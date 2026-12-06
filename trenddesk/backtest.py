"""Streaming, deterministic research simulator. Never submits exchange orders.

Run ``python -m trenddesk.backtest --help`` for the offline CSV command. This is
the PDF's unconstrained last-price model, not a Bybit liquidation simulation.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .strategy import (
    FOUR_HOURS_MS, MINUTE_MS, Candle, SignalAccumulator, StrategyConfig,
    aggregate_4h, direction_sign, fixed_stop, size_position,
)


@dataclass(frozen=True, slots=True)
class FundingEvent:
    timestamp: int
    rate: float

    def __post_init__(self) -> None:
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, int) or self.timestamp < 0:
            raise ValueError("funding timestamp must be nonnegative integer Unix milliseconds")
        if not isfinite(self.rate):
            raise ValueError("funding rate must be finite")


@dataclass
class BacktestResult:
    config: dict[str, Any]
    summary: dict[str, Any]
    trades: list[dict[str, Any]]
    equity_curve: list[dict[str, Any]]
    terminal_position: dict[str, Any] | None
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_backtest(
    btc_candles: Iterable[Candle],
    eth_minutes: Iterable[Candle],
    funding_events: Iterable[FundingEvent] = (),
    config: StrategyConfig | None = None,
    initial_equity: float = 1000.0,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    btc_interval_ms: int = MINUTE_MS,
    equity_sink: Callable[[dict[str, Any]], None] | None = None,
    retain_equity: bool = True,
) -> BacktestResult:
    """Simulate the PDF rule using streaming input; bounds are inclusive minutes.

    Supply history *before* start_ms for indicator warmup. BTC may be raw minute
    candles or preaggregated completed four-hour bars (btc_interval_ms=14400000).
    BTC and ETH history must begin on the same four-hour boundary. The first ETH
    four-hour aggregate is matched to the first BTC aggregate; no future bar is
    used before its availability time.

    Minute ordering is exact-timestamp funding on existing positions, one entry
    check, funding with sub-minute offsets, stop, timeout, then close marking.
    Thus no exit can enable another entry in that minute. Offset funding is a
    reproduction convention, not a claim about intraminute execution sequence.

    Set retain_equity=False and provide equity_sink to keep a multi-year run's
    memory bounded. No exchange margin, liquidation or order-size impact model
    is applied; a nonpositive minute-close equity only sets an insolvency flag.
    """
    cfg = config or StrategyConfig()
    if not isfinite(initial_equity) or initial_equity <= 0:
        raise ValueError("initial_equity must be finite and positive")
    for name, value in (("start_ms", start_ms), ("end_ms", end_ms)):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0 or value % MINUTE_MS
        ):
            raise ValueError(f"{name} must be an aligned UTC minute in Unix milliseconds")
    if start_ms is not None and end_ms is not None and end_ms < start_ms:
        raise ValueError("end_ms cannot be earlier than start_ms")
    if btc_interval_ms == MINUTE_MS:
        btc_bars = iter(aggregate_4h(btc_candles))
    elif btc_interval_ms == FOUR_HOURS_MS:
        btc_bars = iter(btc_candles)
    else:
        raise ValueError("BTC interval must be one minute or four hours")

    funding_by_minute: dict[int, list[FundingEvent]] = defaultdict(list)
    previous_funding_timestamp: int | None = None
    for event in funding_events:
        if previous_funding_timestamp is not None and event.timestamp <= previous_funding_timestamp:
            raise ValueError("funding events must be unique and strictly chronological")
        previous_funding_timestamp = event.timestamp
        funding_by_minute[event.timestamp // MINUTE_MS * MINUTE_MS].append(event)

    signals = SignalAccumulator(cfg)
    cash = initial_equity
    equity = initial_equity
    peak = initial_equity
    max_drawdown = 0.0
    max_entry_exposure = 0.0
    fees = funding_pnl = 0.0
    position: dict[str, Any] | None = None
    trades: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    skipped: dict[str, int] = defaultdict(int)
    entries = 0
    evaluation_minutes = 0
    first_evaluated: int | None = None
    last_evaluated: int | None = None
    previous_timestamp: int | None = None
    last_close: float | None = None
    first_timestamp: int | None = None
    insolvent = False
    yearly: dict[int, dict[str, Any]] = {}
    bar_first: Candle | None = None
    bar_count = 0
    bar_high = bar_low = bar_volume = 0.0
    minute_index = -1

    def settle_funding(event: FundingEvent, minute: Candle) -> None:
        nonlocal cash, funding_pnl
        if position is None:
            return
        amount = -position["sign"] * position["quantity"] * minute.open * event.rate
        cash += amount
        funding_pnl += amount
        position["funding_pnl"] += amount
        events.append({
            "timestamp": event.timestamp, "minute_timestamp": minute.timestamp,
            "type": "funding", "trade_id": position["trade_id"],
            "amount": amount, "rate": event.rate, "price": minute.open,
            "quantity": position["quantity"],
        })

    def close_position(minute: Candle, raw_fill: float, reason: str) -> None:
        nonlocal position, cash, fees
        assert position is not None
        p = position
        exit_price = raw_fill * (1 - p["sign"] * cfg.slippage)
        exit_fee = p["quantity"] * exit_price * cfg.fee_rate
        gross_pnl = p["sign"] * p["quantity"] * (exit_price - p["entry_price"])
        cash += gross_pnl - exit_fee
        fees += exit_fee
        net_pnl = gross_pnl - p["entry_fee"] - exit_fee + p["funding_pnl"]
        trades.append({
            key: value for key, value in p.items() if key not in ("sign", "entry_index")
        } | {
            "exit_timestamp": minute.timestamp,
            "exit_price": exit_price, "exit_raw_price": raw_fill,
            "exit_reason": reason, "exit_fee": exit_fee,
            "gross_pnl": gross_pnl, "net_pnl": net_pnl,
            "equity_after_exit": cash,
            "hold_minutes": minute_index - p["entry_index"] + 1,
        })
        events.append({
            "timestamp": minute.timestamp, "type": "exit", "trade_id": p["trade_id"],
            "amount": gross_pnl - exit_fee, "price": exit_price,
            "quantity": p["quantity"], "fee": exit_fee, "reason": reason,
        })
        position = None

    for minute in eth_minutes:
        if end_ms is not None and minute.timestamp > end_ms:
            break
        if minute.timestamp % MINUTE_MS:
            raise ValueError("ETH minutes must align to UTC minute boundaries")
        if previous_timestamp is not None and minute.timestamp != previous_timestamp + MINUTE_MS:
            raise ValueError("ETH minutes must be contiguous, unique and chronological")
        if first_timestamp is None:
            first_timestamp = minute.timestamp
            if first_timestamp % FOUR_HOURS_MS:
                raise ValueError("ETH history must start at a four-hour boundary")
            if start_ms is not None and first_timestamp > start_ms:
                raise ValueError("ETH history does not cover the requested evaluation start")
        previous_timestamp = minute.timestamp
        last_close = minute.close
        minute_index += 1
        in_evaluation = start_ms is None or minute.timestamp >= start_ms
        if in_evaluation:
            if first_evaluated is None:
                first_evaluated = minute.timestamp
            last_evaluated = minute.timestamp
            evaluation_minutes += 1
            year = datetime.fromtimestamp(minute.timestamp / 1000, timezone.utc).year
            if year not in yearly:
                yearly[year] = {"year": year, "starting_equity": equity}
            minute_funding = funding_by_minute.get(minute.timestamp, ())
            for event in minute_funding:
                if event.timestamp == minute.timestamp:
                    settle_funding(event, minute)

            # Entry is checked exactly once, before any exit this minute.
            if minute.timestamp % FOUR_HOURS_MS == 0 and position is None:
                signal = signals.snapshot()
                if signal["ready"] and signal["signal_time"] == minute.timestamp:
                    if signal["direction"] != "NEUTRAL":
                        sign = direction_sign(signal["direction"])
                        entry = minute.open * (1 + sign * cfg.slippage)
                        stop = fixed_stop(signal, config=cfg)
                        sizing = size_position(cash, entry, stop, sign, cfg)
                        if sizing["eligible"]:
                            entries += 1
                            entry_fee = sizing["entry_notional"] * cfg.fee_rate
                            equity_before_entry = cash
                            cash -= entry_fee
                            fees += entry_fee
                            max_entry_exposure = max(max_entry_exposure, sizing["notional_to_equity"])
                            position = {
                                "trade_id": entries, "direction": signal["direction"],
                                "sign": sign, "entry_timestamp": minute.timestamp,
                                "signal_timestamp": signal["signal_time"],
                                "entry_index": minute_index, "entry_price": entry,
                                "entry_raw_price": minute.open, "stop_price": stop,
                                "quantity": sizing["quantity"],
                                "entry_notional": sizing["entry_notional"],
                                "planned_price_risk": sizing["planned_price_risk"],
                                "notional_to_equity": sizing["notional_to_equity"],
                                "equity_before_entry": equity_before_entry,
                                "entry_fee": entry_fee, "funding_pnl": 0.0,
                            }
                            events.append({
                                "timestamp": minute.timestamp, "type": "entry",
                                "trade_id": entries, "amount": -entry_fee,
                                "price": entry, "quantity": sizing["quantity"], "fee": entry_fee,
                            })
                        else:
                            skipped[sizing["reason"]] += 1
                    else:
                        skipped["neutral_signal"] += 1
                else:
                    skipped["signal_not_ready"] += 1

            for event in minute_funding:
                if event.timestamp != minute.timestamp:
                    settle_funding(event, minute)
            if position is not None:
                stop = position["stop_price"]
                sign = position["sign"]
                if (sign == 1 and minute.low <= stop) or (sign == -1 and minute.high >= stop):
                    raw_fill = min(minute.open, stop) if sign == 1 else max(minute.open, stop)
                    close_position(minute, raw_fill, "stop")
                elif minute_index - position["entry_index"] + 1 >= cfg.hold_minutes:
                    close_position(minute, minute.close, "timeout")

            unrealized = (position["sign"] * position["quantity"] * (
                minute.close - position["entry_price"]
            ) if position is not None else 0.0)
            equity = cash + unrealized
            peak = max(peak, equity)
            drawdown = (peak - equity) / peak
            max_drawdown = max(max_drawdown, drawdown)
            yearly[year]["ending_equity"] = equity
            row = {
                "timestamp": minute.timestamp, "close_timestamp": minute.timestamp + MINUTE_MS,
                "equity": equity, "cash": cash, "unrealized_pnl": unrealized,
                "drawdown_pct": drawdown * 100,
                "direction": position["direction"] if position else "FLAT",
            }
            if retain_equity:
                curve.append(row)
            if equity_sink is not None:
                equity_sink(row)
            if equity <= 0:
                insolvent = True
                break

        # A minute is only added to an indicator after its trading events.
        if bar_first is None:
            bar_first = minute
            bar_count = 0
            bar_high, bar_low, bar_volume = minute.high, minute.low, 0.0
        bar_count += 1
        bar_high, bar_low = max(bar_high, minute.high), min(bar_low, minute.low)
        bar_volume += minute.volume
        if bar_count == 240:
            eth_bar = Candle(bar_first.timestamp, bar_first.open, bar_high, bar_low, minute.close, bar_volume)
            try:
                btc_bar = next(btc_bars)
            except StopIteration as exc:
                raise ValueError("BTC history does not cover a completed ETH four-hour interval") from exc
            signals.update(btc_bar, eth_bar)
            bar_first = None

    if first_evaluated is None:
        raise ValueError("No ETH minutes in the requested evaluation interval")
    if not insolvent and end_ms is not None and last_evaluated != end_ms:
        raise ValueError("ETH history does not cover the requested evaluation endpoint")
    terminal = None
    if position is not None:
        terminal = {key: value for key, value in position.items() if key not in ("sign", "entry_index")}
        terminal.update({
            "mark_timestamp": last_evaluated, "mark_price": last_close,
            "unrealized_pnl": equity - cash,
            "hold_minutes": minute_index - position["entry_index"] + 1,
            "forced_close": False,
        })
    for item in yearly.values():
        item["return_pct"] = (item["ending_equity"] / item["starting_equity"] - 1) * 100
    positive = sum(t["net_pnl"] for t in trades if t["net_pnl"] > 0)
    negative = -sum(t["net_pnl"] for t in trades if t["net_pnl"] < 0)
    summary = {
        "model": "unconstrained_research", "live_trading": False,
        "initial_equity": initial_equity, "final_equity": equity,
        "return_pct": (equity / initial_equity - 1) * 100,
        "max_drawdown_pct": max_drawdown * 100,
        "entries": entries, "closed_trades": len(trades),
        "win_rate_pct": (sum(t["net_pnl"] > 0 for t in trades) / len(trades) * 100 if trades else None),
        "profit_factor": positive / negative if negative else None,
        "total_fees": fees, "total_funding_pnl": funding_pnl,
        "max_entry_notional_to_equity": max_entry_exposure,
        "first_minute": first_evaluated, "last_minute": last_evaluated,
        "evaluation_minutes": evaluation_minutes,
        "insolvent_at_minute_close": insolvent,
        "skipped_entries": dict(skipped), "yearly": list(yearly.values()),
        "assumptions": [
            "Completed UTC four-hour signals; EMA initialized at the first supplied warmup close.",
            "Instantaneous signal availability and entry at next minute open plus adverse slippage.",
            "Last-trade OHLC stop detection; fixed quantity and fixed signal-close stop.",
            "Exact-minute funding before entry; offset funding after entry; minute-open price proxy.",
            "No margin, liquidation, quantity rounding, partial fills, rejection or size-dependent impact.",
            "Drawdown uses minute closes; no forced exit fee at the reporting endpoint.",
        ],
        "reproduction_status": "unverified_against_original_research_ledger",
    }
    return BacktestResult(cfg.to_dict(), summary, trades, curve, terminal, events)


def read_candles_csv(path: str | Path) -> Iterator[Candle]:
    """Stream CSV columns timestamp (ms), open, high, low, close, volume."""
    with Path(path).open(newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp", "open", "high", "low", "close"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f"{path}: required CSV columns are {sorted(required)}")
        for number, row in enumerate(reader, start=2):
            try:
                yield Candle(int(row["timestamp"]), *(float(row[k]) for k in ("open", "high", "low", "close")),
                             float(row.get("volume") or 0))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path}:{number}: {exc}") from exc


def read_funding_csv(path: str | Path) -> Iterator[FundingEvent]:
    with Path(path).open(newline="") as handle:
        reader = csv.DictReader(handle)
        if not {"timestamp", "rate"}.issubset(reader.fieldnames or []):
            raise ValueError("Funding CSV requires timestamp (ms) and rate columns")
        for number, row in enumerate(reader, start=2):
            try:
                yield FundingEvent(int(row["timestamp"]), float(row["rate"]))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path}:{number}: {exc}") from exc


def _parse_time(value: str) -> int:
    if value.isdigit():
        return int(value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("ISO timestamp must include a timezone, e.g. 2022-01-01T00:00:00Z")
    return int(parsed.timestamp() * 1000)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    keys = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="") as handle:
        if not keys:
            return
        writer = csv.DictWriter(handle, fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--btc", required=True, type=Path, help="BTC CSV with Unix millisecond timestamps")
    parser.add_argument("--eth", required=True, type=Path, help="ETH one-minute CSV with warmup history")
    parser.add_argument("--btc-interval", choices=("1m", "4h"), default="1m")
    parser.add_argument("--funding", type=Path, help="CSV with original timestamp (ms) and rate")
    parser.add_argument("--start", type=_parse_time)
    parser.add_argument("--end", type=_parse_time, help="Inclusive final minute open time")
    parser.add_argument("--initial-equity", type=float, default=1000)
    parser.add_argument("--risk", type=float, default=0.10)
    parser.add_argument("--notional-cap", type=float, default=20.0)
    parser.add_argument("--fee-rate", type=float, default=0.00055)
    parser.add_argument("--slippage", type=float, default=0.0002)
    parser.add_argument("--output", type=Path, required=True, help="New output directory; refuses overwrites")
    parser.add_argument("--venue", required=True, help="Price venue identifier, e.g. binance-usdm")
    parser.add_argument("--funding-venue", help="Funding venue identifier; defaults to price venue")
    args = parser.parse_args(argv)
    cfg = StrategyConfig(risk_fraction=args.risk, notional_cap=args.notional_cap,
                         fee_rate=args.fee_rate, slippage=args.slippage)
    args.output.mkdir(parents=True, exist_ok=False)
    equity_columns = ["timestamp", "close_timestamp", "equity", "cash", "unrealized_pnl", "drawdown_pct", "direction"]
    try:
        with (args.output / "equity.csv").open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=equity_columns)
            writer.writeheader()
            result = run_backtest(
                read_candles_csv(args.btc), read_candles_csv(args.eth),
                read_funding_csv(args.funding) if args.funding else (),
                cfg, args.initial_equity, args.start, args.end,
                btc_interval_ms=MINUTE_MS if args.btc_interval == "1m" else FOUR_HOURS_MS,
                equity_sink=writer.writerow, retain_equity=False,
            )
        if not args.funding:
            result.summary["assumptions"].append("No funding file supplied: funding costs are omitted.")
        files = {"btc": args.btc, "eth": args.eth}
        if args.funding:
            files["funding"] = args.funding
        manifest = {
            "venue": args.venue, "funding_venue": args.funding_venue or args.venue,
            "timestamp_unit": "milliseconds", "timezone": "UTC",
            "btc_interval": args.btc_interval, "eth_interval": "1m",
            "funding_included": bool(args.funding),
            "files": {name: {"path": str(path.resolve()), "bytes": path.stat().st_size,
                              "sha256": _sha256(path)} for name, path in files.items()},
            "requested_start": args.start, "requested_end": args.end,
        }
        for name, value in (("summary", result.summary), ("config", result.config),
                            ("terminal_position", result.terminal_position), ("manifest", manifest)):
            (args.output / f"{name}.json").write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
        _write_rows(args.output / "trades.csv", result.trades)
        _write_rows(args.output / "events.csv", result.events)
        print(json.dumps(result.summary, indent=2, allow_nan=False))
    except Exception as exc:
        (args.output / "FAILED.json").write_text(json.dumps({"error": str(exc)}, indent=2) + "\n")
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
