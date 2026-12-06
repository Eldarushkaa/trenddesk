"""Runtime recovery checks use only in-memory exchange doubles."""
from copy import deepcopy

import pytest

from trenddesk.execution import new_state
from trenddesk.market import MarketHistory
from trenddesk.runtime import Runtime, normalize_account
from trenddesk.settings import Settings
from trenddesk.strategy import FOUR_HOURS_MS


class OneIteration:
    def __init__(self):
        self.done = False

    def is_set(self):
        return self.done

    def wait(self, timeout):
        self.done = True

    def set(self):
        self.done = True


class OfflineExchange:
    def __init__(self):
        self.posts = []
        self.position_rows = []
        self.order_result = None
        self.get_result = None

    def get(self, path, params=None):
        if self.get_result is not None:
            return self.get_result
        raise OSError("Public feed unavailable")

    def positions(self, symbol="ETHUSDT"):
        return deepcopy(self.position_rows)

    def order(self, link):
        return self.order_result

    def place_order(self, params):
        self.posts.append(deepcopy(params))
        return {"retCode": 0, "result": {"orderId": "mock-timeout-order"}}


@pytest.fixture
def service(tmp_path):
    client = OfflineExchange()
    settings = Settings(tmp_path, "https://test.invalid", "", worker_enabled=False)
    runtime = Runtime(settings, client=client)
    yield runtime, client
    runtime.store.close()


def owned_position(deadline=1):
    return {"symbol": "ETHUSDT", "side": "Buy", "direction": "LONG", "quantity": "0.04",
            "entry_price": 3000.6, "stop": "2760", "entry_time": 1, "deadline": deadline,
            "order_link_id": "td-mock-original", "signal_time": 0,
            "tick_size": ".01", "quantity_step": ".01", "protected": True,
            "exit_attempted": False}


def own_exchange_position():
    return {"symbol": "ETHUSDT", "positionIdx": 0, "side": "Buy", "size": ".04",
            "avgPrice": "3000.6", "stopLoss": "2760"}


def test_independent_execution_manages_timeout_during_public_outage(service):
    runtime, exchange = service
    runtime.execution.update(live_enabled=True, entries_paused=False, position=owned_position())
    runtime.persist_execution(runtime.execution)
    exchange.position_rows = [own_exchange_position()]
    runtime.stopping = OneIteration()
    runtime.run()  # Public market request fails; it must pause only new entries.
    assert runtime.execution["api_outage"] and not runtime.execution["entries_paused"]
    assert exchange.posts == []
    runtime.stopping = OneIteration()
    runtime.execute()  # Independent loop does not depend on initialized public context.
    assert len(exchange.posts) == 1
    assert exchange.posts[0]["reduceOnly"] is True
    assert exchange.posts[0]["side"] == "Sell"
    persisted = runtime.store.get("execution")
    assert persisted["pending"]["kind"] == "exit"
    assert persisted["pending"]["status"] == "acknowledged"


def test_new_runtime_never_activates_itself_when_feeds_fail(service):
    runtime, exchange = service
    runtime.stopping = OneIteration()
    runtime.run()
    runtime.stopping = OneIteration()
    runtime.execute()
    assert runtime.execution["live_enabled"] is False
    assert runtime.execution["entries_paused"] is True
    assert exchange.posts == []


def test_restart_reconciles_persisted_intent_without_resubmission(service):
    runtime, exchange = service
    state = new_state()
    state.update(live_enabled=True, entries_paused=False,
                 pending={"kind": "entry", "created_at": 1, "order_link_id": "td-intent-only", "status": "intent"})
    runtime.persist_execution(state)
    restarted = Runtime(runtime.settings, client=exchange)
    try:
        restarted.stopping = OneIteration()
        restarted.execute()
        assert restarted.execution["pending"]["order_link_id"] == "td-intent-only"
        assert restarted.execution["halted"] is True
        assert exchange.posts == []
    finally:
        restarted.store.close()


