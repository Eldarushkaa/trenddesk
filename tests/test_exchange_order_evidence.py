import pytest

from trenddesk.exchange import ExchangeError, confirmed_order_fills
from test_position_read_incident import client, page


ORDER = {"orderLinkId": "td-original", "orderId": "bybit-order", "symbol": "ETHUSDT", "side": "Buy",
         "orderStatus": "PartiallyFilledCanceled", "cumExecQty": "0.03"}
FILL = {"orderLinkId": ORDER["orderLinkId"], "orderId": ORDER["orderId"], "symbol": "ETHUSDT",
        "side": "Buy", "execType": "Trade", "execId": "trade-1", "execQty": "0.01",
        "execPrice": "1800", "execTime": "1700000000000"}


def test_history_used_after_realtime_cache_miss_and_absence_stays_unknown():
    bybit, http = client(page([]), page([ORDER]))
    assert bybit.order(ORDER["orderLinkId"]) == ORDER
    assert "/order/realtime?" in http.urls[0] and "/order/history?" in http.urls[1]
    assert client(page([]), page([]))[0].order(ORDER["orderLinkId"]) is None


@pytest.mark.parametrize("rows", [[dict(ORDER, symbol="BTCUSDT")], [dict(ORDER, orderLinkId="other")],
                                  [dict(ORDER, orderId="")], [ORDER, dict(ORDER, orderId="other")]])
def test_order_lookup_cannot_adopt_ambiguous_identity(rows):
    with pytest.raises(ExchangeError):
        client(page(rows))[0].order(ORDER["orderLinkId"])


def test_exact_fill_evidence_across_execution_pages_with_overlap():
    second = dict(FILL, execId="trade-2", execQty="0.02")
    bybit, http = client(page([FILL], "next"), page([FILL, second]))
    rows = bybit.order_executions(ORDER["orderId"], ORDER["orderLinkId"])
    assert "cursor=next" in http.urls[1]
    assert confirmed_order_fills(rows, order=ORDER, side="Buy")


@pytest.mark.parametrize("overrides", [{"orderLinkId": ""}, {"orderId": "unrelated"}, {"symbol": "BTCUSDT"}])
def test_execution_filters_checked_on_every_page(overrides):
    bybit, _ = client(page([FILL], "next"), page([dict(FILL, **overrides)]))
    with pytest.raises(ExchangeError):
        bybit.order_executions(ORDER["orderId"], ORDER["orderLinkId"])


@pytest.mark.parametrize("rows", [
    [], [FILL], [FILL, dict(FILL, execQty="0.02")], [dict(FILL, execQty="NaN")],
    [dict(FILL, execQty="0.03", side="Sell")], [dict(FILL, execQty="0.03", execId="")],
    [dict(FILL, execQty="0.03", orderId="other")], [dict(FILL, execQty="0.03", execType="BustTrade")],
])
def test_unattributed_partial_conflicting_or_missing_fills_cannot_confirm(rows):
    assert not confirmed_order_fills(rows, order=ORDER, side="Buy")


def test_confirm_zero_only_on_explicit_zero_cumulative_and_empty_executions():
    cancelled = dict(ORDER, orderStatus="Cancelled", cumExecQty="0")
    assert confirmed_order_fills([], order=cancelled, side="Buy")
    assert not confirmed_order_fills([FILL], order=cancelled, side="Buy")
    for key in ["cumExecQty", "orderLinkId", "orderId", "symbol", "side"]:
        assert not confirmed_order_fills([], order={k: v for k, v in cancelled.items() if k != key}, side="Buy")
