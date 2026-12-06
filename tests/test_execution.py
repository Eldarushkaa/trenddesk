"""Pure mocked tests: no credentials, sockets, exchange or Telegram access."""
import copy
import hashlib
import hmac
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from trenddesk.exchange import BybitClient, ExchangeError
from trenddesk.execution import (CONFIRMATION, FOUR_HOURS, MINUTE, ExecutionController,
                                floor_step, new_state, price_step, readiness)


NOW = 100 * FOUR_HOURS + 1000


def config():
    return {"risk_fraction": .10, "notional_cap": 20, "slippage": .0002,
            "atr_multiple": 3, "hold_minutes": 4320, "entry_order_mode": "market", "maker_wait_seconds": 30,
            "exit_order_mode": "market", "stop_anchor_mode": "eth_4h", "hold_clock": "entry_minute"}


def signal(now=NOW):
    return {"ready": True, "direction": "LONG", "signal_time": now // FOUR_HOURS * FOUR_HOURS,
            "eth_close": 3000, "atr": 80}


def context(now=NOW):
    return {"entry_reference": {"symbol": "ETHUSDT", "category": "linear", "interval": "1", "completed": True,
                                "close": 3000, "candle_time": now // MINUTE * MINUTE - MINUTE,
                                "observed_at": now, "exchange_time": now},
            "account": {"equity": 118, "equity_currency": "USDT", "available_balance": 118,
                        "available_balance_verified": True, "taker_fee": .001, "maker_fee": .00036, "leverage": 3,
                        "margin_mode": "ISOLATED_MARGIN", "position_mode": "ONE_WAY",
                        "api_can_trade": True, "fetched_at": now, "positions": [], "orders": []},
            "market": {"last_price": 3000, "mark_price": 3000, "bid_price": 2999.99, "ask_price": 3000.01, "received_at": now},
            "instrument": {"symbol": "ETHUSDT", "settleCoin": "USDT", "status": "Trading",
                           "contractType": "LinearPerpetual", "priceFilter": {"tickSize": "0.01", "minPrice": "0.01", "maxPrice": "1000000"},
                           "lotSizeFilter": {"qtyStep": "0.01", "minOrderQty": "0.01",
                                             "minNotionalValue": "5", "maxMktOrderQty": "100"},
                           "leverageFilter": {"maxLeverage": "50"}},
            "risk_tiers": [{"symbol": "ETHUSDT", "riskLimitValue": "1000000", "maxLeverage": "50",
                            "maintenanceMargin": "0.005", "mmDeduction": "0"}], "config_version": 1}


class FakeExchange:
    def __init__(self):
        self.posts = []
        self.order_result = None
        self.position_rows = []
        self.failure = None
        self.stop_posts = []
        self.stop_failure = None
        self.cancels = []
        self.cancel_failure = None
        self.execution_rows = []
        self.order_rows = []
        self.position_failure = None
        self.open_order_failure = None

    def place_order(self, params):
        self.posts.append(copy.deepcopy(params))
        if self.failure:
            raise self.failure
        return {"retCode": 0, "result": {"orderId": "mock-order"}}

    def order(self, link):
        return self.order_result

    def positions(self, symbol):
        if self.position_failure:
            raise self.position_failure
        if symbol and not self.position_rows:
            return [{"symbol": symbol, "positionIdx": 0, "size": "0"}]
        return copy.deepcopy(self.position_rows)

    def open_orders(self, symbol=None):
        if self.open_order_failure:
            raise self.open_order_failure
        return copy.deepcopy(self.order_rows)

    def set_trading_stop(self, params):
        self.stop_posts.append(copy.deepcopy(params))
        if self.stop_failure:
            raise self.stop_failure
        return {"retCode": 0, "result": {}}

    def cancel_order(self, params):
        self.cancels.append(copy.deepcopy(params))
        if self.cancel_failure:
            raise self.cancel_failure
        return {"retCode": 0, "result": {"orderId": "mock-order"}}

    def order_executions(self, order_id=None, order_link_id=None):
        return copy.deepcopy(self.execution_rows)


def active_controller():
    exchange = FakeExchange()
    saved = []
    controller = ExecutionController(exchange, saved.append)
    state = new_state()
    controller.activate(state, readiness(signal(), config(), context(), NOW), NOW, CONFIRMATION)
    next_now = state["next_entry_after"] + 1000
    return exchange, controller, state, saved, next_now


def submit_entry():
    exchange, controller, state, saved, now = active_controller()
    controller.tick(state, signal(now), config(), context(now), now)
    return exchange, controller, state, saved, now


def submit_maker(direction="LONG", hold_minutes=4320):
    exchange, controller, state, saved, now = active_controller()
    cfg = config() | {"entry_order_mode": "maker", "hold_minutes": hold_minutes}
    sig = signal(now) | {"direction": direction}
    controller.tick(state, sig, cfg, context(now), now)
    return exchange, controller, state, saved, now, cfg, sig


def order_snapshot(pending, status, filled="0"):
    params = pending["params"]
    return {
        "symbol": "ETHUSDT", "positionIdx": 0, "orderLinkId": pending["order_link_id"],
        "orderId": pending.get("order_id") or "simulated-bybit-id", "orderStatus": status,
        "side": params["side"], "qty": params["qty"], "cumExecQty": filled,
        "leavesQty": str(Decimal(params["qty"]) - Decimal(filled)),
        "avgPrice": params.get("price", "3000") if Decimal(filled) else "",
        "price": params.get("price", "0"), "orderType": params["orderType"],
        "reduceOnly": params.get("reduceOnly", False), "timeInForce": params["timeInForce"],
        "createdTime": str(pending["created_at"]), "updatedTime": str(pending["created_at"] + 1000),
    }


def execution(order, when):
    return {
        "symbol": order["symbol"], "orderId": order["orderId"], "orderLinkId": order["orderLinkId"],
        "side": order["side"], "execType": "Trade", "execId": "simulated-fill-id",
        "execPrice": order["avgPrice"], "execQty": order["cumExecQty"], "execTime": str(when),
    }


