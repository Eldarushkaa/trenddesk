"""Entry anchoring uses an actual completed ETH minute, never a ticker/forming bar."""
from copy import deepcopy
import json

import pytest

from trenddesk.market import MarketHistory


NOW = 120 * 14400000 + 750000 + 1000


class MinuteExchange:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, path, params):
        self.calls.append((path, params))
        return deepcopy(self.response)


@pytest.fixture
def minute_market(tmp_path, monkeypatch):
    boundary = NOW // 60000 * 60000
    row = [str(boundary - 60000), "3000", "3010", "2990", "3005", "10", "30050"]
    response = {"time": NOW - 100, "result": {"category": "linear", "symbol": "ETHUSDT", "list": [row]}}
    client = MinuteExchange(response)
    monkeypatch.setattr("trenddesk.market.time.time", lambda: NOW / 1000)
    return MarketHistory(client, tmp_path), client


def test_latest_completed_minute_is_exact_and_separate_from_four_hour_history(minute_market):
    market, client = minute_market
    original = deepcopy(market.bars)
    reference = market.entry_reference()
    boundary = NOW // 60000 * 60000
    assert reference["close"] == 3005
    assert reference["candle_time"] == boundary - 60000
    assert reference["symbol"] == "ETHUSDT" and reference["category"] == "linear"
    assert reference["completed"] is True and reference["interval"] == "1"
    assert reference["observed_at"] == NOW and reference["exchange_time"] == NOW - 100
    assert market.bars == original
    assert client.calls == [("/v5/market/kline", {"category": "linear", "symbol": "ETHUSDT", "interval": "1",
                                                "start": boundary - 60000, "end": boundary - 1, "limit": 1})]
    json.dumps(reference, allow_nan=False)


@pytest.mark.parametrize("offset", [-120000, 0, 60000])
def test_older_forming_or_future_candle_cannot_anchor_entry(minute_market, offset):
    market, client = minute_market
    client.response["result"]["list"][0][0] = str(NOW // 60000 * 60000 + offset)
    with pytest.raises(ValueError, match="last completed minute"):
        market.entry_reference()


@pytest.mark.parametrize("mutation", [
    lambda r: r["result"].update(symbol="BTCUSDT"),
    lambda r: r["result"].update(category="spot"),
    lambda r: r["result"].update(list=[]),
    lambda r: r["result"]["list"].append(r["result"]["list"][0]),
    lambda r: r["result"]["list"][0].__setitem__(0, True),
    lambda r: r["result"]["list"][0].__setitem__(4, "NaN"),
    lambda r: r["result"]["list"][0].__setitem__(4, "Infinity"),
    lambda r: r["result"]["list"][0].__setitem__(4, "0"),
    lambda r: r["result"]["list"][0].__setitem__(4, "-1"),
    lambda r: r["result"]["list"][0].__setitem__(4, True),
    lambda r: r["result"]["list"][0].__setitem__(2, "2990"),
    lambda r: r["result"]["list"][0].__setitem__(5, "NaN"),
    lambda r: r["result"]["list"].__setitem__(0, []),
    lambda r: r.pop("time"),
    lambda r: r.update(time=True),
    lambda r: r.update(time=str(r["time"])),
    lambda r: r.update(time=NOW + 1),
    lambda r: r.update(time=NOW - 15001),
])
def test_invalid_identity_prices_volume_or_timestamps_fail_closed(minute_market, mutation):
    market, client = minute_market
    mutation(client.response)
    with pytest.raises(ValueError):
        market.entry_reference()


def test_recent_exchange_response_before_minute_closed_is_rejected(minute_market, monkeypatch):
    market, client = minute_market
    boundary = NOW // 60000 * 60000
    monkeypatch.setattr("trenddesk.market.time.time", lambda: (boundary + 1000) / 1000)
    client.response["time"] = boundary - 1
    with pytest.raises(ValueError, match="timestamp"):
        market.entry_reference()


def test_minute_change_during_request_requires_a_new_reference(minute_market, monkeypatch):
    market, _ = minute_market
    boundary = NOW // 60000 * 60000
    monkeypatch.setattr("trenddesk.market.time.time", lambda: (boundary + 60000) / 1000)
    with pytest.raises(ValueError, match="boundary changed"):
        market.entry_reference(boundary + 59999)


@pytest.mark.parametrize("timestamp", [None, True, "100000", 1.0, -1, 0])
def test_invalid_explicit_request_timestamp_is_rejected(minute_market, timestamp):
    market, _ = minute_market
    if timestamp is None:
        # None intentionally requests the real clock rather than a supplied time.
        assert market.entry_reference(timestamp)["close"] == 3005
    else:
        with pytest.raises(ValueError):
            market.entry_reference(timestamp)
