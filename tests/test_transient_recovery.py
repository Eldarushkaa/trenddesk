"""Pure outage and recovery scenarios; exchange calls are mocked throughout."""
import copy
from unittest.mock import patch

import pytest

from trenddesk.exchange import ExchangeError
from trenddesk.execution import CONFIRMATION, ExecutionController, FOUR_HOURS, MINUTE, readiness
from test_execution import active_controller, config, context, signal
from test_maker_policy import entry, owned, start_exit


def temporary(**kwargs):
    return ExchangeError("Exchange transport failed", retryable=True, **kwargs)


def fail(c, state, now, source="position", error=None):
    assert c.record_read_failure(state, now, source, error or temporary(), "Temporary API failure")


def observe(c, state, now, cfg=None, ctx=None):
    c.tick(state, signal(now), cfg or config(), ctx or context(now), now)


def recover_flat(c, state, now):
    observe(c, state, now + 5000)
    assert state["api_outage"]["recovery_observations"] == 1
    observe(c, state, now + 8000)
    assert state["api_outage"] is None


@pytest.mark.parametrize("error,recoverable", [
    (temporary(), True),
    (temporary(code=10006), True),
    (temporary(http_status=503), True),
    (ExchangeError("Exchange HTTP status 403", http_status=403), True),
    (ExchangeError("Exchange HTTP status 403"), True),
    (temporary(code=10005), False),
    (temporary(code=10009), False),
    (temporary(uncertain=True), False),
    (ExchangeError("Position list schema is invalid"), False),
    (ValueError("bad schema"), False),
    (RuntimeError("worker defect"), False),
])
def test_only_classified_transient_read_errors_recover(error, recoverable):
    assert ExecutionController.transient_read_error(error) is recoverable


def test_two_independent_fresh_snapshots_required_then_wait_for_future_boundary():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    assert not state["entries_paused"] and not state["halted"]
    observe(c, state, now + 5000)
    assert state["api_outage"]["recovery_observations"] == 1
    observe(c, state, now + 8000, ctx=context(now + 5000))
    assert state["api_outage"] and not x.posts
    observe(c, state, now + 9000)
    assert state["api_outage"] is None and not x.posts
    boundary = state["next_entry_after"]
    assert boundary > now + 9000
    observe(c, state, boundary - 1)
    assert not x.posts
    observe(c, state, boundary)
    assert len(x.posts) == 1
    assert len([e for e in state["events"] if e["kind"] == "api_recovered"]) == 1


def test_repeated_failures_reset_confirmations_and_exponential_backoff_is_bounded():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    observe(c, state, now + 5000)
    assert state["api_outage"]["recovery_observations"] == 1
    fail(c, state, now + 6000)
    outage = state["api_outage"]
    assert outage["recovery_observations"] == 0
    assert outage["next_check_at"] == now + 16000
    for i in range(20):
        fail(c, state, now + 17000 + i * 60000)
    assert outage["next_check_at"] - outage["last_failure_at"] == 60000
    assert len([e for e in state["events"] if e["kind"] == "api_outage"]) == 1


def test_403_cooldown_applies_globally_and_survives_restart():
    x, c, state, saved, now = active_controller()
    fail(c, state, now, source="position", error=temporary(http_status=403, retry_after=600))
    restored = copy.deepcopy(saved[-1])
    restarted = ExecutionController(x, saved.append)
    with patch.object(x, "positions", wraps=x.positions) as calls:
        observe(restarted, restored, now + 599999)
        assert calls.call_count == 0
    assert not c.read_retry_due(state, "data_refresh", now + 599999)
    observe(restarted, restored, now + 600000)
    observe(restarted, restored, now + 603000)
    assert restored["api_outage"] is None and not restored["halted"]


@pytest.mark.parametrize("action", ["pause", "deactivate", "halt"])
def test_owner_pause_disable_and_manual_halt_survive_recovery(action):
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    if action == "halt":
        c._halt(state, now + 100, "Execution check failed")
    else:
        getattr(c, action)(state, now + 100)
    recover_flat(c, state, now)
    assert state["entries_paused"] is (action != "halt") and not x.posts
    if action == "deactivate":
        assert not state["live_enabled"] and state["disable_after_flat"]
    if action == "halt":
        assert not state["halted"] and state["last_error"] is None


def test_old_halt_is_not_implicitly_migrated_or_reactivated():
    x, c, state, saved, now = active_controller()
    state.update(halted=True, entries_paused=True, last_error="Position refresh failed; exchange stop remains in place")
    state.pop("api_outage")
    observe(c, state, now + 10000)
    assert state["halted"] and state["entries_paused"] and not x.posts