def filled_position(state, now, stop=True):
    pending = state["pending"]
    proposal = pending["proposal"]
    order = order_snapshot(pending, "Filled", proposal["quantity"])
    order.update(updatedTime=str(now), avgPrice=str(proposal["estimated_entry"]))
    position = {"symbol": "ETHUSDT", "side": proposal["side"], "size": proposal["quantity"],
                "avgPrice": str(proposal["estimated_entry"]), "positionIdx": 0,
                "stopLoss": proposal["stop"] if stop else "0"}
    return order, position


class FeasibilityTests(unittest.TestCase):
    def test_decimal_rounding_does_not_increase_size_or_widen_stop(self):
        self.assertEqual(floor_step("0.0499", ".01"), Decimal(".04"))
        self.assertEqual(price_step("2760.001", ".01", "LONG"), Decimal("2760.01"))
        self.assertEqual(price_step("3240.009", ".01", "SHORT"), Decimal("3240.00"))

    def test_real_fee_used_and_full_quantity_is_margin_checked(self):
        result = readiness(signal(), config(), context(), NOW)
        self.assertTrue(result["ready"], result["reasons"])
        self.assertEqual(result["proposal"]["quantity"], "0.04")
        self.assertEqual(result["proposal"]["fee_rate"], .001)
        self.assertLessEqual(result["proposal"]["planned_price_risk"], 11.8)
        self.assertFalse(result["proposal"]["execution_slippage_bounded"])

    def test_insufficient_margin_excludes_instead_of_resizing(self):
        ctx = context()
        ctx["account"]["available_balance"] = 10
        result = readiness(signal(), config(), ctx, NOW)
        self.assertFalse(result["ready"])
        self.assertTrue(result["activation_ready"])
        self.assertEqual(result["proposal"]["quantity"], "0.04")
        self.assertIn("margin_capacity", [c["code"] for c in result["checks"] if not c["ok"]])

    def test_liquidation_before_stop_is_excluded(self):
        ctx = context()
        ctx["account"]["leverage"] = 20
        result = readiness(signal(), config(), ctx, NOW)
        self.assertFalse(result["ready"])
        self.assertIn("stop_before_liquidation", [c["code"] for c in result["checks"] if not c["ok"]])

    def test_neutral_can_activate_without_proposal(self):
        sig = signal()
        sig["direction"] = "NEUTRAL"
        result = readiness(sig, config(), context(), NOW)
        self.assertTrue(result["activation_ready"])
        self.assertIsNone(result["proposal"])

    def test_missing_verified_collateral_blocks_activation(self):
        ctx = context()
        ctx["account"]["available_balance_verified"] = False
        self.assertFalse(readiness(signal(), config(), ctx, NOW)["activation_ready"])

    def test_readonly_key_blocks_activation(self):
        ctx = context()
        ctx["account"]["api_can_trade"] = False
        self.assertFalse(readiness(signal(), config(), ctx, NOW)["activation_ready"])

    def test_stale_account_and_market_fail_closed(self):
        ctx = context()
        ctx["account"]["fetched_at"] = NOW - 61000
        ctx["market"]["received_at"] = NOW - 16000
        failed = {c["code"] for c in readiness(signal(), config(), ctx, NOW)["checks"] if not c["ok"]}
        self.assertTrue({"account_fresh", "market_fresh"} <= failed)

    def test_missing_or_stale_history_blocks_activation(self):
        sig = signal()
        sig["ready"] = False
        self.assertFalse(readiness(sig, config(), context(), NOW)["activation_ready"])
        sig = signal()
        sig["signal_time"] -= FOUR_HOURS
        self.assertFalse(readiness(sig, config(), context(), NOW)["activation_ready"])

    def test_other_positions_and_orders_block_activation(self):
        ctx = context()
        ctx["account"]["positions"] = [{"symbol": "BTCUSDT", "size": ".01"}]
        ctx["account"]["orders"] = [{"symbol": "ETHUSDT"}]
        self.assertFalse(readiness(signal(), config(), ctx, NOW)["activation_ready"])

    def test_hedge_mode_is_rejected(self):
        ctx = context()
        ctx["account"]["position_mode"] = "HEDGE"
        self.assertFalse(readiness(signal(), config(), ctx, NOW)["activation_ready"])

    def test_no_tier_or_quantity_metadata_fails_closed(self):
        ctx = context()
        ctx["risk_tiers"] = []
        self.assertFalse(readiness(signal(), config(), ctx, NOW)["activation_ready"])
        ctx = context()
        del ctx["instrument"]["lotSizeFilter"]["qtyStep"]
        self.assertFalse(readiness(signal(), config(), ctx, NOW)["ready"])

    def test_slippage_does_not_make_already_triggered_lastprice_stop_valid(self):
        for direction, last in [("LONG", 2999.5), ("SHORT", 3000.5)]:
            with self.subTest(direction=direction):
                sig, cfg, ctx = signal(), config(), context()
                sig.update(direction=direction, atr=.1)
                cfg["risk_fraction"] = .0001
                ctx["market"].update(last_price=last, mark_price=last)
                result = readiness(sig, cfg, ctx, NOW)
                failed = {c["code"] for c in result["checks"] if not c["ok"]}
                self.assertIn("last_price_stop", failed)
                self.assertNotIn("stop_distance", failed)
                self.assertFalse(result["ready"])

    def test_stop_outside_price_limits_is_excluded(self):
        ctx = context()
        ctx["instrument"]["priceFilter"]["minPrice"] = "2800"
        result = readiness(signal(), config(), ctx, NOW)
        self.assertIn("price_limits", {c["code"] for c in result["checks"] if not c["ok"]})
        self.assertFalse(result["ready"])

    def test_malformed_position_cannot_appear_flat(self):
        for size in [None, "", "NaN", "Infinity", "-1"]:
            with self.subTest(size=size):
                ctx = context()
                ctx["account"]["positions"] = [{"symbol": "ETHUSDT", "positionIdx": 0, "size": size}]
                self.assertFalse(readiness(signal(), config(), ctx, NOW)["activation_ready"])


