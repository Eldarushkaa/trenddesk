from dataclasses import replace
import json
import math
import unittest

from trenddesk.live_signals import evaluate_live_signal
from trenddesk.strategy import Candle, FOUR_HOURS_MS, StrategyConfig, evaluate_signal


def histories(count=120):
    start = 1609459200000
    btc = []
    eth = []
    for i in range(count):
        btc_close = 1000 + i * 3 + 30 * math.sin(i / 4)
        eth_close = 100 + 10 * math.sin(i / 3) + i / 10
        btc.append(Candle(start + i * FOUR_HOURS_MS, btc_close, btc_close + 5, btc_close - 5, btc_close, 1))
        eth.append(Candle(start + i * FOUR_HOURS_MS, eth_close, eth_close + 2, eth_close - 2, eth_close, 1))
    return btc, eth


class LiveSignalTests(unittest.TestCase):
    def test_trimmed_eth_preserves_full_btc_ema_and_exact_current_atr(self):
        btc, eth = histories(200)
        original = evaluate_signal(btc, eth)
        live = evaluate_live_signal(btc, eth[80:])
        for key in original:
            self.assertEqual(live[key], original[key], key)
        self.assertNotEqual(live["ema"], evaluate_signal(btc[80:], eth[80:])["ema"])
        self.assertEqual(live["warmup"]["btc_bars"], 200)
        self.assertEqual(live["warmup"]["eth_bars"], 120)
        self.assertEqual(live["warmup"]["eth_omitted_prefix_bars"], 80)
        self.assertFalse(live["warmup"]["btc_history_trimmed"])
        self.assertEqual(live["warmup"]["interpolated_bars"], 0)
        self.assertEqual(live["warmup"]["eth_atr_predecessor_timestamp"], eth[-25].timestamp)
        self.assertIn("Exact current-ATR equivalence", live["provenance"]["eth_atr_equivalence"])
        json.dumps(live, allow_nan=False)

    def test_equal_histories_match_existing_reference(self):
        btc, eth = histories()
        result = evaluate_live_signal(btc, eth)
        expected = evaluate_signal(btc, eth)
        self.assertEqual({key: result[key] for key in expected}, expected)
        self.assertEqual(result["warmup"]["eth_omitted_prefix_bars"], 0)

    def test_last_n_plus_predecessor_is_sufficient_and_n_alone_is_not(self):
        btc, eth = histories()
        full = evaluate_signal(btc, eth)
        result = evaluate_live_signal(btc, eth[-25:])
        self.assertTrue(result["ready"])
        self.assertEqual(result["atr"], full["atr"])
        insufficient = evaluate_live_signal(btc, eth[-24:])
        self.assertFalse(insufficient["ready"])
        self.assertEqual(insufficient["direction"], "NEUTRAL")
        self.assertIsNone(insufficient["atr"])
        self.assertIn("predecessor", insufficient["reason"])

    def test_prefix_causality_matches_full_reference_at_each_available_cutoff(self):
        btc, eth = histories(150)
        for cutoff in (75, 90, 120, 150):
            live = evaluate_live_signal(btc[:cutoff], eth[50:cutoff])
            expected = evaluate_signal(btc[:cutoff], eth[:cutoff])
            for key in ("direction", "ema", "momentum_reference", "momentum_pct", "atr", "signal_time"):
                self.assertEqual(live[key], expected[key], (cutoff, key))
            self.assertEqual(live["signal_time"], btc[cutoff - 1].timestamp + FOUR_HOURS_MS)

    def test_internal_gap_duplicate_and_reversed_history_fail_closed(self):
        btc, eth = histories()
        for bad_btc, bad_eth in (
            (btc[:30] + btc[31:], eth[80:]),
            (btc, eth[80:90] + eth[91:]),
            (list(reversed(btc)), eth[80:]),
            (btc, list(reversed(eth[80:]))),
            (btc, eth[80:90] + eth[89:]),
        ):
            result = evaluate_live_signal(bad_btc, bad_eth)
            self.assertFalse(result["ready"])
            self.assertEqual(result["direction"], "NEUTRAL")
            self.assertEqual(result["readiness"], "invalid_data")
            self.assertFalse(result["provenance"]["validated"])

    def test_unaligned_or_different_final_candles_fail_closed(self):
        btc, eth = histories()
        for bad_eth in (eth[80:-1], eth[80:-1] + [replace(eth[-1], timestamp=eth[-1].timestamp + 60000)]):
            result = evaluate_live_signal(btc, bad_eth)
            self.assertFalse(result["ready"])
            self.assertEqual(result["readiness"], "invalid_data")

    def test_missing_btc_warmup_and_empty_histories_are_neutral(self):
        btc, eth = histories(50)
        for bs, es in ((btc, eth[20:]), ([], []), (btc, []), ([], eth)):
            result = evaluate_live_signal(bs, es)
            self.assertFalse(result["ready"])
            self.assertEqual(result["direction"], "NEUTRAL")

    def test_eth_before_btc_history_is_not_an_allowed_missing_prefix(self):
        btc, eth = histories()
        result = evaluate_live_signal(btc[30:], eth)
        self.assertFalse(result["ready"])
        self.assertEqual(result["readiness"], "invalid_data")

    def test_atr_uses_gap_from_actual_predecessor_not_first_bar_range(self):
        btc, eth = histories()
        # A large predecessor gap must be included in the oldest retained TR.
        eth[-25] = replace(eth[-25], open=500, high=501, low=499, close=500)
        live = evaluate_live_signal(btc, eth[-25:])
        self.assertEqual(live["atr"], evaluate_signal(btc, eth)["atr"])
        wrong_first_tr = (sum(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
                              for prev, cur in zip(eth[-24:], eth[-23:])) + eth[-24].high - eth[-24].low) / 24
        self.assertNotAlmostEqual(live["atr"], wrong_first_tr)


if __name__ == "__main__":
    unittest.main()
