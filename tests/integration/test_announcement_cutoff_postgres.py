"""Publication time, issuer tags and candidate limits on authentic PostgreSQL."""
import uuid

from core.user_scope import user_scope
from database.connection import get_connection
from database.repositories.security_lookup_repository import announcement_chunks, security_candidates


def test_issuer_and_real_publication_cutoff_apply_before_limit(isolated_postgres_schema, monkeypatch):
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "personal")
    with user_scope("notice_" + uuid.uuid4().hex[:10]):
        with get_connection() as conn:
            conn.execute("""INSERT INTO stock_basic(stock_code,stock_name,updated_at) VALUES
                ('601318','中国平安','2025-01-02 12:00'),('000001','平安银行','2025-01-02 12:00')""")
            columns = """INSERT INTO news_chunk(chunk_id,news_id,chunk_text,title,stock_code,trade_date,publish_time)
                         VALUES (%s,'sample','正文','公告',%s,%s,%s)"""
            with conn.cursor() as cursor:
                cursor.executemany(columns, [
                    ("before","601318","2025-11-27","2025-11-27 14:35:00"),
                    ("after_close","601318","2025-11-28","2025-11-27T11:00:00Z"),
                    ("unknown_hour","601318","2025-11-27","20251127"),
                    ("invalid","601318","2025-11-27","2025-13-99 12:00"),
                    ("other","000001","2025-11-27","2025-11-27 15:00:00"),
                    *[(f"future{i}", "601318","2025-11-28","2025-11-28 00:00:00") for i in range(12)],
                ])
        assert {r["stock_code"] for r in security_candidates("平安", "2025-11-27 15:00:00")} == {"601318", "000001"}
        assert [r["chunk_id"] for r in announcement_chunks("601318", None, "2025-11-27 15:00:00", 1)] == ["before"]
        assert [r["chunk_id"] for r in announcement_chunks("601318", "2025-11-27", "2025-11-27 20:00:00", 2)] == ["after_close", "before"]
        assert announcement_chunks("601318", "2025-11-27", "2025-11-27 23:59:59", 1)[0]["chunk_id"] == "unknown_hour"


def test_historical_identity_is_attested_by_issuer_and_cutoff(isolated_postgres_schema, monkeypatch):
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "personal")
    with user_scope("identity_" + uuid.uuid4().hex[:10]):
        with get_connection() as conn:
            conn.execute("""INSERT INTO model_prediction(prediction_id,trade_date,stock_code,model_name,stock_name)
                VALUES ('later','2025-12-02','600011','test','更名甲')""")
            conn.execute("""INSERT INTO stock_basic(stock_code,stock_name,updated_at)
                VALUES ('600011','更名甲','2025-12-02 15:00:00')""")
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO news_chunk(chunk_id,news_id,chunk_text,title,stock_code,stock_codes_json,
                    publish_time,is_announcement) VALUES (%s,'news','正文提及乙集团',%s,%s,%s,%s,%s)""", [
                    ("old","甲能源：业绩公告","600011",'["600011"]',"2025-11-10 09:00:00",1),
                    ("other","甲科技:公告","600012",'["600012"]',"2025-11-10 09:00:00",1),
                    ("renamed","更名甲：交易披露","600011",'["600011"]',"2025-11-11 15:30:00",1),
                    ("article","乙集团：报道","600011",'["600011"]',"2025-11-10 09:00:00",0),
                    ("cross","丁股份：公告","600011",'["600012"]',"2025-11-10 09:00:00",1),
                ])
        cutoff = "2025-11-11 15:00:00"
        historical = security_candidates("600011", cutoff)
        assert [(r["stock_name"], r["source"], r["source_id"]) for r in historical] == [("甲能源", "news_chunk", "old")]
        assert security_candidates("甲能源", cutoff)[0]["stock_code"] == "600011"
        assert not security_candidates("更名甲", cutoff)
        assert not security_candidates("乙集团", cutoff) and not security_candidates("丁股份", cutoff)
        assert {r["stock_code"] for r in security_candidates("甲", cutoff)} == {"600011","600012"}
        assert security_candidates("600011", "2025-11-11 16:00:00")[0]["stock_name"] == "更名甲"
