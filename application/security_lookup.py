"""Point-in-time, issuer-scoped lookup for named stock research."""
from __future__ import annotations

import json
import re
from psycopg import Error as DatabaseError

from application.research_data_service import normalize_security, parse_day
from database.repositories.security_lookup_repository import announcement_chunks, published_stock_ranking, security_candidates
from rag.bm25_retriever import BM25Retriever
from rag.decision_time import market_time, normalize_cutoff, published_before
from rag.schemas import RagChunk

_QUERY_DAY = re.compile(r"(?:[0-9]{4}\s*[-/年]\s*)?[0-9]{1,2}\s*[-/月]\s*[0-9]{1,2}\s*日?")

def resolve_security(mention: str, as_of: str | None = None) -> dict:
    term = str(mention or "").strip()
    if not 2 <= len(term) <= 100:
        raise ValueError("请输入公司名称或六位证券代码")
    if re.fullmatch(r"[0-9]+(?:\.[A-Za-z]+)?", term):
        term = normalize_security(term)
    cutoff = normalize_cutoff(as_of)
    rows = security_candidates(term, cutoff, current_master=not as_of)
    exact = [row for row in rows if row["priority"] == 0]
    # Only canonical names, full names and codes override substring suggestions.
    # A short alias that also points at another issuer's name needs clarification.
    choices = exact or rows
    # A weak alias cannot disambiguate the issuer while an identity source is down.
    resolved = len(choices) == 1 and (choices[0]["priority"] == 0 or (
        choices[0]["priority"] == 1 and not choices[0].get("partial_identity_sources")))
    candidates = [{k: row.get(k) for k in ("stock_code", "stock_name", "full_name", "source", "source_id", "source_time")}
                  for row in choices[:8]]
    return {"status": "resolved" if resolved else "ambiguous" if choices else "not_found",
            "candidates": candidates, "as_of": cutoff, "more_candidates": len(choices) > len(candidates)}


def _issuer_chunk(row: dict, security: dict, cutoff: str, since: str | None) -> bool:
    code = security["stock_code"]
    if row.get("stock_code") != code or not published_before(row.get("publish_time"), cutoff):
        return False
    if since and market_time(row["publish_time"]).date().isoformat() < since:
        return False
    labels = row.get("stock_codes_json")
    if labels:
        try:
            labels = json.loads(labels) if isinstance(labels, str) else labels
            if not isinstance(labels, list) or any(normalize_security(str(item)) != code for item in labels):
                return False
        except (ValueError, TypeError):
            return False
    title = str(row.get("title") or "")
    names = [n for n in (security["stock_name"], security.get("full_name"), code) if n]
    header = re.split(r"[:：]", title, maxsplit=1)
    if len(header) == 2 and len(header[0]) <= 15:
        return any(n in header[0] for n in names)
    # Supplemental reports with passing mentions or several issuer tags cannot
    # establish facts about this issuer. Restrict reports to titles naming it.
    return bool(row.get("is_announcement")) or any(n in title for n in names)


def _evidence(chunk: RagChunk, *, overview: bool = False) -> dict:
    result = {"chunk_id": chunk.chunk_id, "news_id": chunk.news_id, "title": chunk.title,
            "published_at": chunk.publish_time, "trade_date": chunk.trade_date, "source": chunk.source, "content_level": chunk.content_level,
            "url": chunk.url if chunk.url.startswith(("https://", "http://")) else "",
            "excerpt": chunk.chunk_text[:850], "excerpt_truncated": len(chunk.chunk_text) > 850}
    if not overview:
        return result
    # The notice feed sometimes labels a title plus the distributor's legal
    # footer as full_text. Only the text actually delivered can support a claim.
    text = re.split(r"(?:数据来源|文章来源|郑重声明|免责声明)\s*[:：]", result["excerpt"], maxsplit=1)[0].strip()
    title = re.sub(r"[\W_]+", "", chunk.title).casefold()
    content = re.sub(r"[\W_]+", "", text).casefold()
    if chunk.content_level == "title_only" or not content or content in title or (title and not content.replace(title, "")):
        result.update(content_level="title_only", citation_scope="title_and_date",
                      excerpt="", excerpt_truncated=False)
    else:
        result.update(content_level="excerpt", citation_scope="quoted_excerpt", excerpt=text)
    return result


