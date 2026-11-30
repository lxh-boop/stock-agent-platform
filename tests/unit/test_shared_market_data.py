from pathlib import Path

import pytest

from core.market_scope import shared_market_enabled, market_schema, SHARED_SCHEMA
from core.user_scope import user_scope, owned_path, workspace


def test_shared_paths_do_not_share_outputs_or_other_user_files(monkeypatch, tmp_path):
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'shared')
    monkeypatch.setenv('STOCK_USER_WORKSPACE_ROOT', str(tmp_path / 'users'))
    root = tmp_path / 'users' / 'source_owner' / 'data'
    monkeypatch.setenv('STOCK_SHARED_DATA_ROOT', str(root))
    for user in ('alice', 'bob'):
        with user_scope(user):
            assert owned_path('data/prices.csv') == root / 'prices.csv'
            assert owned_path(root / 'prices.csv') == root / 'prices.csv'
            assert owned_path('outputs/report.json') == workspace(user) / 'outputs/report.json'
            with pytest.raises(ValueError):
                owned_path(root.parent / 'outputs/private.json')
            with pytest.raises(ValueError):
                owned_path('data/../outputs/private.json')
            assert market_schema(user) == SHARED_SCHEMA


def test_shared_mode_blocks_download_even_with_explicit_personal_token(monkeypatch):
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'shared')
    from data_tushare import get_token
    from application.user_daily_service import submit_personal_daily, run_personal_daily
    from application.user_credentials_service import get_user_tushare_token
    with user_scope('alice'):
        for operation in (lambda: get_token('do-not-use'), lambda: get_user_tushare_token('alice'),
                          lambda: submit_personal_daily('alice'), lambda: run_personal_daily('alice')):
            with pytest.raises(ValueError, match='共享数据'):
                operation()


def test_shared_dispatcher_never_enumerates_user_schedules(monkeypatch):
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'shared')
    from scheduler import account_scheduler
    monkeypatch.setattr(account_scheduler, 'AuthRepository', lambda: pytest.fail('must not submit per-user jobs'))
    account_scheduler.dispatch_due_accounts()


def test_invalid_mode_fails_closed(monkeypatch):
    monkeypatch.setenv('STOCK_MARKET_DATA_MODE', 'typo')
    with pytest.raises(ValueError, match='invalid_market_data_mode'):
        shared_market_enabled()
