#!/usr/bin/env python3
"""Reproduce the PDF from pinned, checksummed Binance USD-M public archives.

No credentials, private APIs or exchange writes are used. Raw archives are never
overwritten. Restarting revalidates existing raw checksums and reuses completed
profiles only when code, configuration and input fingerprints all match.

Official format/integrity reference: https://github.com/binance/binance-public-data
Archive samples verified: old futures klines have 12 columns without a header;
funding has calc_time,funding_interval_hours,last_funding_rate and millisecond
offsets (for example the first January 2021 ETH event is 1609459200002).
"""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from trenddesk.backtest import BacktestResult, FundingEvent, run_backtest
from trenddesk.strategy import FOUR_HOURS_MS, MINUTE_MS, Candle, StrategyConfig, aggregate_4h

BASE_URL = "https://data.binance.vision/data/futures/um/monthly"
REFERENCE_URL = "https://github.com/binance/binance-public-data"
HOUR_MS = 3_600_000
PDF_START = 1_640_995_200_000
PDF_BENCHMARKS = {
    "reference": {"return_pct": 39.59, "max_drawdown_pct": 8.32, "trades": 609},
    "rescaled_base": {"return_pct": 3076.14, "max_drawdown_pct": 77.25, "trades": 609},
    "direct_stress": {"return_pct": 390.25, "max_drawdown_pct": 83.01, "trades": 609},
}
STRESS_COMPARISON_NOTE = (
    "The PDF higher-slippage benchmark belongs to direct sizing with the stressed slipped entry-to-stop distance "
    "(equivalently, rescaling a reference generated with those same stress costs). Freezing baseline-cost reference "
    "quantities while changing fill slippage is a separate counterfactual: it does not recalculate that distance. "
    "Both outputs are retained. No parameters or computed returns were changed to obtain agreement."
)
PROFILE_NAMES = {
    "rescaled_stress": "10% risk · frozen baseline quantities (counterfactual)",
    "direct_stress": "10% risk · PDF higher-slippage replay",
}
MISMATCH_NOTE = "At least one PDF benchmark differs. No parameters were optimized to recover the headline; inspect each profile's exact comparison and ledger."


