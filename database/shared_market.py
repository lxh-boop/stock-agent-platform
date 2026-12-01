"""Install read-only references to an existing dataset, without copying or deleting it."""
from __future__ import annotations

from core.market_scope import SHARED_SCHEMA, SHARED_TABLES, validate_source_schema


def install_shared_market_views(conn, source_schema: str) -> dict:
    from psycopg import sql

    source = validate_source_schema(source_schema)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("shared-market-install",))
    from core.market_release import published_generation
    state = published_generation(conn)
    if state and state["source_schema"] != source:
        raise ValueError("managed_market_source_switch_requires_republication")
    available = {row["table_name"] for row in conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema=%s AND table_type='BASE TABLE'",
        (source,),
    ).fetchall()}
    required = set(SHARED_TABLES) - {"alpha158_daily", "alpha158_state", "backtest_index_cache"}
    if not required <= available:
        raise ValueError("shared_market_source_tables_missing")
    if ("alpha158_daily" in available) != ("alpha158_state" in available):
        raise ValueError("shared_market_alpha158_incomplete")
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(SHARED_SCHEMA)))
    existing = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema=%s", (SHARED_SCHEMA,)
    ).fetchall()
    if any(row["table_name"] not in SHARED_TABLES for row in existing):
        raise ValueError("shared_market_schema_contains_private_tables")
    installed = []
    for name in SHARED_TABLES:
        if name not in available:
            # Do not retain a view referencing a previous dataset when switching sources.
            if any(row["table_name"] == name for row in existing):
                raise ValueError("shared_market_source_switch_requires_review")
            continue
        # UNION makes this non-updatable while allowing read predicates to use source indexes.
        conn.execute(sql.SQL("CREATE OR REPLACE VIEW {} AS SELECT * FROM {} UNION ALL SELECT * FROM {} WHERE false").format(
            sql.Identifier(SHARED_SCHEMA, name), sql.Identifier(source, name), sql.Identifier(source, name)))
        installed.append(name)
    return {"schema": SHARED_SCHEMA, "tables": installed, "copies_created": 0}
