"""Live signal evaluation when ETH listed after the BTC EMA warmup began.

BTC retains its complete caller-verified history, including its original EMA
initialization. ETH may omit only an initial prelisting prefix. Its latest ATR
needs exactly N actual true ranges and the preceding actual close, so ETH data
earlier than that window cannot affect the current ATR. No candle is invented.

The market-history layer verifies venue, listing date and candle completion.
This module independently verifies alignment/continuity and reports the actual
history/window used. All timestamps are UTC Unix milliseconds.
"""

from __future__ import annotations

from typing import Any, Sequence

from .strategy import Candle, FOUR_HOURS_MS, StrategyConfig, evaluate_signal


def _validate_history(candles: Sequence[Candle], label: str) -> None:
    previous = None
    for candle in candles:
        if not isinstance(candle, Candle):
            raise ValueError(f"{label} history must contain validated Candle values")
        if candle.timestamp % FOUR_HOURS_MS:
            raise ValueError(f"{label} four-hour candles must align to the UTC Unix epoch")
        if previous is not None and candle.timestamp != previous + FOUR_HOURS_MS:
            raise ValueError(f"{label} four-hour candles must be contiguous and strictly increasing")
        previous = candle.timestamp


def _evidence(btc: Sequence[Candle], eth: Sequence[Candle], cfg: StrategyConfig) -> dict[str, Any]:
    btc_start = btc[0].timestamp if btc else None
    eth_start = eth[0].timestamp if eth else None
    window_ready = len(eth) >= cfg.atr_period + 1
    return {
        "btc_start": btc_start, "eth_start": eth_start,
        "btc_bars": len(btc), "eth_bars": len(eth),
        "btc_ema_initialization": "first_supplied_btc_close",
        "btc_history_trimmed": False,
        "eth_omitted_prefix_bars": ((eth_start - btc_start) // FOUR_HOURS_MS
                                    if btc_start is not None and eth_start is not None else None),
        "eth_atr_window_start": eth[-cfg.atr_period].timestamp if window_ready else None,
        "eth_atr_window_end": eth[-1].timestamp if window_ready else None,
        "eth_atr_predecessor_timestamp": eth[-cfg.atr_period - 1].timestamp if window_ready else None,
        "eth_atr_has_actual_previous_close": window_ready,
        "interpolated_bars": 0,
    }


