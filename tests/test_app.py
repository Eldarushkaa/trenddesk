from dataclasses import replace
import math

from fastapi.testclient import TestClient
import pytest

from trenddesk.app import create_app
from trenddesk.auth import hash_password
from trenddesk.runtime import Runtime, normalize_account, normalize_closed_trade, now_ms
from trenddesk.settings import Settings


class NoNetworkClient:
    def get(self, *args, **kwargs):
        raise AssertionError("No real exchange calls belong in API tests")

    def post(self, *args, **kwargs):
        raise AssertionError("No real exchange writes belong in API tests")


@pytest.fixture
def app_client(tmp_path):
    settings = Settings(tmp_path, "https://testserver", hash_password("test-password"), worker_enabled=False)
    runtime = Runtime(settings, client=NoNetworkClient())
    app = create_app(settings, runtime)
    with TestClient(app, base_url="https://testserver") as client:
        yield client, runtime


HEADERS = {"X-Requested-With": "TrendDesk", "Origin": "https://testserver"}


def sign_in(client):
    response = client.post("/api/login", json={"password": "test-password"}, headers=HEADERS)
    assert response.status_code == 200
    return response


def test_private_api_requires_login_and_secure_cookie(app_client):
    client, runtime = app_client
    assert client.get("/api/state").status_code == 401
    response = sign_in(client)
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie
    result = client.get("/api/state").json()
    assert result["live_enabled"] is False
    assert "api_key" not in str(result)
    assert client.get("/api/state").headers["cache-control"] == "no-store"


def test_cross_origin_cannot_change_configuration(app_client):
    client, runtime = app_client
    sign_in(client)
    result = client.put("/api/config", json={"expected_version": 1, "risk_fraction": .005},
                        headers=HEADERS | {"Origin": "https://attacker.example"})
    assert result.status_code == 403
    assert runtime.config["version"] == 1


def test_configuration_is_versioned_and_pauses_entries(app_client):
    client, runtime = app_client
    sign_in(client)
    # Fake persisted state tests control semantics, without a running worker.
    runtime.execution.update(live_enabled=True, entries_paused=False)
    result = client.put("/api/config", json={"expected_version": 1, "risk_fraction": .005}, headers=HEADERS)
    assert result.status_code == 200
    assert runtime.config["version"] == 2
    assert runtime.execution["entries_paused"] is True
    stale = client.put("/api/config", json={"expected_version": 1, "risk_fraction": .01}, headers=HEADERS)
    assert stale.status_code == 409
    assert runtime.config["risk_fraction"] == .005
    restarted = Runtime(runtime.settings, client=NoNetworkClient())
    assert restarted.config["version"] == 2
    assert restarted.execution["entries_paused"] is True


def test_invalid_configuration_cannot_cross_execution_cap(app_client):
    client, runtime = app_client
    sign_in(client)
    assert client.put("/api/config", json={"expected_version": 1, "risk_fraction": .11}, headers=HEADERS).status_code == 422
    assert client.put("/api/config", json={"expected_version": 1, "ema_span": 3.5}, headers=HEADERS).status_code == 422
    assert client.put("/api/config", json={"expected_version": 1, "live_enabled": True}, headers=HEADERS).status_code == 422


def test_activation_cannot_bypass_confirmation_or_readiness(app_client):
    client, runtime = app_client
    sign_in(client)
    runtime.account = {"fetched_at": now_ms()}
    for action in ["enable_live", "resume"]:
        response = client.post("/api/control", json={"action": action}, headers=HEADERS)
        assert response.status_code == 409
    response = client.post("/api/control", json={"action": "enable_live", "confirmation": "ENABLE LIVE TRADING"}, headers=HEADERS)
    assert response.status_code == 409
    assert not runtime.execution["live_enabled"]


def test_logout_revokes_server_side_session(app_client):
    client, runtime = app_client
    sign_in(client)
    token = client.cookies.get("trenddesk_session")
    assert client.post("/api/logout", json={}, headers=HEADERS).status_code == 200
    assert not runtime.store.check_session(token)


def account_fixture():
    coin = {"coin": "USDT", "equity": "118.12", "walletBalance": "118.12", "totalPositionIM": "10", "totalOrderIM": "5", "locked": "1", "bonus": "2", "spotBorrow": "0", "borrowAmount": "0", "accruedInterest": "0"}
    return {"coin": [coin], "totalEquity": "117.98"}, coin


def test_isolated_available_balance_uses_documented_coin_formula():
    wallet, coin = account_fixture()
    result = normalize_account(wallet, {"marginMode": "ISOLATED_MARGIN"}, [], [{"symbol": "ETHUSDT", "size": "0", "positionIdx": 0, "leverage": "3"}], [], {"takerFeeRate": ".001"}, {"readOnly": 0, "permissions": {"ContractTrade": ["Order", "Position"]}}, 123)
    assert result["available_balance"] == pytest.approx(100.12)
    assert result["available_balance_verified"] is True
    assert result["equity"] == 118.12
    assert result["equity_usd"] == 117.98
    assert result["api_can_trade"] is True


@pytest.mark.parametrize("field,value", [("totalPositionIM", ""), ("borrowAmount", "1"), ("walletBalance", "NaN")])
def test_missing_collateral_or_borrow_fails_closed(field, value):
    wallet, coin = account_fixture()
    coin[field] = value
    result = normalize_account(wallet, {"marginMode": "ISOLATED_MARGIN"}, [], [{"symbol": "ETHUSDT", "size": "0", "positionIdx": 0, "leverage": "3"}], [], {}, {}, 123)
    assert result["available_balance_verified"] is False


def test_malformed_trade_does_not_advance_history_checkpoint(app_client):
    client, runtime = app_client
    runtime._all_pages = lambda *args: [{}]
    with pytest.raises(ValueError, match="order ID"):
        runtime.refresh_trades()
    assert runtime.store.get("trades_scanned_through") is None
    assert runtime.store.get("exchange_trades") is None


def test_closed_trade_keeps_missing_fees_unknown():
    row = normalize_closed_trade({"orderId": "a", "symbol": "ETHUSDT", "side": "Sell", "closedSize": ".02",
                                  "avgEntryPrice": "2000", "avgExitPrice": "2100", "closedPnl": "1.8",
                                  "createdTime": "1794210000000", "updatedTime": "1794210001000"})
    assert row["side"] == "LONG"
    assert row["pnl"] == 1.8
    assert row["fees"] is None
    assert row["opened_at"] is None


def test_failed_execution_journal_is_not_reported_healthy(app_client, monkeypatch):
    import sqlite3
    client, runtime = app_client
    sign_in(client)
    def broken_write(*args):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(runtime.store, "set", broken_write)
    runtime.supervised(lambda: runtime.persist_execution(runtime.execution), "execution-test")
    assert runtime.fatal_error
    assert runtime.execution["entries_paused"] is True
    assert client.get("/health").status_code == 503
    assert client.post("/api/control", json={"action": "enable_live", "confirmation": "ENABLE LIVE TRADING", "expected_version": 1}, headers=HEADERS).status_code == 409
