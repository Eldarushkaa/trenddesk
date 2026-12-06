"""End-to-end execution-controller scenarios with simulated lost Bybit replies."""
from copy import deepcopy
from decimal import Decimal

import pytest

from trenddesk.exchange import ExchangeError
from trenddesk.execution import ExecutionController, FOUR_HOURS
from test_execution import active_controller, context, execution, filled_position, order_snapshot, signal
from test_maker_policy import owned, policy


def poll(exchange, controller, state, cfg, when):
    ctx = context(when)
    ctx["account"]["positions"] = deepcopy(exchange.position_rows)
    ctx["account"]["orders"] = deepcopy(exchange.order_rows)
    controller.tick(state, signal(when), cfg, ctx, when)


def unknown_entry():
    exchange, controller, state, saved, now = active_controller()
    cfg = policy(retry_direction_mode="cancel_on_change")
    exchange.failure = ExchangeError("Simulated lost submission acknowledgement", uncertain=True)
    poll(exchange, controller, state, cfg, now)
    exchange.failure = None
    assert len(exchange.posts) == 1 and state["pending"]["status"] == "unknown"
    return exchange, controller, state, saved, now, cfg


def protective_order(position):
    is_long = position["side"] == "Buy"
    return {
        "symbol": "ETHUSDT", "positionIdx": 0, "orderId": "simulated-attached-sl",
        "orderLinkId": "", "side": "Sell" if is_long else "Buy", "qty": position["size"],
        "orderStatus": "Untriggered", "stopOrderType": "StopLoss", "orderType": "Market",
        "reduceOnly": True, "closeOnTrigger": True, "triggerBy": "LastPrice",
        "triggerDirection": 2 if is_long else 1, "triggerPrice": position["stopLoss"],
    }


def fresh_polls(exchange, controller, state, cfg, start):
    for delay in (0, 5000, 12000, 20000):
        poll(exchange, controller, state, cfg, start + delay)


def next_bar(when):
    return (when // FOUR_HOURS + 1) * FOUR_HOURS


@pytest.mark.parametrize("status", ["Cancelled", "Rejected"])
def test_visible_terminal_zero_fill_after_lost_ack_survives_restart_and_returns_to_schedule(status):
    x, c, state, saved, now, cfg = unknown_entry()
    original = state["pending"]["order_link_id"]
    restored, restarted = deepcopy(saved[-1]), ExecutionController(x, saved.append)
    # A deadline for alerting on a missing acknowledgement must not turn a
    # subsequent positive identification of the order into a manual intervention.
    poll(x, restarted, restored, cfg, now + 40000)
    assert restored["pending"]["order_link_id"] == original
    x.order_result = order_snapshot(restored["pending"], status)
    fresh_polls(x, restarted, restored, cfg, now + 45000)
    assert restored["pending"] is None and restored["position"] is None
    assert len(x.posts) == 1 and restored["live_enabled"]
    poll(x, restarted, restored, cfg, next_bar(now))
    assert len(x.posts) == 2 and x.posts[1]["orderLinkId"] != original


def test_flat_account_alone_cannot_resolve_an_unknown_submission_even_at_next_decision():
    x, c, state, _, now, cfg = unknown_entry()
    identity = state["pending"]["order_link_id"]
    fresh_polls(x, c, state, cfg, now + 40000)
    poll(x, c, state, cfg, next_bar(now))
    assert state["pending"]["order_link_id"] == identity
    assert len(x.posts) == 1 and state["position"] is None


@pytest.mark.parametrize("action", ["pause", "deactivate"])
def test_explicit_owner_control_during_lost_ack_survives_positive_terminal_evidence(action):
    x, c, state, _, now, cfg = unknown_entry()
    getattr(c, action)(state, now + 2000)
    x.order_result = order_snapshot(state["pending"], "Cancelled")
    fresh_polls(x, c, state, cfg, now + 5000)
    poll(x, c, state, cfg, next_bar(now))
    assert state["pending"] is None and state["entries_paused"]
    assert len(x.posts) == 1
    if action == "deactivate":
        assert not state["live_enabled"]


def test_lost_maker_cancel_reply_does_not_reissue_cancel_or_leave_permanent_halt():
    x, c, state, _, now = active_controller()
    cfg = policy()
    poll(x, c, state, cfg, now)
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "New")
    x.order_rows = [deepcopy(x.order_result)]
    x.cancel_failure = ExchangeError("Simulated lost cancellation acknowledgement", uncertain=True)
    when = pending["expires_at"]
    poll(x, c, state, cfg, when)
    x.cancel_failure = None
    fresh_polls(x, c, state, cfg, when + 40000)
    assert len(x.cancels) == 1 and len(x.posts) == 1
    x.order_result = order_snapshot(pending, "Cancelled")
    x.order_rows = []
    fresh_polls(x, c, state, cfg, when + 70000)
    poll(x, c, state, cfg, next_bar(when))
    assert len(x.cancels) == 1 and len(x.posts) == 2