class ArchiveError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    with temporary.open("w") as handle:
        json.dump(value, handle, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def month_bounds(month: str) -> tuple[int, int]:
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise ValueError("month must have YYYY-MM format")
    year, number = map(int, month.split("-"))
    first = datetime(year, number, 1, tzinfo=timezone.utc)
    following = datetime(year + (number == 12), 1 if number == 12 else number + 1, 1, tzinfo=timezone.utc)
    return int(first.timestamp() * 1000), int(following.timestamp() * 1000)


def months_between(start: str, end: str) -> list[str]:
    first, _ = month_bounds(start)
    final, _ = month_bounds(end)
    if final < first:
        raise ValueError("end month precedes start month")
    months = []
    current = start
    while True:
        months.append(current)
        if current == end:
            return months
        _, next_timestamp = month_bounds(current)
        current = datetime.fromtimestamp(next_timestamp / 1000, timezone.utc).strftime("%Y-%m")


@dataclass(frozen=True)
class ArchiveSpec:
    kind: str
    symbol: str
    month: str

    def __post_init__(self) -> None:
        if self.kind not in ("klines", "fundingRate"):
            raise ValueError("unsupported archive kind")
        if self.symbol not in ("BTCUSDT", "ETHUSDT"):
            raise ValueError("unsupported contract")
        month_bounds(self.month)

    @property
    def filename(self) -> str:
        interval = "1m" if self.kind == "klines" else "fundingRate"
        return f"{self.symbol}-{interval}-{self.month}.zip"

    @property
    def relative_path(self) -> Path:
        parent = Path(self.kind) / self.symbol
        if self.kind == "klines":
            parent /= "1m"
        return parent / self.filename

    @property
    def url(self) -> str:
        return BASE_URL + "/" + self.relative_path.as_posix()


def parse_checksum(text: str, expected_filename: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise ArchiveError("checksum sidecar must contain exactly one entry")
    match = re.fullmatch(r"([a-fA-F0-9]{64})\s+\*?([^\s]+)", lines[0])
    if not match or match.group(2) != expected_filename:
        raise ArchiveError("checksum sidecar has invalid digest or mismatched filename")
    return match.group(1).lower()


def download_file(url: str, destination: Path, retries: int = 3) -> None:
    """Download public data; retry only transient failures, never access denial."""
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "TrendDesk-research/1.0"})
            with urllib.request.urlopen(request, timeout=45) as response:
                if response.status != 200:
                    raise ArchiveError(f"unexpected HTTP status {response.status}")
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    raise ArchiveError("archive endpoint returned HTML instead of data")
                expected_bytes = response.headers.get("Content-Length")
                written = 0
                with destination.open("wb") as handle:
                    for chunk in iter(lambda: response.read(1024 * 1024), b""):
                        handle.write(chunk)
                        written += len(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
                if expected_bytes is not None and written != int(expected_bytes):
                    raise OSError("incomplete HTTP response body")
                return
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt + 1 == retries:
                raise ArchiveError(f"HTTP {exc.code}: {url}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt + 1 == retries:
                raise ArchiveError(f"Download failed for {url}: {exc}") from exc
        time.sleep(2 ** attempt)
    raise ArchiveError(f"Download failed for {url}")


def ensure_archive(
    directory: Path, spec: ArchiveSpec,
    fetcher: Callable[[str, Path], None] = download_file,
) -> dict[str, Any]:
    """Pin official checksum and reuse immutable local bytes only after validation."""
    path = directory / "raw" / spec.relative_path
    checksum_path = path.with_name(path.name + ".CHECKSUM")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not checksum_path.exists():
        part = checksum_path.with_name(checksum_path.name + ".part")
        fetcher(spec.url + ".CHECKSUM", part)
        parse_checksum(part.read_text(), spec.filename)
        os.replace(part, checksum_path)
        checksum_path.chmod(0o444)
    expected = parse_checksum(checksum_path.read_text(), spec.filename)
    cached = path.exists()
    if cached:
        actual = sha256(path)
        if actual != expected:
            raise ArchiveError(f"Checksum mismatch in immutable cached archive: {spec.filename}")
    else:
        part = path.with_name(path.name + ".part")
        fetcher(spec.url, part)
        actual = sha256(part)
        if actual != expected:
            raise ArchiveError(f"Checksum mismatch in downloaded archive: {spec.filename}")
        if not zipfile.is_zipfile(part):
            raise ArchiveError(f"Not a ZIP archive: {spec.filename}")
        os.replace(part, path)
        path.chmod(0o444)
    if not zipfile.is_zipfile(path):
        raise ArchiveError(f"Not a ZIP archive: {spec.filename}")
    return {
        **asdict(spec), "url": spec.url, "path": str(path), "sha256": expected,
        "bytes": path.stat().st_size, "status": "cached" if cached else "downloaded",
        "verified_at": utc_now(),
    }


def _normal_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _zip_rows(path: Path, spec: ArchiveSpec) -> Iterator[tuple[int, list[str]]]:
    with zipfile.ZipFile(path) as archive:
        expected = spec.filename[:-4] + ".csv"
        names = [name for name in archive.namelist() if not name.endswith("/")]
        if names != [expected]:
            raise ArchiveError(f"Unexpected ZIP members in {spec.filename}: expected only {expected}")
        with archive.open(expected) as binary:
            with io.TextIOWrapper(binary, encoding="utf-8-sig", newline="") as handle:
                for number, row in enumerate(csv.reader(handle), 1):
                    if not row or not any(item.strip() for item in row):
                        continue
                    yield number, row


def _timestamp(value: str, context: str) -> int:
    if not re.fullmatch(r"\d+", value.strip()):
        raise ArchiveError(f"{context}: timestamp must be integer milliseconds")
    timestamp = int(value)
    if not 1_200_000_000_000 <= timestamp < 4_200_000_000_000:
        raise ArchiveError(f"{context}: timestamp is not in the supported Unix millisecond range")
    return timestamp


def iter_klines(path: Path, spec: ArchiveSpec, audit: dict[str, Any] | None = None) -> Iterator[Candle]:
    start, end = month_bounds(spec.month)
    expected_timestamp = start
    columns = {"timestamp": 0, "open": 1, "high": 2, "low": 3, "close": 4, "volume": 5, "close_time": 6}
    rows = 0
    for number, row in _zip_rows(path, spec):
        context = f"{spec.filename}:{number}"
        if rows == 0 and not row[0].strip().isdigit():
            names = {_normal_header(name): index for index, name in enumerate(row)}
            aliases = {"timestamp": ("opentime", "timestamp"), "close_time": ("closetime",)}
            columns = {}
            for key in ("timestamp", "open", "high", "low", "close", "volume", "close_time"):
                match = next((names[name] for name in aliases.get(key, (key,)) if name in names), None)
                if match is None:
                    raise ArchiveError(f"{context}: missing required kline column {key}")
                columns[key] = match
            continue
        try:
            timestamp = _timestamp(row[columns["timestamp"]], context)
            if timestamp != expected_timestamp:
                raise ArchiveError(f"{context}: missing, duplicate or out-of-order minute; expected {expected_timestamp}, got {timestamp}")
            if timestamp >= end:
                raise ArchiveError(f"{context}: candle is outside its archive month")
            close_time = _timestamp(row[columns["close_time"]], context)
            if close_time != timestamp + MINUTE_MS - 1:
                raise ArchiveError(f"{context}: close_time does not describe exactly one minute")
            candle = Candle(timestamp, *(float(row[columns[key]]) for key in ("open", "high", "low", "close", "volume")))
        except (ValueError, IndexError) as exc:
            if isinstance(exc, ArchiveError):
                raise
            raise ArchiveError(f"{context}: invalid OHLCV row: {exc}") from exc
        expected_timestamp += MINUTE_MS
        rows += 1
        yield candle
    if expected_timestamp != end:
        raise ArchiveError(f"{spec.filename}: missing month tail; expected {end - MINUTE_MS}, last row {expected_timestamp - MINUTE_MS}")
    if audit is not None:
        audit.update({"rows": rows, "first_timestamp": start, "last_timestamp": end - MINUTE_MS,
                      "schema": "USD-M one-minute OHLCV", "continuity": "complete"})


def read_funding(path: Path, spec: ArchiveSpec, audit: dict[str, Any] | None = None) -> list[FundingEvent]:
    start, end = month_bounds(spec.month)
    columns = {"timestamp": 0, "interval": 1, "rate": 2}
    events = []
    previous_timestamp = previous_slot = None
    last_interval = None
    interval_values = set()
    for number, row in _zip_rows(path, spec):
        context = f"{spec.filename}:{number}"
        if not events and not row[0].strip().isdigit():
            names = {_normal_header(name): index for index, name in enumerate(row)}
            aliases = {"timestamp": ("calctime", "fundingtime", "timestamp"),
                       "interval": ("fundingintervalhours",), "rate": ("lastfundingrate", "fundingrate", "rate")}
            columns = {}
            for key, candidates in aliases.items():
                match = next((names[name] for name in candidates if name in names), None)
                if match is None:
                    raise ArchiveError(f"{context}: missing funding column {key}")
                columns[key] = match
            continue
        try:
            timestamp = _timestamp(row[columns["timestamp"]], context)
            interval = int(row[columns["interval"]])
            if interval < 1 or interval > 24:
                raise ArchiveError(f"{context}: invalid funding interval")
            if not start <= timestamp < end:
                raise ArchiveError(f"{context}: funding event lies outside its archive month")
            slot = timestamp // HOUR_MS * HOUR_MS
            if previous_timestamp is not None and timestamp <= previous_timestamp:
                raise ArchiveError(f"{context}: duplicate or out-of-order funding timestamp")
            if previous_slot is None:
                if slot != start:
                    raise ArchiveError(f"{context}: missing first funding settlement of month")
            elif slot - previous_slot != interval * HOUR_MS:
                raise ArchiveError(f"{context}: missing or irregular funding settlement; interval is {interval} hours")
            event = FundingEvent(timestamp, float(row[columns["rate"]]))
        except (ValueError, IndexError) as exc:
            if isinstance(exc, ArchiveError):
                raise
            raise ArchiveError(f"{context}: invalid funding row: {exc}") from exc
        events.append(event)
        previous_timestamp, previous_slot, last_interval = timestamp, slot, interval
        interval_values.add(interval)
    if previous_slot is None or previous_slot + last_interval * HOUR_MS != end:
        raise ArchiveError(f"{spec.filename}: missing month-end funding coverage")
    if audit is not None:
        audit.update({"rows": len(events), "first_timestamp": events[0].timestamp,
                      "last_timestamp": events[-1].timestamp, "interval_hours": sorted(interval_values),
                      "timestamp_offsets_preserved": True, "continuity": "complete"})
    return events


def stream_candles(records: list[dict[str, Any]], audits: dict[str, Any] | None = None) -> Iterator[Candle]:
    previous = None
    for record in records:
        spec = ArchiveSpec(record["kind"], record["symbol"], record["month"])
        audit: dict[str, Any] = {}
        for candle in iter_klines(Path(record["path"]), spec, audit):
            if previous is not None and candle.timestamp != previous + MINUTE_MS:
                raise ArchiveError("Archive list contains a missing or overlapping month")
            previous = candle.timestamp
            yield candle
        if audits is not None:
            audits[spec.filename] = audit


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", newline="") as handle:
        if fields:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)


def _load_result(path: Path) -> BacktestResult:
    value = json.loads(path.read_text())
    return BacktestResult(**value)


def compare_pdf(profile_id: str, result: BacktestResult, start: int, end: int) -> dict[str, Any]:
    benchmark = PDF_BENCHMARKS.get(profile_id)
    if benchmark is None:
        if profile_id == "rescaled_stress":
            return {"status": "separate_frozen_baseline_quantity_counterfactual", "pdf_benchmark": False,
                    "explanation": "Baseline reference quantities are frozen while fill slippage changes; the PDF stress profile recalculates the slipped sizing distance."}
        return {"status": "separate_direct_sizing_model"}
    expected_end = month_bounds("2026-08")[1] - MINUTE_MS
    if start != PDF_START or end != expected_end:
        return {"status": "different_evaluation_period", "expected": benchmark}
    actual = {"return_pct": result.summary["return_pct"],
              "max_drawdown_pct": result.summary["max_drawdown_pct"],
              "trades": result.summary["closed_trades"]}
    differences = {key: actual[key] - benchmark[key] for key in benchmark}
    matches = (actual["trades"] == benchmark["trades"] and result.terminal_position is None and
               abs(differences["return_pct"]) <= 0.015 and abs(differences["max_drawdown_pct"]) <= 0.015)
    return {"status": "matches_reported_rounding" if matches else "mismatch_requires_investigation",
            "expected": benchmark, "actual": actual, "differences": differences,
            "terminal_position_matches": result.terminal_position is None}


def report_benchmark_status(profiles: list[dict[str, Any]]) -> str:
    comparisons = {profile["id"]: profile.get("pdf_comparison", {}).get("status")
                   for profile in profiles if profile.get("id") in PDF_BENCHMARKS}
    if set(comparisons) != set(PDF_BENCHMARKS):
        return "reproduction_pending"
    return ("benchmarks_reproduced" if all(value == "matches_reported_rounding" for value in comparisons.values())
            else "complete_with_differences")


def refresh_report(directory: Path) -> dict[str, Any]:
    """Correct benchmark labels/comparisons from saved results without simulations.

    Keeps numerical fields and CSV ledgers/equity curves unchanged, records the
    superseded comparisons, and retains the frozen-base-quantity stress output
    as an explicitly separate counterfactual. Refuses concurrent reproduction.
    """
    directory = directory.resolve()
    report_path = directory / "report.json"
    if not report_path.is_file():
        raise ValueError("No existing reproduction report is available to refresh")
    with (directory / ".run.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Reproduction is still running; refresh comparisons after it completes") from error
        report = json.loads(report_path.read_text())
        prior_status = report.get("status")
        reviewed_at = utc_now()
        for profile in report.get("profiles", []):
            output = Path(profile["directory"]).resolve()
            if not output.is_relative_to(directory / "profiles"):
                raise ValueError("Profile directory must be inside the research profiles directory")
            result_path = output / "result.json"
            result = _load_result(result_path)
            before_digest = sha256(result_path)
            start = result.summary["first_minute"]
            end = result.summary["last_minute"]
            previous = result.summary.get("pdf_comparison", profile.get("pdf_comparison"))
            comparison = compare_pdf(profile["id"], result, start, end)
            if previous != comparison:
                result.summary.setdefault("comparison_history", []).append({
                    "reviewed_at": reviewed_at, "superseded_comparison": previous,
                    "reason": STRESS_COMPARISON_NOTE, "previous_result_sha256": before_digest,
                })
            result.summary["pdf_comparison"] = comparison
            result.summary["comparison_review"] = {
                "reviewed_at": reviewed_at, "numerical_results_recomputed": False,
                "method": "Saved-result benchmark mapping review only",
            }
            profile["pdf_comparison"] = comparison
            profile["status"] = comparison["status"]
            profile["name"] = PROFILE_NAMES.get(profile["id"], profile["name"])
            profile["comparison_history"] = result.summary.get("comparison_history", [])
            # These values are read from the already completed calculation; no
            # data loader, simulator or parameter optimizer is called here.
            profile["return_pct"] = result.summary["return_pct"]
            profile["max_drawdown_pct"] = result.summary["max_drawdown_pct"]
            profile["trades"] = result.summary["closed_trades"]
            atomic_json(output / "summary.json", result.summary)
            atomic_json(result_path, result.to_dict())
        report["status"] = report_benchmark_status(report.get("profiles", []))
        report["notes"] = [note for note in report.get("notes", []) if note != MISMATCH_NOTE]
        if STRESS_COMPARISON_NOTE not in report["notes"]:
            report["notes"].append(STRESS_COMPARISON_NOTE)
        if report["status"] == "complete_with_differences":
            report["notes"].append(MISMATCH_NOTE)
        report["comparison_review"] = {"reviewed_at": reviewed_at, "previous_status": prior_status,
                                        "numerical_results_recomputed": False,
                                        "benchmark_profile_ids": list(PDF_BENCHMARKS)}
        report["updated_at"] = reviewed_at
        atomic_json(report_path, report)
        return report


def compare_paths(reference: BacktestResult, target: BacktestResult, risk_multiple: float = 20) -> dict[str, Any]:
    mismatches = []
    scaling_error = 0.0
    if len(reference.trades) != len(target.trades):
        mismatches.append({"kind": "trade_count", "reference": len(reference.trades), "target": len(target.trades)})
    for number, (old, new) in enumerate(zip(reference.trades, target.trades), 1):
        for key in ("entry_timestamp", "exit_timestamp", "direction", "exit_reason", "stop_price"):
            if old[key] != new[key]:
                mismatches.append({"trade": number, "field": key, "reference": old[key], "target": new[key]})
        expected_quantity = old["quantity"] * new["equity_before_entry"] / old["equity_before_entry"] * risk_multiple
        scaling_error = max(scaling_error, abs(new["quantity"] - expected_quantity) / max(abs(expected_quantity), 1e-300))
    return {"path_matches_reference": not mismatches, "mismatch_count": len(mismatches),
            "mismatches": mismatches, "max_relative_quantity_scaling_error": scaling_error}


def run_fixed_path_rescaling(
    reference: BacktestResult, eth_minutes: Iterable[Candle], funding_events: list[FundingEvent],
    config: StrategyConfig, initial_equity: float, start_ms: int, end_ms: int,
    equity_sink: Callable[[dict[str, Any]], None],
) -> BacktestResult:
    """Reconstruct baseline rescaling or a frozen-base-quantity counterfactual.

    Quantity is q_reference * (current_equity / reference_entry_equity) * 20.
    Changing slippage changes prices/costs, not this reference quantity formula
    or entry/exit timestamps. Under higher slippage this is a counterfactual,
    distinct from the PDF's direct sizing with a recalculated stressed distance.
    """
    paths = list(reference.trades)
    if reference.terminal_position is not None:
        paths.append(reference.terminal_position)
    by_entry = {trade["entry_timestamp"]: trade for trade in paths}
    if len(by_entry) != len(paths):
        raise ValueError("Reference contains duplicate entry timestamps")
    funding: dict[int, list[FundingEvent]] = {}
    for event in funding_events:
        funding.setdefault(event.timestamp // MINUTE_MS * MINUTE_MS, []).append(event)
    factor = config.risk_fraction / reference.config["risk_fraction"]
    cash = equity = peak = initial_equity
    max_drawdown = fees = funding_total = max_exposure = 0.0
    position = None
    trades = []
    events = []
    yearly = {}
    first = last = last_price = None
    count = entries = 0
    insolvent = False

    def charge(event: FundingEvent, minute: Candle) -> None:
        nonlocal cash, funding_total
        if position is None:
            return
        amount = -position["sign"] * position["quantity"] * minute.open * event.rate
        cash += amount
        funding_total += amount
        position["funding_pnl"] += amount
        events.append({"timestamp": event.timestamp, "type": "funding", "trade_id": position["trade_id"],
                       "amount": amount, "rate": event.rate, "price": minute.open, "quantity": position["quantity"]})

    for minute in eth_minutes:
        if minute.timestamp < start_ms:
            continue
        if minute.timestamp > end_ms:
            break
        if last is not None and minute.timestamp != last + MINUTE_MS:
            raise ValueError("Frozen replay ETH history must be contiguous")
        if first is None:
            first = minute.timestamp
        last, last_price = minute.timestamp, minute.close
        count += 1
        year = datetime.fromtimestamp(minute.timestamp / 1000, timezone.utc).year
        if year not in yearly:
            yearly[year] = {"year": year, "starting_equity": equity}
        settlements = funding.get(minute.timestamp, ())
        for event in settlements:
            if event.timestamp == minute.timestamp:
                charge(event, minute)
        old = by_entry.get(minute.timestamp)
        if old is not None:
            if position is not None:
                raise ValueError("Frozen reference path contains overlapping positions")
            sign = 1 if old["direction"] == "LONG" else -1
            price = old["entry_raw_price"] * (1 + sign * config.slippage)
            quantity = old["quantity"] * cash / old["equity_before_entry"] * factor
            before = cash
            entry_fee = quantity * price * config.fee_rate
            cash -= entry_fee
            fees += entry_fee
            entries += 1
            exposure = quantity * price / before
            max_exposure = max(max_exposure, exposure)
            position = {
                "trade_id": entries, "direction": old["direction"], "sign": sign,
                "entry_timestamp": minute.timestamp, "entry_price": price,
                "entry_raw_price": old["entry_raw_price"], "stop_price": old["stop_price"],
                "quantity": quantity, "entry_notional": quantity * price,
                "planned_price_risk": quantity * sign * (price - old["stop_price"]),
                "notional_to_equity": exposure, "equity_before_entry": before,
                "entry_fee": entry_fee, "funding_pnl": 0.0,
                "reference": old,
            }
            events.append({"timestamp": minute.timestamp, "type": "entry", "trade_id": entries,
                           "amount": -entry_fee, "fee": entry_fee, "price": price, "quantity": quantity})
        for event in settlements:
            if event.timestamp != minute.timestamp:
                charge(event, minute)
        if position is not None and position["reference"].get("exit_timestamp") == minute.timestamp:
            p = position
            old = p["reference"]
            price = old["exit_raw_price"] * (1 - p["sign"] * config.slippage)
            exit_fee = p["quantity"] * price * config.fee_rate
            gross = p["sign"] * p["quantity"] * (price - p["entry_price"])
            cash += gross - exit_fee
            fees += exit_fee
            trades.append({key: value for key, value in p.items() if key not in ("reference", "sign")} | {
                "exit_timestamp": minute.timestamp, "exit_price": price,
                "exit_raw_price": old["exit_raw_price"], "exit_reason": old["exit_reason"],
                "exit_fee": exit_fee, "gross_pnl": gross,
                "net_pnl": gross - p["entry_fee"] - exit_fee + p["funding_pnl"],
                "equity_after_exit": cash, "hold_minutes": old["hold_minutes"],
            })
            events.append({"timestamp": minute.timestamp, "type": "exit", "trade_id": p["trade_id"],
                           "amount": gross - exit_fee, "fee": exit_fee, "price": price,
                           "quantity": p["quantity"], "reason": old["exit_reason"]})
            position = None
        unrealized = (position["sign"] * position["quantity"] * (minute.close - position["entry_price"])
                      if position else 0.0)
        equity = cash + unrealized
        peak = max(peak, equity)
        drawdown = (peak - equity) / peak
        max_drawdown = max(max_drawdown, drawdown)
        yearly[year]["ending_equity"] = equity
        equity_sink({"timestamp": minute.timestamp, "close_timestamp": minute.timestamp + MINUTE_MS,
                     "equity": equity, "cash": cash, "unrealized_pnl": unrealized,
                     "drawdown_pct": drawdown * 100, "direction": position["direction"] if position else "FLAT"})
        if equity <= 0:
            insolvent = True
            break
    if first != start_ms or (not insolvent and last != end_ms):
        raise ValueError("Frozen replay does not cover the requested evaluation interval")
    terminal = None
    if position is not None:
        terminal = {key: value for key, value in position.items() if key not in ("reference", "sign")}
        terminal.update({"mark_timestamp": last, "mark_price": last_price,
                         "unrealized_pnl": equity - cash, "forced_close": False,
                         "hold_minutes": (last - position["entry_timestamp"]) // MINUTE_MS + 1})
    for value in yearly.values():
        value["return_pct"] = (value["ending_equity"] / value["starting_equity"] - 1) * 100
    positive = sum(t["net_pnl"] for t in trades if t["net_pnl"] > 0)
    negative = -sum(t["net_pnl"] for t in trades if t["net_pnl"] < 0)
    summary = {
        "model": "fixed_reference_path_rescaling", "live_trading": False,
        "initial_equity": initial_equity, "final_equity": equity,
        "return_pct": (equity / initial_equity - 1) * 100, "max_drawdown_pct": max_drawdown * 100,
        "entries": entries, "closed_trades": len(trades), "total_fees": fees,
        "total_funding_pnl": funding_total, "max_entry_notional_to_equity": max_exposure,
        "first_minute": first, "last_minute": last, "evaluation_minutes": count,
        "win_rate_pct": sum(t["net_pnl"] > 0 for t in trades) / len(trades) * 100 if trades else None,
        "profit_factor": positive / negative if negative else None,
        "insolvent_at_minute_close": insolvent, "yearly": list(yearly.values()),
        "quantity_scaling_multiple": factor,
        "assumptions": reference.summary["assumptions"] + [
            "Entry/exit path and baseline reference quantity frozen before aggressive compounding.",
            "Stress changes fill prices and fees; reference quantity scaling does not recompute slipped stop distance.",
        ],
        "reproduction_status": "unverified_against_original_research_ledger",
    }
    return BacktestResult(config.to_dict(), summary, trades, [], terminal, events)


class ReproductionRunner:
    def __init__(self, directory: Path, start_month: str, end_month: str, initial_equity: float = 1000) -> None:
        self.directory = directory
        self.months = months_between(start_month, end_month)
        self.initial_equity = initial_equity
        if not math.isfinite(initial_equity) or initial_equity <= 0:
            raise ValueError("initial equity must be finite and positive")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.manifest = {"source": BASE_URL, "documentation": REFERENCE_URL, "venue": "Binance USD-M perpetuals",
                         "timestamp_unit": "milliseconds", "start_month": start_month, "end_month": end_month,
                         "files": [], "audits": {}, "errors": [], "created_at": utc_now()}
        self.report = {"status": "running", "profiles": [], "notes": [
            "Public Binance USD-M history is separate from the Bybit public feed used by the dashboard.",
            "The original research source and trade ledger were unavailable; numerical agreement does not establish an independent original-source match.",
            "Raw files are pinned by official SHA-256 sidecars. No missing candle or funding event is interpolated.",
            "The aggressive profile is an unconstrained simulation; margin, liquidation and size-dependent impact are excluded.",
            "Fixed-path rescaling and direct sizing under stress costs are reported separately.",
            STRESS_COMPARISON_NOTE,
        ], "downloads": {"status": "pending"}, "updated_at": utc_now()}

    def progress(self, stage: str, message: str, current: int = 0, total: int = 0, **extra: Any) -> None:
        value = {"status": "running", "stage": stage, "message": message,
                 "current": current, "total": total, "percent": current / total * 100 if total else 0,
                 "updated_at": utc_now(), **extra}
        atomic_json(self.directory / "progress.json", value)
        self.report["downloads"] = value
        self.save_report()

    def save_report(self) -> None:
        self.report["updated_at"] = utc_now()
        atomic_json(self.directory / "report.json", self.report)

    def download(self) -> None:
        specs = [ArchiveSpec(kind, symbol, month) for month in self.months
                 for kind, symbol in (("klines", "BTCUSDT"), ("klines", "ETHUSDT"), ("fundingRate", "ETHUSDT"))]
        for number, spec in enumerate(specs, 1):
            self.progress("download", f"Verifying {spec.filename}", number - 1, len(specs))
            try:
                record = ensure_archive(self.directory, spec)
                self.manifest["files"].append(record)
            except Exception as exc:
                self.manifest["errors"].append({"file": spec.filename, "url": spec.url, "error": str(exc)})
                atomic_json(self.directory / "manifest.json", self.manifest)
                raise
            atomic_json(self.directory / "manifest.json", self.manifest)
            self.progress("download", f"Verified {spec.filename}", number, len(specs))

    def records(self, kind: str, symbol: str) -> list[dict[str, Any]]:
        return [record for record in self.manifest["files"] if record["kind"] == kind and record["symbol"] == symbol]

    def _fingerprint(self, cfg: StrategyConfig, start: int, end: int, method: str) -> str:
        code = {str(path.relative_to(REPO_ROOT)): sha256(path) for path in
                (Path(__file__).resolve(), REPO_ROOT / "trenddesk/strategy.py", REPO_ROOT / "trenddesk/backtest.py")}
        value = {"config": cfg.to_dict(), "start": start, "end": end, "initial_equity": self.initial_equity,
                 "method": method, "files": {record["url"]: record["sha256"] for record in self.manifest["files"]}, "code": code}
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def run_profile(
        self, profile_id: str, name: str, cfg: StrategyConfig, start: int, end: int,
        btc_4h: list[Candle], funding: list[FundingEvent], reference: BacktestResult | None = None,
        rescale: bool = False,
    ) -> BacktestResult:
        method = "fixed_path_rescaling" if rescale else "direct_strategy"
        fingerprint = self._fingerprint(cfg, start, end, method)
        output = self.directory / "profiles" / f"{profile_id}-{fingerprint[:12]}"
        output.mkdir(parents=True, exist_ok=True)
        result_path = output / "result.json"
        if result_path.exists():
            result = _load_result(result_path)
            self.progress("backtest", f"Reused verified profile {name}", 1, 1, profile=profile_id)
        else:
            self.progress("backtest", f"Running {name}", 0, (end - start) // MINUTE_MS + 1, profile=profile_id)
            temporary = output / "equity.csv.part"
            with temporary.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["timestamp", "close_timestamp", "equity", "cash", "unrealized_pnl", "drawdown_pct", "direction"])
                writer.writeheader()
                count = 0
                total = (end - start) // MINUTE_MS + 1

                def sink(row: dict[str, Any]) -> None:
                    nonlocal count
                    writer.writerow(row)
                    count += 1
                    if count % 20000 == 0:
                        self.progress("backtest", f"Running {name}", count, total, profile=profile_id)

                eth = stream_candles(self.records("klines", "ETHUSDT"), self.manifest["audits"])
                if rescale:
                    if reference is None:
                        raise ValueError("Frozen rescaling requires a completed reference run")
                    result = run_fixed_path_rescaling(reference, eth, funding, cfg, self.initial_equity, start, end, sink)
                else:
                    result = run_backtest(btc_4h, eth, funding, cfg, self.initial_equity, start, end,
                                          btc_interval_ms=FOUR_HOURS_MS, equity_sink=sink, retain_equity=False)
            os.replace(temporary, output / "equity.csv")
            result.summary["pdf_comparison"] = compare_pdf(profile_id, result, start, end)
            if reference is not None:
                result.summary["reference_path_comparison"] = compare_paths(reference, result)
            atomic_json(output / "summary.json", result.summary)
            atomic_json(output / "config.json", result.config)
            atomic_json(output / "terminal_position.json", result.terminal_position)
            atomic_json(output / "fingerprint.json", {"sha256": fingerprint, "method": method})
            _write_csv(output / "trades.csv", result.trades)
            _write_csv(output / "events.csv", result.events)
            atomic_json(result_path, result.to_dict())
        comparison = result.summary.get("pdf_comparison", {})
        self.report["profiles"].append({
            "id": profile_id, "name": name, "status": comparison.get("status", "complete"),
            "return_pct": result.summary["return_pct"], "max_drawdown_pct": result.summary["max_drawdown_pct"],
            "trades": result.summary["closed_trades"], "source": "Official Binance USD-M archives; " + method,
            "method": method, "directory": str(output), "pdf_comparison": comparison,
            "reference_path_comparison": result.summary.get("reference_path_comparison"),
            "max_notional_to_equity": result.summary["max_entry_notional_to_equity"],
            "terminal_position": result.terminal_position,
        })
        self.save_report()
        atomic_json(self.directory / "manifest.json", self.manifest)
        return result

    def backtest(self) -> None:
        start = max(PDF_START, month_bounds(self.months[0])[0])
        end = month_bounds(self.months[-1])[1] - MINUTE_MS
        if start > end:
            raise ValueError("Selected months precede the 2022 evaluation start; use --download-only for warmup-only downloads")
        if self.months[0] != "2021-01":
            self.report["notes"].append("Warmup does not begin in January 2021; EMA initialization differs from the PDF.")
        self.progress("validate", "Validating BTC minutes and aggregating completed four-hour bars")
        btc_4h = list(aggregate_4h(stream_candles(self.records("klines", "BTCUSDT"), self.manifest["audits"])))
        funding = []
        for record in self.records("fundingRate", "ETHUSDT"):
            spec = ArchiveSpec(record["kind"], record["symbol"], record["month"])
            audit: dict[str, Any] = {}
            funding.extend(read_funding(Path(record["path"]), spec, audit))
            self.manifest["audits"][spec.filename] = audit
        self.progress("validate", f"Validated {len(btc_4h)} BTC four-hour bars and {len(funding)} funding events")
        atomic_json(self.directory / "manifest.json", self.manifest)
        ref_cfg = StrategyConfig(risk_fraction=0.005, notional_cap=1)
        reference = self.run_profile("reference", "Reference · 0.5% risk", ref_cfg, start, end, btc_4h, funding)
        if reference.summary["insolvent_at_minute_close"]:
            raise ValueError("Reference became insolvent; cannot treat its truncated path as the complete study")
        base_cfg = StrategyConfig(risk_fraction=0.10, notional_cap=20)
        stress_cfg = StrategyConfig(risk_fraction=0.10, notional_cap=20, slippage=0.001)
        for identifier, name, cfg, rescale in (
            ("rescaled_base", "10% risk · frozen-path baseline", base_cfg, True),
            ("rescaled_stress", PROFILE_NAMES["rescaled_stress"], stress_cfg, True),
            ("direct_base", "10% risk · direct sizing baseline", base_cfg, False),
            ("direct_stress", PROFILE_NAMES["direct_stress"], stress_cfg, False),
        ):
            self.run_profile(identifier, name, cfg, start, end, btc_4h, funding, reference, rescale)
        self.report["status"] = report_benchmark_status(self.report["profiles"])
        if self.report["status"] == "complete_with_differences":
            self.report["notes"].append(MISMATCH_NOTE)
        self.report["evaluation"] = {"start_ms": start, "end_ms": end, "minutes": (end - start) // MINUTE_MS + 1,
                                     "expected_pdf_minutes": 2453760, "warmup_start": month_bounds(self.months[0])[0]}
        self.progress("complete", "Historical reconstruction completed; review benchmark differences", 1, 1)
        self.report["downloads"]["status"] = "complete"
        atomic_json(self.directory / "progress.json", self.report["downloads"])
        self.save_report()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--download-only", action="store_true")
    parser.add_argument("--refresh-report", action="store_true", help="Review saved benchmark comparisons without downloading or recalculating")
    parser.add_argument("--start-month", default="2021-01")
    parser.add_argument("--end-month", default="2026-08")
    parser.add_argument("--initial-equity", type=float, default=1000)
    args = parser.parse_args(argv)
    if args.refresh_report:
        if args.download_only:
            parser.error("--refresh-report cannot be combined with --download-only")
        try:
            report = refresh_report(args.directory)
        except (ValueError, OSError, KeyError) as error:
            print(str(error), file=sys.stderr)
            return 1
        print(json.dumps({"status": report["status"], "profiles": len(report["profiles"]),
                          "numerical_results_recomputed": False}, indent=2))
        return 0
    runner = ReproductionRunner(args.directory.resolve(), args.start_month, args.end_month, args.initial_equity)
    with (runner.directory / ".run.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another reproduction process is already running in this directory.", file=sys.stderr)
            return 2
        try:
            runner.download()
            if args.download_only:
                runner.report["status"] = "downloaded_not_backtested"
                runner.progress("download_complete", "All archive checksums verified; semantic data audit runs before/during backtests", 1, 1)
                runner.report["downloads"]["status"] = "complete"
                atomic_json(runner.directory / "progress.json", runner.report["downloads"])
                runner.save_report()
            else:
                runner.backtest()
        except Exception as exc:
            runner.manifest["errors"].append({"stage": "reproduction", "error": str(exc), "at": utc_now()})
            atomic_json(runner.directory / "manifest.json", runner.manifest)
            runner.report["status"] = "blocked"
            runner.report["notes"].append(str(exc))
            error = {"status": "blocked", "stage": "error", "message": str(exc), "updated_at": utc_now()}
            runner.report["downloads"] = error
            atomic_json(runner.directory / "progress.json", error)
            runner.save_report()
            print(str(exc), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
