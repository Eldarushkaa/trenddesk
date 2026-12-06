"""Observed account values, independent of strategy execution and its locks.

Statistics consume every retained minute observation in the selected window.
Chart reduction preserves extrema, while CSV streams the unreduced observations.
Cashflows and manual activity are deliberately not labelled strategy returns.
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import math
import time
from typing import Iterator

from .store import Store

RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "all": None}
NOTE = ("Unadjusted account equity; deposits, withdrawals and manual activity are included. "
        "This is not strategy return. Drawdown uses retained minute observations, not intraminute prices.")
CHART_FIELDS = ("equity", "wallet_balance", "unrealised_pnl", "drawdown_usdt", "drawdown_pct")


def finite(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def account_observation(wallet: dict) -> tuple[float, float, float] | None:
    """Read the actual USDT fields; normalization defaults must not create history."""
    coins = wallet.get("coin")
    if not isinstance(coins, list):
        return None
    matches = [coin for coin in coins if isinstance(coin, dict) and coin.get("coin") == "USDT"]
    if len(matches) != 1:
        return None
    coin = matches[0]
    values = tuple(finite(coin.get(field)) for field in ("equity", "unrealisedPnl", "walletBalance"))
    return values if all(value is not None for value in values) else None


def bounds(selected_range: str, now: int | None = None) -> tuple[int | None, int]:
    if selected_range not in RANGES:
        raise ValueError("Unknown performance range")
    current = int(time.time()) if now is None else now
    if isinstance(current, bool) or not isinstance(current, int) or current < 0:
        raise ValueError("Performance time must be nonnegative Unix seconds")
    duration = RANGES[selected_range]
    return (max(0, current - duration) if duration is not None else None), current


def raw_rows(connection, start: int | None, end: int) -> Iterator[dict]:
    cursor = connection.execute(
        "SELECT e.time,e.value,e.unrealised,d.wallet_balance FROM equity e "
        "LEFT JOIN equity_details d ON d.time=e.time "
        "WHERE e.time>=? AND e.time<=? ORDER BY e.time",
        (0 if start is None else start, end),
    )
    while rows := cursor.fetchmany(512):
        for row in rows:
            yield dict(row)


def sample(row: dict) -> dict | None:
    stamp = finite(row.get("time"))
    equity, unrealised = finite(row.get("value")), finite(row.get("unrealised"))
    wallet = finite(row.get("wallet_balance"))
    if (stamp is None or stamp < 0 or stamp != int(stamp) or int(stamp) % 60 or
            equity is None or unrealised is None or
            (row.get("wallet_balance") is not None and wallet is None)):
        return None
    return {"time": int(stamp), "equity": equity, "wallet_balance": wallet,
            "unrealised_pnl": unrealised}


class Statistics:
    def __init__(self):
        self.count = 0
        self.wallet_count = 0
        self.first = self.last = self.peak_point = None
        self.peak = None
        self.max_amount = 0.0
        self.max_pct = None
        self.amount_at_max_pct = None
        self.amount_peak = self.amount_trough = None
        self.pct_peak = self.pct_trough = None
        self.gap_count = 0
        self.max_gap_seconds = 0
        self.wallet_gap_index = 0
        self.gaps: list[dict] = []

    def add(self, point: dict) -> dict:
        point = dict(point)
        if self.last and point["time"] - self.last["time"] > 60:
            missing = (point["time"] - self.last["time"]) // 60 - 1
            self.gap_count += 1
            self.max_gap_seconds = max(self.max_gap_seconds, missing * 60)
            if len(self.gaps) < 100:
                self.gaps.append({"from": self.last["time"] + 60, "to": point["time"] - 60,
                                  "missing_samples": missing})
        self.count += 1
        if point["wallet_balance"] is None:
            self.wallet_gap_index += 1
        else:
            self.wallet_count += 1
        new_peak = self.peak is None or point["equity"] > self.peak
        if new_peak:
            self.peak = point["equity"]
        amount = max(0.0, self.peak - point["equity"])
        pct = amount / self.peak * 100 if self.peak > 0 else None
        point.update(drawdown_usdt=finite(amount), drawdown_pct=finite(pct),
                     _gap_index=self.gap_count, _wallet_gap_index=self.wallet_gap_index)
        if new_peak:
            self.peak_point = point
        if self.first is None:
            self.first = point
        self.last = point
        if amount > self.max_amount:
            self.max_amount = amount
            self.amount_peak, self.amount_trough = self.peak_point, point
        if pct is not None and (self.max_pct is None or pct > self.max_pct):
            self.max_pct = pct
            self.amount_at_max_pct = amount
            self.pct_peak, self.pct_trough = self.peak_point, point
        return point

    def summary(self) -> dict:
        def timestamp(point):
            return point["time"] if point else None
        first, last = self.first, self.last
        change = last["equity"] - first["equity"] if first else None
        change_pct = change / first["equity"] * 100 if first and first["equity"] > 0 else None
        return {
            "starting_equity": first["equity"] if first else None,
            "ending_equity": last["equity"] if last else None,
            "change_usdt": finite(change), "change_pct": finite(change_pct),
            "peak_equity": self.peak,
            "current_drawdown_usdt": last["drawdown_usdt"] if last else None,
            "current_drawdown_pct": last["drawdown_pct"] if last else None,
            "max_drawdown_usdt": finite(self.max_amount) if first else None,
            "max_drawdown_pct": finite(self.max_pct),
            "max_drawdown_amount_at_max_pct": finite(self.amount_at_max_pct),
            "max_drawdown_pct_peak_time": timestamp(self.pct_peak),
            "max_drawdown_pct_trough_time": timestamp(self.pct_trough),
            "max_drawdown_usdt_peak_time": timestamp(self.amount_peak),
            "max_drawdown_usdt_trough_time": timestamp(self.amount_trough),
            "latest_wallet_balance": last["wallet_balance"] if last else None,
            "latest_unrealised_pnl": last["unrealised_pnl"] if last else None,
        }

    def coverage(self, raw_count: int, now: int) -> dict:
        first = self.first["time"] if self.first else None
        last = self.last["time"] if self.last else None
        expected = (last - first) // 60 + 1 if first is not None else 0
        age = now - last if last is not None else None
        return {"raw_samples": raw_count, "valid_samples": self.count,
                "invalid_samples": raw_count - self.count, "wallet_samples": self.wallet_count,
                "observed_from": first, "observed_to": last, "expected_samples": expected,
                "missing_samples": expected - self.count,
                "coverage_pct": self.count / expected * 100 if expected else None,
                "gap_count": self.gap_count, "max_gap_seconds": self.max_gap_seconds,
                "age_seconds": age, "stale": age is None or age > 180,
                "sample_interval_seconds": 60, "gaps": self.gaps,
                "gaps_truncated": self.gap_count > len(self.gaps)}

    def important_points(self) -> list[dict]:
        return [p for p in (self.first, self.last, self.peak_point, self.amount_peak,
                            self.amount_trough, self.pct_peak, self.pct_trough) if p]


class ExtremaBucket:
    def __init__(self):
        self.first = self.last = None
        self.minimum: dict[str, dict] = {}
        self.maximum: dict[str, dict] = {}

    def add(self, point: dict) -> None:
        if self.first is None:
            self.first = point
        self.last = point
        for field in CHART_FIELDS:
            if point[field] is None:
                continue
            if field not in self.minimum or point[field] < self.minimum[field][field]:
                self.minimum[field] = point
            if field not in self.maximum or point[field] > self.maximum[field][field]:
                self.maximum[field] = point

    def points(self) -> list[dict]:
        points = [self.first, self.last, *self.minimum.values(), *self.maximum.values()]
        return [p for p in points if p]


def build_performance(store: Store, selected_range: str = "24h", *, now: int | None = None,
                      limit: int = 2000) -> dict:
    start, end = bounds(selected_range, now)
    if limit < 24:
        raise ValueError("Chart point limit must be at least 24")
    stats = Statistics()
    chosen: dict[int, dict] = {}
    with store.equity_snapshot() as connection:
        raw_count = connection.execute("SELECT COUNT(*) FROM equity WHERE time>=? AND time<=?",
                                       (0 if start is None else start, end)).fetchone()[0]
        # Each bucket contributes at most 12 unique points. Reserve eight slots
        # for exact summary-event peaks/troughs and the latest/first observation.
        bucket_count = max(1, (limit - 8) // 12)
        width = max(1, math.ceil(raw_count / bucket_count))
        bucket, bucket_id = ExtremaBucket(), 0
        for index, row in enumerate(raw_rows(connection, start, end)):
            if raw_count > limit and index // width != bucket_id:
                chosen.update((p["time"], p) for p in bucket.points())
                bucket, bucket_id = ExtremaBucket(), index // width
            point = sample(row)
            if point is None:
                continue
            point = stats.add(point)
            if raw_count <= limit:
                chosen[point["time"]] = point
            else:
                bucket.add(point)
        if raw_count > limit:
            chosen.update((p["time"], p) for p in bucket.points())
        chosen.update((p["time"], p) for p in stats.important_points())
    series = []
    previous = None
    for point in sorted(chosen.values(), key=lambda p: p["time"]):
        public = {k: v for k, v in point.items() if not k.startswith("_")}
        public["gap_before"] = previous is not None and point["_gap_index"] != previous["_gap_index"]
        public["wallet_gap_before"] = public["gap_before"] or (
            previous is not None and point["_wallet_gap_index"] != previous["_wallet_gap_index"])
        series.append(public)
        previous = point
    return {"range": selected_range, "generated_at": end, "currency": "USDT",
            "scope": "unadjusted_account_equity", "note": NOTE,
            "status": "empty" if stats.count == 0 else "single_sample" if stats.count == 1 else "ready",
            "window": {"from": start, "to": end}, "summary": stats.summary(),
            "coverage": stats.coverage(raw_count, end), "series": series,
            "downsampling": {"applied": len(series) < stats.count, "input_points": stats.count,
                             "output_points": len(series), "limit": limit, "method": "bucket_extrema"}}


def stream_performance_csv(store: Store, selected_range: str = "24h", *, now: int | None = None) -> Iterator[str]:
    start, end = bounds(selected_range, now)
    stats = Statistics()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["time", "timestamp_utc", "equity_usdt", "wallet_balance_usdt",
                     "unrealised_pnl_usdt", "drawdown_usdt", "drawdown_pct", "valid_sample"])
    yield output.getvalue()
    output.seek(0)
    output.truncate(0)
    with store.equity_snapshot() as connection:
        for index, row in enumerate(raw_rows(connection, start, end)):
            point = sample(row)
            if point is not None:
                point = stats.add(point)
                stamp = point["time"]
                writer.writerow([stamp, datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                                 point["equity"], point["wallet_balance"], point["unrealised_pnl"],
                                 point["drawdown_usdt"], point["drawdown_pct"], "true"])
            else:
                # Keep an exported row for every retained raw observation, with
                # invalid fields blank rather than inventing zero or CSV formulas.
                writer.writerow([finite(row.get("time")), "", finite(row.get("value")),
                                 finite(row.get("wallet_balance")), finite(row.get("unrealised")),
                                 "", "", "false"])
            if (index + 1) % 256 == 0:
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)
        if output.tell():
            yield output.getvalue()
