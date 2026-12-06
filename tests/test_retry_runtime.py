"""Read-only market/retry integration with an in-memory exchange double."""
from copy import deepcopy

import pytest

from trenddesk.runtime import Runtime
from trenddesk.settings import Settings
from trenddesk.strategy import Candle, FOUR_HOURS_MS
from test_execution import FakeExchange, context


@pytest.fixture
def retry_runtime(tmp_path, monkeypatch):
    boundary = 120 * FOUR_HOURS_MS
    clock = {"now": boundary + 75 * 60000 + 1000, "fetches": 0}
    monkeypatch.setattr("trenddesk.runtime.now_ms", lambda: clock["now"])
    client = FakeExchange()
    runtime = Runtime(Settings(tmp_path, "https://test.invalid", "", worker_enabled=False), client=client)
    btc = [Candle(i * FOUR_HOURS_MS, 1000 + i, 1002 + i, 998 + i, 1000 + i) for i in range(120)]
    eth = [Candle(i * FOUR_HOURS_MS, 3000, 3040, 2960, 3000) for i in range(120)]
    runtime.market.bars.update(BTCUSDT=btc, ETHUSDT=eth)
    runtime.execution.update(live_enabled=True, entries_paused=False,
                             last_signal_time=boundary, next_entry_after=boundary,
                             retry={"signal_time": boundary, "original_direction": "LONG",
                                    "missed_at": boundary + 60 * 60000 + 1000,
                                    "last_decision_time": None})
    runtime.context = context(clock["now"])
    runtime.signal = runtime._signal()

    def fetch():
        clock["fetches"] += 1
        return {"symbol": "BTCUSDT", "category": "linear",
                "observed_at": clock["now"], "exchange_time": clock["now"] - 100,
                "candle": Candle(boundary, 1140, 1142, 1138, 1140)}

    def entry_reference():
        return {"symbol": "ETHUSDT", "category": "linear", "interval": "1", "completed": True,
                "close": 2990, "candle_time": clock["now"] // 60000 * 60000 - 60000,
                "observed_at": clock["now"], "exchange_time": clock["now"] - 100}

    monkeypatch.setattr(runtime.market, "forming_btc", fetch)
    monkeypatch.setattr(runtime.market, "entry_reference", entry_reference)
    yield runtime, client, clock, fetch
    runtime.store.close()


def test_forming_retry_hooks_into_execution_using_fresh_context(retry_runtime):
    runtime, client, clock, _ = retry_runtime
    runtime.refresh_entry_reference()
    runtime.refresh_forming_signal()
    assert runtime.context["forming_signal"] == runtime.forming_signal
    assert runtime.forming_signal["ready"] is True
    assert runtime.health["retry_signal"]["status"] == "ready"
    runtime.controller.tick(runtime.execution, runtime.signal, runtime.config, runtime.context, clock["now"])
    assert len(client.posts) == 1
    assert client.posts[0]["timeInForce"] == "PostOnly"
    assert client.posts[0]["side"] == "Buy"
    pending = runtime.store.get("execution")["pending"]
    assert pending["signal_kind"] == "forming"
    assert pending["decision_time"] == clock["now"] // 900000 * 900000
    assert pending["expires_at"] == clock["now"] + 3600000
    assert pending["proposal"]["exit_order_mode"] == "maker_then_market"
    assert pending["proposal"]["stop_anchor_mode"] == "eth_1m"
    assert pending["proposal"]["stop_anchor_close"] == 2990
    assert pending["proposal"]["stop_anchor_time"] == clock["now"] // 60000 * 60000 - 60000
    assert client.posts[0]["stopLoss"] == "2750"


def test_successful_observation_is_cached_once_per_slot_and_version(retry_runtime):
    runtime, _, clock, _ = retry_runtime
    runtime.refresh_forming_signal()
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 1
    clock["now"] += 900000
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 2
    runtime.config["version"] += 1
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 3


