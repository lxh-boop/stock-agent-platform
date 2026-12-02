import uuid

from application.security_lookup import stock_research_brief
from core.user_scope import user_scope
from database.connection import get_connection


def test_snapshot_availability_and_same_issuer_news(isolated_postgres_schema, monkeypatch):
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "personal")
    with user_scope("brief_" + uuid.uuid4().hex[:10]):
        with get_connection() as conn:
            conn.execute("""INSERT INTO stock_basic(stock_code,stock_name,updated_at)
                VALUES ('002916','深南电路','2025-01-01'), ('000001','平安银行','2025-01-01')""")
            conn.execute("""INSERT INTO model_prediction(prediction_id,trade_date,prediction_for_date,model_name,
                    stock_code,stock_name,pred_score,pred_rank,updated_at) VALUES
                ('early','2025-06-10','2025-06-11','ranker','002916','深南电路',0.62,2,'2025-06-10 16:00'),
                ('peer','2025-06-10','2025-06-11','ranker','000001','平安银行',0.70,1,'2025-06-10 16:00'),
                ('backfilled','2025-06-11','2025-06-12','ranker','002916','深南电路',0.88,1,'2025-06-11 15:50'),
                ('last_written','2025-06-11','2025-06-12','ranker','000001','平安银行',0.10,2,'2025-06-12 18:00')""")
            conn.execute("""INSERT INTO news_chunk(chunk_id,news_id,chunk_text,stock_code,title,is_announcement,publish_time,source)
                VALUES ('a','article','旧公告','002916','深南电路：业绩公告',1,'2025-06-10 15:59','交易所'),
                ('b','new','只有日期','002916','深南电路：融资公告',1,'2025-06-11 00:00:00','akshare_stock_notice_report'),
                ('c','future','新公告','002916','深南电路：股东会公告',1,'2025-06-12 20:00','交易所'),
                ('d','peer','他股公告','000001','平安银行：公告',1,'2025-06-11 15:50','交易所')""")
            conn.execute("INSERT INTO news_event(news_id,url) VALUES ('article','https://example.org/notice')")

        result = stock_research_brief("深南电路", "2025-06-11 16:00")
        assert result["status"] == "ok"
        ranking = result["ranking"]
        assert (ranking["prediction_id"], ranking["rank"], ranking["universe_size"]) == ("early", 2, 2)
        assert ranking["trade_date"] == "2025-06-10" and ranking["prediction_for_date"] == "2025-06-11"
        announcements = result["evidence"]["announcements"]
        assert [r["chunk_id"] for r in announcements] == ["a"]
        assert announcements[0]["url"] == "https://example.org/notice"
        with_new_data = stock_research_brief("002916.SZ", "2025-06-12 18:05")
        assert with_new_data["ranking"]["prediction_id"] == "backfilled"
        assert [r["chunk_id"] for r in with_new_data["evidence"]["announcements"]] == ["b", "a"]

        with get_connection() as conn:
            conn.execute("""INSERT INTO model_prediction(prediction_id,trade_date,prediction_for_date,model_name,
                    stock_code,stock_name,pred_score,pred_rank,updated_at) VALUES
                ('second','2025-06-11','2025-06-12','another','002916','深南电路',0.9,1,'2025-06-12 18:00')""")
        ambiguous = stock_research_brief("002916", "2025-06-12 18:05")
        assert ambiguous["status"] == "partial" and ambiguous["ranking"]["status"] == "multiple_scores"
        assert "rank" not in ambiguous["ranking"] and ambiguous["evidence"]["announcements"]


def test_legacy_news_schema_cannot_hide_a_verified_stock_score(isolated_postgres_schema, monkeypatch):
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "personal")
    with user_scope("brief_" + uuid.uuid4().hex[:10]):
        with get_connection() as conn:
            conn.execute("""INSERT INTO model_prediction(prediction_id,trade_date,prediction_for_date,model_name,
                    stock_code,stock_name,pred_score,pred_rank,updated_at) VALUES
                ('p','2025-06-10','2025-06-11','ranker','002916','深南电路',0.62,1,'2025-06-10 16:00')""")
            conn.execute("ALTER TABLE news_chunk RENAME COLUMN stock_codes_json TO legacy_codes")
        result = stock_research_brief("深南电路", "2025-06-11 16:00")
        assert result["security"]["stock_code"] == "002916"
        assert result["status"] == "partial" and result["ranking"]["prediction_id"] == "p"
        assert result["evidence"]["status"] == "unavailable"
