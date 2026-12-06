import pytest

from test_position_read_incident import client, page


NOW = 1_800_000_000_000
ENTRY = "td-entry"
ORDER = {"orderId": "exchange-stop-id", "orderLinkId": "", "parentOrderLinkId": ENTRY,
         "symbol": "ETHUSDT", "side": "Sell", "positionIdx": 0,
         "orderType": "Market", "stopOrderType": "StopLoss", "orderStatus": "Filled",
         "reduceOnly": True, "closeOnTrigger": True, "triggerBy": "LastPrice",
         "triggerPrice": "2100", "cumExecQty": "0.02", "qty": "0.02"}
TRADE = {"orderId": ORDER["orderId"], "orderLinkId": "", "execId": "execution-1",
         "execType": "Trade", "symbol": "ETHUSDT", "side": "Sell", "execQty": "0.02",
         "stopOrderType": "StopLoss", "orderType": "Market", "isMaker": False,
         "execPrice": "2099.50", "closedSize": "0.02", "execTime": str(NOW - 500)}


def confirm(bybit, since=NOW - 1000, side="Buy"):
    for _ in range(5):
        result = bybit.confirmed_stop_close(ENTRY, side, "2100", "0.02", since, NOW)
        if not bybit._stop_history_scan:
            return result
    raise AssertionError("Fixture should reconcile in at most ten GET pages")


@pytest.mark.parametrize("side", ["Buy", "Sell"])
def test_full_stop_proven_by_parent_and_unique_actual_taker_trades(side):
    close_side = "Sell" if side == "Buy" else "Buy"
    a = dict(TRADE, execQty="0.01", closedSize="0.01", side=close_side)
    b = dict(a, execId="execution-2")
    order = dict(ORDER, side=close_side, createdTime=str(NOW - 3 * 86400000))
    bybit, http = client(page([a], "next"), page([a, b]), page([order]))
    assert confirm(bybit, side=side) == ORDER["orderId"]
    assert "/execution/list?" in http.urls[0] and "cursor=next" in http.urls[1]
    assert "/order/history?" in http.urls[2] and "orderId=exchange-stop-id" in http.urls[2]


@pytest.mark.parametrize("changes", [
    {"parentOrderLinkId": "other-entry"}, {"orderId": "wrong"}, {"orderLinkId": "other"},
    {"triggerPrice": "2099.5"}, {"triggerBy": "MarkPrice"}, {"qty": "0.03"},
    {"cumExecQty": "0.01"}, {"positionIdx": False}, {"positionIdx": 1}, {"side": "Buy"},
    {"stopOrderType": "TakeProfit"}, {"tpslMode": "Partial"}, {"reduceOnly": False},
    {"closeOnTrigger": False}, {"orderType": "Limit"}, {"orderStatus": "Cancelled"},
])
def test_other_order_or_different_stop_cannot_explain_flat_position(changes):
    bybit, _ = client(page([TRADE]), page([ORDER | changes]))
    assert confirm(bybit) is None


@pytest.mark.parametrize("changes", [
    {"execTime": str(NOW - 1001)}, {"execTime": str(NOW + 1)}, {"execQty": "0.015"},
    {"execQty": "NaN"}, {"execPrice": "Infinity"}, {"execPrice": "-10"}, {"execId": ""},
    {"closedSize": "0.01"}, {"isMaker": True}, {"orderType": "Limit"}, {"execType": "Funding"},
    {"symbol": "BTCUSDT"}, {"stopOrderType": "UNKNOWN"}, {"orderLinkId": "other"},
])
def test_ambiguous_or_out_of_window_trades_are_unusable(changes):
    bybit, _ = client(page([TRADE | changes]), page([ORDER]))
    assert confirm(bybit) is None


def test_empty_partial_duplicate_or_conflicting_closures_cannot_prove_ownership():
    assert confirm(client(page([]))[0]) is None
    assert confirm(client(page([TRADE]), page([]), page([]))[0]) is None
    part = dict(TRADE, execQty="0.01", closedSize="0.01")
    assert confirm(client(page([part, part]), page([ORDER]))[0]) is None
    other = dict(TRADE, orderId="other-stop", execId="other-exec")
    assert confirm(client(page([TRADE, other]), page([ORDER]), page([dict(ORDER, orderId="other-stop")]))[0]) is None


def test_scans_only_supported_trade_windows_and_identifies_original_stop():
    since = NOW - 9 * 86_400_000
    bybit, http = client(page([]), page([TRADE]), page([ORDER]))
    assert confirm(bybit, since) == ORDER["orderId"]
    assert f"startTime={since}" in http.urls[0]
    assert f"startTime={since + 7 * 86_400_000}" in http.urls[1]


def test_long_search_keeps_at_most_two_get_pages_per_poll_and_freezes_time_bound():
    since = NOW - 9 * 86_400_000
    bybit, http = client(page([], "one"), page([], "two"), page([]), page([TRADE]), page([ORDER]))
    assert bybit.confirmed_stop_close(ENTRY, "Buy", "2100", "0.02", since, NOW) is None
    assert len(http.urls) == 2
    assert bybit.confirmed_stop_close(ENTRY, "Buy", "2100", "0.02", since, NOW + 30000) is None
    assert len(http.urls) == 4 and f"endTime={NOW}&" in http.urls[-1]
    assert bybit.confirmed_stop_close(ENTRY, "Buy", "2100", "0.02", since, NOW + 60000) == ORDER["orderId"]
    assert len(http.urls) == 5


def test_recent_stop_is_visible_in_realtime_while_historical_index_catches_up():
    bybit, http = client(page([TRADE]), page([]), page([ORDER]))
    assert confirm(bybit) == ORDER["orderId"]
    assert "/order/realtime?" in http.urls[2] and "orderId=exchange-stop-id" in http.urls[2]
