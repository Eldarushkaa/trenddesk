import json
import math
import unittest
from dataclasses import replace

from trenddesk.strategy import (
    FOUR_HOURS_MS, MINUTE_MS, Candle, SignalAccumulator, StrategyConfig,
    aggregate_4h, evaluate_signal, fixed_stop, size_position,
)


def bar(index, close, high=None, low=None):
    return Candle(index * FOUR_HOURS_MS, close, high or close + 1,
                  low or close - 1, close, 1)


class SignalTests(unittest.TestCase):
    def test_default_rule_and_recursive_ema_initialization(self):
        cfg = StrategyConfig()
        self.assertEqual((cfg.ema_span, cfg.momentum_bars, cfg.atr_period), (72, 24, 24))
        self.assertEqual((cfg.atr_multiple, cfg.hold_minutes), (3, 4320))
        btc = [bar(i, 100 + i) for i in range(80)]
        eth = [bar(i, 200) for i in range(80)]
        result = evaluate_signal(btc, eth)
        expected = 100.0
        for i in range(1, 80):
            expected = expected * (71 / 73) + (100 + i) * (2 / 73)
        self.assertAlmostEqual(result["ema"], expected, places=12)
        self.assertEqual(result["momentum_reference"], 155)
        self.assertAlmostEqual(result["momentum_pct"], (179 / 155 - 1) * 100)
        self.assertEqual(result["atr"], 2)
        self.assertEqual(result["direction"], "LONG")
        self.assertEqual(result["signal_time"], 80 * FOUR_HOURS_MS)
        json.dumps(result, allow_nan=False)

    def test_missing_warmup_is_neutral_not_an_early_ema(self):
        result = evaluate_signal([bar(i, 100 + i) for i in range(71)],
                                 [bar(i, 200) for i in range(71)])
        self.assertFalse(result["ready"])
        self.assertIsNone(result["ema"])
        self.assertEqual(result["direction"], "NEUTRAL")

    def test_simple_atr_uses_previous_close_gaps_and_first_true_range(self):
        cfg = StrategyConfig(ema_span=2, momentum_bars=1, atr_period=3)
        btc = [bar(i, 100 + i) for i in range(4)]
        eth = [bar(0, 100, 102, 98), bar(1, 110, 111, 109),
               bar(2, 108, 110, 106), bar(3, 108, 109, 107)]
        self.assertAlmostEqual(evaluate_signal(btc[:3], eth[:3], cfg)["atr"], (4 + 11 + 4) / 3)
        self.assertAlmostEqual(evaluate_signal(btc, eth, cfg)["atr"], (11 + 4 + 2) / 3)
        self.assertNotAlmostEqual(evaluate_signal(btc, eth, cfg)["atr"], ((4 + 11 + 4) / 3 * 2 + 2) / 3)

    def test_strict_long_short_and_equality(self):
        cfg = StrategyConfig(ema_span=2, momentum_bars=1, atr_period=1)
        eth = [bar(0, 200), bar(1, 200)]
        for closes, expected in (([100, 101], "LONG"), ([101, 100], "SHORT"), ([100, 100], "NEUTRAL")):
            result = evaluate_signal([bar(i, close) for i, close in enumerate(closes)], eth, cfg)
            self.assertTrue(result["ready"])
            self.assertEqual(result["direction"], expected)

    def test_momentum_equality_blocks_otherwise_positive_trend(self):
        cfg = StrategyConfig(ema_span=3, momentum_bars=2, atr_period=1)
        result = evaluate_signal([bar(i, x) for i, x in enumerate([100, 80, 100])],
                                 [bar(i, 200) for i in range(3)], cfg)
        self.assertGreater(result["btc_close"], result["ema"])
        self.assertEqual(result["direction"], "NEUTRAL")

    def test_prefix_causality_and_availability_labels(self):
        cfg = StrategyConfig(ema_span=3, momentum_bars=2, atr_period=2)
        btc = [bar(i, 100 + math.sin(i) * 5) for i in range(40)]
        eth = [bar(i, 200 + math.cos(i) * 5) for i in range(40)]
        full_state = SignalAccumulator(cfg)
        full_history = [full_state.update(b, e) for b, e in zip(btc, eth)]
        for count in (1, 3, 10, 24):
            prefix = evaluate_signal(btc[:count], eth[:count], cfg)
            self.assertEqual(prefix, full_history[count - 1])
            self.assertEqual(prefix["signal_time"], count * FOUR_HOURS_MS)
        self.assertEqual(full_history[0]["btc_close"], 100)

    def test_invalid_sequences_fail_closed(self):
        good = [bar(0, 100), bar(1, 101), bar(2, 102)]
        for bad in ([good[0], good[2]], [good[0], good[0]], list(reversed(good)),
                    [replace(good[0], timestamp=MINUTE_MS)]):
            result = evaluate_signal(bad, bad)
            self.assertFalse(result["ready"])
            self.assertEqual(result["readiness"], "invalid_data")
            self.assertEqual(result["direction"], "NEUTRAL")
        self.assertEqual(evaluate_signal(good, good[:2])["readiness"], "invalid_data")
        self.assertEqual(evaluate_signal(good[:2], good[1:])["readiness"], "invalid_data")

    def test_duplicate_update_does_not_advance_indicator_state(self):
        state = SignalAccumulator(StrategyConfig(ema_span=2, momentum_bars=1, atr_period=1))
        state.update(bar(0, 100), bar(0, 200))
        before = state.snapshot()
        with self.assertRaises(ValueError):
            state.update(bar(0, 110), bar(0, 210))
        self.assertEqual(state.snapshot(), before)
        expected = evaluate_signal([bar(0, 100), bar(1, 102)], [bar(0, 200), bar(1, 202)], state.config)
        self.assertEqual(state.update(bar(1, 102), bar(1, 202)), expected)

    def test_aggregate_completed_bars_only_and_epoch_boundaries(self):
        minutes = [Candle(i * MINUTE_MS, 100, 102, 98, 101, 2) for i in range(481)]
        bars = list(aggregate_4h(minutes))
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0], Candle(0, 100, 102, 98, 101, 480))
        self.assertEqual(bars[1].timestamp, FOUR_HOURS_MS)
        self.assertEqual(list(aggregate_4h(minutes[:239])), [])
        for bad in (minutes[1:], minutes[:2] + minutes[3:], minutes[:2] + minutes[1:]):
            with self.assertRaises(ValueError):
                list(aggregate_4h(bad))


