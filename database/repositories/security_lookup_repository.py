"""Read securities and their published material in the authenticated market schema."""
from __future__ import annotations

from psycopg import sql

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
                       (trade_date || ' 15:00:00')::timestamptz AS evidenced_at
                FROM {table}
                WHERE source_kind='ranking' AND replace(trade_date,'-','') = (
                    SELECT max(replace(trade_date,'-','')) FROM {table}
                    WHERE source_kind='ranking' AND replace(trade_date,'-','') <=
                        to_char(CASE WHEN %(cutoff)s::timestamptz::time < time '15:00' THEN %(cutoff)s::timestamptz::date - 1
                                     ELSE %(cutoff)s::timestamptz::date END, 'YYYYMMDD'))
                """).format(table=sql.Identifier(schema, "model_prediction")))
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
                """).format(stamp=_timestamp(sql.Identifier("publish_time")), table=sql.Identifier(schema, "news_chunk")))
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
            """).format(inputs=sql.SQL(" UNION ALL ").join(inputs))
        return list(conn.execute(statement, parameters))


def announcement_chunks(code: str, start_day: str | None, cutoff: str, limit: int) -> list[dict]:
    # Do not traverse news-to-industry/sector mappings. This tool works with direct issuer tags.
    table = sql.Identifier(_schema(), "news_chunk")
    with get_connection() as conn:
        conn.execute("SET LOCAL TIME ZONE 'Asia/Shanghai'")
        return list(conn.execute(sql.SQL("""
            WITH timed AS (
                SELECT chunk_id, news_id, chunk_index, left(chunk_text,3500) AS chunk_text, title,
                       publish_time, trade_date, stock_code, stock_codes_json, source, is_announcement, content_level,
                       {stamp} AS published
                FROM {table} WHERE stock_code=%s
            )
            SELECT * FROM timed
            WHERE published <= %s::timestamptz AND published >= coalesce(%s::timestamptz,'-infinity'::timestamptz)
            ORDER BY published DESC, news_id, chunk_index, chunk_id
            LIMIT %s
        """).format(table=table,stamp=_timestamp(sql.Identifier("publish_time"))), (code, cutoff, start_day, limit)))