@pytest.mark.parametrize("change", [
    {"retry": None}, {"live_enabled": False}, {"entries_paused": True},
    {"halted": True}, {"pending": {"kind": "entry"}}, {"position": {"quantity": "1"}},
    {"disable_after_flat": True}, {"next_entry_after": 121 * FOUR_HOURS_MS},
])
def test_ineligible_execution_state_does_not_fetch(retry_runtime, change):
    runtime, client, clock, _ = retry_runtime
    runtime.execution.update(change)
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 0
    assert client.posts == []


@pytest.mark.parametrize("change", ["retry_disabled", "outside_decision_minute", "old_four_hour_window",
                                         "current_slot_missed", "current_slot_consumed"])
def test_retry_schedule_restrictions_do_not_fetch(retry_runtime, change):
    runtime, _, clock, _ = retry_runtime
    if change == "retry_disabled":
        runtime.config["retry_enabled"] = False
    elif change == "outside_decision_minute":
        clock["now"] += 60000
    elif change == "old_four_hour_window":
        runtime.execution["retry"]["signal_time"] -= FOUR_HOURS_MS
    elif change == "current_slot_missed":
        runtime.execution["retry"].update(missed_at=clock["now"], last_decision_time=clock["now"] - 900000)
    else:
        runtime.execution["retry"]["last_decision_time"] = clock["now"] // 900000 * 900000
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 0


def test_stale_cached_observation_never_enters_or_consumes_slot(retry_runtime):
    runtime, client, clock, _ = retry_runtime
    runtime.refresh_forming_signal()
    clock["now"] += 16000
    runtime.context.update(context(clock["now"]))
    runtime.refresh_forming_signal()
    runtime.controller.tick(runtime.execution, runtime.signal, runtime.config, runtime.context, clock["now"])
    assert clock["fetches"] == 1
    assert client.posts == []
    assert runtime.execution["retry"]["last_decision_time"] is None


def test_retry_failure_is_isolated_and_can_recover_in_same_slot(retry_runtime, monkeypatch):
    runtime, client, clock, fetch = retry_runtime
    before = deepcopy(runtime.execution)

    def unavailable():
        raise OSError("private transport description must not leak into health")

    monkeypatch.setattr(runtime.market, "forming_btc", unavailable)
    runtime.refresh_forming_signal()
    assert runtime.execution == before
    assert "forming_signal" not in runtime.context
    assert runtime.forming_signal is None and runtime.forming_cache_key is None
    assert runtime.health["retry_signal"]["error"] == "OSError"
    assert "private" not in str(runtime.health)
    assert client.posts == []
    monkeypatch.setattr(runtime.market, "forming_btc", fetch)
    runtime.refresh_forming_signal()
    assert runtime.forming_signal["ready"] is True


def test_invalid_snapshot_does_not_poison_success_cache(retry_runtime, monkeypatch):
    runtime, _, clock, fetch = retry_runtime
    monkeypatch.setattr(runtime.market, "forming_btc", lambda: fetch() | {"exchange_time": clock["now"] - 30000})
    runtime.refresh_forming_signal()
    assert runtime.forming_signal["ready"] is False
    assert runtime.forming_cache_key is None
    monkeypatch.setattr(runtime.market, "forming_btc", fetch)
    runtime.refresh_forming_signal()
    assert runtime.forming_signal["ready"] is True
    assert clock["fetches"] == 2


def test_config_update_clears_retry_and_rejects_inflight_old_configuration(retry_runtime, monkeypatch):
    runtime, client, _, fetch = retry_runtime

    def change_during_fetch():
        observation = fetch()
        runtime.update_config({"ema_span": 80}, runtime.config["version"])
        return observation

    monkeypatch.setattr(runtime.market, "forming_btc", change_during_fetch)
    runtime.refresh_forming_signal()
    assert runtime.config["version"] == 2
    assert runtime.forming_signal is None and runtime.forming_cache_key is None
    assert runtime.execution["retry"] is None
    assert runtime.execution["entries_paused"] is True
    assert "forming_signal" not in runtime.context
    assert client.posts == []