@pytest.mark.parametrize("partial", [False, True])
def test_owned_fills_and_fixed_stop_reconciled_after_lost_submission_reply(partial):
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    _, venue_position = filled_position(state, now + 1000)
    fill_size = "0.02" if partial else pending["params"]["qty"]
    first_status = "PartiallyFilled" if partial else "Filled"
    x.order_result = order_snapshot(pending, first_status, fill_size)
    x.execution_rows = [execution(x.order_result, now + 1000)]
    venue_position.update(size=fill_size, avgPrice=x.order_result["avgPrice"])
    x.position_rows = [venue_position]
    stop = protective_order(venue_position)
    x.order_rows = [stop, deepcopy(x.order_result)] if partial else [stop]
    poll(x, c, state, cfg, now + 5000)
    assert state["position"]["protected"] and state["position"]["quantity"] == fill_size
    if partial:
        assert len(x.cancels) == 1
        x.order_result = order_snapshot(pending, "Cancelled", fill_size)
        x.order_rows = [stop]
    fresh_polls(x, c, state, cfg, now + 12000)
    assert state["pending"] is None and len(x.posts) == 1
    assert not state["halted"] and not state["entries_paused"]
    assert state["position"]["stop"] == pending["proposal"]["stop"]


def test_fully_filled_uncertain_maker_exit_closes_once_and_can_trade_next_bar():
    x, c, state, _, _, cfg = owned()
    deadline = state["position"]["deadline"]
    x.failure = ExchangeError("Simulated lost maker-exit acknowledgement", uncertain=True)
    poll(x, c, state, cfg, deadline)
    pending = state["pending"]
    assert pending["kind"] == "exit" and pending["status"] == "unknown"
    x.failure = None
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    x.execution_rows = [execution(x.order_result, deadline + 500)]
    x.position_rows = []
    fresh_polls(x, c, state, cfg, deadline + 5000)
    assert state["pending"] is None and state["position"] is None
    assert len(state["closed_trades"]) == 1 and len(x.posts) == 2
    poll(x, c, state, cfg, next_bar(deadline))
    assert len(x.posts) == 3 and not x.posts[-1].get("reduceOnly")


def test_foreign_live_order_during_reconciliation_blocks_release():
    x, c, state, _, now, cfg = unknown_entry()
    x.order_result = order_snapshot(state["pending"], "Cancelled")
    x.order_rows = [dict(x.order_result, orderStatus="New", orderId="manual", orderLinkId="manual-link")]
    fresh_polls(x, c, state, cfg, now + 5000)
    assert len(x.posts) == 1
    assert state["halted"] and not state["entries_paused"]
    # Once both account checks pass again, the next decision is eligible.
    x.order_rows = []
    fresh_polls(x, c, state, cfg, now + 60000)
    poll(x, c, state, cfg, next_bar(now))
    assert len(x.posts) == 2 and not state["halted"]


