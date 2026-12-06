"""Notification routing is exercised without network, credentials or live orders."""
from copy import deepcopy
import hashlib
import json
import queue

import pytest

from trenddesk.execution import CONFIRMATION
from trenddesk.notifications import Notification
from trenddesk.runtime import Runtime
from trenddesk.settings import Settings
from trenddesk.strategy import FOUR_HOURS_MS


NOW = 1794300000000


class NoNetwork:
    def get(self, *args, **kwargs):
        raise AssertionError("Notification tests cannot call the exchange")

    def positions(self, *args, **kwargs):
        raise AssertionError("Notification tests cannot refresh positions")

    def place_order(self, *args, **kwargs):
        raise AssertionError("Notification tests cannot place orders")

    def cancel_order(self, *args, **kwargs):
        raise AssertionError("Notification tests cannot cancel orders")


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr("trenddesk.runtime.now_ms", lambda: NOW)
    service = Runtime(Settings(tmp_path, "https://trend.invalid", "", worker_enabled=False,
                               telegram_token="test-only-token", telegram_chat="test-only-chat"), client=NoNetwork())
    service.account = {"connected": True, "equity": 118, "fetched_at": NOW, "positions": [], "orders": []}
    yield service
    service.store.close()


def drain(service):
    items = []
    while True:
        try:
            items.append(service.notifier.queue.get_nowait())
            service.notifier.queue.task_done()
        except queue.Empty:
            return items


def event(kind, *, seq=1, timestamp=NOW, **details):
    return {"id": seq, "timestamp": timestamp, "kind": kind,
            "message": "Recorded event", "level": "info", **details}


def capture_renderer(monkeypatch):
    calls = []
    def render(kind, message, context, details=None, timestamp=None):
        calls.append({"kind": kind, "message": message, "context": deepcopy(context),
                      "details": deepcopy(details), "timestamp": timestamp})
        return Notification("recorded " + kind)
    monkeypatch.setattr("trenddesk.runtime.render_notification", render)
    return calls


def owned():
    return {"order_link_id": "owned-entry", "symbol": "ETHUSDT", "side": "Sell", "direction": "SHORT",
            "quantity": ".13", "entry_price": 3000, "stop": "3200", "entry_time": NOW - 10000,
            "deadline": NOW + 4320 * 60000, "quantity_step": ".01", "tick_size": ".01", "protected": True,
            "exit_order_mode": "maker_then_market", "exit_maker_wait_seconds": 900}


def closed_trade():
    return {"id": "owned-entry", "direction": "LONG", "quantity": ".04", "initial_quantity": ".04",
            "entry_price": 3000, "entry_time": NOW - 10000, "exit_confirmed_at": NOW, "exit_reason": "timeout",
            "exit_order_id": "taker", "exit_orders": [
                {"order_id": "maker", "filled_quantity": ".01"},
                {"order_id": "taker", "filled_quantity": ".03"}]}


def exchange_results():
    return [{"id": "maker", "quantity": .01, "exit_price": 3100, "fees": .1, "pnl": .9, "closed_at": NOW - 1000},
            {"id": "taker", "quantity": .03, "exit_price": 3200, "fees": .2, "pnl": 5.8, "closed_at": NOW}]


def record_close(service):
    state = deepcopy(service.execution)
    state.update(position=None, pending=None, closed_trades=[closed_trade()], events=[event("position_closed", reason="timeout")])
    service.persist_execution(state)
    return state


def test_repeated_persistence_and_restart_do_not_replay_execution_events(runtime, monkeypatch):
    calls = capture_renderer(monkeypatch)
    state = deepcopy(runtime.execution)
    state["events"] = [event("entry_skipped", reasons=["Unavailable market data"])]
    runtime.persist_execution(state)
    runtime.persist_execution(deepcopy(state))
    assert [call["kind"] for call in calls] == ["entry_skipped"]
    assert len(drain(runtime)) == 1
    restarted = Runtime(runtime.settings, client=NoNetwork())
    try:
        restarted.persist_execution(deepcopy(state))
        assert drain(restarted) == []
        assert len(calls) == 1
        assert restarted.execution == state
    finally:
        restarted.store.close()


def test_existing_pre_upgrade_event_digest_is_respected(runtime, monkeypatch):
    calls = capture_renderer(monkeypatch)
    old_event = event("position_opened", quantity=".13", entry_price=3000, stop="3200")
    digest = hashlib.sha256(json.dumps(old_event, sort_keys=True, default=str).encode()).hexdigest()
    runtime.store.event("position_opened", old_event["message"], "info", old_event, "execution:" + digest)
    state = deepcopy(runtime.execution)
    state.update(events=[old_event], position=owned())
    runtime.persist_execution(state)
    assert calls == [] and drain(runtime) == []


