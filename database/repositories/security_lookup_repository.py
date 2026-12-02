"""Read securities and their published material in the authenticated market schema."""
from __future__ import annotations

from math import isfinite

from psycopg import DataError, ProgrammingError, sql

from core.market_scope import market_schema
from core.user_scope import current_owner
from database.connection import get_connection


def _schema():
    owner = current_owner()
    if not owner:
        raise ValueError("请先登录后查询证券资料")
    return market_schema(owner)


def _timestamp(column):
    # Legacy source times mix China local times, ISO offsets, compact dates and
    # malformed rows. A date without a time is not evidence of intraday availability.
    stamp = sql.SQL("""CASE WHEN trim({c}) ~ '^([0-9]{{8}}|[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})$'
                           THEN trim({c}) || ' 23:59:59' ELSE trim({c}) END""").format(c=column)
    return sql.SQL("""CASE WHEN ({s}) ~ '^[0-9]{{4}}-?[0-9]{{2}}-?[0-9]{{2}}[T ][0-9]{{2}}:[0-9]{{2}}'
                          AND pg_input_is_valid(({s}), 'timestamp with time zone')
                       THEN ({s})::timestamptz END""").format(s=stamp)


def _prediction_timestamp():
    # Replacements can be backfilled well after the signal date.
    return _timestamp(sql.SQL("coalesce(nullif(updated_at,''),created_at)"))


def _news_timestamp():
    # Date-only notice feeds store midnight after normalization.
    return _timestamp(sql.SQL("""CASE WHEN source='akshare_stock_notice_report'
        AND publish_time ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T]00:00:00$'
        THEN left(publish_time,10) ELSE publish_time END"""))


