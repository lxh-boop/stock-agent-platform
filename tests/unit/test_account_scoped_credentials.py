"""Regression tests: user credentials live in user_account and never cross users."""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from core.config.user_credentials import decrypt_credential, encrypt_credential
import application.user_credentials_service as service


class FakeAccounts:
    records = {}

    def account_settings(self, user_id):
        if user_id not in self.records:
            raise ValueError("account_not_found_or_disabled")
        return dict(self.records[user_id])

    def save_account_settings(self, user_id, *, config, llm_ciphertext, tushare_ciphertext):
        self.records[user_id].update(config=dict(config), llm_api_key_ciphertext=llm_ciphertext)
        if tushare_ciphertext is not None:
            self.records[user_id]["tushare_token_ciphertext"] = tushare_ciphertext


@pytest.fixture()
def accounts(monkeypatch):
    monkeypatch.setenv("STOCK_USER_CREDENTIAL_KEY", Fernet.generate_key().decode("ascii"))
    FakeAccounts.records = {
        user: {"config": {}, "llm_api_key_ciphertext": "", "tushare_token_ciphertext": ""}
        for user in ("alice", "bob")
    }
    monkeypatch.setattr(service, "AuthRepository", FakeAccounts)
    return FakeAccounts.records


def test_user_tokens_are_encrypted_and_isolated(accounts):
    service.update_user_settings(
        "alice", config={"llm_mode": "api", "llm_api_model": "test-model"},
        llm_key="alice-key", tushare_token="alice-tushare",
    )
    assert "alice-key" not in str(accounts["alice"])
    assert accounts["bob"]["llm_api_key_ciphertext"] == ""
    assert decrypt_credential(accounts["alice"]["llm_api_key_ciphertext"]) == "alice-key"
    assert service.get_user_tushare_token("alice") == "alice-tushare"
    assert service.get_user_llm_settings("alice").credential == "alice-key"
    with pytest.raises(ValueError, match="user_llm_credential_not_configured"):
        service.get_user_llm_settings("bob")
    with pytest.raises(ValueError, match="user_tushare_token_not_configured"):
        service.get_user_tushare_token("bob")
    assert service.public_user_settings("alice")["llm_configured"] is True
    assert "alice-key" not in str(service.public_user_settings("alice"))


def test_clear_key_does_not_affect_other_account(accounts):
    service.update_user_settings("alice", config={}, llm_key="alice-key")
    service.update_user_settings("bob", config={}, llm_key="bob-key")
    service.update_user_settings("alice", config={}, clear_llm=True)
    assert accounts["alice"]["llm_api_key_ciphertext"] == ""
    assert decrypt_credential(accounts["bob"]["llm_api_key_ciphertext"]) == "bob-key"


def test_encryption_fails_closed_without_master_key(monkeypatch):
    monkeypatch.delenv("STOCK_USER_CREDENTIAL_KEY", raising=False)
    with pytest.raises(RuntimeError, match="user_credential_encryption_key_not_configured"):
        encrypt_credential("secret")


def test_shared_web_settings_protect_provider_token_and_allow_model_changes(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import Mock

    from database.repositories.auth_repository import AuthRepository
    from server.api.routers.web_settings import router
    from server.api.security import AuthUser, require_user

    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "shared")
    monkeypatch.setenv("STOCK_USER_CREDENTIAL_KEY", Fernet.generate_key().decode("ascii"))
    encrypted = encrypt_credential("private-provider-test-value")
    account = {"llm_config_json": "{}", "tushare_token_ciphertext": encrypted}
    store = Mock()
    monkeypatch.setattr(AuthRepository, "__init__", lambda self: setattr(self, "store", store))
    monkeypatch.setattr(AuthRepository, "get_account", lambda self, user: account)
    monkeypatch.setattr("scheduler.account_scheduler.public_status", lambda user: {})
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_user] = lambda: AuthUser("cht1", "", "user")
    path = "/api/v1/web/settings"
    valid = dict(request_id="1", idempotency_key="1", confirmed=True, llm_mode="api", api_model="test")
    with TestClient(app) as client:
        for change in ({"tushare_credential": "replacement"}, {"clear_tushare_credential": True}):
            response = client.put(path, json={**valid, **change}).json()
            assert response["success"] is False
            assert response["error"]["details"]["reason"] == "shared_market_personal_download_disabled"
        store.update.assert_not_called()
        settings = client.get(path).json()["data"]
        assert settings["market_data"]["mode"] == "shared"
        assert settings["credentials"]["tushare_configured"] is False
        assert not any(settings["configuration"]["tushare"].values())
        assert "private-provider-test-value" not in str(settings) and encrypted not in str(settings)
        result = client.put(path, json={**valid, "api_credential": "new-model-key"}).json()
        assert result["success"] is True
    changes = [call.args[2] for call in store.update.call_args_list]
    assert changes and all("tushare_token_ciphertext" not in update for update in changes)
    assert decrypt_credential(changes[0]["llm_api_key_ciphertext"]) == "new-model-key"


def test_shared_runtime_does_not_resolve_provider_token(accounts, monkeypatch):
    accounts["alice"]["tushare_token_ciphertext"] = "unreadable-on-purpose"
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "shared")
    monkeypatch.setattr(FakeAccounts, "scheduler_settings", lambda self, user: {}, raising=False)
    assert service.private_credential_for_user("alice", "tushare_token") == ""
    assert service.runtime_config_for_user("alice")["tushare_token"] == ""


def test_personal_provider_token_can_still_be_replaced_and_cleared(accounts, monkeypatch):
    monkeypatch.setenv("STOCK_MARKET_DATA_MODE", "personal")
    service.update_user_settings("alice", config={}, tushare_token="personal-test-value")
    assert service.get_user_tushare_token("alice") == "personal-test-value"
    service.update_user_settings("alice", config={}, clear_tushare=True)
    assert accounts["alice"]["tushare_token_ciphertext"] == ""