def test_resolved_order_preserves_previous_pending_context_despite_in_place_mutation(runtime, monkeypatch):
    calls = capture_renderer(monkeypatch)
    pending = {"kind": "entry", "entry_order_mode": "maker", "order_link_id": "entry-123",
               "proposal": {"quantity": ".13", "direction": "SHORT", "stop": "3200"},
               "cancel_intent": {"reason": "maker_deadline"}}
    runtime.execution["pending"] = deepcopy(pending)
    runtime.persist_execution(runtime.execution)
    runtime.execution["pending"] = None
    runtime.execution["events"].append(event("entry_unfilled"))
    runtime.persist_execution(runtime.execution)
    assert calls[-1]["context"]["execution"]["pending"] is None
    assert calls[-1]["details"]["pending"] == pending
    pending["proposal"]["quantity"] = "999"
    assert calls[-1]["details"]["pending"]["proposal"]["quantity"] == ".13"


def test_resolved_entry_notification_keeps_its_expiration_reason(runtime):
    runtime.execution["pending"] = {"kind": "entry", "entry_order_mode": "maker",
                                    "cancel_intent": {"reason": "maker_deadline"}}
    runtime.persist_execution(runtime.execution)
    runtime.execution["pending"] = None
    runtime.execution["events"].append(event("entry_unfilled"))
    runtime.persist_execution(runtime.execution)
    messages = drain(runtime)
    assert len(messages) == 1
    assert "expired without a fill" in messages[0].text


@pytest.mark.parametrize("action", ["pause", "resume", "disable_live", "enable_live"])
def test_owner_action_sends_one_message_with_controller_audit_events_preserved(runtime, monkeypatch, action):
    runtime.execution.update(live_enabled=action != "enable_live", entries_paused=action == "resume")
    monkeypatch.setattr(runtime.controller, "readiness", lambda *args: {"activation_ready": True, "checked_at": NOW})
    runtime.control(action, CONFIRMATION if action == "enable_live" else "", runtime.config["version"])
    messages = drain(runtime)
    assert len(messages) == 1
    assert isinstance(messages[0], Notification)
    assert "MSK" in messages[0].text
    kinds = [row["type"] for row in runtime.store.events()]
    assert "user_control" in kinds
    assert ("activation" if action == "enable_live" else "control") in kinds


def test_configuration_change_sends_one_message_and_preserves_owned_contract(runtime):
    position = owned()
    runtime.execution.update(live_enabled=True, entries_paused=False, position=deepcopy(position))
    runtime.persist_execution(runtime.execution)
    runtime.update_config({"risk_fraction": .005}, runtime.config["version"])
    messages = drain(runtime)
    assert len(messages) == 1 and "Configuration updated" in messages[0].text
    assert runtime.execution["position"] == position
    assert runtime.execution["entries_paused"] is True
    assert {row["type"] for row in runtime.store.events()} >= {"configuration", "control"}


def test_accepted_order_and_confirmed_fill_remain_distinct_notifications(runtime):
    state = deepcopy(runtime.execution)
    state["pending"] = {"kind": "entry", "entry_order_mode": "maker", "expires_at": NOW + 3600000,
                        "proposal": {"direction": "SHORT", "quantity": ".13", "stop": "3200", "limit_price": "3000"}}
    state["events"] = [event("order_acknowledged")]
    runtime.persist_execution(state)
    acknowledged = drain(runtime)[0].text
    assert "not a fill confirmation" in acknowledged
    assert "Position opened" not in acknowledged
    state.update(pending=None, position=owned())
    state["events"].append(event("position_opened", seq=2, quantity=".13", entry_price=3000, stop="3200"))
    runtime.persist_execution(state)
    opened = drain(runtime)[0].text
    assert "Position opened" in opened and "SHORT ETHUSDT" in opened
    assert "Stop verified" in opened


@pytest.mark.parametrize("failure_at", ["formatter", "enqueue"])
def test_notification_failure_never_changes_execution_or_configuration(runtime, monkeypatch, failure_at):
    state = deepcopy(runtime.execution)
    state.update(live_enabled=True, entries_paused=False, position=owned(), events=[event("position_opened")])
    config = deepcopy(runtime.config)
    def fail(*args, **kwargs):
        raise RuntimeError("test-only-token private failure")
    if failure_at == "formatter":
        monkeypatch.setattr("trenddesk.runtime.render_notification", fail)
    else:
        monkeypatch.setattr(runtime.notifier, "send", fail)
    runtime.persist_execution(state)
    assert runtime.execution == state
    assert runtime.store.get("execution") == state
    assert runtime.config == config and runtime.fatal_error is None
    assert runtime.execution["entries_paused"] is False and runtime.execution["halted"] is False
    assert "test-only-token" not in json.dumps(runtime.store.events())


