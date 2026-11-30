"""Offline contracts for the first service extraction."""
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from server.task_runtime.manager import TaskManager
from server.task_runtime.routing import execution_service_for, service_tasks
from server.task_runtime.handlers import resolve_queued_agent_settings


def _manager():
    manager = TaskManager.__new__(TaskManager)
    manager.store = Mock()
    manager._lock = threading.RLock()
    manager._processes = {}
    manager._spawn = Mock()
    return manager


def test_routing_and_legacy_fallback(monkeypatch):
    monkeypatch.setenv("STOCK_TASK_EXECUTION_MODE", "local")
    assert execution_service_for("agent.run") == "api"
    monkeypatch.setenv("STOCK_TASK_EXECUTION_MODE", "distributed")
    assert execution_service_for("agent.run") == "agent"
    assert execution_service_for("agent.resume") == "agent"
    assert execution_service_for("backtest.run") == "research"
    assert execution_service_for("paper-trading.update") == "market"
    assert execution_service_for("paper-profile.scheduler-manual") == "market"
    assert execution_service_for("diagnostic.sleep") == "api"
    assert service_tasks("research") == ("backtest.run",)


def test_queued_task_does_not_spawn_or_persist_secret(monkeypatch):
    import server.task_runtime.manager as module

    monkeypatch.setenv("STOCK_TASK_EXECUTION_MODE", "distributed")
    monkeypatch.setattr(module, "get_service_settings", lambda: SimpleNamespace(max_concurrent_tasks=4))
    manager = _manager()
    manager.store.get.return_value = {"status": "queued"}
    result = manager.submit(task_type="agent.run", owner_id="alice",
        kwargs={"user_id": "alice", "llm_settings_descriptor": {"mode": "api", "config_hash": "frozen"}},
        max_retries=3, secrets={"llm_credential": "must-not-persist"})
    assert result["status"] == "queued"
    manager._spawn.assert_not_called()
    saved = manager.store.create.call_args.kwargs
    assert saved["execution_service"] == "agent" and saved["max_retries"] == 0
    assert "must-not-persist" not in repr(saved)


def test_claim_and_cancel_respect_execution_owner():
    manager = _manager()
    manager.store.get.return_value = {"execution_service": "agent", "task_type": "agent.run",
        "status": "running", "owner_id": "alice"}
    manager.store.owns_claim.return_value = False
    with pytest.raises(PermissionError):
        manager.launch_claimed("task_one", "agent", "stale")
    manager._spawn.assert_not_called()
    manager.store.owns_claim.return_value = True
    manager.launch_claimed("task_one", "agent", "current")
    manager._spawn.assert_called_once_with("task_one", "alice", claim_token="current", service="agent")
    manager.store.request_cancel.return_value = {"execution_service": "agent", "status": "cancelling"}
    assert manager.cancel("task_one")["status"] == "cancelling"
    manager.store.update.assert_not_called()


def test_queued_agent_key_uses_only_matching_profile(monkeypatch):
    import application.user_credentials_service as credentials
    from core.user_scope import user_scope

    frozen = dict(mode="api", config_hash="h", profile_id="p", provider="openai_compatible",
                  base_url="https://example.invalid/v1", model="m")
    settings = SimpleNamespace(**frozen, is_configured=True, credential="private")
    resolver = Mock(return_value=settings)
    monkeypatch.setattr(credentials, "get_user_llm_settings", resolver)
    with user_scope("alice"):
        assert resolve_queued_agent_settings(frozen, "alice") is settings
        with pytest.raises(ValueError, match="profile_changed"):
            resolve_queued_agent_settings({**frozen, "base_url": "https://other.invalid/v1"}, "alice")
        with pytest.raises(PermissionError):
            resolve_queued_agent_settings(frozen, "bob")
    assert all(call.args == ("alice",) for call in resolver.call_args_list)