def evaluate_live_signal(
    btc_full4h: Sequence[Candle], eth_available4h: Sequence[Candle],
    config: StrategyConfig | None = None,
) -> dict[str, Any]:
    """Return the ordinary signal shape plus explicit warmup/provenance evidence.

    ETH must be a contiguous tail of the full BTC time interval, with the same
    final completed timestamp. At least atr_period+1 ETH candles are required,
    even when the two histories have identical starts. This excludes the first
    ETH bar's unknown prelisting close from the ATR window.

    The BTC warmup start is enforced by the caller's market-data policy; this
    function preserves every supplied BTC candle rather than aligning by
    truncating BTC to ETH's later listing date.
    """
    cfg = config or StrategyConfig()
    neutral = {
        "direction": "NEUTRAL", "btc_close": None, "ema": None,
        "momentum_reference": None, "momentum_pct": None,
        "eth_close": None, "atr": None, "signal_time": None,
        "ready": False, "readiness": "warming_up", "reason": "",
        "reasons": [], "completed_bars": 0,
    }
    try:
        _validate_history(btc_full4h, "BTC")
        _validate_history(eth_available4h, "ETH")
        if btc_full4h and eth_available4h:
            if eth_available4h[0].timestamp < btc_full4h[0].timestamp:
                raise ValueError("ETH history must be a tail of the supplied full BTC interval")
            if btc_full4h[-1].timestamp != eth_available4h[-1].timestamp:
                raise ValueError("BTC and ETH must end at the same completed four-hour candle")
    except ValueError as error:
        reason = str(error)
        return neutral | {"readiness": "invalid_data", "reason": reason, "reasons": [reason],
                          "warmup": {"interpolated_bars": 0, "btc_history_trimmed": False},
                          "provenance": {"validated": False, "reason": reason}}

    evidence = _evidence(btc_full4h, eth_available4h, cfg)
    provenance = {
        "validated": True,
        "input_completion": "Caller supplies completed candles only",
        "btc_ema": "All supplied BTC closes, recursive adjust=False initialization; no ETH-based truncation",
        "eth_atr": "Arithmetic mean of actual ETH true ranges, including an actual predecessor close",
        "eth_atr_equivalence": (
            "Exact current-ATR equivalence to a complete earlier ETH history: earlier candles lie outside every required true range"
            if evidence["eth_atr_has_actual_previous_close"] else "Insufficient actual ETH predecessor/window data"
        ),
        "missing_prefix_policy": "Only an initial ETH prefix may be absent; no internal gaps or interpolation",
    }
    missing = []
    if len(btc_full4h) < cfg.ema_span:
        missing.append(f"BTC EMA needs {cfg.ema_span} completed bars")
    if len(btc_full4h) < cfg.momentum_bars + 1:
        missing.append(f"BTC momentum needs {cfg.momentum_bars + 1} completed bars")
    if len(eth_available4h) < cfg.atr_period + 1:
        missing.append(f"ETH ATR needs {cfg.atr_period + 1} actual bars, including the predecessor close")

    if not missing and len(btc_full4h) == len(eth_available4h):
        result = evaluate_signal(btc_full4h, eth_available4h, cfg)
        return result | {"warmup": evidence, "provenance": provenance}

    ema = None
    alpha = 2.0 / (cfg.ema_span + 1)
    for candle in btc_full4h:
        ema = candle.close if ema is None else (1.0 - alpha) * ema + alpha * candle.close
    if len(btc_full4h) < cfg.ema_span:
        ema = None
    reference = btc_full4h[-cfg.momentum_bars - 1].close if len(btc_full4h) > cfg.momentum_bars else None
    atr = None
    if evidence["eth_atr_has_actual_previous_close"]:
        window = eth_available4h[-cfg.atr_period - 1:]
        true_ranges = [max(current.high - current.low,
                           abs(current.high - previous.close),
                           abs(current.low - previous.close))
                       for previous, current in zip(window, window[1:])]
        atr = sum(true_ranges) / cfg.atr_period
    close = btc_full4h[-1].close if btc_full4h else None
    direction = "NEUTRAL"
    if not missing:
        if close > ema and close > reference:
            direction = "LONG"
        elif close < ema and close < reference:
            direction = "SHORT"
    reason = "; ".join(missing) if missing else (
        "Strict trend and momentum agree" if direction != "NEUTRAL"
        else "Trend and momentum do not strictly agree"
    )
    return {
        "direction": direction, "btc_close": close, "ema": ema,
        "momentum_reference": reference,
        "momentum_pct": (close / reference - 1) * 100 if reference is not None else None,
        "eth_close": eth_available4h[-1].close if eth_available4h else None,
        "atr": atr,
        "signal_time": btc_full4h[-1].timestamp + FOUR_HOURS_MS if btc_full4h else None,
        "ready": not missing, "readiness": "warming_up" if missing else "ready",
        "reason": reason, "reasons": missing, "completed_bars": len(btc_full4h),
        "warmup": evidence, "provenance": provenance,
    }


