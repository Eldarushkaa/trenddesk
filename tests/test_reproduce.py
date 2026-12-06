import csv
import copy
import fcntl
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.reproduce import (
    ArchiveError, ArchiveSpec, ReproductionRunner, compare_paths, compare_pdf,
    ensure_archive, iter_klines, month_bounds, months_between, parse_checksum,
    read_funding, run_fixed_path_rescaling, stream_candles, refresh_report,
    PDF_START, STRESS_COMPARISON_NOTE, MISMATCH_NOTE,
)
from trenddesk.backtest import FundingEvent, run_backtest
from trenddesk.strategy import FOUR_HOURS_MS, MINUTE_MS, Candle, StrategyConfig


def archive_bytes(spec, rows):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerows(rows)
        archive.writestr(spec.filename[:-4] + ".csv", text.getvalue())
    return output.getvalue()


def minute_rows(month, header=False):
    start, end = month_bounds(month)
    if header:
        yield ["open_time", "open", "high", "low", "close", "volume", "close_time",
               "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
    for timestamp in range(start, end, MINUTE_MS):
        yield [timestamp, 100, 102, 98, 101, 10, timestamp + MINUTE_MS - 1, 1000, 5, 5, 500, 0]


def funding_rows(month, offset=2):
    start, end = month_bounds(month)
    yield ["calc_time", "funding_interval_hours", "last_funding_rate"]
    for timestamp in range(start, end, 8 * 3_600_000):
        yield [timestamp + offset, 8, 0.0001]


class DownloadTests(unittest.TestCase):
    def test_official_archive_paths_and_calendar_range(self):
        self.assertEqual(months_between("2021-12", "2022-02"), ["2021-12", "2022-01", "2022-02"])
        spec = ArchiveSpec("fundingRate", "ETHUSDT", "2021-01")
        self.assertEqual(spec.url, "https://data.binance.vision/data/futures/um/monthly/fundingRate/ETHUSDT/ETHUSDT-fundingRate-2021-01.zip")
        self.assertIn("/klines/BTCUSDT/1m/BTCUSDT-1m-2021-01.zip", ArchiveSpec("klines", "BTCUSDT", "2021-01").url)
        self.assertEqual(len(months_between("2021-01", "2026-08")), 68)
        with self.assertRaises(ValueError):
            months_between("2022-01", "2021-01")

    def test_checksum_requires_correct_filename_and_digest(self):
        value = "a" * 64
        self.assertEqual(parse_checksum(value + "  archive.zip\n", "archive.zip"), value)
        for text in (value + "  wrong.zip", "bad  archive.zip", "<html>blocked</html>",
                     value + "  archive.zip\n" + value + "  second.zip"):
            with self.assertRaises(ArchiveError):
                parse_checksum(text, "archive.zip")

    def test_download_restart_revalidates_and_never_overwrites_raw(self):
        spec = ArchiveSpec("fundingRate", "ETHUSDT", "2021-01")
        raw = archive_bytes(spec, funding_rows(spec.month))
        digest = hashlib.sha256(raw).hexdigest()
        calls = []

        def fetch(url, destination):
            calls.append(url)
            destination.write_bytes((digest + "  " + spec.filename + "\n").encode() if url.endswith(".CHECKSUM") else raw)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = ensure_archive(root, spec, fetch)
            second = ensure_archive(root, spec, fetch)
            self.assertEqual(first["status"], "downloaded")
            self.assertEqual(second["status"], "cached")
            self.assertEqual(len(calls), 2)
            path = Path(first["path"])
            path.chmod(0o644)
            path.write_bytes(b"corrupted")
            with self.assertRaisesRegex(ArchiveError, "immutable cached"):
                ensure_archive(root, spec, fetch)
            self.assertEqual(path.read_bytes(), b"corrupted")
            self.assertEqual(len(calls), 2)

    def test_bad_download_never_commits_final_archive(self):
        spec = ArchiveSpec("fundingRate", "ETHUSDT", "2021-01")

        def fetch(url, destination):
            destination.write_bytes(("a" * 64 + "  " + spec.filename).encode() if url.endswith(".CHECKSUM") else b"bad bytes")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ArchiveError, "Checksum mismatch"):
                ensure_archive(root, spec, fetch)
            self.assertFalse((root / "raw" / spec.relative_path).exists())


class ParsingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.folder = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def write_archive(self, spec, rows):
        path = self.folder / spec.filename
        path.write_bytes(archive_bytes(spec, rows))
        return path

    def test_headerless_and_header_klines_have_exact_complete_month(self):
        spec = ArchiveSpec("klines", "BTCUSDT", "2021-02")
        start, end = month_bounds(spec.month)
        for header in (False, True):
            path = self.write_archive(spec, minute_rows(spec.month, header))
            audit = {}
            count = 0
            for candle in iter_klines(path, spec, audit):
                count += 1
                self.assertEqual(candle.close, 101)
            self.assertEqual(count, 28 * 1440)
            self.assertEqual(audit["first_timestamp"], start)
            self.assertEqual(audit["last_timestamp"], end - MINUTE_MS)
            self.assertEqual(audit["continuity"], "complete")

    def test_gaps_duplicates_out_of_order_and_incomplete_month_fail(self):
        spec = ArchiveSpec("klines", "ETHUSDT", "2021-02")
        rows = list(minute_rows(spec.month))[:4]
        for bad in (rows[:1] + rows[2:], rows[:1] + rows, list(reversed(rows)), rows):
            path = self.write_archive(spec, bad)
            with self.assertRaises(ArchiveError):
                list(iter_klines(path, spec))

    def test_microsecond_timestamp_or_wrong_close_time_is_rejected(self):
        spec = ArchiveSpec("klines", "ETHUSDT", "2021-02")
        row = next(minute_rows(spec.month))
        for index, value in ((0, row[0] * 1000), (6, row[6] + 1)):
            bad = list(row)
            bad[index] = value
            path = self.write_archive(spec, [bad])
            with self.assertRaises(ArchiveError):
                list(iter_klines(path, spec))

    def test_funding_preserves_offsets_and_validates_full_month(self):
        spec = ArchiveSpec("fundingRate", "ETHUSDT", "2021-01")
        path = self.write_archive(spec, funding_rows(spec.month, 6))
        audit = {}
        events = read_funding(path, spec, audit)
        self.assertEqual(len(events), 31 * 3)
        self.assertEqual(events[0].timestamp, month_bounds(spec.month)[0] + 6)
        self.assertEqual(events[0].rate, 0.0001)
        self.assertTrue(audit["timestamp_offsets_preserved"])

    def test_funding_duplicate_gap_missing_tail_and_nonfinite_rate_fail(self):
        spec = ArchiveSpec("fundingRate", "ETHUSDT", "2021-01")
        rows = list(funding_rows(spec.month))
        variants = [rows[:2] + rows[3:], rows[:2] + rows[1:], rows[:-1], rows[:1] + rows[2:]]
        bad_rate = [list(row) for row in rows]
        bad_rate[1][2] = "nan"
        variants.append(bad_rate)
        for bad in variants:
            path = self.write_archive(spec, bad)
            with self.assertRaises(ArchiveError):
                read_funding(path, spec)

    def test_unexpected_archive_members_are_rejected(self):
        spec = ArchiveSpec("fundingRate", "ETHUSDT", "2021-01")
        path = self.folder / spec.filename
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("../../outside.csv", "anything")
        with self.assertRaises(ArchiveError):
            read_funding(path, spec)


