"""Simulated exchange tests for timed maker entries, retries and timed exits."""
import copy
from unittest.mock import patch

import pytest

from trenddesk.exchange import ExchangeError
from trenddesk.execution import ExecutionController, FOUR_HOURS, MINUTE, readiness
from test_execution import active_controller, config, context, filled_position, order_snapshot, signal


def policy(**changes):
    return config() | {"entry_order_mode": "maker", "maker_wait_seconds": 3600,
                       "retry_enabled": True, "retry_interval_minutes": 15,
                       "retry_direction_mode": "latest", "exit_order_mode": "maker_then_market",
                       "exit_maker_wait_seconds": 900, "stop_order_mode": "market",
                       "stop_anchor_mode": "eth_1m", "hold_clock": "fill_time"} | changes


def entry(**changes):
    x, c, state, saved, now = active_controller()
    cfg = policy(**changes)
    c.tick(state, signal(now), cfg, context(now), now)
    return x, c, state, saved, now, cfg


def missed(**changes):
    x, c, state, saved, now, cfg = entry(**changes)
    expiry = state["pending"]["expires_at"]
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    c.tick(state, signal(expiry), cfg, context(expiry), expiry)
    x.order_result = {"orderStatus": "Cancelled", "cumExecQty": "0"}
    c.tick(state, signal(expiry), cfg, context(expiry + 1000), expiry + 1000)
    return x, c, state, saved, now, cfg


