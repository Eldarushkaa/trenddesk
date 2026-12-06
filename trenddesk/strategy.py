"""Causal BTC-direction / ETH-position rules from the 9 November 2026 PDF.

Timestamps are UTC Unix milliseconds. A Candle timestamp labels the *start* of
its interval. Callers of ``evaluate_signal`` must supply completed four-hour
bars only. This module contains no exchange client or order submission code.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from math import isfinite
from typing import Any, Iterable, Iterator, Mapping, Sequence

MINUTE_MS = 60_000
FOUR_HOURS_MS = 240 * MINUTE_MS


@dataclass(frozen=True, slots=True)
class StrategyConfig:
    ema_span: int = 72
    momentum_bars: int = 24
    atr_period: int = 24
    atr_multiple: float = 3.0
    hold_minutes: int = 4320
    risk_fraction: float = 0.10
    notional_cap: float = 20.0
    fee_rate: float = 0.00055
    slippage: float = 0.0002

    def __post_init__(self) -> None:
        for name in ("ema_span", "momentum_bars", "atr_period", "hold_minutes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        for name in ("atr_multiple", "risk_fraction", "notional_cap"):
            value = getattr(self, name)
            if not isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.risk_fraction > 1:
            raise ValueError("risk_fraction cannot exceed 1")
        for name in ("fee_rate", "slippage"):
            value = getattr(self, name)
            if not isfinite(value) or not 0 <= value < 1:
                raise ValueError(f"{name} must be finite and in [0, 1)")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, int):
            raise ValueError("candle timestamp must be integer Unix milliseconds")
        if self.timestamp < 0:
            raise ValueError("candle timestamp cannot be negative")
        for name in ("open", "high", "low", "close"):
            value = getattr(self, name)
            if not isfinite(value) or value <= 0:
                raise ValueError(f"candle {name} must be finite and positive")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("candle high is below an OHLC value")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("candle low is above an OHLC value")
        if not isfinite(self.volume) or self.volume < 0:
            raise ValueError("candle volume must be finite and nonnegative")


def direction_sign(direction: str | int) -> int:
    if direction == "LONG" or direction == 1:
        return 1
    if direction == "SHORT" or direction == -1:
        return -1
    raise ValueError("direction must be LONG, SHORT, +1, or -1")


def _empty_signal(reason: str, readiness: str = "warming_up") -> dict[str, Any]:
    return {
        "direction": "NEUTRAL", "btc_close": None, "ema": None,
        "momentum_reference": None, "momentum_pct": None,
        "eth_close": None, "atr": None, "signal_time": None,
        "ready": False, "readiness": readiness, "reason": reason, "reasons": [reason],
        "completed_bars": 0,
    }


class SignalAccumulator:
    """Incremental equivalent of pandas ewm(adjust=False, min_periods=span).

Updates are atomic with respect to input validation. Missing, duplicate,
unaligned or mismatched bars raise ValueError instead of advancing indicators.
The first ETH true range is high-low, matching pandas' skip-NaN row maximum.
"""

    def __init__(self, config: StrategyConfig | None = None) -> None:
        self.config = config or StrategyConfig()
        self.count = 0
        self.last_timestamp: int | None = None
        self._ema: float | None = None
        self._btc_closes: deque[float] = deque(maxlen=self.config.momentum_bars + 1)
        self._true_ranges: deque[float] = deque(maxlen=self.config.atr_period)
        self._eth_close: float | None = None
        self._snapshot = _empty_signal("No completed four-hour candles")

    def update(self, btc: Candle, eth: Candle) -> dict[str, Any]:
        if btc.timestamp != eth.timestamp:
            raise ValueError("BTC and ETH four-hour timestamps must match")
        if btc.timestamp % FOUR_HOURS_MS:
            raise ValueError("four-hour candle must align to the UTC Unix epoch")
        if self.last_timestamp is not None:
            if btc.timestamp != self.last_timestamp + FOUR_HOURS_MS:
                raise ValueError("four-hour candles must be contiguous and strictly increasing")
        alpha = 2.0 / (self.config.ema_span + 1)
        self._ema = btc.close if self._ema is None else (
            (1.0 - alpha) * self._ema + alpha * btc.close
        )
        previous_eth_close = self._eth_close
        tr = eth.high - eth.low
        if previous_eth_close is not None:
            tr = max(tr, abs(eth.high - previous_eth_close), abs(eth.low - previous_eth_close))
        self._btc_closes.append(btc.close)
        self._true_ranges.append(tr)
        self._eth_close = eth.close
        self.count += 1
        self.last_timestamp = btc.timestamp
        ema = self._ema if self.count >= self.config.ema_span else None
        momentum_reference = (
            self._btc_closes[0]
            if len(self._btc_closes) == self.config.momentum_bars + 1 else None
        )
        atr = (sum(self._true_ranges) / self.config.atr_period
               if len(self._true_ranges) == self.config.atr_period else None)
        missing = []
        if ema is None:
            missing.append(f"EMA needs {self.config.ema_span} bars")
        if momentum_reference is None:
            missing.append(f"momentum needs {self.config.momentum_bars + 1} bars")
        if atr is None:
            missing.append(f"ATR needs {self.config.atr_period} bars")
        direction = "NEUTRAL"
        if not missing:
            if btc.close > ema and btc.close > momentum_reference:
                direction = "LONG"
            elif btc.close < ema and btc.close < momentum_reference:
                direction = "SHORT"
        self._snapshot = {
            "direction": direction,
            "btc_close": btc.close,
            "ema": ema,
            "momentum_reference": momentum_reference,
            "momentum_pct": ((btc.close / momentum_reference - 1) * 100
                             if momentum_reference is not None else None),
            "eth_close": eth.close,
            "atr": atr,
            "signal_time": btc.timestamp + FOUR_HOURS_MS,
            "ready": not missing,
            "readiness": "warming_up" if missing else "ready",
            "reason": "; ".join(missing) if missing else (
                "Strict trend and momentum agree" if direction != "NEUTRAL"
                else "Trend and momentum do not strictly agree"
            ),
            "reasons": missing,
            "completed_bars": self.count,
        }
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return dict(self._snapshot)


def evaluate_signal(
    btc_4h: Sequence[Candle], eth_4h: Sequence[Candle],
    config: StrategyConfig | None = None,
) -> dict[str, Any]:
    """Evaluate completed bars; malformed sequences fail closed to NEUTRAL.