class RescalingTests(unittest.TestCase):
    def data(self, count=962):
        offset = month_bounds("2022-01")[0]
        btc = [Candle(offset + i * FOUR_HOURS_MS, 100 + i, 101 + i, 99 + i, 100 + i)
               for i in range(5)]
        eth = [Candle(offset + i * MINUTE_MS, 100, 101, 99, 100) for i in range(count)]
        cfg = StrategyConfig(ema_span=2, momentum_bars=1, atr_period=1, hold_minutes=2,
                             risk_fraction=0.005, notional_cap=1)
        start = offset + 480 * MINUTE_MS
        end = eth[-1].timestamp
        funding = [FundingEvent(start + 1, 0.0001)]
        reference = run_backtest(btc, eth, funding, cfg, 1000, start, end, btc_interval_ms=FOUR_HOURS_MS)
        return btc, eth, funding, cfg, start, end, reference

    def test_independent_fixed_path_matches_direct_base_entire_equity_curve(self):
        btc, eth, funding, cfg, start, end, reference = self.data()
        aggressive = replace(cfg, risk_fraction=0.10, notional_cap=20)
        direct = run_backtest(btc, eth, funding, aggressive, 1000, start, end, btc_interval_ms=FOUR_HOURS_MS)
        rows = []
        fixed = run_fixed_path_rescaling(reference, eth, funding, aggressive, 1000, start, end, rows.append)
        self.assertEqual(len(rows), len(direct.equity_curve))
        for actual, expected in zip(rows, direct.equity_curve):
            self.assertAlmostEqual(actual["equity"], expected["equity"], places=10)
        self.assertAlmostEqual(fixed.summary["return_pct"], direct.summary["return_pct"], places=10)
        self.assertAlmostEqual(fixed.summary["max_drawdown_pct"], direct.summary["max_drawdown_pct"], places=10)
        comparison = compare_paths(reference, direct)
        self.assertTrue(comparison["path_matches_reference"])
        self.assertLess(comparison["max_relative_quantity_scaling_error"], 1e-12)

    def test_stress_fixed_quantity_formula_is_separate_from_direct_sizing(self):
        btc, eth, funding, cfg, start, end, reference = self.data()
        stress = replace(cfg, risk_fraction=0.10, notional_cap=20, slippage=0.001)
        fixed = run_fixed_path_rescaling(reference, eth, funding, stress, 1000, start, end, lambda row: None)
        direct = run_backtest(btc, eth, funding, stress, 1000, start, end, btc_interval_ms=FOUR_HOURS_MS)
        self.assertAlmostEqual(fixed.trades[0]["quantity"], reference.trades[0]["quantity"] * 20)
        self.assertNotAlmostEqual(fixed.trades[0]["quantity"], direct.trades[0]["quantity"])
        self.assertTrue(compare_paths(reference, fixed)["path_matches_reference"])

    def test_terminal_position_has_no_forced_close_and_minute_funding_order(self):
        btc, eth, funding, cfg, start, end, reference = self.data(count=481)
        stress = replace(cfg, risk_fraction=0.10, notional_cap=20)
        result = run_fixed_path_rescaling(reference, eth, funding, stress, 1000, start, end, lambda row: None)
        self.assertEqual(result.summary["closed_trades"], 0)
        self.assertFalse(result.terminal_position["forced_close"])
        self.assertEqual([event["type"] for event in result.events], ["entry", "funding"])

    def test_pdf_comparison_does_not_claim_matching_for_a_shorter_period(self):
        _, _, _, _, start, end, reference = self.data()
        self.assertEqual(compare_pdf("reference", reference, start, end)["status"], "different_evaluation_period")

    def test_manifest_and_progress_are_json_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = ReproductionRunner(Path(directory), "2021-01", "2021-01")
            runner.progress("download", "example", 1, 3)
            value = json.loads((Path(directory) / "progress.json").read_text())
            self.assertEqual(value["stage"], "download")
            self.assertAlmostEqual(value["percent"], 100 / 3)
            self.assertEqual(json.loads((Path(directory) / "report.json").read_text())["status"], "running")

    def test_stress_benchmark_targets_recomputed_distance_not_frozen_base_quantity(self):
        *_, reference = self.data()
        end = month_bounds("2026-08")[1] - MINUTE_MS
        reference.summary.update(return_pct=390.25383712157054, max_drawdown_pct=83.01413256247524,
                                 closed_trades=609)
        direct = compare_pdf("direct_stress", reference, PDF_START, end)
        frozen = compare_pdf("rescaled_stress", reference, PDF_START, end)
        self.assertEqual(direct["status"], "matches_reported_rounding")
        self.assertEqual(frozen["status"], "separate_frozen_baseline_quantity_counterfactual")
        self.assertFalse(frozen["pdf_benchmark"])

    def test_refresh_report_relabels_saved_results_without_numerical_rerun(self):
        *_, template = self.data()
        end = month_bounds("2026-08")[1] - MINUTE_MS
        measurements = {
            "reference": (39.5903937, 8.32),
            "rescaled_base": (3076.14447, 77.25),
            "rescaled_stress": (389.4873, 83.6861),
            "direct_base": (3076.14447, 77.25),
            "direct_stress": (390.25383712157054, 83.01413256247524),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profiles = []
            originals = {}
            for identifier, (ret, drawdown) in measurements.items():
                output = root / "profiles" / identifier
                output.mkdir(parents=True)
                result = copy.deepcopy(template)
                result.summary.update(return_pct=ret, max_drawdown_pct=drawdown, closed_trades=609,
                                      first_minute=PDF_START, last_minute=end)
                old_comparison = {"status": "mismatch_requires_investigation", "expected": {"return_pct": 390.25}}
                if identifier != "rescaled_stress":
                    old_comparison = {"status": "old_comparison"}
                result.summary["pdf_comparison"] = old_comparison
                (output / "result.json").write_text(json.dumps(result.to_dict()))
                (output / "equity.csv").write_text("original equity bytes\n")
                (output / "trades.csv").write_text("original trade bytes\n")
                originals[identifier] = copy.deepcopy(result.to_dict())
                profiles.append({"id": identifier, "name": identifier, "directory": str(output),
                                 "pdf_comparison": old_comparison})
            (root / "report.json").write_text(json.dumps({"status": "complete_with_differences", "profiles": profiles,
                                                          "notes": [MISMATCH_NOTE]}))
            with patch("scripts.reproduce.run_backtest", side_effect=AssertionError("No recomputation allowed")), \
                 patch("scripts.reproduce.run_fixed_path_rescaling", side_effect=AssertionError("No recomputation allowed")), \
                 patch("scripts.reproduce.download_file", side_effect=AssertionError("No download allowed")):
                report = refresh_report(root)
            self.assertEqual(report["status"], "benchmarks_reproduced")
            self.assertFalse(report["comparison_review"]["numerical_results_recomputed"])
            self.assertIn(STRESS_COMPARISON_NOTE, report["notes"])
            self.assertNotIn(MISMATCH_NOTE, report["notes"])
            by_id = {profile["id"]: profile for profile in report["profiles"]}
            self.assertIn("counterfactual", by_id["rescaled_stress"]["name"])
            self.assertEqual(by_id["rescaled_stress"]["return_pct"], 389.4873)
            self.assertEqual(by_id["direct_stress"]["status"], "matches_reported_rounding")
            for identifier, original in originals.items():
                output = root / "profiles" / identifier
                updated = json.loads((output / "result.json").read_text())
                for key in ("config", "trades", "events", "terminal_position", "equity_curve"):
                    self.assertEqual(updated[key], original[key])
                for key, value in original["summary"].items():
                    if key != "pdf_comparison":
                        self.assertEqual(updated["summary"][key], value)
                self.assertEqual((output / "equity.csv").read_text(), "original equity bytes\n")
                self.assertEqual((output / "trades.csv").read_text(), "original trade bytes\n")
            frozen = json.loads((root / "profiles/rescaled_stress/result.json").read_text())
            self.assertEqual(frozen["summary"]["comparison_history"][0]["superseded_comparison"]["expected"]["return_pct"], 390.25)
            refresh_report(root)
            twice = json.loads((root / "profiles/rescaled_stress/result.json").read_text())
            self.assertEqual(len(twice["summary"]["comparison_history"]), 1)

    def test_refresh_report_refuses_an_active_reproduction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "report.json").write_text(json.dumps({"profiles": []}))
            with (root / ".run.lock").open("a") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, "still running"):
                    refresh_report(root)


if __name__ == "__main__":
    unittest.main()
