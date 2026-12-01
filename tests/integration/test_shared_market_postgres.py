"""Real PostgreSQL shared reads, non-updatable views and private definitions."""
import os
from uuid import uuid4

import pandas as pd
import pytest

from core.user_scope import user_scope, user_schema
from core.market_scope import SHARED_SCHEMA, SHARED_TABLES
from database.connection import get_connection
from database.shared_market import install_shared_market_views

pytestmark = pytest.mark.skipif(os.getenv('STOCK_TEST_DATABASE') != '1', reason='isolated test database only')


@pytest.fixture
def shared(isolated_postgres_schema, monkeypatch, tmp_path):
    from psycopg import sql
    from database.repositories import PredictionRepository
    from factor_storage import refresh_alpha158
    source = 'source_' + uuid4().hex[:12]
    readers = ['reader_' + uuid4().hex[:12] for _ in range(2)]
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'personal')
    with user_scope(source):
        PredictionRepository().replace_snapshot([
            {'date': '2026-11-27', 'code': '000001', 'model_name': 'cross_sectional_ranker', 'score': 0.7, 'rank': 1}
        ], exclusive_scope=True)
        refresh_alpha158(pd.DataFrame({'date': pd.bdate_range('2026-11-23', periods=5),
            'code': '000001', 'open': 10., 'high': 12., 'low': 9., 'close': 11.,
            'volume': 1000., 'vwap': 10.5}), as_of='2026-11-27')
    # An existing reader's old private market table must not shadow shared data.
    with user_scope(readers[0]):
        PredictionRepository().replace_snapshot([
            {'date': '2020-01-01', 'code': '000002', 'model_name': 'cross_sectional_ranker', 'score': 0.1, 'rank': 1}
        ], exclusive_scope=True)
    with get_connection(scoped=False) as conn:
        install_shared_market_views(conn, user_schema(source))
        conn.commit()
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'shared')
    monkeypatch.setenv('STOCK_SHARED_DATA_ROOT', str(tmp_path / 'data'))
    yield source, readers
    with get_connection(scoped=False) as conn:
        conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(SHARED_SCHEMA)))
        for owner in [source, *readers]:
            conn.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(user_schema(owner))))
        conn.commit()


def test_dashboard_dates_follow_committed_shared_rows_not_file_timestamps(shared, monkeypatch):
    from psycopg import sql
    from application.web_read_service import web_read_service
    from config import LATEST_RAW_DATA_PATH
    from core.user_scope import owned_path

    source, readers = shared
    monkeypatch.setattr('scheduler.account_scheduler.completed_signal_date', lambda: '2026-11-30')
    with user_scope(readers[0]):
        path = owned_path(LATEST_RAW_DATA_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        dates = {item['key']: item for item in web_read_service.data_freshness() if item['kind'] == 'trade_date'}
        assert dates['raw_data']['status'] == 'missing'
        assert dates['feature_data']['trade_date'] == dates['ranking']['trade_date'] == '2026-11-27'
        assert dates['feature_data']['status'] == dates['ranking']['status'] == 'stale'
        assert dates['ranking']['expected_date'] == '2026-11-30'

    with get_connection(scoped=False) as conn:
        price_table = sql.Identifier(user_schema(source), 'market_data_daily')
        for day in ('20261127', '2026-11-30'):
            conn.execute(sql.SQL('INSERT INTO {} (trade_date, stock_code) VALUES (%s,%s)').format(price_table),
                         (day, '000001'))
        conn.commit()
    with user_scope(readers[1]):
        market = next(item for item in web_read_service.data_freshness() if item['key'] == 'raw_data')
        assert market['trade_date'] == '2026-11-30'
        assert market['status'] == 'ready'


def test_all_users_share_existing_data_without_market_table_copies(shared):
    from database.repositories import PredictionRepository
    from database.alpha158_store import Alpha158Store
    from database.repositories.research_data_repository import ResearchDataRepository
    from backtesting.store import catalog
    _, readers = shared
    for user in readers:
        with user_scope(user):
            rows = PredictionRepository().list_latest_predictions()
            assert rows[0]['trade_date'] == '2026-11-27'
            assert rows[0]['pred_score'] == 0.7
            assert len(Alpha158Store().read()) == 5
            assert ResearchDataRepository().catalog()['tables']['alpha158_daily']['row_count'] == 5
            assert catalog()['coverage']['end_date'] == '2026-11-27'
    with get_connection(scoped=False) as conn:
        tables = conn.execute('SELECT table_name FROM information_schema.tables WHERE table_schema=%s',
                              (user_schema(readers[1]),)).fetchall()
        assert not set(r['table_name'] for r in tables) & set(SHARED_TABLES)


def test_shared_data_cannot_be_changed_through_user_connection(shared):
    import psycopg
    _, readers = shared
    with user_scope(readers[0]), get_connection() as conn:
        conn.commit()
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            conn.execute('UPDATE model_prediction SET pred_score=999')
        conn.rollback()
        assert conn.execute('SELECT pred_score FROM model_prediction').fetchone()['pred_score'] == 0.7


def test_private_factor_definitions_and_reports_stay_private(shared):
    from psycopg import sql
    from psycopg.types.json import Jsonb
    from backtesting.store import _reports, get_report
    from application.factor_catalog_service import FactorCatalogService
    from database.repositories.research_data_repository import ResearchDataRepository
    _, readers = shared
    report_id = uuid4()
    with user_scope(readers[0]):
        FactorCatalogService().create(name='private factor', expression='shift(close, 1)',
            request_id='private-test', idempotency_key='private-test', confirmed=True)
        assert any(d['source'] == 'custom' for d in ResearchDataRepository().definitions())
        with get_connection() as conn:
            table = _reports(conn)
            conn.execute(sql.SQL('INSERT INTO {} (run_id, report) VALUES (%s,%s)').format(table),
                         (report_id, Jsonb({'kind': 'backtest', 'private_marker': 'owner-only'})))
        assert get_report(str(report_id))['private_marker'] == 'owner-only'
    with user_scope(readers[1]):
        with pytest.raises(KeyError):
            get_report(str(report_id))
        FactorCatalogService().catalog()
        assert not any(d['source'] == 'custom' for d in ResearchDataRepository().definitions())
        with get_connection() as conn:
            assert conn.execute("SELECT to_regclass(%s) AS name", (SHARED_SCHEMA + '.factor_catalog',)).fetchone()['name'] is None
