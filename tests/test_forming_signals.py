from copy import deepcopy
from dataclasses import replace

import pytest

from trenddesk.live_signals import evaluate_forming_signal, evaluate_live_signal
from trenddesk.market import MarketHistory
from trenddesk.strategy import Candle, FOUR_HOURS_MS, StrategyConfig


START = 1609459200000


def histories(count=120):
    btc, eth = [], []
    for index in range(count):
        timestamp = START + index * FOUR_HOURS_MS
        b = 1000 + index * 2 + (index % 7)
        e = 100 + index / 2 + (index % 3)
        btc.append(Candle(timestamp, b, b + 3, b - 3, b, 1))
        eth.append(Candle(timestamp, e, e + 2, e - 2, e, 1))
    return btc, eth


def observation(btc, close=None, offset=30 * 60000 + 5000):
    boundary = btc[-1].timestamp + FOUR_HOURS_MS
    price = btc[-1].close + 20 if close is None else close
    now = boundary + offset
    candle = Candle(boundary, price, price + 1, price - 1, price, 1)
    return {"symbol": "BTCUSDT", "category": "linear", "candle": candle,
            "observed_at": now, "exchange_time": now - 100}, now


def evaluate(btc, eth, obs, now, **kwargs):
    return evaluate_forming_signal(btc, eth, obs, now_ms=now, **kwargs)


def test_forming_ema_momentum_and_completed_eth_match_independent_calculation():
    btc, eth = histories()
    obs, now = observation(btc)
    before = deepcopy((btc, eth))
    result = evaluate(btc, eth[60:], obs, now)
    alpha = 2 / 73
    ema = btc[0].close
    for close in [c.close for c in btc[1:]] + [obs["candle"].close]:
        ema = (1 - alpha) * ema + alpha * close
    assert result["ready"] is True
    assert result["ema"] == ema
    # Index 120 (forming) minus 24 is index 96, not the old index 95.
    assert result["momentum_reference"] == btc[96].close
    assert result["momentum_reference"] != btc[95].close
    assert result["atr"] == evaluate_live_signal(btc, eth)["atr"]
    assert result["eth_close"] == eth[-1].close
    assert result["signal_kind"] == "forming"
    assert result["provisional"] is True
    assert result["signal_time"] == obs["candle"].timestamp
    assert result["decision_time"] == now // 900000 * 900000
    assert result["observed_at"] == now
    assert result["completed_bars"] == len(btc)
    assert (btc, eth) == before


def test_updates_within_one_forming_candle_do_not_compound_ema():
    btc, eth = histories()
    obs, now = observation(btc, close=1000)
    first = evaluate(btc, eth, obs, now)
    later, then = observation(btc, close=1500, offset=45 * 60000 + 5000)
    second = evaluate(btc, eth, later, then)
    alpha = 2 / 73
    completed = evaluate_live_signal(btc, eth)["ema"]
    assert first["direction"] == "SHORT"
    assert second["direction"] == "LONG"
    assert second["ema"] == (1 - alpha) * completed + alpha * 1500
    assert second["ema"] != (1 - alpha) * first["ema"] + alpha * 1500


@pytest.mark.parametrize("cutoff", [80, 96, 120])
def test_each_prefix_is_causal_and_retains_complete_btc_warmup(cutoff):
    btc, eth = histories(150)
    obs, now = observation(btc[:cutoff])
    result = evaluate(btc[:cutoff], eth[50:cutoff], obs, now)
    assert result["ready"] is True
    assert result["warmup"]["btc_bars"] == cutoff
    assert result["momentum_reference"] == btc[cutoff - 24].close
    assert result["atr"] == evaluate_live_signal(btc[:cutoff], eth[:cutoff])["atr"]
    # Future completed data cannot silently be used for a historical retry.
    assert evaluate(btc, eth, obs, now)["ready"] is False


def test_exact_momentum_equality_is_neutral():
    btc, eth = histories()
    obs, now = observation(btc, close=btc[-24].close)
    assert evaluate(btc, eth, obs, now)["direction"] == "NEUTRAL"


@pytest.mark.parametrize("age", [-1, 15001])
@pytest.mark.parametrize("field", ["observed_at", "exchange_time"])
def test_future_or_stale_observation_is_not_a_signal(field, age):
    btc, eth = histories()
    obs, now = observation(btc)
    obs[field] = now - age
    result = evaluate(btc, eth, obs, now)
    assert result["ready"] is False
    assert result["direction"] == "NEUTRAL"


@pytest.mark.parametrize("field", ["observed_at", "exchange_time"])
@pytest.mark.parametrize("value", [None, True, "1794268800000", 1.5])
def test_invalid_observation_timestamp_fails_closed(field, value):
    btc, eth = histories()
    obs, now = observation(btc)
    obs[field] = value
    assert evaluate(btc, eth, obs, now)["ready"] is False


def test_fresh_previous_slot_observation_cannot_be_relabelled_as_current():
    btc, eth = histories()
    obs, now = observation(btc, offset=15 * 60000 + 1000)
    obs["observed_at"] -= 2000
    obs["exchange_time"] -= 2000
    result = evaluate(btc, eth, obs, now)
    assert result["ready"] is False
    assert "predates" in result["reason"]