@pytest.mark.parametrize("override", [
    {"orderLinkId": "unrelated"},
    {"symbol": "BTCUSDT"},
    {"side": "Sell"},
    {"cumExecQty": "0", "orderStatus": "Filled"},
])
def test_unrelated_or_self_contradictory_terminal_evidence_cannot_release(override):
    x, c, state, _, now, cfg = unknown_entry()
    x.order_result = order_snapshot(state["pending"], "Cancelled") | override
    fresh_polls(x, c, state, cfg, now + 5000)
    poll(x, c, state, cfg, next_bar(now))
    assert len(x.posts) == 1


def test_one_venue_observation_and_repeated_cached_account_snapshot_cannot_release():
    x, c, state, _, now, cfg = unknown_entry()
    assert state.get("order_recovery") and not state["halted"] and not state["entries_paused"]
    x.order_result = order_snapshot(state["pending"], "Cancelled")
    first = now + 5000
    poll(x, c, state, cfg, first)
    assert state.get("order_recovery")
    reused = context(first + 5000)
    reused["account"]["fetched_at"] = first
    c.tick(state, signal(first + 5000), cfg, reused, first + 5000)
    assert state.get("order_recovery") and len(x.posts) == 1
    fresh_polls(x, c, state, cfg, first + 12000)
    assert not state.get("order_recovery")
    assert state["next_entry_after"] == next_bar(first)
    assert not state.get("retry")


@pytest.mark.parametrize("trade_issue", ["empty", "partial_ledger", "wrong_order", "duplicate_id"])
def test_venue_position_and_order_total_without_the_matching_trade_quantity_cannot_release(trade_issue):
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    _, venue = filled_position(state, now + 1000)
    venue["avgPrice"] = x.order_result["avgPrice"]
    x.position_rows = [venue]
    trade = execution(x.order_result, now + 1000)
    if trade_issue == "empty":
        x.execution_rows = []
    elif trade_issue == "wrong_order":
        x.execution_rows = [dict(trade, orderId="other-order")]
    elif trade_issue == "duplicate_id":
        half = dict(trade, execQty=str(Decimal(trade["execQty"]) / 2))
        x.execution_rows = [half, deepcopy(half)]
    else:
        x.execution_rows = [dict(trade, execQty="0.01")]
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state.get("order_recovery") or state["halted"]
    assert len(x.posts) == 1


def test_unverified_protection_does_not_release_owned_fill():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    x.execution_rows = [execution(x.order_result, now + 1000)]
    _, venue = filled_position(state, now + 1000)
    venue["avgPrice"] = x.order_result["avgPrice"]
    del venue["stopLoss"]
    x.position_rows = [venue]
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state.get("order_recovery") or state["halted"]
    assert len(x.posts) == 1 and not x.stop_posts


def test_delayed_fill_ledger_on_uncertain_maker_exit_cancel_blocks_market_fallback():
    x, c, state, _, _, cfg = owned()
    deadline = state["position"]["deadline"]
    poll(x, c, state, cfg, deadline)
    pending = state["pending"]
    qty = Decimal(pending["params"]["qty"])
    partial_size = str(qty / 2)
    remainder = str(qty - Decimal(partial_size))
    x.order_result = order_snapshot(pending, "PartiallyFilled", partial_size)
    x.position_rows[0]["size"] = remainder
    x.order_rows = [deepcopy(x.order_result)]
    x.cancel_failure = ExchangeError("Simulated lost exit-cancel acknowledgement", uncertain=True)
    expiry = pending["expires_at"]
    poll(x, c, state, cfg, expiry)
    x.cancel_failure = None
    assert len(x.cancels) == 1 and len(x.posts) == 2
    x.order_result = order_snapshot(pending, "Cancelled", partial_size)
    x.order_rows = [protective_order(x.position_rows[0])]
    x.execution_rows = []
    fresh_polls(x, c, state, cfg, expiry + 5000)
    assert len(x.posts) == 2 and state["position"]["protected"]
    x.execution_rows = [execution(x.order_result, deadline + 1000)]
    fresh_polls(x, c, state, cfg, expiry + 30000)
    assert len(x.cancels) == 1 and len(x.posts) == 3
    assert x.posts[-1]["orderType"] == "Market" and x.posts[-1]["reduceOnly"] is True
    assert Decimal(x.posts[-1]["qty"]) == Decimal(remainder)