def test_activate_and_resume_cannot_bypass_api_gate():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    c.pause(state, now)
    c.resume(state, now)
    assert state["api_outage"] and not state["entries_paused"]
    with pytest.raises(ValueError, match="API recovery"):
        c.activate(state, readiness(signal(now), config(), context(now), now), now, CONFIRMATION)
    assert state["api_outage"]


@pytest.mark.parametrize("mutation", ["old_account", "future_account", "old_market", "permission", "instrument", "signal"])
def test_incomplete_readiness_never_clears_outage(mutation):
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    when = now + 10000
    ctx = context(when)
    sig = signal(when)
    if mutation == "old_account": ctx["account"]["fetched_at"] = now
    if mutation == "future_account": ctx["account"]["fetched_at"] = when + 1
    if mutation == "old_market": ctx["market"]["received_at"] = when - 16000
    if mutation == "permission": ctx["account"]["api_can_trade"] = False
    if mutation == "instrument": ctx["instrument"]["status"] = "Settling"
    if mutation == "signal": sig["ready"] = False
    c.tick(state, sig, config(), ctx, when)
    assert state["api_outage"]["recovery_observations"] == 0 and not x.posts


def test_unrelated_position_in_new_direct_snapshot_causes_manual_halt():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    x.position_rows = [{"symbol": "BTCUSDT", "side": "Buy", "positionIdx": 0, "size": "1"}]
    observe(c, state, now + 5000)
    assert state["halted"] and state["api_outage"] and not x.posts


def test_unrelated_order_in_new_direct_snapshot_causes_manual_halt():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    x.order_rows = [{"symbol": "ETHUSDT", "side": "Buy", "qty": "1", "orderId": "manual", "orderStatus": "New"}]
    observe(c, state, now + 5000)
    assert state["halted"] and state["api_outage"] and not x.posts


def test_cached_account_lag_waits_without_inventing_manual_halt():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    ctx = context(now + 5000)
    ctx["account"]["positions"] = [{"symbol": "ETHUSDT", "side": "Buy", "positionIdx": 0, "size": "1"}]
    observe(c, state, now + 5000, ctx=ctx)
    assert not state["halted"] and state["api_outage"]["recovery_observations"] == 0
    observe(c, state, now + 8000)
    observe(c, state, now + 11000)
    assert state["api_outage"] is None


def test_owned_position_remains_managed_and_stop_is_verified_during_recovery():
    x, c, state, saved, now, cfg = owned()
    now += 3000
    x.position_failure = temporary()
    observe(c, state, now, cfg)
    assert not state["halted"] and state["position"] and state["api_outage"]
    with patch.object(x, "positions", wraps=x.positions) as calls:
        observe(c, state, now + 1000, cfg)
        assert calls.call_count == 0
    x.position_failure = None
    for elapsed in (5000, 8000):
        ctx = context(now + elapsed)
        ctx["account"]["positions"] = copy.deepcopy(x.position_rows)
        observe(c, state, now + elapsed, cfg, ctx)
    assert state["api_outage"] is None and state["position"]["protected"] and len(x.posts) == 1


def test_unknown_protection_is_manual_even_after_network_recovery():
    x, c, state, saved, now, cfg = owned()
    fail(c, state, now + 3000)
    x.position_rows[0].pop("stopLoss")
    ctx = context(now + 8000)
    ctx["account"]["positions"] = copy.deepcopy(x.position_rows)
    observe(c, state, now + 8000, cfg, ctx)
    assert state["halted"] and state["api_outage"] and not x.stop_posts


def test_pending_read_outage_reconciles_same_intent_without_duplicate_or_permanent_halt():
    x, c, state, saved, now, cfg = entry()
    x.position_failure = temporary()
    observe(c, state, now + 1000, cfg)
    assert state["pending"] and state["api_outage"] and not state["halted"]
    x.position_failure = None
    x.order_result = {"orderStatus": "Cancelled", "cumExecQty": "0"}
    observe(c, state, now + 6000, cfg)
    assert state["pending"] is None and state["retry"] is None
    observe(c, state, now + 9000, cfg)
    assert state["api_outage"] is None and len(x.posts) == 1


def test_transient_preflight_failure_submits_nothing_and_does_not_halt():
    x, c, state, saved, now = active_controller()
    x.position_failure = temporary()
    observe(c, state, now)
    assert not x.posts and state["pending"] is None and state["api_outage"] and not state["halted"]


def test_not_submitted_cooldown_race_is_not_unknown_order():
    x, c, state, saved, now = active_controller()
    x.failure = temporary(http_status=403, retry_after=600, not_submitted=True)
    observe(c, state, now)
    assert state["pending"] is None and not state["halted"] and state["api_outage"]
    # Fake records attempted invocation; the real client guarantees no HTTP.
    assert len(x.posts) == 1