def evaluate_forming_signal(
    btc_full4h: Sequence[Candle], eth_available4h: Sequence[Candle],
    observation: dict[str, Any], *, now_ms: int,
    config: StrategyConfig | None = None, retry_interval_minutes: int = 15,
) -> dict[str, Any]:
    """Evaluate one provisional BTC bar without changing completed history.

    This validates a working maker entry or an already-armed missed-entry
    retry. The execution controller owns eligibility, timing and order de-duplication.
    BTC uses one provisional close appended to its complete recursive EMA;
    momentum compares that close with the actual close N four-hour bars ago.
    ETH ATR remains based on completed four-hour candles. The entry stop
    anchor is supplied separately at placement time; this function's
    ``eth_close`` is only the completed four-hour reference/legacy anchor.

    ``observation`` comes from ``MarketHistory.forming_btc``. Both its local
    receipt and exchange response timestamps must be current and belong to
    the decision slot. It is never permissible to label an old observation as
    a fresh retry. All timestamps are integer UTC Unix milliseconds.
    """
    cfg = config or StrategyConfig()
    result = evaluate_live_signal(btc_full4h, eth_available4h, cfg)
    result = result | {"signal_kind": "forming", "provisional": True,
                       "decision_time": None, "observed_at": None,
                       "forming_bar_time": None,
                       "eth_reference": "last_completed_four_hour_candle",
                       "eth_atr_timeframe": "4h", "stop_anchor_source": "entry_execution_context"}

    def invalid(reason: str) -> dict[str, Any]:
        return result | {"ready": False, "direction": "NEUTRAL",
                         "readiness": "invalid_data", "reason": reason,
                         "reasons": [reason]}

    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        return invalid("Retry evaluation needs a valid current timestamp")
    if (isinstance(retry_interval_minutes, bool)
            or not isinstance(retry_interval_minutes, int)
            or retry_interval_minutes not in (5, 15, 30, 60)):
        return invalid("Retry interval must be 5, 15, 30 or 60 minutes")
    boundary = now_ms // FOUR_HOURS_MS * FOUR_HOURS_MS
    interval = retry_interval_minutes * 60_000
    decision = now_ms // interval * interval
    result.update(signal_time=boundary, decision_time=decision)
    if not result["ready"]:
        return result
    if (btc_full4h[-1].timestamp + FOUR_HOURS_MS != boundary
            or eth_available4h[-1].timestamp + FOUR_HOURS_MS != boundary):
        return invalid("Retry requires completed BTC and ETH history through the current four-hour boundary")
    if not isinstance(observation, dict):
        return invalid("Forming BTC observation is missing")
    if observation.get("symbol") != "BTCUSDT" or observation.get("category") != "linear":
        return invalid("Forming BTC observation has an unexpected contract identity")
    candle = observation.get("candle")
    if not isinstance(candle, Candle) or candle.timestamp != boundary:
        return invalid("Forming BTC candle must start at the current UTC four-hour boundary")
    for field in ("observed_at", "exchange_time"):
        value = observation.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= now_ms - value <= 15_000:
            return invalid("Forming BTC observation is stale, in the future, or has an invalid timestamp")
        if value < decision:
            return invalid("Forming BTC observation predates this retry decision slot")
    if observation["exchange_time"] > observation["observed_at"]:
        return invalid("Forming BTC exchange timestamp is later than its local receipt")

    alpha = 2.0 / (cfg.ema_span + 1)
    ema = (1.0 - alpha) * result["ema"] + alpha * candle.close
    reference = btc_full4h[-cfg.momentum_bars].close
    direction = "NEUTRAL"
    if candle.close > ema and candle.close > reference:
        direction = "LONG"
    elif candle.close < ema and candle.close < reference:
        direction = "SHORT"
    reason = ("Provisional BTC trend and momentum agree" if direction != "NEUTRAL"
              else "Provisional BTC trend and momentum do not strictly agree")
    return result | {
        "direction": direction, "btc_close": candle.close, "ema": ema,
        "momentum_reference": reference,
        "momentum_pct": (candle.close / reference - 1) * 100,
        "reason": reason, "reasons": [],
        "observed_at": observation["observed_at"],
        "exchange_time": observation["exchange_time"],
        "forming_bar_time": candle.timestamp,
        "provenance": result["provenance"] | {
            "input_completion": "Completed BTC history plus one explicitly provisional current BTC candle",
            "btc_ema": "All completed BTC closes plus one current provisional close; no repeated EMA updates within the same candle",
            "eth_stop_basis": "Completed four-hour ETH simple ATR; stop anchor is supplied separately at entry placement",
            "source": "Bybit linear BTCUSDT kline, interval 240",
        },
    }