def test_restart_from_before_post_checkpoint_never_assumes_a_write_did_not_happen():
    x, _, _, saved, now, cfg = unknown_entry()
    # The only on-disk evidence if power is lost between POST and persisting
    # its response is the original intent checkpoint.
    state = deepcopy(next(snapshot for snapshot in reversed(saved)
                          if (snapshot.get("pending") or {}).get("status") == "intent"))
    c = ExecutionController(x, saved.append)
    identity = state["pending"]["order_link_id"]
    fresh_polls(x, c, state, cfg, now + 31000)
    assert state["pending"]["order_link_id"] == identity and len(x.posts) == 1
    x.order_result = order_snapshot(state["pending"], "Cancelled")
    fresh_polls(x, c, state, cfg, now + 65000)
    poll(x, c, state, cfg, next_bar(now))
    assert len(x.posts) == 2 and x.posts[-1]["orderLinkId"] != identity


def test_visible_working_maker_after_lost_reply_keeps_original_expiry():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "New")
    x.order_rows = [deepcopy(x.order_result)]
    fresh_polls(x, c, state, cfg, now + 35000)
    poll(x, c, state, cfg, pending["expires_at"] - 1)
    assert len(x.posts) == 1 and not x.cancels
    poll(x, c, state, cfg, pending["expires_at"])
    assert len(x.cancels) == 1 and x.cancels[0]["orderLinkId"] == pending["order_link_id"]


def test_single_lagging_position_after_uncertain_exit_fill_does_not_latch_a_manual_halt():
    x, c, state, _, _, cfg = owned()
    deadline = state["position"]["deadline"]
    x.failure = ExchangeError("Simulated lost maker-exit acknowledgement", uncertain=True)
    poll(x, c, state, cfg, deadline)
    x.failure = None
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    x.execution_rows = [execution(x.order_result, deadline + 500)]
    # Order history has advanced but the first position snapshot still shows
    # the protected size from immediately before the fill.
    x.order_rows = [protective_order(x.position_rows[0])]
    poll(x, c, state, cfg, deadline + 5000)
    assert len(x.posts) == 2 and state["pending"] and not state["halted"]
    x.position_rows = []
    x.order_rows = []
    fresh_polls(x, c, state, cfg, deadline + 10000)
    assert state["pending"] is None and state["position"] is None
    assert not state["order_recovery"] and not state["halted"]
    assert len(state["closed_trades"]) == 1 and len(x.posts) == 2


def test_failed_read_between_account_observations_requires_two_new_confirmations():
    x, c, state, _, now, cfg = unknown_entry()
    x.order_result = order_snapshot(state["pending"], "Rejected")
    poll(x, c, state, cfg, now + 5000)
    assert state["order_recovery"]["recovery_observations"] == 1
    x.open_order_failure = ExchangeError("Simulated 503", retryable=True, http_status=503)
    poll(x, c, state, cfg, now + 10000)
    x.open_order_failure = None
    poll(x, c, state, cfg, now + 16000)
    assert state["order_recovery"]["recovery_observations"] == 1
    poll(x, c, state, cfg, now + 21000)
    assert not state["order_recovery"] and len(x.posts) == 1


@pytest.mark.parametrize("change", ["missing", "duplicate", {"qty": "0.01"}, {"qty": "0.08"},
                                     {"side": "Buy"}, {"triggerBy": "MarkPrice"},
                                     {"triggerPrice": "1000"}, {"orderType": "Limit"}])
def test_release_with_open_eth_requires_one_exact_full_position_protective_order(change):
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    x.execution_rows = [execution(x.order_result, now + 1000)]
    _, venue = filled_position(state, now + 1000)
    venue["avgPrice"] = x.order_result["avgPrice"]
    x.position_rows = [venue]
    stop = protective_order(venue)
    if change == "missing":
        x.order_rows = []
    elif change == "duplicate":
        x.order_rows = [stop, dict(stop, orderId="different-stop-id")]
    else:
        x.order_rows = [stop | change]
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state["position"]
    assert state["order_recovery"] or state["halted"]
    assert len(x.posts) == 1 and not x.stop_posts