def test_real_uncertain_write_uses_order_recovery_independently_of_read_outages():
    x, c, state, saved, now = active_controller()
    x.failure = temporary(uncertain=True)
    observe(c, state, now)
    assert state["pending"]["status"] == "unknown" and state["order_recovery"]
    assert not state["halted"] and state["api_outage"] is None
    assert len(x.posts) == 1


def test_not_submitted_cancellation_race_keeps_original_order_and_can_retry_later():
    x, c, state, saved, now, cfg = entry()
    x.cancel_failure = temporary(http_status=403, retry_after=600, not_submitted=True)
    c._cancel_maker(state, now + 1, "maker_deadline")
    assert not state["pending"].get("cancel_intent") and state["api_outage"] and not state["halted"]


def test_not_submitted_stop_repair_remains_manual_for_missing_stop_but_not_unknown_write():
    x, c, state, saved, now, cfg = owned()
    x.stop_failure = temporary(http_status=403, retry_after=600, not_submitted=True)
    c._repair_stop(state, now + 3000)
    assert state["protection_pending"] is None and not state["position"].get("protection_repair_attempted")
    assert state["halted"] and state["api_outage"]


def test_shared_client_cooldown_prevents_pending_cancellation_and_management_calls():
    x, c, state, saved, now, cfg = start_exit()
    x.request_cooldown_remaining = lambda: 100
    with patch.object(x, "positions", wraps=x.positions) as reads:
        observe(c, state, now + 901000, cfg)
        assert not reads.called
    assert not x.cancels and len(x.posts) == 2


def test_fill_timestamp_after_tick_start_is_recovered_and_old_bound_is_not_reused():
    x, c, state, saved, now = active_controller()
    pending = {"order_id": "entry-1", "order_link_id": "td-entry", "created_at": 1700000001000,
               "first_fill_observed_at": 1700000003000, "first_fill_at": 1700000001500,
               "first_fill_source": "order_creation_conservative"}
    x.execution_rows = [{"orderId": "entry-1", "orderLinkId": "td-entry", "symbol": "ETHUSDT",
                         "execType": "Trade", "execQty": "0.20", "execTime": "1700000003500"}]
    assert c._first_fill_time(pending, {}, 1700000003000) == (1700000001500, "order_creation_conservative")
    assert c._first_fill_time(pending, {}, 1700000033000) == (1700000003500, "execution")


@pytest.mark.parametrize("field,value", [("symbol", "BTCUSDT"), ("orderId", "other"), ("orderLinkId", "other"),
                                          ("execTime", "1700000000000"), ("execTime", "1700000100000"),
                                          ("execType", "Funding"), ("execQty", "0")])
def test_fill_timestamp_rejects_foreign_or_impossible_execution(field, value):
    x, c, state, saved, now = active_controller()
    pending = {"order_id": "entry-1", "order_link_id": "td-entry", "created_at": 1700000001000}
    row = {"orderId": "entry-1", "orderLinkId": "td-entry", "symbol": "ETHUSDT", "execType": "Trade",
           "execQty": "0.20", "execTime": "1700000003500"}
    row[field] = value
    x.execution_rows = [row]
    assert c._first_fill_time(pending, {}, 1700000033000)[1] == "order_creation_conservative"


def test_local_shared_cooldown_preserves_remaining_deadline_without_restarting_ten_minutes():
    x, c, state, saved, now = active_controller()
    fail(c, state, now, error=temporary(http_status=403, retry_after=47, not_submitted=True))
    assert state["api_outage"]["next_check_at"] == now + 47000


def test_market_snapshot_must_still_be_fresh_after_recovery_reads():
    x, c, state, saved, now = active_controller()
    fail(c, state, now)
    when = now + 30000
    ctx = context(when)
    ctx["market"]["received_at"] = when - 14000
    with patch("trenddesk.execution.time.monotonic", side_effect=[100, 104]):
        observe(c, state, when, ctx=ctx)
    assert state["api_outage"]["recovery_observations"] == 0


def test_owner_pause_cancellation_retries_after_local_cooldown_without_duplicate_submission():
    x, c, state, saved, now, cfg = entry()
    x.cancel_failure = temporary(http_status=403, retry_after=600, not_submitted=True)
    c.pause(state, now + 1000)
    assert state["entries_paused"] and not state["pending"].get("cancel_intent")
    x.cancel_failure = None
    x.order_result = {"orderStatus": "New", "cumExecQty": "0"}
    observe(c, state, now + 601000, cfg)
    assert state["pending"]["cancel_intent"]["status"] == "acknowledged"
    assert state["pending"]["cancel_intent"]["reason"] == "entries_paused"
    assert len(x.posts) == 1
    # One mock invocation was locally rejected; the second is the actual retry.
    assert len(x.cancels) == 2
