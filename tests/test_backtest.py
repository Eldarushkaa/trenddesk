import csv
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from io import StringIO

from trenddesk.backtest import FundingEvent, main, read_candles_csv, run_backtest
from trenddesk.strategy import FOUR_HOURS_MS, MINUTE_MS, Candle, StrategyConfig, aggregate_4h


def config(**changes):
    return replace(StrategyConfig(ema_span=2, momentum_bars=1, atr_period=1,
                                  hold_minutes=2, fee_rate=0, slippage=0), **changes)


def eth_minutes(count, changes=None, offset=0):
    changes = changes or {}
    for index in range(count):
        values = changes.get(index, (100, 101, 99, 100))
        yield Candle(offset + index * MINUTE_MS, *values, 1)


def btc_bars(count, closes=None, offset=0):
    for index in range(count):
        close = closes[index] if closes and index < len(closes) else 100 + index * 2
        yield Candle(offset + index * FOUR_HOURS_MS, close, close + 1, close - 1, close, 1)


def replay(count=482, changes=None, cfg=None, funding=(), closes=None, **kwargs):
    return run_backtest(btc_bars((count + 239) // 240, closes), eth_minutes(count, changes), funding,
                        cfg or config(), start_ms=480 * MINUTE_MS,
                        btc_interval_ms=FOUR_HOURS_MS, **kwargs)


class BacktestTests(unittest.TestCase):
    def test_reference_timeout_matches_independent_cash_and_equity_ledger(self):
        cfg = config(fee_rate=0.001, slippage=0.01, hold_minutes=3)
        result = replay(count=483, cfg=cfg)
        quantity = 1000 * 0.10 / (101 - 94)
        entry_fee = quantity * 101 * 0.001
        exit_fee = quantity * 99 * 0.001
        independent_equity = [1000 - entry_fee + quantity * (100 - 101)] * 2
        independent_equity.append(1000 - entry_fee + quantity * (99 - 101) - exit_fee)
        for actual, expected in zip(result.equity_curve, independent_equity):
            self.assertAlmostEqual(actual["equity"], expected)
        trade = result.trades[0]
        self.assertEqual(trade["entry_timestamp"], 480 * MINUTE_MS)
        self.assertEqual(trade["exit_timestamp"], 482 * MINUTE_MS)
        self.assertEqual(trade["hold_minutes"], 3)
        self.assertEqual(trade["exit_reason"], "timeout")
        self.assertEqual(trade["stop_price"], 94)
        self.assertAlmostEqual(trade["net_pnl"], independent_equity[-1] - 1000)
        self.assertAlmostEqual(result.summary["total_fees"], entry_fee + exit_fee)
        self.assertIsNone(result.terminal_position)

    def test_entry_minute_stop_uses_current_low(self):
        result = replay(count=481, changes={480: (100, 101, 90, 99)})
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0]["exit_reason"], "stop")
        self.assertEqual(result.trades[0]["hold_minutes"], 1)
        self.assertEqual(result.trades[0]["exit_price"], 94)
        self.assertAlmostEqual(result.summary["final_equity"], 900)

    def test_long_gap_stop_and_adverse_exit_slippage(self):
        result = replay(changes={481: (90, 92, 89, 91)}, cfg=config(slippage=0.01))
        self.assertEqual(result.trades[0]["exit_raw_price"], 90)
        self.assertAlmostEqual(result.trades[0]["exit_price"], 89.1)
        self.assertLess(result.trades[0]["net_pnl"], -100)

    def test_short_gap_stop_and_adverse_exit_slippage(self):
        result = replay(changes={481: (110, 112, 109, 111)}, closes=[102, 100],
                        cfg=config(slippage=0.01))
        trade = result.trades[0]
        self.assertEqual(trade["direction"], "SHORT")
        self.assertEqual(trade["stop_price"], 106)
        self.assertEqual(trade["entry_price"], 99)
        self.assertEqual(trade["exit_raw_price"], 110)
        self.assertAlmostEqual(trade["exit_price"], 111.1)

    def test_stop_has_priority_over_timeout(self):
        result = replay(changes={481: (100, 101, 90, 100)})
        self.assertEqual(result.trades[0]["exit_reason"], "stop")
        self.assertEqual(result.trades[0]["exit_price"], 94)

    def test_original_4320_bar_timeout_includes_entry_minute(self):
        result = replay(count=480 + 4320, cfg=config(hold_minutes=4320), retain_equity=False)
        self.assertEqual(result.trades[0]["exit_timestamp"], (480 + 4319) * MINUTE_MS)
        self.assertEqual(result.trades[0]["hold_minutes"], 4320)
        self.assertEqual(result.summary["entries"], 1)

    def test_existing_gap_stop_at_signal_time_blocks_reentry(self):
        result = replay(count=721, changes={720: (90, 91, 89, 90)}, cfg=config(hold_minutes=1000))
        self.assertEqual(result.summary["entries"], 1)
        self.assertEqual(result.trades[0]["exit_timestamp"], 720 * MINUTE_MS)
        self.assertIsNone(result.terminal_position)

    def test_repeated_condition_can_enter_again_next_eligible_time(self):
        result = replay(count=721, cfg=config(hold_minutes=1, fee_rate=0.001))
        self.assertEqual(result.summary["entries"], 2)
        self.assertEqual([t["entry_timestamp"] for t in result.trades], [480 * MINUTE_MS, 720 * MINUTE_MS])
        self.assertAlmostEqual(result.trades[1]["equity_before_entry"], result.trades[0]["equity_after_exit"])
        self.assertLess(result.trades[1]["quantity"], result.trades[0]["quantity"])

    def test_btc_reversal_does_not_exit_existing_position(self):
        result = replay(count=721, closes=[100, 110, 90, 80], cfg=config(hold_minutes=1000))
        self.assertEqual(result.summary["closed_trades"], 0)
        self.assertEqual(result.summary["entries"], 1)
        self.assertEqual(result.terminal_position["direction"], "LONG")
        self.assertEqual(result.terminal_position["stop_price"], 94)

    def test_funding_exact_minute_and_offset_eligibility_and_ledger(self):
        entry = 480 * MINUTE_MS
        funding = [FundingEvent(entry, 0.01), FundingEvent(entry + 1, 0.01),
                   FundingEvent(entry + MINUTE_MS, 0.02), FundingEvent(entry + MINUTE_MS + 9, 0.03)]
        result = replay(funding=funding)
        quantity = 100 / 6
        self.assertAlmostEqual(result.summary["total_funding_pnl"], -quantity * 100 * 0.06)
        self.assertEqual(len([e for e in result.events if e["type"] == "funding"]), 3)
        self.assertAlmostEqual(result.trades[0]["funding_pnl"], -100)
        self.assertAlmostEqual(result.summary["final_equity"], 900)
        self.assertAlmostEqual(sum(e["amount"] for e in result.events), -100)

    def test_positive_funding_credits_shorts_using_minute_open(self):
        event = FundingEvent(481 * MINUTE_MS, 0.01)
        result = replay(closes=[102, 100], funding=[event], cfg=config(slippage=0.01))
        self.assertAlmostEqual(result.summary["total_funding_pnl"], (100 / 7) * 100 * 0.01)

    def test_entry_minute_stop_still_gets_offset_funding_after_entry(self):
        result = replay(count=481, changes={480: (100, 101, 90, 99)},
                        funding=[FundingEvent(480 * MINUTE_MS + 5, 0.001)])
        self.assertEqual([e["type"] for e in result.events], ["entry", "funding", "exit"])
        self.assertLess(result.summary["final_equity"], 900)

    def test_terminal_position_marking_has_no_forced_close_fee(self):
        result = replay(count=481, cfg=config(fee_rate=0.001, slippage=0.01))
        q = 100 / 7
        self.assertEqual(result.summary["closed_trades"], 0)
        self.assertFalse(result.terminal_position["forced_close"])
        self.assertAlmostEqual(result.summary["total_fees"], q * 101 * 0.001)
        self.assertAlmostEqual(result.summary["final_equity"], 1000 - q * 101 * 0.001 - q)

    def test_drawdown_is_from_running_peak(self):
        changes = {481: (160, 161, 159, 160), 482: (130, 131, 129, 130)}
        result = replay(count=483, changes=changes, cfg=config(hold_minutes=1000))
        self.assertAlmostEqual(result.equity_curve[1]["equity"], 2000)
        self.assertAlmostEqual(result.summary["final_equity"], 1500)
        self.assertAlmostEqual(result.summary["max_drawdown_pct"], 25)

    def test_year_boundary_preserves_position_and_equity(self):
        offset = int(datetime(2025, 12, 31, 12, tzinfo=timezone.utc).timestamp() * 1000)
        result = run_backtest(btc_bars(4, offset=offset), eth_minutes(721, offset=offset),
                              config=config(hold_minutes=1000, fee_rate=0.001),
                              start_ms=offset + 480 * MINUTE_MS, btc_interval_ms=FOUR_HOURS_MS)
        self.assertEqual(result.summary["entries"], 1)
        self.assertEqual(result.summary["closed_trades"], 0)
        self.assertEqual(result.terminal_position["entry_timestamp"], offset + 480 * MINUTE_MS)
        first, second = result.summary["yearly"]
        self.assertEqual([first["year"], second["year"]], [2025, 2026])
        self.assertEqual(first["ending_equity"], second["starting_equity"])

    def test_streaming_sink_matches_retained_equity(self):
        normal = replay(count=483)
        rows = []
        streaming = replay(count=483, equity_sink=rows.append, retain_equity=False)
        self.assertEqual(streaming.equity_curve, [])
        self.assertEqual(rows, normal.equity_curve)
        self.assertEqual(streaming.summary, normal.summary)
        self.assertEqual(streaming.trades, normal.trades)

    def test_raw_btc_minutes_and_preaggregated_btc_are_identical(self):
        raw_btc = [Candle(i * MINUTE_MS, 100 + i // 240 * 2, 101 + i // 240 * 2,
                          99 + i // 240 * 2, 100 + i // 240 * 2) for i in range(483)]
        raw = run_backtest(iter(raw_btc), eth_minutes(483), config=config(), start_ms=480 * MINUTE_MS)
        bars = run_backtest(aggregate_4h(raw_btc), eth_minutes(483), config=config(),
                           start_ms=480 * MINUTE_MS, btc_interval_ms=FOUR_HOURS_MS)
        self.assertEqual(raw.to_dict(), bars.to_dict())

    def test_missing_duplicate_out_of_order_and_unaligned_feed_fail(self):
        good = list(eth_minutes(483))
        variants = (good[:480] + good[481:], good[:480] + good[479:],
                    good[:480] + [good[481], good[480]], [replace(good[0], timestamp=1)])
        for bad in variants:
            with self.assertRaises(ValueError):
                run_backtest(btc_bars(3), bad, config=config(), start_ms=480 * MINUTE_MS,
                             btc_interval_ms=FOUR_HOURS_MS)
        with self.assertRaises(ValueError):
            replay(count=482, end_ms=482 * MINUTE_MS)
        with self.assertRaises(ValueError):
            replay(funding=[FundingEvent(1, 0), FundingEvent(1, 0)])
        with self.assertRaises(ValueError):
            run_backtest(btc_bars(1), eth_minutes(483), config=config(), btc_interval_ms=FOUR_HOURS_MS)

    def test_nonpositive_equity_is_flagged_not_called_exchange_liquidation(self):
        result = replay(changes={481: (1, 2, 1, 1)}, cfg=config(hold_minutes=1000))
        self.assertTrue(result.summary["insolvent_at_minute_close"])
        self.assertLess(result.summary["final_equity"], 0)
        self.assertEqual(result.trades[0]["exit_reason"], "stop")
        self.assertEqual(result.summary["model"], "unconstrained_research")

    def test_no_lookahead_from_unfinished_eth_bar_or_future_btc(self):
        prefix = replay(count=481, cfg=config(hold_minutes=1000))
        extended = replay(count=721, changes={600: (150, 151, 149, 150)},
                          cfg=config(hold_minutes=1000))
        self.assertEqual(prefix.events[0], extended.events[0])
        self.assertEqual(prefix.terminal_position["stop_price"], extended.terminal_position["stop_price"])
        self.assertEqual(prefix.equity_curve, extended.equity_curve[:1])


class CsvTests(unittest.TestCase):
    def test_csv_reader_and_cli_artifacts_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            btc, eth, out = folder / "btc.csv", folder / "eth.csv", folder / "out"
            for path, candles in ((btc, btc_bars(3)), (eth, eth_minutes(481))):
                with path.open("w", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
                    for c in candles:
                        writer.writerow([c.timestamp, c.open, c.high, c.low, c.close, c.volume])
            self.assertEqual(len(list(read_candles_csv(btc))), 3)
            args = ["--btc", str(btc), "--eth", str(eth), "--btc-interval", "4h",
                    "--start", str(480 * MINUTE_MS), "--output", str(out), "--venue", "synthetic"]
            with redirect_stdout(StringIO()):
                self.assertEqual(main(args), 0)
            manifest = json.loads((out / "manifest.json").read_text())
            self.assertEqual(manifest["timestamp_unit"], "milliseconds")
            self.assertEqual(len(manifest["files"]["btc"]["sha256"]), 64)
            self.assertFalse(manifest["funding_included"])
            with (out / "equity.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 1)
            self.assertFalse((out / "FAILED.json").exists())
            with self.assertRaises(FileExistsError):
                main(args)


if __name__ == "__main__":
    unittest.main()