def test_pause_during_network_fetch_discards_inflight_retry_observation(retry_runtime, monkeypatch):
    runtime, client, _, fetch = retry_runtime

    def pause_during_fetch():
        observation = fetch()
        runtime.execution = runtime.controller.pause(runtime.execution, observation["observed_at"])
        return observation

    monkeypatch.setattr(runtime.market, "forming_btc", pause_during_fetch)
    runtime.refresh_forming_signal()
    assert runtime.execution["entries_paused"] is True
    assert runtime.execution["retry"] is None
    assert runtime.forming_signal is None
    assert "forming_signal" not in runtime.context
    assert client.posts == []


@pytest.mark.parametrize("partial_position", [None, {"quantity": ".01"}])
def test_pending_maker_entries_are_observed_even_with_partial_fill_or_retries_disabled(retry_runtime, partial_position):
    runtime, _, clock, _ = retry_runtime
    runtime.config["retry_enabled"] = False
    runtime.execution.update(retry=None, position=partial_position, pending={
        "kind": "entry", "entry_order_mode": "maker", "order_link_id": "working",
        "created_at": clock["now"] - 900000, "signal_time": 120 * FOUR_HOURS_MS,
    })
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 1
    assert runtime.forming_signal["ready"] is True
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 1


@pytest.mark.parametrize("patch", [
    {"kind": "exit"}, {"entry_order_mode": "market"}, {"cancel_intent": {"status": "intent"}},
    {"last_signal_check_time": 120 * FOUR_HOURS_MS + 75 * 60000},
    {"created_at": 120 * FOUR_HOURS_MS + 75 * 60000},
])
def test_ineligible_working_order_does_not_fetch(retry_runtime, patch):
    runtime, _, clock, _ = retry_runtime
    runtime.execution.update(retry=None, pending={
        "kind": "entry", "entry_order_mode": "maker", "order_link_id": "working",
        "created_at": clock["now"] - 900000, "signal_time": 120 * FOUR_HOURS_MS,
    } | patch)
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 0


def test_pending_entry_keeps_monitoring_across_four_hour_boundary(retry_runtime):
    runtime, _, clock, _ = retry_runtime
    runtime.execution.update(retry=None, pending={
        "kind": "entry", "entry_order_mode": "maker", "order_link_id": "working",
        "created_at": 120 * FOUR_HOURS_MS - 900000, "signal_time": 119 * FOUR_HOURS_MS,
    })
    runtime.refresh_forming_signal()
    assert clock["fetches"] == 1
    assert runtime.forming_signal["signal_time"] == 120 * FOUR_HOURS_MS


def test_pending_entry_identity_change_discards_inflight_signal(retry_runtime, monkeypatch):
    runtime, _, clock, fetch = retry_runtime
    runtime.execution.update(retry=None, pending={
        "kind": "entry", "entry_order_mode": "maker", "order_link_id": "old",
        "created_at": clock["now"] - 900000,
    })
    def change_pending():
        observation = fetch()
        runtime.execution["pending"]["order_link_id"] = "different"
        return observation
    monkeypatch.setattr(runtime.market, "forming_btc", change_pending)
    runtime.refresh_forming_signal()
    assert runtime.forming_signal is None
    assert "forming_signal" not in runtime.context