def test_protected_matched_entry_keeps_scheduled_exit_while_execution_history_lags():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    _, venue = filled_position(state, now + 1000)
    venue["avgPrice"] = x.order_result["avgPrice"]
    x.position_rows = [venue]
    x.order_rows = [protective_order(venue)]
    x.execution_rows = []
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state["position"]["protected"] and state["order_recovery"]
    assert len(x.posts) == 1
    deadline = state["position"]["deadline"]
    poll(x, c, state, cfg, deadline)
    assert state["order_recovery"] and len(x.posts) == 2
    assert x.posts[-1]["reduceOnly"] is True and x.posts[-1]["qty"] == venue["size"]


@pytest.mark.parametrize("stopped_remainder", [False, True])
def test_flat_after_uncertain_fill_requires_proof_of_the_same_entrys_protective_close(stopped_remainder):
    if stopped_remainder:
        x, c, state, _, _, cfg = owned()
        entry_link = state["position"]["order_link_id"]
        side, stop = state["position"]["side"], state["position"]["stop"]
        now = state["position"]["deadline"]
        x.failure = ExchangeError("Simulated lost maker-exit acknowledgement", uncertain=True)
        poll(x, c, state, cfg, now)
        x.failure = None
        pending = state["pending"]
        half = Decimal(pending["params"]["qty"]) / 2
        x.order_result = order_snapshot(pending, "Cancelled", str(half))
        expected_stopped_qty = Decimal(pending["params"]["qty"]) - half
    else:
        x, c, state, _, now, cfg = unknown_entry()
        pending = state["pending"]
        entry_link, side, stop = pending["order_link_id"], pending["params"]["side"], pending["params"]["stopLoss"]
        x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
        expected_stopped_qty = Decimal(pending["params"]["qty"])

    x.execution_rows = [execution(x.order_result, now + 500)]
    x.position_rows, x.order_rows = [], []
    # Emulate the client's strict parent/quantity lookup with a stop belonging
    # to another entry. An otherwise flat account does not identify the exit.
    venue_parent = "other-entry"
    lookups = []

    def stop_close(request_link, request_side, request_stop, request_qty, since_ms, observed_at):
        lookups.append((request_link, request_side, request_stop, request_qty, since_ms, observed_at))
        if (request_link == venue_parent and request_side == side and Decimal(request_stop) == Decimal(stop)
                and Decimal(request_qty) == expected_stopped_qty and since_ms <= now + 600 <= observed_at):
            return "confirmed-protective-close"
        return None

    x.confirmed_stop_close = stop_close
    fresh_polls(x, c, state, cfg, now + 5000)
    assert lookups and state["pending"] and state["order_recovery"] and not state["closed_trades"]
    posts_before_close = len(x.posts)
    venue_parent = entry_link
    fresh_polls(x, c, state, cfg, now + 70000)
    assert state["pending"] is None and state["position"] is None
    assert not state["order_recovery"] and not state["halted"]
    assert len(state["closed_trades"]) == 1 and len(x.posts) == posts_before_close
    assert state["closed_trades"][0]["exit_order_id"] == "confirmed-protective-close"


def test_temporarily_absent_position_stop_field_recovers_only_after_protection_is_verified():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    x.execution_rows = [execution(x.order_result, now + 1000)]
    _, venue = filled_position(state, now + 1000)
    venue["avgPrice"] = x.order_result["avgPrice"]
    x.order_rows = [protective_order(venue)]
    expected_stop = venue.pop("stopLoss")
    x.position_rows = [venue]
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state["order_recovery"] and state["position"]["stop_state_unknown"] and not x.stop_posts
    assert any(event["kind"] == "order_recovery_attention" for event in state["events"])
    venue["stopLoss"] = expected_stop
    fresh_polls(x, c, state, cfg, now + 30000)
    assert state["position"]["protected"] and not state["order_recovery"]
    assert not state["halted"] and not state["entries_paused"]
    assert len(x.posts) == 1 and not x.stop_posts