def forming_context(now, direction="LONG", interval=15):
    return context(now) | {"forming_signal": signal(now) | {
        "direction": direction, "signal_kind": "forming", "observed_at": now, "exchange_time": now,
        "decision_time": now // (interval * MINUTE) * (interval * MINUTE)}}


def owned(**changes):
    x, c, state, saved, now, cfg = entry(**changes)
    x.order_result, position = filled_position(state, now + 1000)
    x.position_rows = [position]
    x.execution_rows = [{"execType": "Trade", "execQty": position["size"], "execTime": str(now + 1000)}]
    c.tick(state, signal(now), cfg, context(now + 2000), now + 2000)
    return x, c, state, saved, now, cfg


def start_exit(**changes):
    x, c, state, saved, now, cfg = owned(**changes)
    deadline = state["position"]["deadline"]
    c.tick(state, signal(deadline), cfg, context(deadline), deadline)
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    return x, c, state, saved, deadline, cfg


def test_new_defaults_and_duration_validation():
    cfg = config()
    del cfg["maker_wait_seconds"]
    del cfg["exit_order_mode"]
    now = 100 * FOUR_HOURS + 1000
    proposal = readiness(signal(now), cfg, context(now), now)["proposal"]
    assert proposal["maker_wait_seconds"] == 3600
    assert proposal["exit_order_mode"] == "maker_then_market"
    assert proposal["exit_maker_wait_seconds"] == 900
    for key, value in [("maker_wait_seconds", 4), ("maker_wait_seconds", 86401),
                       ("exit_maker_wait_seconds", 3601), ("exit_maker_wait_seconds", 1.5),
                       ("retry_enabled", "true"), ("retry_interval_minutes", 7),
                       ("retry_direction_mode", "unknown"), ("stop_order_mode", "maker")]:
        result = readiness(signal(now), policy(**{key: value}), context(now), now)
        assert not result["activation_ready"], (key, value)


def test_entry_rests_full_hour_then_cancels_without_taker():
    x, c, state, saved, now, cfg = entry()
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    c.tick(state, signal(now), cfg, context(now), now + 3599999)
    assert not x.cancels
    c.tick(state, signal(now), cfg, context(now), now + 3600000)
    assert len(x.cancels) == 1 and len(x.posts) == 1
    assert saved[-1]["pending"]["cancel_intent"]["reason"] == "maker_deadline"
    assert x.posts[0]["slOrderType"] == "Market"


def test_retry_waits_next_quarter_hour_and_accepts_changed_direction_once():
    x, c, state, saved, now, cfg = missed()
    assert state["retry"]["original_direction"] == "LONG"
    boundary = now // FOUR_HOURS * FOUR_HOURS
    early = boundary + 60 * MINUTE + 5000
    c.tick(state, signal(early), cfg, forming_context(early, "SHORT"), early)
    assert len(x.posts) == 1
    retry_at = boundary + 75 * MINUTE + 1000
    c.tick(state, signal(retry_at), cfg, forming_context(retry_at, "SHORT"), retry_at)
    assert len(x.posts) == 2
    assert x.posts[-1]["side"] == "Sell" and x.posts[-1]["timeInForce"] == "PostOnly"
    assert x.posts[-1]["orderLinkId"] != x.posts[0]["orderLinkId"]
    assert state["pending"]["decision_time"] == boundary + 75 * MINUTE
    assert state["pending"]["expires_at"] == retry_at + 3600000
    restored = copy.deepcopy(state)
    ExecutionController(x, saved.append).tick(restored, signal(retry_at), cfg, forming_context(retry_at), retry_at + 1000)
    assert len(x.posts) == 2


@pytest.mark.parametrize("direction,enabled,mode", [("SHORT", True, "original"), ("LONG", False, "latest"), ("NEUTRAL", True, "latest")])
def test_retry_respects_policy_and_neutral(direction, enabled, mode):
    x, c, state, saved, now, cfg = missed(retry_enabled=enabled, retry_direction_mode=mode)
    retry_at = now // FOUR_HOURS * FOUR_HOURS + 75 * MINUTE + 1000
    c.tick(state, signal(retry_at), cfg, forming_context(retry_at, direction), retry_at)
    assert len(x.posts) == 1


@pytest.mark.parametrize("mutation", ["stale", "previous_slot", "not_ready", "wrong_bar", "late"])
def test_retry_rejects_stale_or_misaligned_signal(mutation):
    x, c, state, saved, now, cfg = missed()
    retry_at = now // FOUR_HOURS * FOUR_HOURS + 75 * MINUTE + 1000
    ctx = forming_context(retry_at)
    if mutation == "stale":
        ctx["forming_signal"]["observed_at"] -= 16000
    elif mutation == "previous_slot":
        ctx["forming_signal"]["decision_time"] -= 15 * MINUTE
    elif mutation == "not_ready":
        ctx["forming_signal"]["ready"] = False
    elif mutation == "wrong_bar":
        ctx["forming_signal"]["signal_time"] -= FOUR_HOURS
    else:
        retry_at += MINUTE
    c.tick(state, signal(retry_at), cfg, ctx, retry_at)
    assert len(x.posts) == 1


def test_retry_expired_by_new_closed_candle_and_never_arms_after_trade():
    x, c, state, saved, now, cfg = missed()
    next_bar = (now // FOUR_HOURS + 1) * FOUR_HOURS
    c.tick(state, signal(next_bar) | {"direction": "NEUTRAL"}, cfg, forming_context(next_bar), next_bar)
    assert state["retry"] is None and len(x.posts) == 1
    x, c, state, saved, now, cfg = owned()
    x.position_rows = []
    c.tick(state, signal(now), cfg, context(now + 3000), now + 3000)
    c.tick(state, signal(now), cfg, context(now + 4000), now + 4000)
    assert state["retry"] is None
    retry_at = now // FOUR_HOURS * FOUR_HOURS + 15 * MINUTE + 1000
    c.tick(state, signal(retry_at), cfg, forming_context(retry_at), retry_at)
    assert len(x.posts) == 1


def test_uncertain_entry_outcome_never_arms_retries():
    x, c, state, saved, now = active_controller()
    x.failure = ExchangeError("timeout", uncertain=True)
    cfg = policy()
    c.tick(state, signal(now), cfg, context(now), now)
    x.failure = None
    retry_at = now // FOUR_HOURS * FOUR_HOURS + 75 * MINUTE + 1000
    c.tick(state, signal(retry_at), cfg, forming_context(retry_at), retry_at)
    assert len(x.posts) == 1 and state["retry"] is None


def test_maker_exit_starts_at_hold_deadline_and_freezes_policy():
    x, c, state, saved, now, cfg = owned()
    deadline = state["position"]["deadline"]
    changed = policy(exit_order_mode="market", exit_maker_wait_seconds=5)
    c.tick(state, signal(deadline - 1), changed, context(deadline - 1), deadline - 1)
    assert len(x.posts) == 1
    c.tick(state, signal(deadline), changed, context(deadline), deadline)
    params = x.posts[-1]
    assert params["orderType"] == "Limit" and params["timeInForce"] == "PostOnly"
    assert params["side"] == "Sell" and params["price"] == "3000.01" and params["reduceOnly"]
    assert "stopLoss" not in params
    assert state["pending"]["expires_at"] == deadline + 900000
    assert any((s.get("pending") or {}).get("status") == "intent" and s["pending"]["kind"] == "exit" for s in saved)


def test_fallback_waits_terminal_cancellation_and_uses_partial_remainder():
    x, c, state, saved, deadline, cfg = start_exit()
    original_qty = state["position"]["quantity"]
    x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02")
    x.position_rows[0]["size"] = str(float(original_qty) - .02)
    expiry = deadline + 900000
    c.tick(state, signal(expiry - 1), cfg, context(expiry - 1), expiry - 1)
    assert not x.cancels and len(x.posts) == 2
    c.tick(state, signal(expiry), cfg, context(expiry), expiry)
    assert len(x.cancels) == 1 and len(x.posts) == 2
    c.tick(state, signal(expiry), cfg, context(expiry + 1000), expiry + 1000)
    assert len(x.posts) == 2
    x.order_result["orderStatus"] = "Cancelled"
    c.tick(state, signal(expiry), cfg, context(expiry + 2000), expiry + 2000)
    assert state["pending"] is None
    c.tick(state, signal(expiry), cfg, context(expiry + 3000), expiry + 3000)
    assert len(x.posts) == 3 and x.posts[-1]["orderType"] == "Market"
    assert x.posts[-1]["qty"] == x.position_rows[0]["size"] and x.posts[-1]["reduceOnly"]
    assert state["position"]["initial_quantity"] == original_qty
    assert state["position"]["exit_orders"][0]["filled_quantity"] == ".02"


def test_fully_filled_maker_exit_never_cancels_or_uses_market():
    x, c, state, saved, deadline, cfg = start_exit()
    x.order_result = {"orderStatus": "Filled", "cumExecQty": state["position"]["quantity"]}
    x.position_rows = []
    expiry = deadline + 900000
    c.tick(state, signal(expiry), cfg, context(expiry), expiry)
    c.tick(state, signal(expiry), cfg, context(expiry + 1000), expiry + 1000)
    assert not x.cancels and len(x.posts) == 2 and state["position"] is None
    assert state["closed_trades"][0]["exit_orders"][0]["mode"] == "maker"


def test_stop_during_working_maker_exit_cancels_rest_and_confirms_flat():
    x, c, state, saved, deadline, cfg = start_exit()
    x.position_rows = []
    c.tick(state, signal(deadline), cfg, context(deadline + 1000), deadline + 1000)
    assert len(x.cancels) == 1 and state["pending"] is not None
    x.order_result["orderStatus"] = "Cancelled"
    c.tick(state, signal(deadline), cfg, context(deadline + 2000), deadline + 2000)
    assert state["position"] is not None
    c.tick(state, signal(deadline), cfg, context(deadline + 3000), deadline + 3000)
    assert state["position"] is None and len(x.posts) == 2


def test_unknown_cancellation_survives_restart_without_duplicate_then_reconciles():
    x, c, state, saved, deadline, cfg = start_exit()
    expiry = deadline + 900000
    x.cancel_failure = ExchangeError("timeout", uncertain=True)
    x.order_result = order_snapshot(state["pending"], "New")
    x.execution_rows = []
    c.tick(state, signal(expiry), cfg, context(expiry), expiry)
    assert state["pending"]["cancel_intent"]["status"] == "unknown"
    restored = copy.deepcopy(state)
    restarted = ExecutionController(x, saved.append)
    restarted.tick(restored, signal(expiry), cfg, context(expiry + 1000), expiry + 1000)
    assert len(x.cancels) == 1 and len(x.posts) == 2
    x.order_result["orderStatus"] = "Cancelled"
    restarted.tick(restored, signal(expiry), cfg, context(expiry + 2000), expiry + 2000)
    restarted.tick(restored, signal(expiry), cfg, context(expiry + 3000), expiry + 3000)
    assert len(x.posts) == 3 and x.posts[-1]["reduceOnly"]
    assert not restored["halted"]


@pytest.mark.parametrize("change", [{"avgPrice": "3100"}, {"side": "Sell"}, {"size": ".03"}])
def test_unexplained_position_change_blocks_fallback(change):
    x, c, state, saved, deadline, cfg = start_exit()
    x.order_result["orderStatus"] = "Cancelled"
    x.position_rows[0].update(change)
    expiry = deadline + 900000
    c.tick(state, signal(expiry), cfg, context(expiry), expiry)
    c.tick(state, signal(expiry), cfg, context(expiry + 1000), expiry + 1000)
    assert len(x.posts) == 2 and state["halted"] and state["pending"] is not None


def test_unknown_maker_submission_is_not_resubmitted_or_blindly_crossed():
    x, c, state, saved, now, cfg = owned()
    deadline = state["position"]["deadline"]
    x.failure = ExchangeError("timeout", uncertain=True)
    c.tick(state, signal(deadline), cfg, context(deadline), deadline)
    x.failure = None
    x.order_result = None
    restored = copy.deepcopy(state)
    expiry = deadline + 900000
    ExecutionController(x, saved.append).tick(restored, signal(expiry), cfg, context(expiry), expiry)
    assert len(x.posts) == 2 and len(x.cancels) == 1 and restored["pending"] is not None


def test_known_maker_rejection_waits_deadline_then_market_once():
    x, c, state, saved, now, cfg = owned()
    deadline = state["position"]["deadline"]
    x.failure = ExchangeError("PostOnly rejected", code=110003)
    c.tick(state, signal(deadline), cfg, context(deadline), deadline)
    x.failure = None
    assert state["pending"] is None and state["position"]["exit_maker_done"]
    c.tick(state, signal(deadline), cfg, context(deadline + 1000), deadline + 1000)
    assert len(x.posts) == 2
    expiry = deadline + 900000
    c.tick(state, signal(expiry), cfg, context(expiry), expiry)
    assert len(x.posts) == 3 and x.posts[-1]["orderType"] == "Market"


def test_stale_quote_cannot_extend_deadline_and_disable_retains_exit_management():
    x, c, state, saved, now, cfg = owned()
    c.deactivate(state, now + 3000)
    deadline = state["position"]["deadline"]
    stale = context(deadline - 16000)
    c.tick(state, signal(deadline), cfg, stale, deadline)
    assert len(x.posts) == 1
    expiry = deadline + 900000
    c.tick(state, signal(expiry), cfg, stale, expiry)
    assert len(x.posts) == 2 and x.posts[-1]["orderType"] == "Market"


def test_missing_stop_during_maker_exit_repairs_original_market_stop_once():
    x, c, state, saved, deadline, cfg = start_exit()
    x.position_rows[0]["stopLoss"] = "0"
    c.tick(state, signal(deadline), cfg, context(deadline + 1000), deadline + 1000)
    c.tick(state, signal(deadline), cfg, context(deadline + 2000), deadline + 2000)
    assert len(x.stop_posts) == 1 and x.stop_posts[0]["slOrderType"] == "Market"
    assert state["pending"]["kind"] == "exit"


def test_legacy_owned_position_keeps_market_exit():
    x, c, state, saved, now, cfg = owned()
    for key in ("exit_order_mode", "exit_maker_deadline", "exit_maker_wait_seconds"):
        state["position"].pop(key)
    deadline = state["position"]["deadline"]
    c.tick(state, signal(deadline), cfg, context(deadline), deadline)
    assert x.posts[-1]["orderType"] == "Market"


def test_reconciliation_recovers_unknown_exit_order_id_for_history():
    x, c, state, saved, deadline, cfg = start_exit()
    state["pending"].pop("order_id")
    x.order_result = {"orderStatus": "Filled", "cumExecQty": state["position"]["quantity"], "orderId": "recovered-id"}
    x.position_rows = []
    c.tick(state, signal(deadline), cfg, context(deadline + 1000), deadline + 1000)
    c.tick(state, signal(deadline), cfg, context(deadline + 2000), deadline + 2000)
    trade = state["closed_trades"][0]
    assert trade["exit_order_id"] == "recovered-id"
    assert trade["exit_orders"][0]["order_id"] == "recovered-id"
    assert "recovered-id" in state["owned_order_ids"]


@pytest.mark.parametrize("filled", ["NaN", "Infinity", "1000", "-1"])
def test_malformed_exit_quantity_cannot_release_ownership_even_when_flat(filled):
    x, c, state, saved, deadline, cfg = start_exit()
    x.order_result = {"orderStatus": "Filled", "cumExecQty": filled}
    x.position_rows = []
    for delta in (1000, 2000, 3000):
        c.tick(state, signal(deadline), cfg, context(deadline + delta), deadline + delta)
    assert state["position"] is not None and state["pending"] is not None and state["halted"]
    assert len(x.posts) == 2


@pytest.mark.parametrize("scenario", ["quote_expired", "deadline_crossed", "slow_preflight"])
def test_maker_exit_rechecks_freshness_and_deadline_after_preflight(scenario):
    x, c, state, saved, now, cfg = owned()
    deadline = state["position"]["deadline"]
    when = deadline + 899000 if scenario == "deadline_crossed" else deadline
    ctx = context(when - 14000 if scenario == "quote_expired" else when)
    elapsed = 6 if scenario == "slow_preflight" else 2
    with patch("trenddesk.execution.time.monotonic", side_effect=[100, 100 + elapsed]):
        c.tick(state, signal(when), cfg, ctx, when)
    assert len(x.posts) == 1 and state["pending"] is None
    assert not state["position"].get("exit_maker_attempted")


def test_retry_rechecks_btc_observation_age_after_preflight():
    x, c, state, saved, now, cfg = missed()
    retry_at = now // FOUR_HOURS * FOUR_HOURS + 75 * MINUTE + 15000
    ctx = forming_context(retry_at)
    ctx["forming_signal"]["observed_at"] = retry_at - 14000
    ctx["forming_signal"]["exchange_time"] = retry_at - 14000
    with patch("trenddesk.execution.time.monotonic", side_effect=[100, 102]):
        c.tick(state, signal(retry_at), cfg, ctx, retry_at)
    assert len(x.posts) == 1 and state["halted"]


def test_short_position_exit_posts_buy_at_bid():
    x, c, state, saved, now = active_controller()
    cfg = policy()
    c.tick(state, signal(now) | {"direction": "SHORT"}, cfg, context(now), now)
    x.order_result, position = filled_position(state, now + 1000)
    x.position_rows = [position]
    c.tick(state, signal(now), cfg, context(now + 2000), now + 2000)
    deadline = state["position"]["deadline"]
    c.tick(state, signal(deadline), cfg, context(deadline), deadline)
    assert x.posts[-1]["side"] == "Buy" and x.posts[-1]["price"] == "2999.99"


def test_exit_order_visibility_lag_gets_grace_without_duplicate_or_halt():
    x, c, state, saved, deadline, cfg = start_exit()
    x.order_result = None
    c.tick(state, signal(deadline), cfg, context(deadline + 1000), deadline + 1000)
    assert not state["halted"] and state["pending"] is not None
    assert len(x.posts) == 2
    c.tick(state, signal(deadline), cfg, context(deadline + 31000), deadline + 31000)
    assert state["order_recovery"] and not state["halted"] and len(x.posts) == 2


def test_retry_exchange_observation_age_rechecked_after_preflight():
    x, c, state, saved, now, cfg = missed()
    retry_at = now // FOUR_HOURS * FOUR_HOURS + 75 * MINUTE + 15000
    ctx = forming_context(retry_at)
    ctx["forming_signal"]["exchange_time"] = retry_at - 14000
    with patch("trenddesk.execution.time.monotonic", side_effect=[100, 102]):
        c.tick(state, signal(retry_at), cfg, ctx, retry_at)
    assert len(x.posts) == 1 and state["halted"]