@pytest.mark.parametrize("direction", ["NEUTRAL", "SHORT"])
def test_pending_maker_neutral_or_opposite_observation_cancels_and_stays_ended(retry_runtime, monkeypatch, direction):
    runtime, client, clock, fetch = retry_runtime
    runtime.refresh_entry_reference()
    runtime.refresh_forming_signal()
    runtime.controller.tick(runtime.execution, runtime.signal, runtime.config, runtime.context, clock["now"])
    assert len(client.posts) == 1
    pending = runtime.execution["pending"]
    client.order_result = {"orderStatus": "New", "cumExecQty": "0", "orderId": "mock-order"}
    clock["now"] += 900000
    runtime.context.update(context(clock["now"]))
    # Stop invalidation must still work while the independent ETH minute feed
    # is unavailable; only new placements depend on that reference.
    def unavailable_reference():
        raise OSError("reference unavailable")
    monkeypatch.setattr(runtime.market, "entry_reference", unavailable_reference)
    runtime.refresh_entry_reference()
    assert "entry_reference" not in runtime.context
    def changed_signal():
        result = fetch()
        # Equality to the exact forming momentum reference is neutral.
        price = runtime.market.bars["BTCUSDT"][-24].close if direction == "NEUTRAL" else 900
        result["candle"] = Candle(120 * FOUR_HOURS_MS, price, price + 1, price - 1, price)
        return result
    monkeypatch.setattr(runtime.market, "forming_btc", changed_signal)
    runtime.refresh_forming_signal()
    assert runtime.forming_signal["direction"] == direction
    runtime.controller.tick(runtime.execution, runtime.signal, runtime.config, runtime.context, clock["now"])
    assert len(client.cancels) == 1
    assert client.cancels[0]["orderLinkId"] == pending["order_link_id"]
    assert runtime.execution["retry"] is None
    assert runtime.execution["retry_cancelled"]["direction"] == direction
    client.order_result["orderStatus"] = "Cancelled"
    runtime.controller.tick(runtime.execution, runtime.signal, runtime.config, runtime.context, clock["now"] + 1)
    assert runtime.execution["pending"] is None
    clock["now"] += 900000
    monkeypatch.setattr(runtime.market, "forming_btc", fetch)
    runtime.refresh_forming_signal()
    runtime.controller.tick(runtime.execution, runtime.signal, runtime.config, runtime.context, clock["now"])
    assert len(client.posts) == 1
    assert runtime.snapshot()["retry_cancelled"]["direction"] == direction


def test_entry_reference_refresh_is_read_only_and_failure_preserves_execution(retry_runtime, monkeypatch):
    runtime, client, _, _ = retry_runtime
    before = deepcopy(runtime.execution)
    runtime.refresh_entry_reference()
    assert runtime.context["entry_reference"]["close"] == 2990
    assert runtime.health["entry_reference"]["status"] == "ready"
    assert runtime.snapshot()["entry_reference"]["close"] == 2990
    def unavailable():
        raise OSError("secret transport payload")
    monkeypatch.setattr(runtime.market, "entry_reference", unavailable)
    runtime.refresh_entry_reference()
    assert runtime.entry_reference is None
    assert "entry_reference" not in runtime.context
    assert runtime.health["entry_reference"]["error"] == "OSError"
    assert "secret" not in str(runtime.health)
    assert runtime.execution == before
    assert client.posts == [] and client.cancels == []


def test_entry_reference_failure_does_not_interrupt_main_market_loop(retry_runtime, monkeypatch):
    from test_runtime_recovery import OneIteration
    runtime, client, clock, _ = retry_runtime
    runtime.execution["retry"] = None
    runtime.last_meta = clock["now"]
    runtime.last_history = clock["now"] // FOUR_HOURS_MS * FOUR_HOURS_MS
    def tickers(path, params):
        assert path == "/v5/market/tickers"
        return {"result": {"category": "linear", "list": [{"symbol": params["symbol"], "lastPrice": "3000",
                                                                   "markPrice": "3000", "bid1Price": "2999.99", "ask1Price": "3000.01"}]}}
    monkeypatch.setattr(client, "get", tickers, raising=False)
    monkeypatch.setattr(runtime, "refresh_account", lambda: context(clock["now"])["account"])
    def unavailable():
        raise OSError("one-minute feed unavailable")
    monkeypatch.setattr(runtime.market, "entry_reference", unavailable)
    runtime.stopping = OneIteration()
    runtime.run()
    assert runtime.health["engine"]["status"] == "running"
    assert runtime.health["entry_reference"]["status"] == "degraded"
    assert runtime.execution["entries_paused"] is False
    assert any(check["code"] == "entry_reference" and not check["ok"] for check in runtime.readiness["checks"])
    assert client.posts == [] and client.cancels == []