def test_configuration_update_preserves_owned_position_contract(service):
    runtime, exchange = service
    original = owned_position(deadline=123456789)
    runtime.execution.update(live_enabled=True, entries_paused=False, position=original)
    runtime.persist_execution(runtime.execution)
    runtime.update_config({"risk_fraction": .005, "atr_multiple": 4, "hold_minutes": 120}, 1)
    assert runtime.execution["position"] == original
    assert runtime.execution["entries_paused"] is True
    assert runtime.store.get("execution")["position"] == original
    assert exchange.posts == []


@pytest.mark.parametrize("result", [{}, {"list": None}, {"list": ["bad-row"]}])
def test_missing_account_list_is_never_treated_as_empty(service, result):
    runtime, exchange = service
    exchange.get_result = {"retCode": 0, "result": result}
    with pytest.raises(ValueError):
        runtime._all_pages("/v5/position/list", {})


def test_missing_four_hour_bar_cannot_mark_history_ready(tmp_path, monkeypatch):
    exchange = OfflineExchange()
    exchange.get_result = {"retCode": 0, "result": {"category": "linear", "symbol": "BTCUSDT", "list": [["0", "100", "102", "99", "101", "1"]]}}
    monkeypatch.setattr("trenddesk.market.WARMUP_START", 0)
    history = MarketHistory(exchange, tmp_path)
    with pytest.raises(ValueError, match="Missing four-hour history"):
        history.update(2 * FOUR_HOURS_MS)
    assert history.status != "ready"


def test_unfinished_candle_cannot_enter_signal_history():
    rows = [["0", "100", "102", "99", "101", "1"],
            [str(FOUR_HOURS_MS), "101", "103", "100", "102", "1"]]
    result = MarketHistory.parse(rows, FOUR_HOURS_MS, FOUR_HOURS_MS + 1000)
    assert [c.timestamp for c in result] == [0]


def test_conflicting_duplicate_ohlc_is_rejected():
    rows = [["0", "100", "102", "99", "101", "1"],
            ["0", "100", "103", "99", "102", "1"]]
    with pytest.raises(ValueError, match="Conflicting duplicate"):
        MarketHistory.parse(rows, FOUR_HOURS_MS, FOUR_HOURS_MS)


@pytest.mark.parametrize("category,symbol", [("inverse", "BTCUSDT"), ("linear", "DOGEUSDT"), (None, "BTCUSDT")])
def test_wrong_market_identity_cannot_enter_history(tmp_path, monkeypatch, category, symbol):
    exchange = OfflineExchange()
    exchange.get_result = {"retCode": 0, "result": {"category": category, "symbol": symbol, "list": [["0", "100", "102", "99", "101", "1"]]}}
    monkeypatch.setattr("trenddesk.market.WARMUP_START", 0)
    history = MarketHistory(exchange, tmp_path)
    with pytest.raises(ValueError, match="contract identity"):
        history.update(FOUR_HOURS_MS)
    assert history.status != "ready"
    assert history.bars["BTCUSDT"] == []


def test_eth_prelisting_interval_is_not_invented(tmp_path, monkeypatch):
    monkeypatch.setattr("trenddesk.market.WARMUP_START", 0)
    class ListedExchange:
        def get(self, path, params):
            return {"retCode": 0, "result": {"category": "linear", "symbol": params["symbol"],
                "list": [[str(t), "100", "102", "99", "101", "1"] for t in range(params["start"], params["end"] + 1, FOUR_HOURS_MS)]}}
    history = MarketHistory(ListedExchange(), tmp_path)
    history.set_eth_launch_time(2 * FOUR_HOURS_MS)
    history.update(10 * FOUR_HOURS_MS)
    assert len(history.bars["BTCUSDT"]) == 10
    assert len(history.bars["ETHUSDT"]) == 8
    assert history.bars["BTCUSDT"][0].timestamp == 0
    assert history.bars["ETHUSDT"][0].timestamp == 2 * FOUR_HOURS_MS
    assert history.status == "ready"