def security_candidates(mention: str, cutoff: str, *, current_master: bool = False) -> list[dict]:
    schema = _schema()
    with get_connection() as conn:
        conn.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
        available = {r["relname"] for r in conn.execute(
            """SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname=%s AND c.relname = ANY(%s)""",
            (schema, ["stock_basic", "stock_alias", "news_mapping_stock_master", "news_mapping_stock_alias", "model_prediction", "news_chunk"]),
        )}
        inputs = []
        parameters = {"day": cutoff[:10].replace("-", ""), "cutoff":cutoff, "mention": mention, "current": current_master}
        for master, alias_table, code, name, fullname, alias_code, alias in (
            ("stock_basic", "stock_alias", "stock_code", "stock_name", "full_name", "stock_code", "alias_name"),
            ("news_mapping_stock_master", "news_mapping_stock_alias", "code", "name", "fullname", "code", "alias"),
        ):
            if master not in available:
                continue
            join = sql.SQL("")
            alternate = sql.SQL("NULL::text")
            if alias_table in available:
                join = sql.SQL("""LEFT JOIN {} a ON a.{}=m.{} AND a.{}=%(mention)s
                                  AND (%(current)s OR {} <= %(cutoff)s::timestamptz)""").format(
                    sql.Identifier(schema, alias_table), sql.Identifier(alias_code), sql.Identifier(code), sql.Identifier(alias),
                    _timestamp(sql.SQL("a.updated_at")))
                alternate = sql.SQL("a.{}").format(sql.Identifier(alias))
            inputs.append(sql.SQL("""
                SELECT m.{code} AS code, m.{name} AS name, m.{fullname} AS fullname,
                       {alternate} AS alias, {source} AS source, m.{code} AS source_id, {stamp} AS evidenced_at
                FROM {master} m {join}
                WHERE coalesce(replace(m.list_date,'-',''),'') <= %(day)s
                      AND (%(current)s OR {stamp} <= %(cutoff)s::timestamptz)
                """).format(code=sql.Identifier(code), name=sql.Identifier(name), fullname=sql.Identifier(fullname),
                            alternate=alternate, source=sql.Literal(master), master=sql.Identifier(schema, master), join=join,
                            stamp=_timestamp(sql.SQL("m.updated_at"))))
        if "model_prediction" in available:
            inputs.append(sql.SQL("""
                SELECT stock_code, stock_name, NULL::text, NULL::text, 'model_prediction', prediction_id,
                       {stamp} AS evidenced_at
                FROM {table}
                WHERE source_kind='ranking' AND {stamp} <= %(cutoff)s::timestamptz AND replace(trade_date,'-','') = (
                    SELECT max(replace(trade_date,'-','')) FROM {table}
                    WHERE source_kind='ranking' AND {stamp} <= %(cutoff)s::timestamptz AND replace(trade_date,'-','') <=
                        to_char(CASE WHEN %(cutoff)s::timestamptz::time < time '15:00' THEN %(cutoff)s::timestamptz::date - 1
                                     ELSE %(cutoff)s::timestamptz::date END, 'YYYYMMDD'))
                """).format(table=sql.Identifier(schema, "model_prediction"), stamp=_prediction_timestamp()))
        if "news_chunk" in available:
            # Only an issuer-prefixed disclosure with a direct, consistent stock
            # tag can identify a security. Never derive identity from article text.
            inputs.append(sql.SQL("""
                SELECT stock_code, issuer, NULL::text, NULL::text, 'news_chunk', chunk_id, published
                FROM (
                    SELECT stock_code, chunk_id, trim(split_part(replace(title,'：',':'),':',1)) AS issuer,
                           {stamp} AS published
                    FROM {table} WHERE is_announcement=1 AND title ~ '^[^：:]{{2,30}}[：:]'
                      AND regexp_replace(coalesce(stock_codes_json,''),'[[:space:]]','','g')
                              IN ('','[]','["' || stock_code || '"]')
                ) notices WHERE published <= %(cutoff)s::timestamptz
                    AND issuer !~ '^(公告|证券代码|证券简称|关于|提示|标题|来源|资讯|摘要)'
                """).format(stamp=_news_timestamp(), table=sql.Identifier(schema, "news_chunk")))
        if not inputs:
            return []
        statement = sql.SQL("""
            WITH identities(code,name,fullname,alias,source,source_id,evidenced_at) AS ({inputs}), matches AS (
                SELECT *, CASE WHEN code=%(mention)s OR name=%(mention)s OR fullname=%(mention)s THEN 0
                               WHEN alias=%(mention)s THEN 1 ELSE 2 END AS priority
                FROM identities WHERE code=%(mention)s OR alias=%(mention)s
                    OR strpos(name,%(mention)s)>0 OR strpos(fullname,%(mention)s)>0
            ), distinct_codes AS (
                SELECT DISTINCT ON (code) code AS stock_code, name AS stock_name, fullname AS full_name,
                    source, source_id, to_char(evidenced_at,'YYYY-MM-DD HH24:MI:SS') AS source_time, priority
                FROM matches WHERE code ~ '^[0-9]{{6}}$'
                ORDER BY code, priority, evidenced_at DESC NULLS LAST, source, source_id, name
            ) SELECT * FROM distinct_codes ORDER BY priority, stock_code LIMIT 9
            """)

        def read_sources(sources):
            query = statement.format(inputs=sql.SQL(" UNION ALL ").join(sources))
            with conn.transaction():
                return list(conn.execute(query, parameters))

        try:
            return read_sources(inputs)
        except (ProgrammingError, DataError):
            # A legacy optional table may exist but be unreadable (e.g. a
            # missing column or permission). Preserve the same cross-source
            # disambiguation over the sources we can actually read.
            readable = []
            for source in inputs:
                try:
                    read_sources([source])
                except (ProgrammingError, DataError):
                    continue
                readable.append(source)
            if not readable:
                raise
            rows = read_sources(readable)
            if not rows:
                raise  # Missing evidence in an unreadable source is unknown.
            return [{**row, "partial_identity_sources": True} for row in rows]