class SizingTests(unittest.TestCase):
    def test_signal_close_anchors_stop_and_slipped_entry_sizes_risk(self):
        cfg = StrategyConfig(slippage=0.01)
        signal = {"direction": "LONG", "eth_close": 100, "atr": 2}
        stop = fixed_stop(signal, config=cfg)
        self.assertEqual(stop, 94)
        result = size_position(1000, 101, stop, "LONG", cfg)
        self.assertTrue(result["eligible"])
        self.assertAlmostEqual(result["quantity"], 100 / 7)
        self.assertAlmostEqual(result["planned_price_risk"], 100)
        self.assertFalse(result["cap_limited"])
        self.assertEqual(fixed_stop(signal, "SHORT", cfg), 106)

    def test_notional_cap_binds_independently_of_risk(self):
        cfg = StrategyConfig(risk_fraction=0.10, notional_cap=1)
        result = size_position(1000, 100, 99, 1, cfg)
        self.assertEqual(result["quantity"], 10)
        self.assertEqual(result["planned_price_risk"], 10)
        self.assertTrue(result["cap_limited"])
        self.assertEqual(result["notional_to_equity"], 1)

    def test_aggressive_profile_cap_is_twenty_not_one(self):
        aggressive = size_position(1000, 100, 99.9, "LONG")
        reference = size_position(1000, 100, 99.9, "LONG",
                                  StrategyConfig(risk_fraction=0.005, notional_cap=1))
        self.assertEqual(aggressive["quantity"], reference["quantity"] * 20)
        self.assertEqual(aggressive["notional_to_equity"], 20)

    def test_short_and_invalid_distances(self):
        self.assertAlmostEqual(size_position(1000, 99, 106, "SHORT")["quantity"], 100 / 7)
        for args in ((1000, 100, 100, "LONG"), (1000, 100, 99, "SHORT"),
                     (0, 100, 94, "LONG"), (1000, math.nan, 94, "LONG"),
                     (1000, 100, -1, "LONG")):
            result = size_position(*args)
            self.assertFalse(result["eligible"])
            self.assertEqual(result["quantity"], 0)

    def test_nonfinite_or_inconsistent_data_and_invalid_config_rejected(self):
        for kwargs in ({"risk_fraction": 0}, {"risk_fraction": 1.1}, {"atr_period": 0},
                       {"hold_minutes": 1.5}, {"slippage": math.inf}, {"fee_rate": -1}):
            with self.assertRaises(ValueError):
                StrategyConfig(**kwargs)
        for values in ((0, 100, 99, 98, 100), (0, 100, 101, 102, 100),
                       (0, 100, math.nan, 98, 100), (0.0, 100, 101, 99, 100)):
            with self.assertRaises(ValueError):
                Candle(*values)


if __name__ == "__main__":
    unittest.main()
