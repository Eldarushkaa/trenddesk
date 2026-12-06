"""Exchange recovery boundaries: transport doubles only; no live API calls."""
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import Mock

import httpx
import pytest

from trenddesk.exchange import BybitClient, ExchangeError


class Clock:
    value = 1000.0

    def __call__(self):
        return self.value


@pytest.fixture
def client(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("trenddesk.exchange.time.monotonic", clock)
    http = Mock()
    result = BybitClient("private-key", "private-secret", client=http)
    return result, http, clock


def test_403_is_deferred_without_immediate_retries_and_expires(client, monkeypatch):
    api, http, clock = client
    sleep = Mock()
    monkeypatch.setattr("trenddesk.exchange.time.sleep", sleep)
    http.request.side_effect = [httpx.Response(403, text="private rejection detail"),
                                httpx.Response(200, json={"retCode": 0, "result": {}})]
    with pytest.raises(ExchangeError) as error:
        api.get("/v5/position/list")
    assert error.value.http_status == 403
    assert error.value.retry_after == 600
    assert error.value.retryable and not error.value.uncertain
    assert not error.value.not_submitted
    assert "private" not in str(error.value)
    assert api.request_cooldown_remaining() == 600
    sleep.assert_not_called()
    clock.value += 599
    with pytest.raises(ExchangeError) as deferred:
        api.get("/v5/market/time")
    assert deferred.value.not_submitted
    assert deferred.value.retry_after == 1
    assert http.request.call_count == 1
    clock.value += 1
    assert api.get("/v5/position/list")["retCode"] == 0
    assert http.request.call_count == 2
    assert api.request_cooldown_remaining() == 0


def test_cooldown_blocks_writes_before_network_with_explicit_evidence(client):
    api, http, _ = client
    api.defer_requests(600)
    with pytest.raises(ExchangeError) as error:
        api.post("/v5/order/create", {"symbol": "ETHUSDT"})
    assert error.value.not_submitted is True
    assert error.value.uncertain is False
    assert error.value.retryable is True
    http.request.assert_not_called()


def test_actual_post_403_remains_uncertain_and_is_never_retried(client):
    api, http, _ = client
    http.request.return_value = httpx.Response(403)
    with pytest.raises(ExchangeError) as error:
        api.post("/v5/order/create", {})
    assert error.value.uncertain is True
    assert error.value.not_submitted is False
    assert http.request.call_count == 1


def test_inflight_reads_can_finish_but_new_attempts_stop_after_403(client):
    api, http, _ = client
    first_entered, second_entered = threading.Event(), threading.Event()
    release_first, release_second = threading.Event(), threading.Event()

    def response(method, url, **kwargs):
        if "/v5/position/list" in url:
            first_entered.set()
            assert release_first.wait(2)
            return httpx.Response(403)
        second_entered.set()
        assert release_second.wait(2)
        return httpx.Response(200, json={"retCode": 0})

    http.request.side_effect = response
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(api.get, "/v5/position/list")
        assert first_entered.wait(2)
        second = pool.submit(api.get, "/v5/market/time")
        try:
            assert second_entered.wait(2), "Independent management cannot wait behind another HTTP request"
            release_first.set()
            with pytest.raises(ExchangeError) as first_error:
                first.result(timeout=2)
            with pytest.raises(ExchangeError) as third_error:
                api.get("/v5/account/wallet-balance")
        finally:
            release_first.set()
            release_second.set()
        assert second.result(timeout=2) == {"retCode": 0}
    assert first_error.value.not_submitted is False
    assert third_error.value.not_submitted is True
    assert http.request.call_count == 2


def test_restored_cooldown_cannot_be_shortened(client):
    api, http, clock = client
    api.defer_requests(600)
    clock.value += 60
    api.defer_requests(30)
    assert api.request_cooldown_remaining() == 540
    api.defer_requests(900)
    assert api.request_cooldown_remaining() == 900
    http.request.assert_not_called()


@pytest.mark.parametrize("bad", [True, -1, float("nan"), float("inf")])
def test_invalid_restored_cooldown_is_rejected(client, bad):
    with pytest.raises(ValueError):
        client[0].defer_requests(bad)


@pytest.mark.parametrize("code", [10003, 10004, 10005, 10007, 10009, 10010, 10024, 10027])
def test_auth_and_restriction_errors_remain_nonrecoverable(client, code):
    api, http, _ = client
    http.request.return_value = httpx.Response(200, json={"retCode": code})
    with pytest.raises(ExchangeError) as error:
        api.get("/v5/position/list")
    assert error.value.code == code
    assert not error.value.retryable
    assert not error.value.uncertain
    assert http.request.call_count == 1
    assert api.request_cooldown_remaining() == 0


def test_other_transient_reads_retain_bounded_retry_and_no_cooldown(client, monkeypatch):
    api, http, _ = client
    sleeps = []
    monkeypatch.setattr("trenddesk.exchange.time.sleep", sleeps.append)
    http.request.side_effect = [httpx.Response(503), httpx.ConnectError("private-secret"),
                                httpx.Response(200, json={"retCode": 0})]
    assert api.get("/v5/market/time") == {"retCode": 0}
    assert sleeps == [.25, .5]
    assert http.request.call_count == 3
    assert api.request_cooldown_remaining() == 0


@pytest.mark.parametrize("response", [httpx.Response(200, text="invalid"),
                                     httpx.Response(200, json={"missing": "retCode"})])
def test_malformed_success_is_not_transient(client, response):
    api, http, _ = client
    http.request.return_value = response
    with pytest.raises(ExchangeError) as error:
        api.get("/v5/position/list")
    assert not error.value.retryable
    assert http.request.call_count == 1


def test_post_transport_failure_is_uncertain_without_retry(client):
    api, http, _ = client
    http.request.side_effect = httpx.ReadTimeout("private-key")
    with pytest.raises(ExchangeError) as error:
        api.post("/v5/order/create", {})
    assert error.value.uncertain and not error.value.not_submitted
    assert http.request.call_count == 1
    assert "private" not in str(error.value)