def test_forming_candle_and_completed_histories_must_match_current_boundary():
    btc, eth = histories()
    obs, now = observation(btc)
    for offset in (-FOUR_HOURS_MS, 1, FOUR_HOURS_MS):
        bad = obs | {"candle": replace(obs["candle"], timestamp=obs["candle"].timestamp + offset)}
        assert evaluate(btc, eth, bad, now)["ready"] is False
    assert evaluate(btc[:-1], eth[:-1], obs, now)["ready"] is False
    # At the next exact four-hour boundary this old provisional bar is invalid.
    assert evaluate(btc, eth, obs, obs["candle"].timestamp + FOUR_HOURS_MS)["ready"] is False


@pytest.mark.parametrize("interval", [5, 15, 30, 60])
def test_allowed_retry_slots_are_epoch_aligned(interval):
    btc, eth = histories()
    obs, now = observation(btc, offset=73 * 60000)
    result = evaluate(btc, eth, obs, now, retry_interval_minutes=interval)
    assert result["ready"] is True
    assert result["decision_time"] == now // (interval * 60000) * interval * 60000


@pytest.mark.parametrize("interval", [0, 1, 10, 240, 15.0, True, None])
def test_bad_retry_interval_fails_closed(interval):
    btc, eth = histories()
    obs, now = observation(btc)
    assert evaluate(btc, eth, obs, now, retry_interval_minutes=interval)["ready"] is False


def test_invalid_gap_and_insufficient_histories_fail_closed():
    btc, eth = histories()
    obs, now = observation(btc)
    for bs, es in ((btc[:20] + btc[21:], eth), (btc, eth[-24:]), ([], [])):
        assert evaluate(bs, es, obs, now)["ready"] is False


@pytest.mark.parametrize("patch", [{"symbol": "ETHUSDT"}, {"category": "spot"}, {"candle": None}])
def test_invalid_observation_identity_fails_closed(patch):
    btc, eth = histories()
    obs, now = observation(btc)
    assert evaluate(btc, eth, obs | patch, now)["ready"] is False


class CandleExchange:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, path, params):
        self.calls.append((path, params))
        return deepcopy(self.response)


def market_setup(tmp_path, monkeypatch):
    btc, _ = histories()
    obs, now = observation(btc)
    candle = obs["candle"]
    row = [str(x) for x in (candle.timestamp, candle.open, candle.high,
                           candle.low, candle.close, candle.volume, 0)]
    response = {"time": now - 100, "result": {"category": "linear", "symbol": "BTCUSDT", "list": [row]}}
    exchange = CandleExchange(response)
    monkeypatch.setattr("trenddesk.market.time.time", lambda: now / 1000)
    history = MarketHistory(exchange, tmp_path)
    history.bars["BTCUSDT"] = btc
    return history, exchange, now, candle


def test_market_fetch_uses_current_actual_kline_without_polluting_completed_cache(tmp_path, monkeypatch):
    history, exchange, now, candle = market_setup(tmp_path, monkeypatch)
    before = deepcopy(history.bars)
    result = history.forming_btc()
    assert result["candle"] == candle
    assert result["observed_at"] == now
    assert result["exchange_time"] == now - 100
    assert history.bars == before
    assert exchange.calls == [("/v5/market/kline", {
        "category": "linear", "symbol": "BTCUSDT", "interval": "240",
        "start": candle.timestamp, "end": now, "limit": 1,
    })]


@pytest.mark.parametrize("mutation", [
    lambda r: r["result"].update(symbol="ETHUSDT"),
    lambda r: r["result"].update(category="spot"),
    lambda r: r["result"].update(list=[]),
    lambda r: r["result"]["list"].append(r["result"]["list"][0]),
    lambda r: r["result"]["list"][0].__setitem__(0, "0"),
    lambda r: r["result"]["list"][0].__setitem__(0, True),
    lambda r: r["result"]["list"][0].__setitem__(2, "NaN"),
    lambda r: r["result"]["list"][0].__setitem__(4, "-1"),
    lambda r: r["result"]["list"].__setitem__(0, [r["result"]["list"][0][0], True, True, True, True, True]),
    lambda r: r["result"]["list"].__setitem__(0, []),
    lambda r: r.pop("time"),
    lambda r: r.update(time=True),
    lambda r: r.update(time=r["time"] - 15000),
    lambda r: r.update(time=r["time"] + 101),
])
def test_market_rejects_invalid_response(tmp_path, monkeypatch, mutation):
    history, exchange, _, _ = market_setup(tmp_path, monkeypatch)
    mutation(exchange.response)
    with pytest.raises(ValueError):
        history.forming_btc()


def test_market_rejects_response_crossing_four_hour_boundary(tmp_path, monkeypatch):
    history, _, _, candle = market_setup(tmp_path, monkeypatch)
    request_time = candle.timestamp + FOUR_HOURS_MS - 1
    monkeypatch.setattr("trenddesk.market.time.time", lambda: (request_time + 1) / 1000)
    with pytest.raises(ValueError, match="boundary changed"):
        history.forming_btc(request_time)