def announcement_chunks(code: str, start_day: str | None, cutoff: str, limit: int) -> list[dict]:
    # Do not traverse news-to-industry/sector mappings. This tool works with direct issuer tags.
    schema = _schema()
    with get_connection() as conn:
        conn.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
        return list(conn.execute(sql.SQL("""
            WITH timed AS (
                SELECT chunk_id, news_id, chunk_index, left(chunk_text,3500) AS chunk_text, title,
                       publish_time, trade_date, stock_code, stock_codes_json, source, is_announcement, content_level,
                       {stamp} AS published
                FROM {table} WHERE stock_code=%s
            )
            SELECT p.*, e.url FROM (
                SELECT * FROM timed
                WHERE published <= %s::timestamptz AND published >= coalesce(%s::timestamptz,'-infinity'::timestamptz)
                ORDER BY published DESC, news_id, chunk_index, chunk_id LIMIT %s
            ) p LEFT JOIN {events} e USING (news_id)
            ORDER BY p.published DESC, p.news_id, p.chunk_index, p.chunk_id
        """).format(table=sql.Identifier(schema, "news_chunk"), events=sql.Identifier(schema, "news_event"),
                    stamp=_news_timestamp()), (code, cutoff, start_day, limit)))


def published_stock_ranking(code: str, cutoff: str) -> dict:
    """Read one security in the most recent fully available ranking at the cutoff."""
    table = sql.Identifier(_schema(), "model_prediction")
    query = sql.SQL("""
        WITH dated AS (
            SELECT prediction_id, stock_code, trade_date, coalesce(prediction_for_date,'') AS target,
                   model_name, coalesce(CASE WHEN pg_input_is_valid(payload_json,'jsonb')
                       THEN payload_json::jsonb->>'model_version' END,'') AS version,
                   pred_rank, pred_score, confidence, risk_level, {stamp} AS available_at
            FROM {table} WHERE source_kind='ranking' AND replace(trade_date,'-','') <=
                to_char(CASE WHEN %(cutoff)s::timestamptz::time < time '15:00' THEN %(cutoff)s::timestamptz::date - 1
                         ELSE %(cutoff)s::timestamptz::date END, 'YYYYMMDD')
        ), snapshots AS (
            SELECT trade_date, target, model_name, version, count(*) AS universe_size, max(available_at) AS available_at
            FROM dated GROUP BY trade_date, target, model_name, version
            HAVING count(available_at)=count(*) AND max(available_at) <= %(cutoff)s::timestamptz
        )
        SELECT s.trade_date, s.target AS prediction_for_date, s.model_name, s.version AS model_version,
               s.universe_size, s.available_at, d.prediction_id, d.pred_rank AS rank, d.pred_score AS score,
               d.confidence, d.risk_level, count(d.prediction_id) OVER () AS matching_scores
        FROM snapshots s LEFT JOIN dated d
          ON (d.trade_date,d.target,d.model_name,d.version)=(s.trade_date,s.target,s.model_name,s.version)
          AND d.stock_code=%(code)s
        WHERE replace(s.trade_date,'-','')=(SELECT max(replace(trade_date,'-','')) FROM snapshots)
        ORDER BY d.prediction_id IS NULL,s.target,s.model_name,s.version,d.prediction_id LIMIT 2
    """).format(table=table, stamp=_prediction_timestamp())
    with get_connection() as conn:
        conn.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
        records = list(conn.execute(query, {"code": code, "cutoff": cutoff}))
    result = {"source": "model_prediction.ranking", "stock_code": code}
    if not records:
        return {**result, "status": "no_score", "message": "截止时点前没有完整可用的榜单"}
    row = records[0]
    count = row.pop("matching_scores")
    if not count:
        return {**result, "status": "no_score", "trade_date": row["trade_date"], "message": "该股未列入最新一期榜单"}
    if count > 1:
        options = [{k: r[k] for k in ("prediction_for_date", "model_name", "model_version")} for r in records]
        return {**result, "status": "multiple_scores", "trade_date": row["trade_date"],
                "matching_scores": count, "candidates": options, "message": "最新信号日有多条匹配记录，请指定模型或预测目标日"}
    if row["score"] is None or not isfinite(row["score"]) or row["rank"] is None:
        return {**result, "status": "incomplete_score", "trade_date": row["trade_date"]}
    return {**result, "status": "ok", **row}
