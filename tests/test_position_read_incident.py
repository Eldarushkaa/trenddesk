"""Exchange GET response shapes and recovery during transient read failures."""
from copy import deepcopy

import pytest

from trenddesk.exchange import BybitClient, ExchangeError, PositionReadUnavailable
from test_execution import FakeResponse, active_controller
from test_maker_policy import owned
from test_transient_recovery import observe


SLOT = {"symbol": "ETHUSDT", "positionIdx": 0, "size": "0"}


class Pages:
    def __init__(self, *pages):
        self.pages = iter(pages)
        self.urls = []

    def request(self, method, url, **kwargs):
        assert method == "GET"
        self.urls.append(url)
        return FakeResponse({"retCode": 0, "result": next(self.pages)})


def page(rows, cursor=""):
    return {"category": "linear", "list": rows, "nextPageCursor": cursor}


def client(*pages):
    http = Pages(*pages)
    return BybitClient("fixture", "fixture", client=http), http


def test_symbol_cursor_is_extraneous_even_though_first_page_contains_valid_slot():
    bybit, http = client(page([SLOT], "non-empty-cursor"))
    assert bybit.positions("ETHUSDT") == [SLOT]
    assert len(http.urls) == 1 and "limit=200" in http.urls[0]


@pytest.mark.parametrize("response", [page([]),page([SLOT, SLOT]),page([dict(SLOT,size="NaN")]), None])
def test_unusable_symbol_response_never_establishes_flatness(response):
    bybit, _ = client(response)
    with pytest.raises(PositionReadUnavailable):
        bybit.positions("ETHUSDT")


def test_other_symbol_or_hedge_mode_stays_manual():
    _, c, _, _, _ = active_controller()
    for row in [dict(SLOT,symbol="BTCUSDT"),dict(SLOT, positionIdx=2)]:
        bybit, _ = client(page([row]))
        with pytest.raises(ExchangeError) as caught:
            bybit.positions("ETHUSDT")
        assert not c.transient_read_error(caught.value)


def test_account_reconciliation_consumes_all_pages_and_collapses_overlapping_slots():
    second = dict(SLOT, symbol="BTCUSDT")
    bybit, http = client(page([SLOT], "next"),page([SLOT,second]))
    assert bybit.positions(None) == [SLOT,second]
    assert len(http.urls) == 2 and "cursor=next" in http.urls[1]


def test_inconsistent_or_incomplete_account_pagination_cannot_be_used():
    for final in [page([dict(SLOT, size="1",side="Buy")]), page([SLOT], "repeat")]:
        bybit, _ = client(page([SLOT], "repeat"),final)
        with pytest.raises(PositionReadUnavailable):
            bybit.positions(None)


def test_unusable_slot_gate_survives_restart_and_requires_two_valid_symbol_reads(monkeypatch):
    exchange, controller, state, saved, now = active_controller()
    failure = PositionReadUnavailable("Exchange pagination cursor repeated")
    controller._read_failure(state, now, "position", failure, "Position refresh failed")
    restored = deepcopy(saved[-1])
    assert restored["events"][-1]["diagnosis"] == "Exchange pagination cursor repeated"
    assert not restored["halted"]
    calls = []
    def positions(symbol):
        calls.append(symbol)
        return []
    monkeypatch.setattr(exchange, "positions", positions)
    observe(controller, restored, now+5000)
    assert calls == [None,"ETHUSDT"]
    assert restored["api_outage"]["recovery_observations"] == 0
    monkeypatch.setattr(exchange,"positions",lambda symbol: [SLOT] if symbol else [])
    observe(controller, restored, now+11000)
    assert restored["api_outage"]["recovery_observations"] == 1
    observe(controller, restored, now+14000)
    assert restored["api_outage"] is None and not exchange.posts


@pytest.mark.parametrize("code", [10002,-1,429])
def test_timing_or_overload_get_error_retries_after_backoff_with_code_recorded(code):
    _, c, state, _, now = active_controller()
    assert c.record_read_failure(state, now, "data_refresh", ExchangeError("secret string",code=code), "Refresh failed")
    assert state["events"][-1]["code"] == code and "secret string" not in str(state)
    assert not c.read_retry_due(state,"data_refresh",now+1000)


def test_hard_rejection_retains_code_and_http_status_without_exception_text():
    _, c, state, _, now = active_controller()
    c._read_failure(state,now,"position",ExchangeError("SECRET",code=10005,http_status=401), "Position refresh failed")
    assert state["halted"] and "Bybit 10005" in state["last_error"] and "HTTP 401" in state["last_error"]
    assert state["events"][-1]["source"] == "position"
    assert "SECRET" not in str(state)

def test_flat_confirmation_finishes_before_recovery_after_stop_during_outage():
    exchange, controller, state, _, now, cfg = owned()
    controller.record_read_failure(state, now, "position",
                                   PositionReadUnavailable("Position size is invalid"), "Read failed")
    exchange.position_rows = []
    observe(controller, state, now + 5000, cfg)
    assert state["position"]["flat_observations"] == 1 and not state["halted"]
    observe(controller, state, now + 6500, cfg)
    assert state["position"] is None and not state["halted"]
    observe(controller, state, now + 10000, cfg)
    assert state["api_outage"] is None and not state["entries_paused"]
