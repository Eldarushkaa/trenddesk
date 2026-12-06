"""Runtime outage/recovery integration with real controller and mocked I/O."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from trenddesk.exchange import ExchangeError
from trenddesk.execution import CONFIRMATION, FOUR_HOURS
from trenddesk.runtime import Runtime
from trenddesk.settings import Settings
from test_execution import FakeExchange, context, signal
from test_runtime_recovery import OneIteration


NOW = 1794729300000


class RuntimeExchange(FakeExchange):
    def __init__(self):
        super().__init__()
        self.data_failure = None
        self.get_calls = 0
        self.deferred = []

    def get(self, path, params):
        self.get_calls += 1
        if self.data_failure:
            raise self.data_failure
        assert path == "/v5/market/tickers"
        return {"result": {"category": "linear", "list": [{
            "symbol": params["symbol"], "lastPrice": "3000", "markPrice": "3000",
            "bid1Price": "2999.99", "ask1Price": "3000.01"}]}}

    def defer_requests(self, seconds):
        self.deferred.append(seconds)


@pytest.fixture
def service(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr("trenddesk.runtime.now_ms", lambda: clock.now)
    exchange = RuntimeExchange()
    runtime = Runtime(Settings(tmp_path, "https://test.invalid", "", worker_enabled=False), client=exchange)
    inputs = context(clock.now)
    runtime.instrument = deepcopy(inputs["instrument"])
    runtime.risk_tiers = deepcopy(inputs["risk_tiers"])
    runtime.context = deepcopy(inputs)
    runtime.account = deepcopy(inputs["account"]) | {"connected": True}
    runtime.signal = signal(clock.now)
    runtime.last_meta = clock.now
    runtime.last_history = clock.now // FOUR_HOURS * FOUR_HOURS
    monkeypatch.setattr(runtime, "_signal", lambda: signal(clock.now))
    monkeypatch.setattr(runtime, "refresh_account", lambda: context(clock.now)["account"] | {"connected": True})
    monkeypatch.setattr(runtime, "refresh_entry_reference", lambda: setattr(runtime, "entry_reference", context(clock.now)["entry_reference"]))
    monkeypatch.setattr(runtime, "refresh_forming_signal", lambda: None)
    yield runtime, exchange, clock
    runtime.store.close()


def once(runtime, method):
    runtime.stopping = OneIteration()
    getattr(runtime, method)()


def outage(runtime, exchange):
    exchange.data_failure = ExchangeError("Exchange transport failed", retryable=True)
    once(runtime, "run")
    exchange.data_failure = None


def recover(runtime, clock):
    clock.now += 6000
    once(runtime, "run")
    once(runtime, "execute")
    assert runtime.execution["api_outage"] is not None
    assert runtime.execution["api_outage"]["recovery_observations"] == 1
    clock.now += 4000
    once(runtime, "run")
    once(runtime, "execute")
    assert runtime.execution["api_outage"] is None


def test_transient_outage_preserves_owner_intent_and_recovers_after_two_fresh_checks(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    outage(runtime, exchange)
    assert runtime.execution["live_enabled"] is True
    assert runtime.execution["entries_paused"] is False
    assert runtime.execution["halted"] is False
    assert runtime.store.get("execution")["api_outage"]["sources"]["data_refresh"]["status"] == "retrying"
    recover(runtime, clock)
    assert runtime.execution["live_enabled"] and not runtime.execution["entries_paused"]
    assert runtime.execution["next_entry_after"] == (clock.now // FOUR_HOURS + 1) * FOUR_HOURS
    assert exchange.posts == []
    kinds = [row["type"] for row in runtime.store.events()]
    assert kinds.count("api_outage") == kinds.count("api_recovered") == 1


def test_runtime_respects_backoff_without_more_public_http(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    outage(runtime, exchange)
    calls = exchange.get_calls
    for _ in range(3):
        once(runtime, "run")
    assert exchange.get_calls == calls
    assert not exchange.posts


@pytest.mark.parametrize("action", ["pause", "disable_live", "configuration"])
def test_owner_pause_disable_and_configuration_pause_survive_recovery(service, action):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    outage(runtime, exchange)
    if action == "configuration":
        runtime.update_config({"risk_fraction": .01}, runtime.config["version"])
    else:
        runtime.control(action)
    recover(runtime, clock)
    assert runtime.execution["entries_paused"] is True
    assert runtime.execution["live_enabled"] is (action != "disable_live")
    assert exchange.posts == []


def test_disabled_observer_can_recover_data_without_becoming_live(service):
    runtime, exchange, clock = service
    outage(runtime, exchange)
    recover(runtime, clock)
    assert not runtime.execution["live_enabled"]
    assert runtime.execution["entries_paused"]
    assert not exchange.posts


def test_legacy_halt_is_never_cleared_by_data_recovery(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=True, halted=True, last_error="Legacy manual review")
    outage(runtime, exchange)
    recover(runtime, clock)
    assert runtime.execution["halted"] and runtime.execution["entries_paused"]
    assert runtime.execution["last_error"] == "Legacy manual review"
    assert runtime.snapshot()["mode"] == "BLOCKED"
    assert not exchange.posts


@pytest.mark.parametrize("error", [ExchangeError("Previously unclassified rejection", code=340099),
                                  ExchangeError("Key invalid", code=10003),
                                  ExchangeError("Position schema is invalid"),
                                  ValueError("Account schema is incomplete")])
def test_read_failure_requires_successful_refresh_then_recovers_automatically(service, error):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    exchange.data_failure = error
    once(runtime, "run")
    assert runtime.execution["api_outage"] and not runtime.execution["entries_paused"]
    clock.now += 6000
    once(runtime, "execute")
    assert runtime.snapshot()["mode"] == "RECOVERING"
    assert not exchange.posts
    exchange.data_failure = None
    recover(runtime, clock)
    assert runtime.snapshot()["mode"] == "LIVE" and not exchange.posts


def test_recovery_snapshot_blocks_activation_and_entry_readiness(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    outage(runtime, exchange)
    runtime.readiness.update(ready=True, entry_ready=True, activation_ready=True)
    snapshot = runtime.snapshot()
    assert snapshot["mode"] == "RECOVERING"
    assert snapshot["readiness"]["ready"] is False
    assert snapshot["readiness"]["entry_ready"] is False
    assert snapshot["readiness"]["activation_ready"] is False
    with pytest.raises(ValueError, match="API recovery"):
        runtime.control("enable_live", CONFIRMATION, runtime.config["version"])
    once(runtime, "execute")
    assert runtime.health["execution"]["status"] == "recovering"
    assert not exchange.posts


def test_restart_restores_403_shared_cooldown_without_http(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    exchange.data_failure = ExchangeError("Exchange HTTP status 403", http_status=403, retryable=True, retry_after=600)
    once(runtime, "run")
    clock.now += 10_000
    new_exchange = RuntimeExchange()
    restarted = Runtime(runtime.settings, client=new_exchange)
    try:
        assert new_exchange.deferred == [590]
        assert new_exchange.get_calls == 0
        assert restarted.execution["api_outage"]
        assert restarted.execution["live_enabled"] and not restarted.execution["entries_paused"]
        once(restarted, "run")
        assert new_exchange.get_calls == 0 and not new_exchange.posts
    finally:
        restarted.store.close()


def test_repeated_account_snapshot_cannot_supply_both_recovery_confirmations(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    outage(runtime, exchange)
    clock.now += 6000
    once(runtime, "run")
    once(runtime, "execute")
    assert runtime.execution["api_outage"]["recovery_observations"] == 1
    clock.now += 4000
    once(runtime, "execute")
    assert runtime.execution["api_outage"]["recovery_observations"] == 1
    assert not exchange.posts


def test_interrupted_recovery_restarts_confirmation_sequence(service):
    runtime, exchange, clock = service
    runtime.execution.update(live_enabled=True, entries_paused=False)
    outage(runtime, exchange)
    clock.now += 6000
    once(runtime, "run")
    once(runtime, "execute")
    assert runtime.execution["api_outage"]["recovery_observations"] == 1
    clock.now += 4000
    outage(runtime, exchange)
    assert runtime.execution["api_outage"]["recovery_observations"] == 0
    recover(runtime, clock)
    assert not exchange.posts
