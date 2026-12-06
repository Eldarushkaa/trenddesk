"""Execution regressions for the explicitly corrected maker policy."""
import copy
from unittest.mock import patch

import pytest

from trenddesk.exchange import ExchangeError
from trenddesk.execution import ExecutionController, FOUR_HOURS, MINUTE, readiness
from test_execution import active_controller, config, context, filled_position, order_snapshot, signal
from test_maker_policy import entry, forming_context, missed, owned, policy


def strict_policy(**changes):
    return policy(retry_direction_mode="cancel_on_change", **changes)


def quarter_after(now, minutes=15):
    return now // FOUR_HOURS * FOUR_HOURS + minutes * MINUTE + 1000


@pytest.mark.parametrize("direction", ["NEUTRAL", "SHORT"])
def test_first_pending_entry_cancelled_on_signal_change_and_cannot_recover(direction):
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    check = quarter_after(now)
    c.tick(state, signal(check), cfg, forming_context(check, direction), check)
    assert len(x.cancels) == 1
    assert state["pending"]["cancel_intent"]["reason"] == "btc_signal_changed"
    assert state["retry_cancelled"]["reason"] == ("neutral" if direction == "NEUTRAL" else "direction_changed")
    assert state["retry_cancelled"]["decision_time"] == check // (15 * MINUTE) * 15 * MINUTE
    assert state["retry"] is None
    x.order_result["orderStatus"] = "Cancelled"
    c.tick(state, signal(check), cfg, forming_context(check + 1000, direction), check + 1000)
    assert state["pending"] is None and state["retry"] is None
    recovered = quarter_after(now, 30)
    c.tick(state, signal(recovered), cfg, forming_context(recovered, "LONG"), recovered)
    assert len(x.posts) == 1
    new_bar = (now // FOUR_HOURS + 1) * FOUR_HOURS + 1000
    c.tick(state, signal(new_bar), cfg, context(new_bar), new_bar)
    assert len(x.posts) == 2 and state["retry_cancelled"] is None


@pytest.mark.parametrize("direction", ["NEUTRAL", "SHORT"])
def test_waiting_retry_ends_permanently_on_neutral_or_opposite(direction):
    x, c, state, saved, now, cfg = missed(retry_direction_mode="cancel_on_change")
    check = quarter_after(now, 75)
    c.tick(state, signal(check), cfg, forming_context(check, direction), check)
    assert state["retry"] is None and state["retry_cancelled"] is not None
    recovered = quarter_after(now, 90)
    c.tick(state, signal(recovered), cfg, forming_context(recovered), recovered)
    assert len(x.posts) == 1
    assert not x.posts[0]["reduceOnly"]


def test_pending_retry_is_cancelled_too():
    x, c, state, saved, now, cfg = missed(retry_direction_mode="cancel_on_change")
    retry_at = quarter_after(now, 75)
    c.tick(state, signal(retry_at), cfg, forming_context(retry_at), retry_at)
    assert len(x.posts) == 2
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    check = quarter_after(now, 90)
    c.tick(state, signal(check), cfg, forming_context(check, "SHORT"), check)
    assert len(x.cancels) == 2 and state["retry_cancelled"] is not None


def test_pending_cancel_policy_still_applies_when_retries_disabled():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change", retry_enabled=False)
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    check = quarter_after(now)
    c.tick(state, signal(check), cfg, forming_context(check, "NEUTRAL"), check)
    assert len(x.cancels) == 1


def test_one_fresh_signal_check_per_scheduled_slot():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    check = quarter_after(now)
    c.tick(state, signal(check), cfg, forming_context(check), check)
    c.tick(state, signal(check), cfg, forming_context(check + 1000, "NEUTRAL"), check + 1000)
    assert not x.cancels
    next_check = quarter_after(now, 30)
    c.tick(state, signal(next_check), cfg, forming_context(next_check, "NEUTRAL"), next_check)
    assert len(x.cancels) == 1


@pytest.mark.parametrize("mutation", ["old_slot", "stale", "unready", "old_bar", "late"])
def test_pending_signal_cancellation_requires_fresh_scheduled_evidence(mutation):
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    check = quarter_after(now)
    ctx = forming_context(check, "NEUTRAL")
    if mutation == "old_slot":
        ctx["forming_signal"]["decision_time"] -= 15 * MINUTE
    elif mutation == "stale":
        ctx["forming_signal"]["exchange_time"] -= 16000
    elif mutation == "unready":
        ctx["forming_signal"]["ready"] = False
    elif mutation == "old_bar":
        ctx["forming_signal"]["signal_time"] -= FOUR_HOURS
    else:
        check += MINUTE
    c.tick(state, signal(check), cfg, ctx, check)
    assert not x.cancels and state["retry_cancelled"] is None


def test_fill_racing_signal_cancellation_is_adopted_and_protected():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    check = quarter_after(now)
    x.order_result, position = filled_position(state, check - 100)
    x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02")
    position["size"] = ".02"
    x.position_rows = [position]
    x.execution_rows = [{"execType": "Trade", "execQty": ".02", "execTime": str(check - 100)}]
    c.tick(state, signal(check), cfg, forming_context(check, "SHORT"), check)
    assert len(x.cancels) == 1 and state["position"]["protected"]
    assert state["position"]["quantity"] == ".02" and state["retry"] is None
    assert state["position"]["deadline"] == check - 100 + 4320 * MINUTE
    x.order_result["orderStatus"] = "Cancelled"
    c.tick(state, signal(check), cfg, forming_context(check + 1000, "SHORT"), check + 1000)
    assert state["pending"] is None and state["position"]["protected"]
    assert state["retry_cancelled"] is not None


def test_unknown_signal_cancel_restarts_without_duplicate_or_sequence_revival():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    x.order_result = order_snapshot(state["pending"], "New")
    x.cancel_failure = ExchangeError("timeout", uncertain=True)
    check = quarter_after(now)
    c.tick(state, signal(check), cfg, forming_context(check, "NEUTRAL"), check)
    assert state["pending"]["cancel_intent"]["status"] == "unknown"
    restored = copy.deepcopy(state)
    restarted = ExecutionController(x, saved.append)
    restarted.tick(restored, signal(check), cfg, forming_context(check + 1000), check + 1000)
    assert len(x.cancels) == 1 and len(x.posts) == 1
    x.order_result["orderStatus"] = "Cancelled"
    restarted.tick(restored, signal(check), cfg, forming_context(check + 2000), check + 2000)
    assert restored["pending"] is None and restored["retry"] is None
    assert restored["order_recovery"] and not restored["halted"]
    restarted.tick(restored, signal(check), cfg, forming_context(check + 6000), check + 6000)
    assert not restored["order_recovery"] and restored["retry"] is None
    assert restored["retry_cancelled"] and len(x.posts) == 1


def test_crash_between_sequence_block_and_cancel_intent_recovers_cancellation():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    check = quarter_after(now)
    with patch.object(c, "_cancel_maker", side_effect=RuntimeError("simulated process loss")):
        with pytest.raises(RuntimeError):
            c.tick(state, signal(check), cfg, forming_context(check, "NEUTRAL"), check)
    restored = copy.deepcopy(saved[-1])
    assert restored["retry_cancelled"] is not None and not restored["pending"].get("cancel_intent")
    ExecutionController(x, saved.append).tick(restored, signal(check), cfg, context(check + 1000), check + 1000)
    assert len(x.cancels) == 1 and restored["pending"]["cancel_intent"]["reason"] == "btc_signal_changed"


def test_pending_order_across_four_hour_boundary_is_monitored():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change", maker_wait_seconds=86400)
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    boundary = (now // FOUR_HOURS + 1) * FOUR_HOURS + 1000
    c.tick(state, signal(boundary), cfg, forming_context(boundary, "NEUTRAL"), boundary)
    assert len(x.cancels) == 1 and state["retry_cancelled"]["signal_time"] == boundary // FOUR_HOURS * FOUR_HOURS
    x.order_result["orderStatus"] = "Cancelled"
    c.tick(state, signal(boundary), cfg, forming_context(boundary + 1000), boundary + 1000)
    c.tick(state, signal(boundary), cfg, context(boundary + 2000), boundary + 2000)
    assert len(x.posts) == 1  # Cancellation cannot immediately restart in this boundary.


def test_legacy_direction_modes_do_not_cancel_working_entries():
    for mode in ("latest", "original"):
        x, c, state, saved, now, cfg = entry(retry_direction_mode=mode)
        x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
        check = quarter_after(now)
        c.tick(state, signal(check), cfg, forming_context(check, "NEUTRAL"), check)
        assert not x.cancels


def test_latest_one_minute_eth_close_changes_stop_and_risk_sizing():
    now = 100 * FOUR_HOURS + 1000
    ctx = context(now)
    ctx["entry_reference"]["close"] = 3030
    result = readiness(signal(now), strict_policy(), ctx, now)
    assert result["ready"], result["reasons"]
    proposal = result["proposal"]
    assert proposal["stop"] == "2790"  # 3030 - 3 * completed4h ATR80.
    assert proposal["stop_anchor_close"] == 3030 and proposal["stop_anchor_mode"] == "eth_1m"
    assert proposal["stop_anchor_time"] == now // MINUTE * MINUTE - MINUTE
    assert proposal["hold_clock"] == "fill_time"
    assert proposal["planned_price_risk"] <= 118 * .10


@pytest.mark.parametrize("mutation", ["missing", "old_bar", "forming_bar", "old_receipt", "old_exchange", "future_exchange", "bad_close", "wrong_symbol", "wrong_category", "wrong_interval", "uncompleted"])
def test_stop_anchor_rejects_incomplete_or_stale_one_minute_data(mutation):
    now = 100 * FOUR_HOURS + 20000
    ctx = context(now)
    if mutation == "missing":
        ctx.pop("entry_reference")
    elif mutation == "old_bar":
        ctx["entry_reference"]["candle_time"] -= MINUTE
    elif mutation == "forming_bar":
        ctx["entry_reference"]["candle_time"] += MINUTE
    elif mutation == "old_receipt":
        ctx["entry_reference"]["observed_at"] -= 16000
    elif mutation == "old_exchange":
        ctx["entry_reference"]["exchange_time"] -= 16000
    elif mutation == "future_exchange":
        ctx["entry_reference"]["exchange_time"] += 1
    elif mutation == "wrong_symbol":
        ctx["entry_reference"]["symbol"] = "BTCUSDT"
    elif mutation == "wrong_category":
        ctx["entry_reference"]["category"] = "inverse"
    elif mutation == "wrong_interval":
        ctx["entry_reference"]["interval"] = "240"
    elif mutation == "uncompleted":
        ctx["entry_reference"]["completed"] = False
    else:
        ctx["entry_reference"]["close"] = "NaN"
    result = readiness(signal(now), strict_policy(), ctx, now)
    assert not result["ready"] and "entry_reference" in {c["code"] for c in result["checks"] if not c["ok"]}


def test_minute_boundary_crossed_during_preflight_aborts_before_submission():
    x, c, state, saved, initial = active_controller()
    now = initial // MINUTE * MINUTE + 59000
    with patch("trenddesk.execution.time.monotonic", side_effect=[100, 102]):
        c.tick(state, signal(now), strict_policy(), context(now), now)
    assert not x.posts and state["halted"]


def test_reference_age_rechecked_after_preflight():
    x, c, state, saved, initial = active_controller()
    now = initial + 20000
    ctx = context(now)
    ctx["entry_reference"]["exchange_time"] -= 14000
    with patch("trenddesk.execution.time.monotonic", side_effect=[100, 102]):
        c.tick(state, signal(now), strict_policy(), ctx, now)
    assert not x.posts and "ETH one-minute" in state["last_error"]


def test_retry_uses_fresh_eth_anchor_and_existing_order_keeps_original_stop():
    x, c, state, saved, now, cfg = missed(retry_direction_mode="cancel_on_change")
    first_stop = x.posts[0]["stopLoss"]
    retry_at = quarter_after(now, 75)
    ctx = forming_context(retry_at)
    ctx["entry_reference"]["close"] = 3030
    c.tick(state, signal(retry_at), cfg, ctx, retry_at)
    assert first_stop == "2760" and x.posts[-1]["stopLoss"] == "2790"
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    later = quarter_after(now, 90)
    updated = forming_context(later)
    updated["entry_reference"]["close"] = 3100
    c.tick(state, signal(later), cfg, updated, later)
    assert state["pending"]["proposal"]["stop"] == "2790" and len(x.posts) == 2


def test_exact_fill_time_starts_72_hour_clock_and_config_changes_cannot_shift_it():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    filled_at = now + 23456
    x.order_result, position = filled_position(state, filled_at)
    x.position_rows = [position]
    x.execution_rows = [{"execType": "Trade", "execQty": position["size"], "execTime": str(filled_at)}]
    c.tick(state, signal(filled_at), cfg, context(filled_at + 1000), filled_at + 1000)
    expected = filled_at + 4320 * MINUTE
    assert state["position"]["deadline"] == expected
    assert state["position"]["hold_clock"] == "fill_time"
    changed = cfg | {"hold_clock": "entry_minute", "hold_minutes": 1}
    c.tick(state, signal(expected - 1), changed, context(expected - 1), expected - 1)
    assert len(x.posts) == 1
    c.tick(state, signal(expected), changed, context(expected), expected)
    assert len(x.posts) == 2 and state["pending"]["expires_at"] == expected + 900000


def test_preupgrade_pending_proposal_keeps_original_minute_clock():
    x, c, state, saved, now, cfg = entry()
    state["pending"]["proposal"].pop("hold_clock")
    filled_at = now + 23456
    x.order_result, position = filled_position(state, filled_at)
    x.position_rows = [position]
    x.execution_rows = [{"execType": "Trade", "execQty": position["size"], "execTime": str(filled_at)}]
    c.tick(state, signal(filled_at), cfg, context(filled_at + 1000), filled_at + 1000)
    assert state["position"]["deadline"] == (filled_at // MINUTE + 4320) * MINUTE
    assert state["position"]["hold_clock"] == "entry_minute"


def test_new_partial_fill_clock_can_recover_lagging_exact_execution_time():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    filled_at = now + 23456
    x.order_result, position = filled_position(state, filled_at)
    x.order_result.update(orderStatus="PartiallyFilled", cumExecQty=".02", createdTime=str(now))
    position["size"] = ".02"
    x.position_rows = [position]
    c.tick(state, signal(filled_at), cfg, context(filled_at + 1000), filled_at + 1000)
    conservative = state["position"]["deadline"]
    assert state["position"]["deadline_conservative"]
    x.execution_rows = [{"execType": "Trade", "execQty": ".02", "execTime": str(filled_at)}]
    x.order_result["orderStatus"] = "Cancelled"
    c.tick(state, signal(filled_at), cfg, context(filled_at + 2000), filled_at + 2000)
    assert state["position"]["deadline"] == filled_at + 4320 * MINUTE > conservative
    assert not state["position"]["deadline_conservative"]
    assert state["position"]["exit_maker_deadline"] == state["position"]["deadline"] + 900000


def test_terminal_fill_clock_recovers_after_pending_has_cleared_and_survives_restart():
    x, c, state, saved, now, cfg = entry(retry_direction_mode="cancel_on_change")
    filled_at = now + 23456
    observed_at = filled_at + 1000
    x.order_result, position = filled_position(state, filled_at)
    x.order_result["createdTime"] = str(now)
    x.position_rows = [position]
    c.tick(state, signal(observed_at), cfg, context(observed_at), observed_at)
    assert state["pending"] is None and state["position"]["deadline_conservative"]
    assert any(event["kind"] == "fill_time_unconfirmed" for event in state["events"])
    restored = copy.deepcopy(saved[-1])
    x.execution_rows = [{"execType": "Trade", "execQty": position["size"], "execTime": str(filled_at)}]
    check = observed_at + 30000
    ExecutionController(x, saved.append).tick(restored, signal(check), cfg, context(check), check)
    assert restored["position"]["entry_time"] == filled_at
    assert restored["position"]["deadline"] == filled_at + 4320 * MINUTE
    assert not restored["position"]["deadline_conservative"]
    assert any(event["kind"] == "fill_time_confirmed" for event in restored["events"])


def test_unknown_fill_time_lookup_is_bounded_to_once_per_thirty_seconds():
    x, c, state, saved, now, cfg = entry()
    x.order_result, position = filled_position(state, now + 1000)
    x.position_rows = [position]
    observed = now + 2000
    c.tick(state, signal(observed), cfg, context(observed), observed)
    with patch.object(x, "order_executions", wraps=x.order_executions) as lookup:
        for elapsed in (1000, 2000, 29000, 30000, 31000, 59000):
            when = observed + elapsed
            c.tick(state, signal(when), cfg, context(when), when)
        assert lookup.call_count == 1
    assert state["position"]["deadline_conservative"]


def test_lagging_timestamp_cannot_extend_an_exit_already_started():
    x, c, state, saved, now, cfg = entry(hold_minutes=1)
    x.order_result, position = filled_position(state, now + 10000)
    x.order_result["createdTime"] = str(now)
    x.position_rows = [position]
    c.tick(state, signal(now), cfg, context(now + 20000), now + 20000)
    conservative_deadline = state["position"]["deadline"]
    c.tick(state, signal(conservative_deadline), cfg, context(conservative_deadline), conservative_deadline)
    assert state["position"]["exit_maker_attempted"]
    x.execution_rows = [{"execType": "Trade", "execQty": position["size"], "execTime": str(now + 10000)}]
    x.order_result = {"orderStatus": "Cancelled", "cumExecQty": "0"}
    c.tick(state, signal(conservative_deadline), cfg, context(conservative_deadline + 1000), conservative_deadline + 1000)
    c.tick(state, signal(conservative_deadline), cfg, context(conservative_deadline + 2000), conservative_deadline + 2000)
    assert state["position"]["deadline"] == conservative_deadline
    assert state["position"]["deadline_conservative"]