def search_announcements(security: str, query: str = "", as_of: str | None = None,
                         start_date: str | None = None, limit: int = 4) -> dict:
    if not 1 <= limit <= 6:
        raise ValueError("每类结果最多返回六个证据片段")
    if len(query) > 400:
        raise ValueError("请缩短公告事项描述")
    resolution = resolve_security(security, as_of)
    cutoff = resolution["as_of"]
    since = parse_day(start_date).isoformat() if start_date else None
    if since and since > cutoff[:10]:
        raise ValueError("开始日期晚于查询截止时点")
    if resolution["status"] != "resolved":
        return {**resolution, "announcements": [], "related_reports": []}
    issuer = resolution["candidates"][0]
    return _announcements_for_issuer(issuer, cutoff, since, query, limit)


def _announcements_for_issuer(issuer: dict, cutoff: str, since: str | None, query: str, limit: int,
                              *, overview: bool = False) -> dict:
    # Bound memory on heavily covered issuers; callers can narrow the interval
    # when the coverage marker is set. Keep search strictly within that interval.
    scan_limit = 600
    rows = announcement_chunks(issuer["stock_code"], since, cutoff, scan_limit + 1)
    chunks = [RagChunk.from_mapping(row) for row in rows[:scan_limit] if _issuer_chunk(row, issuer, cutoff, since)]
    # Dates and issuer names have already constrained the candidate set. In
    # full user questions these common tokens can swamp rarer disclosure terms.
    topic = _QUERY_DAY.sub(" ", query)
    for label in (issuer["stock_code"], issuer["stock_name"], issuer.get("full_name")):
        if label:
            topic = topic.replace(label, " ")
    if topic.strip() and chunks:
        retriever = BM25Retriever().build_index(chunks)
        by_id = {chunk.chunk_id: chunk for chunk in chunks}
        def ranked(text, announced):
            hits = retriever.search(text, top_k=limit, metadata_filter={"is_announcement": announced})
            return [by_id[hit.chunk_id] for hit in hits]
        disclosures = ranked(topic, True)
        # Official feeds sometimes provide only the title. Use the returned
        # disclosure title to find independently labeled reports about the same event.
        supporting_query = topic + " " + disclosures[0].title if disclosures else topic
        supporting = ranked(supporting_query, False)
    else:
        disclosures = [c for c in chunks if c.is_announcement][:limit]
        supporting = [c for c in chunks if not c.is_announcement][:limit]
    guidance = {}
    if overview:
        # The general overview cites one source class at a time. Keep broader
        # search available for a user who explicitly requests a media review.
        supporting = [] if disclosures else [c for c in chunks if not c.is_announcement and c.source.strip()][:1]
        if disclosures:
            guidance = {"source_mode": "issuer_disclosures", "citation_rule":
                        "仅据各公告本条片段引用。title_and_date 只确认该标题及披露日期，没有正文可核实经营细节。"}
        elif supporting:
            guidance = {"source_mode": "media_only", "citation_rule":
                        "本次只有媒体报道。逐条写明所列媒体及日期，经营说法须归于该报道，不能称为已查证的公司公告。"}
    return {"status": "evidence_found" if disclosures or supporting else "no_evidence", **guidance,
            "security": issuer, "as_of": cutoff, "start_date": since, "scan_truncated": len(rows) > scan_limit,
            "announcements": [_evidence(c, overview=overview) for c in disclosures],
            "related_reports": [_evidence(c, overview=overview) for c in supporting]}


def stock_research_brief(security: str, as_of: str | None = None) -> dict:
    resolution = resolve_security(security, as_of)
    if resolution["status"] != "resolved":
        return resolution
    issuer = resolution["candidates"][0]
    cutoff = resolution["as_of"]
    try:
        ranking = published_stock_ranking(issuer["stock_code"], cutoff)
    except (DatabaseError, OSError, RuntimeError):
        ranking = {"status": "unavailable", "message": "评分数据源暂时不可用"}
    try:
        evidence = _announcements_for_issuer(issuer, cutoff, None, "", 2, overview=True)
    except (DatabaseError, OSError, RuntimeError):
        evidence = {"status": "unavailable", "message": "公告资料库暂时不可用",
                    "announcements": [], "related_reports": []}
    if ranking["status"] == "ok" and evidence["announcements"]:
        status = "ok"
    elif ranking["status"] == "ok" or evidence["status"] == "evidence_found":
        status = "partial"
    else:
        status = "no_data"
    return {"status": status, "security": issuer, "as_of": cutoff, "ranking": ranking, "evidence": evidence}