def test_stop_evidence_cannot_release_or_close_a_nonterminal_entry_with_an_open_remainder():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "PartiallyFilled", "0.02")
    x.execution_rows = [execution(x.order_result, now + 500)]
    x.order_rows = [deepcopy(x.order_result)]
    x.confirmed_stop_close = lambda *args: "linked-protective-close"
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state["pending"] and state["order_recovery"] and not state["closed_trades"]
    assert len(x.posts) == 1 and len(x.cancels) == 1
    x.order_result["orderStatus"] = "Cancelled"
    x.order_rows = []
    fresh_polls(x, c, state, cfg, now + 35000)
    assert len(state["closed_trades"]) == 1 and not state["order_recovery"]
    assert len(x.posts) == 1 and len(x.cancels) == 1


def test_own_terminal_order_still_present_in_open_orders_waits_for_views_to_agree():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Cancelled")
    x.order_rows = [order_snapshot(pending, "New")]
    fresh_polls(x, c, state, cfg, now + 5000)
    assert state["order_recovery"] and len(x.posts) == 1
    x.order_rows = []
    fresh_polls(x, c, state, cfg, now + 45000)
    assert not state["order_recovery"] and not state["halted"]
    poll(x, c, state, cfg, next_bar(now))
    assert len(x.posts) == 2


def test_matching_size_after_proven_full_stop_is_never_adopted_as_our_entry():
    x, c, state, _, now, cfg = unknown_entry()
    pending = state["pending"]
    x.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    x.execution_rows = [execution(x.order_result, now + 1000)]
    _, replacement = filled_position(state, now + 1000)
    replacement["avgPrice"] = x.order_result["avgPrice"]
    x.confirmed_stop_close = lambda *args: "confirmed-stop"
    poll(x, c, state, cfg, now + 5000)
    assert state["pending"] and not state["position"]
    x.position_rows = [replacement]
    poll(x, c, state, cfg, now + 7000)
    assert state["halted"] and not state["position"] and len(x.posts) == 1


@pytest.mark.parametrize("ack", [{"result": None}, {"result": {}},
                                 {"result": {"orderId": "other", "orderLinkId": "foreign"}}])
def test_incomplete_submission_reply_uses_original_intent(ack):
    x, c, state, _, now = active_controller()
    def place(params):
        x.posts.append(deepcopy(params))
        return ack
    x.place_order = place
    poll(x, c, state, policy(), now)
    pending = state["pending"]
    assert pending["status"] == "unknown" and state["order_recovery"] and not pending.get("order_id")
    x.order_result = order_snapshot(pending, "Rejected")
    fresh_polls(x, c, state, policy(), now + 5000)
    assert not state["order_recovery"] and not state["halted"] and len(x.posts) == 1


def test_acknowledged_entry_position_visible_before_fill_recovers_across_restart():
    exchange, controller, state, saved, now = active_controller()
    cfg = policy()
    poll(exchange, controller, state, cfg, now)
    pending = state["pending"]
    _, venue = filled_position(state, now + 1000)
    exchange.order_result = order_snapshot(pending, "New")
    exchange.position_rows = [venue]
    exchange.order_rows = [protective_order(venue)]
    poll(exchange, controller, state, cfg, now + 1500)
    assert state["order_recovery"] and not state["halted"] and not state["entries_paused"]
    state = deepcopy(saved[-1])
    controller = ExecutionController(exchange, saved.append)
    exchange.order_result = order_snapshot(pending, "Filled", pending["params"]["qty"])
    venue["avgPrice"] = exchange.order_result["avgPrice"]
    exchange.execution_rows = [execution(exchange.order_result, now + 1000)]
    fresh_polls(exchange, controller, state, cfg, now + 5500)
    assert state["position"]["protected"] and not state["order_recovery"]
    assert not state["halted"] and not state["entries_paused"]
    assert len(exchange.posts) == 1 and not exchange.cancels