def test_closed_notification_uses_closed_trade_after_position_removed(runtime, monkeypatch):
    calls = capture_renderer(monkeypatch)
    runtime.store.set("exchange_trades", exchange_results())
    record_close(runtime)
    call = calls[-1]
    assert call["context"]["execution"]["position"] is None
    assert call["details"]["trade"] == closed_trade()
    assert call["details"]["pnl_confirmed"] is True
    assert call["details"]["realized_pnl"] == pytest.approx(6.7)
    assert call["details"]["fees"] == pytest.approx(.3)
    assert call["details"]["exit_price"] == 3175
    assert runtime.store.get("notification_trade:owned-entry") == {"awaiting_pnl": False}


def test_partial_result_waits_for_complete_legs_then_notifies_once_across_restart(runtime, monkeypatch):
    calls = capture_renderer(monkeypatch)
    runtime.store.set("exchange_trades", exchange_results()[:1])
    record_close(runtime)
    assert calls[-1]["details"]["pnl_confirmed"] is False
    assert calls[-1]["details"]["realized_pnl"] is None
    assert runtime.store.get("notification_trade:owned-entry")["awaiting_pnl"] is True
    runtime.notify_trade_results(exchange_results()[:1])
    assert len(calls) == 1
    runtime.notify_trade_results(exchange_results())
    runtime.notify_trade_results(exchange_results())
    assert [call["kind"] for call in calls] == ["position_closed", "trade_result_confirmed"]
    assert calls[-1]["details"]["realized_pnl"] == pytest.approx(6.7)
    assert runtime.store.get("notification_trade:owned-entry")["awaiting_pnl"] is False
    restarted = Runtime(runtime.settings, client=NoNetwork())
    try:
        restarted.notify_trade_results(exchange_results())
        assert len(calls) == 2 and drain(restarted) == []
    finally:
        restarted.store.close()


@pytest.mark.parametrize("queued", [False, True])
def test_results_only_follow_closures_that_were_queued(runtime, monkeypatch, queued):
    calls = capture_renderer(monkeypatch)
    runtime.notifier.enabled = queued
    record_close(runtime)
    marker = runtime.store.get("notification_trade:owned-entry")
    assert bool(marker) == queued
    runtime.notifier.enabled = True
    calls.clear()
    runtime.notify_trade_results(exchange_results())
    assert [call["kind"] for call in calls] == (["trade_result_confirmed"] if queued else [])


def test_failed_result_formatting_remains_eligible_for_later_notification(runtime, monkeypatch):
    record_close(runtime)
    drain(runtime)
    execution = deepcopy(runtime.execution)
    def broken(*args, **kwargs):
        raise RuntimeError("formatting failure")
    monkeypatch.setattr("trenddesk.runtime.render_notification", broken)
    runtime.notify_trade_results(exchange_results())
    assert runtime.store.get("notification_trade:owned-entry")["awaiting_pnl"] is True
    calls = capture_renderer(monkeypatch)
    runtime.notify_trade_results(exchange_results())
    assert calls[-1]["kind"] == "trade_result_confirmed"
    assert runtime.store.get("notification_trade:owned-entry")["awaiting_pnl"] is False
    assert runtime.execution == execution


def test_full_queue_does_not_mark_an_unsent_closure_or_result_as_notified(runtime):
    for _ in range(runtime.notifier.queue.maxsize):
        assert runtime.notifier.send(Notification("queued earlier")) is True
    record_close(runtime)
    assert runtime.store.get("notification_trade:owned-entry") is None
    assert runtime.notifier.status == "queue_full"
    # A previously announced close remains eligible if its result cannot queue.
    runtime.store.set("notification_trade:owned-entry", {"awaiting_pnl": True})
    runtime.notify_trade_results(exchange_results())
    assert runtime.store.get("notification_trade:owned-entry")["awaiting_pnl"] is True
    drain(runtime)
    runtime.notify_trade_results(exchange_results())
    assert runtime.store.get("notification_trade:owned-entry")["awaiting_pnl"] is False
    assert len(drain(runtime)) == 1


def test_old_owned_or_unrelated_exchange_trades_do_not_trigger_results(runtime, monkeypatch):
    calls = capture_renderer(monkeypatch)
    runtime.execution["closed_trades"] = [closed_trade()]
    runtime.notify_trade_results(exchange_results())
    assert calls == []