Both histories must cover the same contiguous interval. Initialization is from
the first supplied close, so callers must retain the intended warmup history.
"""
    if len(btc_4h) != len(eth_4h):
        return _empty_signal("BTC and ETH histories must have equal length", "invalid_data")
    state = SignalAccumulator(config)
    try:
        for btc, eth in zip(btc_4h, eth_4h):
            state.update(btc, eth)
    except ValueError as exc:
        return _empty_signal(str(exc), "invalid_data")
    return state.snapshot()


def aggregate_4h(candles: Iterable[Candle]) -> Iterator[Candle]:
    """Stream exact UTC four-hour bars from contiguous one-minute candles.

The first minute must start at a four-hour boundary. A trailing partial bar is
never yielded. Gaps, duplicates and out-of-order data raise ValueError.
"""
    previous: int | None = None
    first: Candle | None = None
    count = 0
    high = low = volume = 0.0
    for candle in candles:
        if candle.timestamp % MINUTE_MS:
            raise ValueError("minute candle timestamp must be aligned to a UTC minute")
        if previous is not None and candle.timestamp != previous + MINUTE_MS:
            raise ValueError("minute candles must be contiguous and strictly increasing")
        previous = candle.timestamp
        if first is None:
            if candle.timestamp % FOUR_HOURS_MS:
                raise ValueError("minute history must begin at a four-hour boundary")
            first = candle
            count = 0
            high, low, volume = candle.high, candle.low, 0.0
        count += 1
        high, low = max(high, candle.high), min(low, candle.low)
        volume += candle.volume
        if count == 240:
            yield Candle(first.timestamp, first.open, high, low, candle.close, volume)
            first = None


def fixed_stop(
    signal: Mapping[str, Any], direction: str | int | None = None,
    config: StrategyConfig | None = None,
) -> float:
    """Anchor the stop to the completed ETH signal close, never slipped entry."""
    cfg = config or StrategyConfig()
    sign = direction_sign(direction if direction is not None else signal["direction"])
    close, atr = signal.get("eth_close"), signal.get("atr")
    if close is None or atr is None or not isfinite(close) or not isfinite(atr):
        raise ValueError("a finite ETH signal close and ATR are required")
    if close <= 0 or atr < 0:
        raise ValueError("ETH close must be positive and ATR nonnegative")
    return close - sign * cfg.atr_multiple * atr


def size_position(
    equity: float, entry: float, stop: float, direction: str | int,
    config: StrategyConfig | None = None,
) -> dict[str, Any]:
    """Research sizing only; the notional cap is not an exchange margin model.

Entry fees are deliberately excluded from the sizing numerator. Invalid
distance/equity/price yields an ineligible zero-size result.
"""
    cfg = config or StrategyConfig()
    sign = direction_sign(direction)
    result: dict[str, Any] = {
        "eligible": False, "quantity": 0.0, "entry_notional": 0.0,
        "planned_price_risk": 0.0, "planned_risk_fraction": 0.0,
        "notional_to_equity": 0.0, "stop_distance": None,
        "cap_limited": False, "reason": "",
    }
    if not all(isfinite(x) for x in (equity, entry, stop)):
        result["reason"] = "Equity, entry and stop must be finite"
        return result
    if equity <= 0 or entry <= 0 or stop <= 0:
        result["reason"] = "Equity, entry and stop must be positive"
        return result
    distance = sign * (entry - stop)
    result["stop_distance"] = distance
    if distance <= 0:
        result["reason"] = "Signed entry-to-stop distance must be positive"
        return result
    risk_quantity = equity * cfg.risk_fraction / distance
    cap_quantity = equity * cfg.notional_cap / entry
    quantity = min(risk_quantity, cap_quantity)
    if not all(isfinite(value) for value in (quantity, quantity * entry, quantity * distance)) or quantity <= 0:
        result["reason"] = "Sizing overflow or nonpositive quantity"
        return result
    result.update({
        "eligible": True, "quantity": quantity,
        "entry_notional": quantity * entry,
        "planned_price_risk": quantity * distance,
        "planned_risk_fraction": quantity * distance / equity,
        "notional_to_equity": quantity * entry / equity,
        "cap_limited": cap_quantity < risk_quantity,
        "reason": "Notional cap binds" if cap_quantity < risk_quantity else "Risk budget binds",
    })
    return result