class ExecutionTests(unittest.TestCase):
    def test_disabled_never_reads_or_writes(self):
        exchange = FakeExchange()
        controller = ExecutionController(exchange)
        state = new_state()
        controller.tick(state, signal(), config(), context(), NOW)
        self.assertEqual(exchange.posts, [])
        self.assertIsNone(state["pending"])

    def test_activation_requires_exact_confirmation_and_fresh_check(self):
        c = ExecutionController(FakeExchange())
        r = readiness(signal(), config(), context(), NOW)
        with self.assertRaises(ValueError):
            c.activate(new_state(), r, NOW, "yes")
        with self.assertRaises(ValueError):
            c.activate(new_state(), r, NOW + 16000, CONFIRMATION)

    def test_resume_cannot_bypass_manual_activation(self):
        with self.assertRaises(ValueError):
            ExecutionController(FakeExchange()).resume(new_state(), NOW)

    def test_activation_mid_candle_waits_for_next_decision(self):
        x, c, state, saved, next_now = active_controller()
        c.tick(state, signal(), config(), context(), NOW)
        self.assertEqual(x.posts, [])
        self.assertEqual(state["next_entry_after"], 101 * FOUR_HOURS)

    def test_no_catchup_entry_after_receipt_delay(self):
        x, c, state, saved, next_now = active_controller()
        delayed = next_now + 61000
        c.tick(state, signal(delayed), config(), context(delayed), delayed)
        self.assertEqual(x.posts, [])

    def test_intent_persisted_before_post_ack_does_not_equal_fill(self):
        x, c, state, saved, now = submit_entry()
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(saved[-2]["pending"]["status"], "intent")
        self.assertEqual(state["pending"]["status"], "acknowledged")
        self.assertIsNone(state["position"])
        self.assertEqual(x.posts[0]["slTriggerBy"], "LastPrice")
        self.assertEqual(x.posts[0]["stopLoss"], "2760")
        self.assertNotIn("slippageTolerance", x.posts[0])
        self.assertLessEqual(len(x.posts[0]["orderLinkId"]), 36)

    def test_failed_persistence_prevents_post(self):
        x, c, state, saved, now = active_controller()
        def broken(_):
            raise OSError("disk full")
        c.persist = broken
        with self.assertRaises(OSError):
            c.tick(state, signal(now), config(), context(now), now)
        self.assertEqual(x.posts, [])

    def test_restart_with_pending_intent_never_resubmits(self):
        x, c, state, saved, now = submit_entry()
        restored = copy.deepcopy(saved[-2])
        ExecutionController(x).tick(restored, signal(now), config(), context(now), now + 5000)
        self.assertEqual(len(x.posts), 1)
        self.assertIsNotNone(restored["pending"])

    def test_unknown_order_outcome_never_retries_submission(self):
        x, c, state, saved, now = active_controller()
        x.failure = ExchangeError("timeout", uncertain=True)
        c.tick(state, signal(now), config(), context(now), now)
        self.assertTrue(state["order_recovery"])
        self.assertFalse(state["halted"])
        self.assertEqual(state["pending"]["status"], "unknown")
        c.tick(state, signal(now), config(), context(now), now + 10000)
        self.assertEqual(len(x.posts), 1)

    def test_filled_entry_requires_matching_position_and_stop(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now + 1000)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        self.assertIsNone(state["pending"])
        self.assertTrue(state["position"]["protected"])
        self.assertEqual(state["position"]["deadline"], (now // MINUTE + 4320) * MINUTE)
        self.assertFalse(state["halted"])

    def test_missing_stop_halts_without_claiming_protection(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now, stop=False)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        self.assertTrue(state["halted"])
        self.assertFalse(state["position"]["protected"])
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(len(x.stop_posts), 1)
        self.assertEqual(x.stop_posts[0]["stopLoss"], "2760")
        self.assertEqual(x.stop_posts[0]["slTriggerBy"], "LastPrice")
        self.assertIsNotNone(state["protection_pending"])

    def test_protective_stop_repair_is_persisted_then_read_verified(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now, stop=False)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        intents = [s for s in saved if (s.get("protection_pending") or {}).get("status") == "intent"]
        self.assertTrue(intents)
        x.position_rows[0]["stopLoss"] = "2760"
        c.tick(state, signal(now), config(), context(now), now + 3000)
        self.assertIsNone(state["protection_pending"])
        self.assertTrue(state["position"]["protected"])
        self.assertEqual(len(x.stop_posts), 1)

    def test_unknown_stop_repair_is_never_retried_but_timeout_still_managed(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now, stop=False)
        x.position_rows = [position]
        x.stop_failure = ExchangeError("timeout", uncertain=True)
        c.tick(state, signal(now), config(), context(now), now + 2000)
        restored = copy.deepcopy(state)
        restarted = ExecutionController(x, saved.append)
        restarted.tick(restored, signal(now), config(), context(now), now + 15000)
        self.assertEqual(len(x.stop_posts), 1)
        self.assertTrue(restored["halted"])
        deadline = restored["position"]["deadline"]
        restarted.tick(restored, signal(deadline), config(), context(deadline), deadline)
        self.assertEqual(len(x.posts), 2)
        self.assertTrue(x.posts[-1]["reduceOnly"])

    def test_changed_nonzero_stop_is_not_overwritten(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        position["stopLoss"] = "2800"
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        self.assertTrue(state["halted"])
        self.assertEqual(x.stop_posts, [])

    def test_worse_fill_halts_entries_but_does_not_widen_stop(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        position["avgPrice"] = "3050"
        x.order_result["avgPrice"] = "3050"
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        self.assertTrue(state["halted"])
        self.assertEqual(state["position"]["stop"], "2760")
        self.assertEqual(len(x.posts), 1)

    def test_partial_fill_records_actual_quantity(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.order_result.update(orderStatus="Cancelled", cumExecQty="0.02")
        position["size"] = "0.02"
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        self.assertEqual(state["position"]["quantity"], "0.02")
        self.assertFalse(state["halted"])

    def test_pause_and_deactivate_keep_timeout_management(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        c.deactivate(state, now + 3000)
        self.assertTrue(state["live_enabled"])
        self.assertTrue(state["entries_paused"])
        deadline = state["position"]["deadline"]
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        self.assertEqual(len(x.posts), 2)
        self.assertTrue(x.posts[-1]["reduceOnly"])
        self.assertNotIn("stopLoss", x.posts[-1])
        x.order_result = {"orderStatus": "Filled", "cumExecQty": position["size"]}
        x.position_rows = []
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 1000)
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 2000)
        self.assertFalse(state["live_enabled"])
        self.assertIsNone(state["position"])

    def test_stop_closure_has_priority_over_timeout_and_no_same_tick_entry(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        deadline = state["position"]["deadline"]
        x.position_rows = []
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        self.assertEqual(len(x.posts), 1)
        self.assertIsNotNone(state["position"])
        c.tick(state, signal(deadline), config(), context(deadline + 1000), deadline + 1000)
        self.assertIsNone(state["position"])
        c.tick(state, signal(deadline), config(), context(deadline + 3000), deadline + 3000)
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(state["last_exit_minute"], deadline // MINUTE)
        self.assertEqual(len(state["closed_trades"]), 1)
        self.assertIsNone(state["closed_trades"][0]["realized_pnl"])

    def test_entry_minute_flat_confirmation_needs_two_observations(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.order_result["avgPrice"] = position["avgPrice"]
        x.position_rows = []
        c.tick(state, signal(now), config(), context(now), now + 4000)
        self.assertIsNotNone(state["pending"])
        c.tick(state, signal(now), config(), context(now), now + 5000)
        self.assertIsNone(state["pending"])
        self.assertEqual(len(state["closed_trades"]), 1)
        self.assertEqual(state["closed_trades"][0]["entry_order_id"], "mock-order")
        self.assertIn("mock-order", state["owned_order_ids"])

    def test_one_transient_flat_read_preserves_timeout_ownership(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        deadline = state["position"]["deadline"]
        x.position_rows = []
        c.tick(state, signal(now), config(), context(now), now + 3000)
        self.assertIsNotNone(state["position"])
        self.assertEqual(state["closed_trades"], [])
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 4000)
        self.assertNotIn("flat_observations", state["position"])
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        self.assertEqual(len(x.posts), 2)
        self.assertTrue(x.posts[-1]["reduceOnly"])

    def test_owned_flat_confirmation_resets_after_failed_malformed_or_nonempty_read(self):
        for intervening in ["failed", "malformed", "nonempty"]:
            with self.subTest(intervening=intervening):
                x, c, state, saved, now = submit_entry()
                x.order_result, position = filled_position(state, now)
                x.position_rows = [position]
                c.tick(state, signal(now), config(), context(now), now + 2000)
                x.position_rows = []
                c.tick(state, signal(now), config(), context(now), now + 3000)
                if intervening == "failed":
                    x.position_failure = OSError("offline")
                elif intervening == "malformed":
                    x.position_rows = [dict(position, size="NaN")]
                else:
                    x.position_rows = [position]
                c.tick(state, signal(now), config(), context(now), now + 4000)
                self.assertNotIn("flat_observations", state["position"])
                x.position_failure = None
                x.position_rows = []
                if intervening == "malformed":
                    now += 5000  # Wait through the position-read retry delay.
                c.tick(state, signal(now), config(), context(now), now + 5000)
                self.assertIsNotNone(state["position"])
                c.tick(state, signal(now), config(), context(now), now + 5500)
                self.assertIsNotNone(state["position"])
                c.tick(state, signal(now), config(), context(now), now + 6000)
                self.assertIsNone(state["position"])
                self.assertEqual(len(state["closed_trades"]), 1)
                self.assertEqual(len(x.posts), 1)

    def test_pending_entry_flat_confirmation_requires_consecutive_valid_reads(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = []
        c.tick(state, signal(now), config(), context(now), now + 4000)
        x.position_failure = OSError("offline")
        c.tick(state, signal(now), config(), context(now), now + 5000)
        self.assertNotIn("flat_observations", state["pending"])
        x.position_failure = None
        c.tick(state, signal(now), config(), context(now), now + 6000)
        self.assertIsNotNone(state["pending"])
        c.tick(state, signal(now), config(), context(now), now + 7000)
        self.assertIsNone(state["pending"])
        self.assertEqual(len(state["closed_trades"]), 1)

    def test_cancelled_exit_with_zero_fills_requires_two_valid_flat_reads(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        deadline = state["position"]["deadline"]
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        x.order_result = {"orderStatus": "Cancelled", "cumExecQty": "0"}
        x.position_rows = []
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 1000)
        self.assertIsNotNone(state["pending"])
        self.assertIsNotNone(state["position"])
        x.position_rows = [dict(position, size="NaN")]
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 2000)
        self.assertNotIn("flat_observations", state["pending"])
        x.position_rows = []
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 7000)
        self.assertIsNotNone(state["position"])
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 8000)
        self.assertIsNone(state["position"])
        self.assertIsNone(state["pending"])
        self.assertEqual(len(x.posts), 2)

    def test_resume_during_managed_shutdown_clears_disable_after_flat(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        c.deactivate(state, now + 3000)
        self.assertTrue(state["disable_after_flat"])
        c.resume(state, now + 4000)
        self.assertFalse(state["disable_after_flat"])
        self.assertFalse(state["entries_paused"])
        x.position_rows = []
        c.tick(state, signal(now), config(), context(now), now + 5000)
        c.tick(state, signal(now), config(), context(now), now + 6000)
        self.assertIsNone(state["position"])
        self.assertTrue(state["live_enabled"])
        c.deactivate(state, now + 7000)
        with self.assertRaises(ValueError):
            c.resume(state, now + 8000)
        self.assertFalse(state["live_enabled"])

    def test_partial_timeout_exit_halts_without_duplicate(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        deadline = state["position"]["deadline"]
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        x.order_result = {"orderStatus": "Cancelled", "cumExecQty": "0.02"}
        x.position_rows[0]["size"] = "0.02"
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 1000)
        c.tick(state, signal(deadline), config(), context(deadline), deadline + 2000)
        self.assertTrue(state["halted"])
        self.assertEqual(state["position"]["quantity"], "0.02")
        self.assertEqual(len(x.posts), 2)

    def test_malformed_position_does_not_get_recorded_as_closed(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        x.position_rows[0]["size"] = "NaN"
        c.tick(state, signal(now), config(), context(now), now + 3000)
        self.assertIsNotNone(state["api_outage"])
        self.assertFalse(state["halted"])
        self.assertIsNotNone(state["position"])
        self.assertEqual(state["closed_trades"], [])
        self.assertEqual(len(x.posts), 1)

    def test_unknown_stop_on_fill_never_becomes_a_zero_stop_repair(self):
        for stop in ["MISSING", None, "NaN", "Infinity", ""]:
            with self.subTest(stop=stop):
                x, c, state, saved, now = submit_entry()
                x.order_result, position = filled_position(state, now)
                if stop == "MISSING":
                    del position["stopLoss"]
                else:
                    position["stopLoss"] = stop
                x.position_rows = [position]
                c.tick(state, signal(now), config(), context(now), now + 2000)
                self.assertTrue(state["halted"])
                self.assertTrue(state["position"]["stop_state_unknown"])
                self.assertIsNone(state["pending"])
                self.assertEqual(x.stop_posts, [])
                self.assertEqual(len(x.posts), 1)

    def test_unknown_stop_never_repairs_but_owned_timeout_remains_active(self):
        for stop in ["MISSING", None, "NaN"]:
            with self.subTest(stop=stop):
                x, c, state, saved, now = submit_entry()
                x.order_result, position = filled_position(state, now)
                x.position_rows = [position]
                c.tick(state, signal(now), config(), context(now), now + 2000)
                if stop == "MISSING":
                    del x.position_rows[0]["stopLoss"]
                else:
                    x.position_rows[0]["stopLoss"] = stop
                deadline = state["position"]["deadline"]
                c.tick(state, signal(deadline), config(), context(deadline), deadline)
                self.assertTrue(state["halted"])
                self.assertEqual(x.stop_posts, [])
                self.assertEqual(len(x.posts), 2)
                self.assertTrue(x.posts[-1]["reduceOnly"])
                self.assertEqual(x.posts[-1]["qty"], "0.04")
                self.assertIsNotNone(state["position"])

    def test_fresh_preflight_detects_position_opened_after_account_poll(self):
        x, c, state, saved, now = active_controller()
        x.position_rows = [{"symbol": "BTCUSDT", "positionIdx": 0, "side": "Buy", "size": ".001"}]
        self.assertEqual(context(now)["account"]["positions"], [])
        c.tick(state, signal(now), config(), context(now), now)
        self.assertEqual(x.posts, [])
        self.assertIsNone(state["pending"])
        self.assertIsNone(state["position"])
        self.assertTrue(state["halted"])

    def test_fresh_preflight_detects_working_order_created_after_poll(self):
        x, c, state, saved, now = active_controller()
        x.order_rows = [{"symbol": "BTCUSDT", "orderId": "manual-order", "side": "Buy", "orderStatus": "New", "qty": ".01"}]
        c.tick(state, signal(now), config(), context(now), now)
        self.assertEqual(x.posts, [])
        self.assertTrue(state["halted"])

    def test_preflight_read_errors_and_malformed_rows_fail_closed(self):
        for failure in ["position_read", "order_read", "bad_position", "bad_order"]:
            with self.subTest(failure=failure):
                x, c, state, saved, now = active_controller()
                if failure == "position_read":
                    x.position_failure = OSError("offline")
                elif failure == "order_read":
                    x.open_order_failure = OSError("offline")
                elif failure == "bad_position":
                    x.position_rows = [{"symbol": "ETHUSDT", "positionIdx": 0, "size": "NaN"}]
                else:
                    x.order_rows = [{}]
                c.tick(state, signal(now), config(), context(now), now)
                self.assertEqual(x.posts, [])
                self.assertIsNone(state["pending"])
                self.assertTrue(state["api_outage"] if failure == "bad_position" else state["halted"])

    def test_preflight_delay_cannot_submit_after_freshness_or_decision_window(self):
        for offset, elapsed in [(0, 6), (58000, 1.1)]:
            with self.subTest(offset=offset, elapsed=elapsed):
                x, c, state, saved, now = active_controller()
                now += offset
                with patch("trenddesk.execution.time.monotonic", side_effect=[100, 100 + elapsed]):
                    c.tick(state, signal(now), config(), context(now), now)
                self.assertEqual(x.posts, [])
                self.assertTrue(state["halted"])

    def test_replacement_or_invalid_entry_price_blocks_repair_and_timeout(self):
        for avg in ["MISSING", None, "NaN", "Infinity", "0", "-1", "3200", "3000.61"]:
            with self.subTest(avg=avg):
                x, c, state, saved, now = submit_entry()
                x.order_result, position = filled_position(state, now)
                x.position_rows = [position]
                c.tick(state, signal(now), config(), context(now), now + 2000)
                expected_entry = state["position"]["entry_price"]
                if avg == "MISSING":
                    del x.position_rows[0]["avgPrice"]
                else:
                    x.position_rows[0]["avgPrice"] = avg
                x.position_rows[0]["stopLoss"] = "0"
                deadline = state["position"]["deadline"]
                c.tick(state, signal(deadline), config(), context(deadline), deadline)
                self.assertTrue(state["halted"])
                self.assertIn("ownership is unverified", state["last_error"])
                self.assertEqual(state["position"]["entry_price"], expected_entry)
                self.assertEqual(x.stop_posts, [])
                self.assertEqual(len(x.posts), 1)

    def test_pending_entry_requires_position_average_to_match_order_average(self):
        for order_avg, position_avg in [("3000.6", "3200"), (None, "3000.6"), ("NaN", "3000.6")]:
            with self.subTest(order_avg=order_avg, position_avg=position_avg):
                x, c, state, saved, now = submit_entry()
                x.order_result, position = filled_position(state, now, stop=False)
                x.order_result["avgPrice"] = order_avg
                position["avgPrice"] = position_avg
                x.position_rows = [position]
                c.tick(state, signal(now), config(), context(now), now + 2000)
                self.assertTrue(state["halted"])
                self.assertIsNotNone(state["pending"])
                self.assertIsNone(state["position"])
                self.assertEqual(x.stop_posts, [])
                self.assertEqual(len(x.posts), 1)

    def test_protection_reconciliation_does_not_accept_replacement_position(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now, stop=False)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        self.assertEqual(len(x.stop_posts), 1)
        x.position_rows[0].update(avgPrice="3200", stopLoss="2760")
        deadline = state["position"]["deadline"]
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        self.assertIsNotNone(state["protection_pending"])
        self.assertFalse(state["position"]["protected"])
        self.assertIn("ownership is unverified", state["last_error"])
        self.assertEqual(len(x.stop_posts), 1)
        self.assertEqual(len(x.posts), 1)

    def test_entry_price_display_rounding_within_half_tick_preserves_timeout(self):
        x, c, state, saved, now = submit_entry()
        x.order_result, position = filled_position(state, now)
        x.position_rows = [position]
        c.tick(state, signal(now), config(), context(now), now + 2000)
        x.position_rows[0]["avgPrice"] = "3000.600000001"
        deadline = state["position"]["deadline"]
        c.tick(state, signal(deadline), config(), context(deadline), deadline)
        self.assertEqual(len(x.posts), 2)
        self.assertTrue(x.posts[-1]["reduceOnly"])
        self.assertFalse(state["halted"])



class MakerTests(unittest.TestCase):
    def test_maker_is_default_and_uses_bid_ask_with_actual_maker_fee(self):
        for direction, expected in [("LONG", "2999.99"), ("SHORT", "3000.01")]:
            with self.subTest(direction=direction):
                cfg = config()
                del cfg["entry_order_mode"]
                ctx = context()
                ctx["market"].update(bid_price=2999.999, ask_price=3000.001)
                result = readiness(signal() | {"direction": direction}, cfg, ctx, NOW)
                self.assertTrue(result["ready"], result["reasons"])
                proposal = result["proposal"]
                self.assertEqual(proposal["entry_order_mode"], "maker")
                self.assertEqual(proposal["limit_price"], expected)
                self.assertEqual(proposal["entry_fee_rate"], .00036)
                self.assertEqual(proposal["exit_fee_rate"], .001)
                qty, price, stop = float(proposal["quantity"]), float(expected), float(proposal["stop"])
                expected_reserve = qty * (price * .00036 + max(price, stop) * .001)
                self.assertAlmostEqual(proposal["fee_reserve"], expected_reserve)
                sign = 1 if direction == "LONG" else -1
                self.assertAlmostEqual(proposal["stop_distance"], sign * (price - stop))

    def test_missing_maker_fee_or_book_blocks_activation(self):
        cfg = config() | {"entry_order_mode": "maker"}
        ctx = context()
        del ctx["account"]["maker_fee"]
        self.assertFalse(readiness(signal(), cfg, ctx, NOW)["activation_ready"])
        ctx = context()
        ctx["market"]["bid_price"] = ctx["market"]["ask_price"]
        self.assertFalse(readiness(signal(), cfg, ctx, NOW)["activation_ready"])

    def test_maker_payload_has_fixed_stop_and_persisted_deadline(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        params = x.posts[0]
        self.assertEqual(params["orderType"], "Limit")
        self.assertEqual(params["timeInForce"], "PostOnly")
        self.assertEqual(params["price"], "2999.99")
        self.assertEqual(params["stopLoss"], "2760")
        self.assertEqual(params["slTriggerBy"], "LastPrice")
        self.assertEqual(saved[-2]["pending"]["expires_at"], now + 30000)
        self.assertIsNone(state["position"])

    def test_postonly_rejection_skips_signal_without_market_fallback(self):
        x, c, state, saved, now = active_controller()
        cfg = config() | {"entry_order_mode": "maker"}
        x.failure = ExchangeError("PostOnly would take liquidity", code=110003)
        c.tick(state, signal(now), cfg, context(now), now)
        self.assertIsNone(state["pending"])
        c.tick(state, signal(now), cfg, context(now), now + 1000)
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(x.posts[0]["orderType"], "Limit")

    def test_unfilled_deadline_cancel_is_persisted_once(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
        c.tick(state, sig, cfg, context(now), now + 29999)
        self.assertEqual(x.cancels, [])
        c.tick(state, sig, cfg, context(now), now + 30000)
        self.assertEqual(len(x.cancels), 1)
        intents = [s for s in saved if (s.get("pending") or {}).get("cancel_intent", {}).get("status") == "intent"]
        self.assertTrue(intents)
        self.assertIsNotNone(state["pending"])
        x.order_result = {"orderStatus": "Cancelled", "cumExecQty": "0"}
        c.tick(state, sig, cfg, context(now), now + 31000)
        self.assertIsNone(state["pending"])
        c.tick(state, sig, cfg, context(now), now + 32000)
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(len(x.cancels), 1)

    def test_cancel_race_full_fill_is_adopted_and_protected(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        x.order_result, position = filled_position(state, now + 29000)
        x.position_rows = [position]
        x.execution_rows = [{"execType": "Trade", "execQty": position["size"], "execTime": str(now + 29000)}]
        c.tick(state, sig, cfg, context(now), now + 30000)
        self.assertEqual(len(x.cancels), 1)
        self.assertIsNone(state["pending"])
        self.assertTrue(state["position"]["protected"])
        self.assertEqual(state["position"]["entry_time"], now + 29000)
        self.assertEqual(len(x.posts), 1)

    def test_partial_fill_is_protected_immediately_and_remainder_cancelled(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        x.order_result, position = filled_position(state, now + 1000, stop=False)
        x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02")
        position["size"] = ".02"
        x.position_rows = [position]
        x.execution_rows = [execution(x.order_result, now + 1000)]
        c.tick(state, sig, cfg, context(now), now + 2000)
        self.assertEqual(state["position"]["quantity"], ".02")
        self.assertFalse(state["position"]["protected"])
        self.assertEqual(len(x.stop_posts), 1)
        self.assertEqual(x.stop_posts[0]["stopLoss"], "2760")
        self.assertEqual(len(x.cancels), 1)
        self.assertEqual(state["pending"]["cancel_intent"]["reason"], "partial_fill")
        self.assertEqual(len(x.posts), 1)
        x.position_rows[0]["stopLoss"] = "2760"
        x.order_result.update(orderStatus="Cancelled", updatedTime=str(now + 45000))
        c.tick(state, sig, cfg, context(now), now + 46000)
        self.assertIsNone(state["pending"])
        self.assertTrue(state["position"]["protected"])
        self.assertEqual(state["position"]["entry_time"], now + 1000)
        self.assertEqual(state["position"]["deadline"], ((now + 1000) // MINUTE + 4320) * MINUTE)

    def test_unknown_stop_does_not_block_known_maker_remainder_cancellation(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        x.order_result, position = filled_position(state, now + 1000)
        x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02")
        position.update(size=".02", stopLoss=None)
        x.position_rows = [position]
        c.tick(state, sig, cfg, context(now), now + 2000)
        self.assertTrue(state["halted"])
        self.assertTrue(state["position"]["stop_state_unknown"])
        self.assertEqual(x.stop_posts, [])
        self.assertEqual(len(x.cancels), 1)
        self.assertEqual(x.cancels[0]["orderLinkId"], state["pending"]["order_link_id"])

    def test_legitimate_partial_fills_update_owned_average_from_matching_order(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        x.order_result, position = filled_position(state, now + 1000)
        x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02")
        position["size"] = ".02"
        x.position_rows = [position]
        c.tick(state, sig, cfg, context(now), now + 2000)
        x.order_result.update(orderStatus="Filled", cumExecQty=".04", avgPrice="2999.98")
        x.position_rows[0].update(size=".04", avgPrice="2999.98")
        c.tick(state, sig, cfg, context(now), now + 3000)
        self.assertIsNone(state["pending"])
        self.assertEqual(state["position"]["entry_price"], 2999.98)
        self.assertFalse(state["halted"])
        deadline = state["position"]["deadline"]
        c.tick(state, sig, cfg, context(deadline), deadline)
        self.assertEqual(len(x.posts), 2)
        self.assertTrue(x.posts[-1]["reduceOnly"])

    def test_cancel_uncertainty_never_recancels_or_resubmits_after_restart(self):
        x, c, state, saved, now, cfg, sig = submit_maker()
        x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
        x.cancel_failure = ExchangeError("timeout", uncertain=True)
        c.tick(state, sig, cfg, context(now), now + 30000)
        self.assertEqual(state["pending"]["cancel_intent"]["status"], "unknown")
        self.assertTrue(state["order_recovery"])
        self.assertFalse(state["halted"])
        restored = copy.deepcopy(state)
        ExecutionController(x, saved.append).tick(restored, sig, cfg, context(now), now + 40000)
        self.assertEqual(len(x.cancels), 1)
        self.assertEqual(len(x.posts), 1)
        self.assertIsNotNone(restored["pending"])

    def test_pause_and_disable_cancel_working_remainder_immediately(self):
        for action in ("pause", "deactivate"):
            with self.subTest(action=action):
                x, c, state, saved, now, cfg, sig = submit_maker()
                getattr(c, action)(state, now + 1000)
                self.assertEqual(len(x.cancels), 1)
                self.assertIsNotNone(state["pending"])
                self.assertTrue(state["entries_paused"])
                self.assertEqual(len(x.posts), 1)

    def test_cancellation_updated_time_never_restarts_hold_clock(self):
        x, c, state, saved, now, cfg, sig = submit_maker(hold_minutes=1)
        x.order_result, position = filled_position(state, now + 1000)
        x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02", createdTime=str(now))
        position["size"] = ".02"
        x.position_rows = [position]
        x.execution_rows = [execution(x.order_result, now + 1000)]
        c.tick(state, sig, cfg, context(now), now + 2000)
        deadline = state["position"]["deadline"]
        x.order_result.update(orderStatus="Cancelled", updatedTime=str(now + 45000))
        c.tick(state, sig, cfg, context(now), now + 46000)
        self.assertEqual(state["position"]["deadline"], deadline)
        c.tick(state, sig, cfg, context(deadline), deadline)
        self.assertEqual(x.posts[-1]["orderType"], "Market")
        self.assertTrue(x.posts[-1]["reduceOnly"])
        self.assertEqual(x.posts[-1]["qty"], ".02")

    def test_uncertain_entry_at_deadline_gets_only_one_cancel_attempt(self):
        x, c, state, saved, now = active_controller()
        cfg = config() | {"entry_order_mode": "maker"}
        x.failure = ExchangeError("timeout", uncertain=True)
        c.tick(state, signal(now), cfg, context(now), now)
        x.failure = None
        c.tick(state, signal(now), cfg, context(now), now + 30000)
        c.tick(state, signal(now), cfg, context(now), now + 31000)
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(len(x.cancels), 1)
        self.assertIsNotNone(state["pending"])

    def test_partial_cancel_ack_without_terminal_status_blocks_entries_and_reports_overdue_timeout(self):
        x, c, state, saved, now, cfg, sig = submit_maker(hold_minutes=1)
        x.order_result, position = filled_position(state, now + 1000)
        x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02")
        position["size"] = ".02"
        x.position_rows = [position]
        x.execution_rows = [execution(x.order_result, now + 1000)]
        c.tick(state, sig, cfg, context(now), now + 2000)
        self.assertEqual(state["pending"]["cancel_intent"]["status"], "acknowledged")
        self.assertFalse(state["halted"])
        c.tick(state, sig, cfg, context(now), now + 32000)
        self.assertTrue(state["order_recovery"])
        self.assertFalse(state["halted"])
        self.assertFalse(state["entries_paused"])
        deadline = state["position"]["deadline"]
        c.tick(state, sig, cfg, context(deadline), deadline)
        self.assertIsNotNone(state["pending"])
        self.assertIsNotNone(state["position"])
        self.assertTrue(state["position"]["protected"])
        self.assertEqual(len(x.posts), 1)
        self.assertEqual(len(x.cancels), 1)
        self.assertTrue(any(e["kind"] == "order_recovery_attention" and "timeout is overdue" in e["message"]
                            for e in state["events"]))
        # Once a fresh read proves the remainder cancelled, timeout can safely
        # close only the actual filled size, without another cancellation.
        x.order_result["orderStatus"] = "Cancelled"
        c.tick(state, sig, cfg, context(deadline), deadline + 1000)
        self.assertIsNone(state["pending"])
        c.tick(state, sig, cfg, context(deadline), deadline + 2000)
        self.assertEqual(len(x.posts), 2)
        self.assertTrue(x.posts[-1]["reduceOnly"])
        self.assertEqual(x.posts[-1]["qty"], ".02")
        self.assertEqual(len(x.cancels), 1)

    def test_later_verified_fill_time_cannot_extend_existing_deadline(self):
        x, c, state, saved, initial_now = active_controller()
        now = initial_now + 49000  # order creation at second 50 of decision minute
        cfg = config() | {"entry_order_mode": "maker", "hold_minutes": 1}
        sig = signal(now)
        c.tick(state, sig, cfg, context(now), now)
        x.order_result, position = filled_position(state, now + 11000)
        x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02", createdTime=str(now))
        position["size"] = ".02"
        x.position_rows = [position]
        c.tick(state, sig, cfg, context(now), now + 11000)
        original_deadline = state["position"]["deadline"]
        self.assertEqual(state["position"]["entry_time_source"], "order_creation_conservative")
        x.execution_rows = [{"execType": "Trade", "execQty": ".02", "execTime": str(now + 10500)}]
        c.tick(state, sig, cfg, context(now), now + 12000)
        self.assertEqual(state["position"]["entry_time_source"], "execution")
        self.assertEqual(state["position"]["entry_time"], now + 10500)
        self.assertEqual(state["position"]["deadline"], original_deadline)
        self.assertTrue(state["position"]["deadline_conservative"])
        self.assertEqual(len(x.posts), 1)

class FakeResponse:
    def __init__(self, payload=None, status=200, content_type="application/json"):
        self.status_code = status
        self.headers = {"content-type": content_type}
        self.payload = payload if payload is not None else {"retCode": 0, "result": {}}

    def json(self):
        return self.payload


class FakeHTTP:
    def __init__(self, response=None, error=None):
        self.calls = []
        self.response = response or FakeResponse()
        self.error = error

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error:
            raise self.error
        return self.response


class ClientTests(unittest.TestCase):
    def test_get_signature_matches_exact_encoded_query(self):
        http = FakeHTTP()
        client = BybitClient("test-key", "test-secret", client=http)
        with patch("trenddesk.exchange.time.time", return_value=1234.5):
            client.get("/v5/position/list", {"symbol": "ETHUSDT", "category": "linear"})
        method, url, kwargs = http.calls[0]
        query = "category=linear&symbol=ETHUSDT"
        expected = hmac.new(b"test-secret", ("1234500test-key5000" + query).encode(), hashlib.sha256).hexdigest()
        self.assertTrue(url.endswith("?" + query))
        self.assertEqual(kwargs["headers"]["X-BAPI-SIGN"], expected)

    def test_post_signs_exact_body_and_preserves_json_boolean(self):
        http = FakeHTTP()
        client = BybitClient("test-key", "test-secret", client=http)
        with patch("trenddesk.exchange.time.time", return_value=1234.5):
            client.post("/v5/order/create", {"reduceOnly": True, "qty": "0.04"})
        kwargs = http.calls[0][2]
        body = kwargs["content"]
        expected = hmac.new(b"test-secret", ("1234500test-key5000" + body).encode(), hashlib.sha256).hexdigest()
        self.assertEqual(kwargs["headers"]["X-BAPI-SIGN"], expected)
        self.assertIs(json.loads(body)["reduceOnly"], True)

    def test_post_transport_error_is_uncertain_and_never_retried(self):
        http = FakeHTTP(error=OSError("contains a secret in original exception"))
        client = BybitClient("test-key", "test-secret", client=http, read_retries=3)
        with self.assertRaises(ExchangeError) as caught:
            client.post("/v5/order/create", {})
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(len(http.calls), 1)
        self.assertNotIn("secret", str(caught.exception))

    def test_html_success_response_is_rejected(self):
        client = BybitClient(client=FakeHTTP(FakeResponse(content_type="text/html")))
        with self.assertRaises(ExchangeError):
            client.get("/v5/market/time")

    def test_duplicate_order_code_requires_reconciliation(self):
        client = BybitClient("test-key", "test-secret", client=FakeHTTP(FakeResponse({"retCode": 110072})))
        with self.assertRaises(ExchangeError) as caught:
            client.post("/v5/order/create", {})
        self.assertTrue(caught.exception.uncertain)

    def test_no_private_call_without_credentials(self):
        http = FakeHTTP()
        with self.assertRaises(ExchangeError):
            BybitClient(client=http).get("/v5/account/info")
        self.assertEqual(http.calls, [])

    def test_positions_reject_malformed_critical_fields(self):
        valid = {"symbol": "ETHUSDT", "positionIdx": 0, "size": ".01", "side": "Buy"}
        for field, value in [("size", None), ("size", "NaN"), ("size", "-1"),
                             ("symbol", ""), ("side", ""), ("positionIdx", None)]:
            with self.subTest(field=field, value=value):
                row = dict(valid, **{field: value})
                http = FakeHTTP(FakeResponse({"retCode": 0, "result": {"list": [row]}}))
                client = BybitClient("test-key", "test-secret", client=http)
                with self.assertRaises(ExchangeError):
                    client.positions()

    def test_open_orders_reject_malformed_critical_fields(self):
        valid = {"symbol": "ETHUSDT", "orderId": "order-id", "side": "Buy", "qty": ".01", "orderStatus": "New"}
        for field in ["symbol", "orderId", "side", "qty", "orderStatus"]:
            with self.subTest(field=field):
                row = dict(valid)
                del row[field]
                http = FakeHTTP(FakeResponse({"retCode": 0, "result": {"list": [row]}}))
                client = BybitClient("test-key", "test-secret", client=http)
                with self.assertRaises(ExchangeError):
                    client.open_orders()


if __name__ == "__main__":
    unittest.main()