def test_notification_snapshot_is_detached_and_current_protection_requires_matching_exchange_evidence(runtime, monkeypatch):
    runtime.execution["position"] = owned()
    runtime.account["positions"] = [{"symbol": "ETHUSDT", "side": "Sell", "size": ".13", "positionIdx": 0,
                                     "avgPrice": "3000", "stopLoss": "3200"}]
    snapshot = runtime.notification_context()
    assert snapshot["protection_verified"] is True
    snapshot["execution"]["position"]["quantity"] = "999"
    snapshot["account"]["equity"] = 0
    snapshot["config"]["risk_fraction"] = 0
    assert runtime.execution["position"]["quantity"] == ".13"
    assert runtime.account["equity"] == 118 and runtime.config["risk_fraction"] == .1
    runtime.account["positions"][0]["stopLoss"] = "0"
    assert runtime.notification_context()["protection_verified"] is False
    monkeypatch.setattr("trenddesk.runtime.now_ms", lambda: NOW + 31000)
    assert runtime.notification_context()["protection_verified"] is None


def test_restart_notice_waits_for_data_and_is_sent_once_without_claiming_entry_resumed(runtime, monkeypatch):
    from test_runtime_recovery import OneIteration
    calls = capture_renderer(monkeypatch)
    runtime.execution.update(live_enabled=True, entries_paused=True)
    runtime.last_meta = NOW
    runtime.last_history = NOW // FOUR_HOURS_MS * FOUR_HOURS_MS
    runtime.last_heartbeat = 100
    monkeypatch.setattr("trenddesk.runtime.time.monotonic", lambda: 100)
    def tickers(path, params):
        assert path == "/v5/market/tickers"
        return {"result": {"category": "linear", "list": [{"symbol": params["symbol"], "lastPrice": "3000",
                                                                   "markPrice": "3000", "bid1Price": "2999.99", "ask1Price": "3000.01"}]}}
    monkeypatch.setattr(runtime.client, "get", tickers)
    monkeypatch.setattr(runtime, "refresh_account", lambda: deepcopy(runtime.account))
    monkeypatch.setattr(runtime, "refresh_entry_reference", lambda: None)
    monkeypatch.setattr(runtime, "refresh_forming_signal", lambda: None)
    assert calls == []
    for _ in range(2):
        runtime.stopping = OneIteration()
        runtime.run()
    assert [call["kind"] for call in calls] == ["service_ready"]
    assert calls[0]["context"]["execution"]["entries_paused"] is True
    assert runtime.execution["entries_paused"] is True


def test_data_outage_is_deduplicated_and_recovery_notice_does_not_resume_entries(runtime, monkeypatch):
    from test_runtime_recovery import OneIteration
    calls = capture_renderer(monkeypatch)
    runtime.execution.update(live_enabled=True, entries_paused=False)
    runtime.last_meta = NOW
    runtime.last_history = NOW // FOUR_HOURS_MS * FOUR_HOURS_MS
    runtime.last_heartbeat = 100
    runtime._startup_notice_sent = True
    monkeypatch.setattr("trenddesk.runtime.time.monotonic", lambda: 100)
    monkeypatch.setattr("trenddesk.runtime.time.time", lambda: NOW / 1000)
    def outage(*args, **kwargs):
        raise OSError("private transport details must not reach notification")
    monkeypatch.setattr(runtime.client, "get", outage)
    for _ in range(2):
        runtime.stopping = OneIteration()
        runtime.run()
    assert [call["kind"] for call in calls] == ["api_outage"]
    assert runtime.execution["entries_paused"] is False
    assert "private transport" not in str(calls)
    monkeypatch.setattr("trenddesk.runtime.now_ms", lambda: NOW + 6000)
    def tickers(path, params):
        return {"result": {"category": "linear", "list": [{"symbol": params["symbol"], "lastPrice": "3000",
                                                                   "markPrice": "3000", "bid1Price": "2999.99", "ask1Price": "3000.01"}]}}
    monkeypatch.setattr(runtime.client, "get", tickers)
    monkeypatch.setattr(runtime, "refresh_account", lambda: deepcopy(runtime.account))
    monkeypatch.setattr(runtime, "refresh_entry_reference", lambda: None)
    monkeypatch.setattr(runtime, "refresh_forming_signal", lambda: None)
    for _ in range(2):
        runtime.stopping = OneIteration()
        runtime.run()
    assert [call["kind"] for call in calls] == ["api_outage", "service_recovered"]
    assert calls[-1]["context"]["execution"]["entries_paused"] is False
    assert calls[-1]["details"]["outage_started_at"] == NOW
    assert runtime.execution["entries_paused"] is False


@pytest.mark.parametrize("has_position", [False, True])
def test_disabled_flat_heartbeat_is_silent_but_owned_position_still_reports(runtime, has_position):
    runtime.execution.update(live_enabled=False, position=owned() if has_position else None)
    sent = runtime.notify("heartbeat")
    assert sent is has_position
    messages = drain(runtime)
    assert len(messages) == int(has_position)
    if has_position:
        assert "SHORT ETHUSDT" in messages[0].text
