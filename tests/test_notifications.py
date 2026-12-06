"""Formatter checks use frozen evidence only; no network or exchange operations."""
from copy import deepcopy
from datetime import datetime, timezone
from html.parser import HTMLParser
import json

import pytest

from trenddesk.notifications import Notification, render_notification

NOW = int(datetime(2026, 11, 10, 8, 15, 30, tzinfo=timezone.utc).timestamp() * 1000)
ORIGIN = NOW // 14_400_000 * 14_400_000


def test_order_recovery_alert_and_resolution_explain_owner_action():
    context = flat_context()
    state = context["execution"]
    state["order_recovery"] = {"orders": {"test-order": {}}}
    checking = render_notification("order_reconciling", "Checking original order.", context,
                                   {"order_link_id": "test-order"}, NOW)
    assert "test-order" in checking.text and "checking Bybit automatically" in checking.text
    alert = render_notification("order_recovery_attention", "Unexplained quantity", context, timestamp=NOW)
    assert "Unexplained quantity" in alert.text and "Inspect the order" in alert.text
    state.update(order_recovery=None, entries_paused=True)
    resolved = render_notification("order_reconciled", "Verified", context, timestamp=NOW)
    assert "Order reconciled" in resolved.text and "New entries paused" in resolved.text


def test_transient_outage_explains_automatic_retry_without_claiming_verified_stop():
    context = example_context()
    context["execution"]["api_outage"] = {"sources": {"position": {"next_retry_at": NOW + 600000}}}
    card = render_notification("api_outage", "Read failed", context, timestamp=NOW)
    assert "Temporary API outage" in card.text
    assert "retries automatically" in card.text
    assert "Two fresh account and order checks" in card.text
    assert "cannot be verified during the outage" in card.text
    assert "Stop verified" not in card.text


@pytest.mark.parametrize("halted,paused", [(True, True), (False, True), (False, False)])
def test_api_recovery_notification_respects_owner_and_manual_blocks(halted, paused):
    context = example_context()
    context["execution"].update(halted=halted, entries_paused=paused, position=None)
    card = render_notification("api_recovered", "Recovered", context, timestamp=NOW)
    assert "Two fresh account and order checks passed" in card.text
    assert "manual-review blocks remain in effect" in card.text
    if halted:
        assert "Blocked · review required" in card.text
    elif paused:
        assert "New entries paused" in card.text
    else:
        assert "next normal 4h decision" in card.text


def example_context():
    return {
        "now_ms": NOW,
        "protection_verified": True,
        "execution": {
            "live_enabled": True, "entries_paused": False, "halted": False,
            "next_entry_after": ORIGIN + 14_400_000,
            "position": {
                "symbol": "ETHUSDT", "direction": "SHORT", "side": "Sell",
                "quantity": "0.13", "entry_price": 2114.75, "stop": "2204.95",
                "actual_price_risk": 11.726, "protected": True,
                "entry_time": NOW - 60_000, "entry_time_source": "order_creation_conservative",
                "deadline": NOW - 60_000 + 259_200_000,
                "deadline_conservative": True, "hold_clock": "fill_time",
                "exit_order_mode": "maker_then_market", "exit_maker_wait_seconds": 900,
                "exit_maker_deadline": NOW - 60_000 + 260_100_000,
                "order_link_id": "fixture-owned-order",
            },
            "pending": None, "retry": None, "retry_cancelled": None,
        },
        "account": {"equity": 118.12, "unrealised_pnl": -0.31, "fetched_at": NOW - 5000,
                    "positions": [{"symbol": "ETHUSDT", "size": "0.13", "side": "Sell"}]},
        "signal": {"direction": "SHORT", "ready": True},
        "config": {"version": 3, "risk_fraction": .10, "notional_cap": 20,
                   "entry_order_mode": "maker", "maker_wait_seconds": 3600,
                   "retry_enabled": True, "retry_interval_minutes": 15,
                   "retry_direction_mode": "cancel_on_change", "stop_anchor_mode": "eth_1m",
                   "hold_clock": "fill_time", "hold_minutes": 4320,
                   "ema_span": 72, "momentum_bars": 24, "atr_period": 24, "atr_multiple": 3.,
                   "exit_order_mode": "maker_then_market", "exit_maker_wait_seconds": 900,
                   "stop_order_mode": "market", "fee_rate": .00055, "slippage": .0002},
        "health": {"market": {"status": "connected"}, "account": {"status": "connected"}},
    }


def flat_context():
    context = example_context()
    context["execution"]["position"] = None
    context["account"]["positions"] = []
    return context


def pending_entry():
    return {"kind": "entry", "status": "acknowledged", "entry_order_mode": "maker",
            "expires_at": NOW + 3_600_000, "signal_time": ORIGIN,
            "proposal": {"direction": "SHORT", "quantity": "0.13", "limit_price": "2114.75", "stop": "2204.95"},
            "params": {"qty": "0.13", "price": "2114.75", "stopLoss": "2204.95"}}


class TelegramHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        assert tag in {"b", "i", "code"}
        assert not attrs
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack.pop() == tag

    def handle_data(self, value):
        self.text.append(value)

    def validate(self, value):
        self.feed(value)
        self.close()
        assert not self.stack


def test_realistic_opened_position_has_prices_risk_and_msk_next_step():
    context = example_context()
    notice = render_notification("position_opened", "Fill and fixed stop confirmed", context)
    assert isinstance(notice, Notification)
    assert "SHORT ETHUSDT" in notice.text
    assert "0.13 ETH" in notice.text
    assert "2,114.75 USDT" in notice.text
    assert "2,204.95 USDT" in notice.text
    assert "11.73 USDT" in notice.text
    assert "fees and gaps excluded" in notice.text
    assert "Conservative exit deadline" in notice.text
    assert "13 Nov 2026 · 11:14:30 MSK" in notice.text
    assert "10 Nov 2026 · 11:15 MSK" in notice.text
    assert "maker for 15 min" in notice.text
    assert "<b>Next:</b>" in notice.text
    assert not notice.silent
    TelegramHTML().validate(notice.text)


def test_render_is_pure_and_deterministic():
    context = example_context()
    details = {"quantity": "0.13", "entry_price": 2114.75, "stop": "2204.95"}
    original, original_details = deepcopy(context), deepcopy(details)
    first = render_notification("position_opened", "confirmed", context, details)
    assert render_notification("position_opened", "confirmed", context, details) == first
    assert context == original and details == original_details


@pytest.mark.parametrize("kind", ["activation", "control", "neutral_signal", "maker_cancel_acknowledged",
                                  "fill_time_unconfirmed", "retry_skipped", "notification", "unknown_event"])
def test_journal_only_events_are_suppressed(kind):
    assert render_notification(kind, "internal detail", example_context()) is None


@pytest.mark.parametrize("action,title", [("enable_live", "Live trading enabled"), ("pause", "New entries paused"),
                                         ("resume", "New entries resumed"), ("disable_live", "Live entries disabled")])
def test_owner_controls_have_one_human_message(action, title):
    context = flat_context()
    context["execution"]["entries_paused"] = action in {"pause", "disable_live"}
    context["execution"]["live_enabled"] = action != "disable_live"
    notice = render_notification("user_control", f"Owner control: {action}", context)
    assert title in notice.text
    assert "Configuration: v3" in notice.text
    assert "118.12 USDT" in notice.text
    assert "MSK" in notice.text
    assert not notice.silent


def test_pause_with_position_describes_management_not_unverified_protection():
    context = example_context()
    context["protection_verified"] = None
    notice = render_notification("user_control", "", context, {"action": "pause"})
    assert "keeps its stop and planned-exit management" in notice.text
    assert "Stop status is unknown" in notice.text
    assert "Stop verified:" not in notice.text


def test_order_acknowledgement_is_not_a_fill_confirmation():
    context = flat_context()
    context["execution"]["pending"] = pending_entry()
    notice = render_notification("order_acknowledged", "Order acknowledged", context)
    assert "Entry order accepted" in notice.text
    assert "this is not a fill confirmation" in notice.text
    assert "SHORT ETHUSDT" in notice.text and "opening 0.13 ETH" in notice.text
    assert "post-only maker" in notice.text and "2,114.75 USDT" in notice.text
    assert "12:15:30 MSK" in notice.text
    assert "protection is verified after a fill" in notice.text
    assert "Position opened" not in notice.text


def test_market_exit_acknowledgement_identifies_closing_long_position():
    context = example_context()
    context["execution"]["position"]["direction"] = "LONG"
    context["execution"]["pending"] = {"kind": "exit", "exit_order_mode": "market", "params": {"qty": "0.07", "side": "Sell"}}
    notice = render_notification("order_acknowledged", "acknowledged", context)
    assert "Exit order accepted" in notice.text
    assert "LONG ETHUSDT" in notice.text and "closing 0.07 ETH" in notice.text
    assert "market / taker" in notice.text
    assert "not a fill confirmation" in notice.text


@pytest.mark.parametrize("kind", ["heartbeat", "service_ready", "service_recovered", "notification_update", "error"])
def test_saved_protection_flag_is_not_current_status_proof(kind):
    context = example_context()
    context.pop("protection_verified")
    notice = render_notification(kind, "Readiness issue", context)
    assert notice is not None
    assert "Stop status is unknown" in notice.text
    assert "Stop verified:" not in notice.text


def test_false_protection_proof_requires_inspection():
    context = example_context()
    context["protection_verified"] = False
    notice = render_notification("heartbeat", "", context)
    assert "Expected stop is not verified" in notice.text
    assert "Inspect the ETH position and protective stop on Bybit now" in notice.text


def test_opened_event_explicit_protection_can_override_older_account_snapshot():
    context = example_context()
    context["protection_verified"] = None
    notice = render_notification("position_opened", "Fill and fixed stop confirmed", context)
    assert "Stop verified:" in notice.text
    context["execution"]["position"]["protected"] = None
    notice = render_notification("position_opened", "", context)
    assert "Stop status is unknown" in notice.text
    assert "Inspect the ETH position" in notice.text


def test_known_zero_values_are_not_confused_with_missing_data():
    context = flat_context()
    context["account"].update(equity=0, unrealised_pnl=0)
    notice = render_notification("notification_update", "", context)
    assert "0.00 USDT" in notice.text
    assert "no open USDT-linear position" in notice.text
    missing = render_notification("notification_update", "", {"now_ms": NOW})
    assert "unknown USDT" in missing.text
    assert "0.00 USDT" not in missing.text
    assert "no open" not in missing.text
    assert "Stop verified" not in missing.text


def test_stale_equity_has_observation_time_and_cannot_prove_flat():
    context = flat_context()
    context["account"]["fetched_at"] = NOW - 120_000
    notice = render_notification("notification_update", "", context)
    assert "Last observed equity" in notice.text
    assert "as of 10 Nov 2026 · 11:13 MSK" in notice.text
    assert "not recently verified" in notice.text
    assert "no open USDT-linear position" not in notice.text


def test_heartbeat_is_quiet_and_disabled_heartbeat_is_suppressed():
    context = example_context()
    assert render_notification("heartbeat", "", context).silent
    context["execution"]["live_enabled"] = False
    assert render_notification("heartbeat", "", context) is not None
    context["execution"]["position"] = None
    assert render_notification("heartbeat", "", context) is None


def test_closed_trade_has_no_invented_pnl_or_stop_reason():
    context = flat_context()
    trade = example_context()["execution"]["position"]
    notice = render_notification("position_closed", "Exchange position is flat", context,
                                 {"trade": trade, "reason": "exchange_exit", "realized_pnl": 9.99})
    assert "confirmed flat" in notice.text
    assert "SHORT ETHUSDT" in notice.text
    assert "pending exchange reconciliation" in notice.text
    assert "not confirmed" in notice.text
    assert "9.99" not in notice.text
    assert "Stop hit" not in notice.text
    assert "stopped out" not in notice.text.lower()


def test_later_exchange_confirmed_result_has_net_pnl_and_fees():
    context = flat_context()
    details = {"trade": example_context()["execution"]["position"], "pnl_confirmed": True,
               "realized_pnl": -2.4637, "fees": .125, "exit_price": 2132.7, "reason": "timeout"}
    notice = render_notification("trade_result_confirmed", "", context, details)
    assert "Trade result confirmed" in notice.text
    assert "Net realized P&amp;L (Bybit): <b>-2.46 USDT</b>" in notice.text
    assert "2,132.70 USDT" in notice.text and "fees: 0.12 USDT" in notice.text
    assert "planned holding-period close" in notice.text
    assert "pending exchange reconciliation" not in notice.text
    assert render_notification("trade_result_confirmed", "", context, {"realized_pnl": 1}) is None


def test_confirmed_zero_pnl_is_not_pending():
    notice = render_notification("position_closed", "", flat_context(),
                                 {"pnl_confirmed": True, "realized_pnl": 0, "fees": 0, "exit_price": 2114.75})
    assert "<b>0.00 USDT</b>" in notice.text
    assert "pending exchange reconciliation" not in notice.text


def test_closed_trade_fallback_requires_matching_event_time():
    context = flat_context()
    trade = {**example_context()["execution"]["position"], "exit_confirmed_at": NOW - 1}
    context["execution"]["closed_trades"] = [trade]
    notice = render_notification("position_closed", "", context)
    assert "2,114.75" not in notice.text
    trade["exit_confirmed_at"] = NOW
    assert "2,114.75" in render_notification("position_closed", "", context).text


@pytest.mark.parametrize("reason,phrase", [("maker_deadline", "expired without a fill"),
                                            ("owner_pause", "new entries were paused"),
                                            ("owner_disable", "live entries were disabled"),
                                            ("btc_signal_changed", "BTC signal changed")])
def test_resolved_pending_entry_preserves_cancel_reason(reason, phrase):
    pending = pending_entry()
    pending["cancel_intent"] = {"reason": reason}
    notice = render_notification("entry_unfilled", "", flat_context(), {"pending": pending})
    assert phrase in notice.text
    assert notice.silent


def test_unfilled_entry_retry_timing_uses_real_missed_slot():
    context = flat_context()
    context["execution"]["retry"] = {"signal_time": ORIGIN, "original_direction": "SHORT", "missed_at": NOW,
                                      "last_decision_time": NOW - 900_000}
    notice = render_notification("entry_unfilled", "", context)
    assert "11:30 MSK" in notice.text
    assert "valid signal and fresh risk checks" in notice.text


def test_ended_retry_sequence_explains_flip_and_no_same_direction_recovery():
    context = flat_context()
    context["execution"]["pending"] = pending_entry()
    context["execution"]["retry_cancelled"] = {"signal_time": ORIGIN, "direction": "NEUTRAL", "cancelled_at": NOW}
    notice = render_notification("retry_sequence_ended", "", context,
                                 {"original_direction": "SHORT", "direction": "NEUTRAL"})
    assert "SHORT → NEUTRAL" in notice.text
    assert "cannot enter the opposite direction or restart" in notice.text
    assert "being cancelled" in notice.text
    assert "15:00 MSK" in notice.text


def test_entry_skip_translates_three_reasons_and_retains_extra_count():
    details = {"reasons": ["Full research quantity plus estimated fees must fit margin with a 2% collateral reserve",
                           "Account data must be less than 60 seconds old", "Current best bid and ask must be valid",
                           "Another condition"]}
    notice = render_notification("entry_skipped", "", flat_context(), details)
    assert "Free USDT margin is too small" in notice.text
    assert "Account data is stale" in notice.text
    assert "current bid/ask" in notice.text
    assert "1 more checks" in notice.text
    assert "Another condition" not in notice.text
    assert notice.silent


def test_error_has_action_without_claiming_unknown_stop_active():
    context = example_context()
    context["protection_verified"] = None
    context["execution"]["halted"] = True
    context["execution"]["pending"] = pending_entry()
    notice = render_notification("error", "Order outcome is uncertain", context)
    assert "Blocked · review required" in notice.text
    assert "Do not assume it failed or submit a duplicate" in notice.text
    assert "Open Bybit now" in notice.text
    assert "Stop status is unknown" in notice.text
    assert not notice.silent


def test_stop_repair_ack_does_not_claim_protection():
    notice = render_notification("protection_acknowledged", "", example_context())
    assert "has not yet been verified" in notice.text
    assert "acknowledgement alone is not protection" in notice.text
    assert "Stop verified:" not in notice.text


def test_exact_fill_timestamp_update_is_quiet_and_precise():
    notice = render_notification("fill_time_confirmed", "", example_context(),
                                 {"entry_time": NOW, "deadline": NOW + 259_200_000})
    assert "10 Nov 2026 · 11:15:30 MSK" in notice.text
    assert "13 Nov 2026 · 11:15:30 MSK" in notice.text
    assert notice.silent


@pytest.mark.parametrize("kind", ["exit_maker_rejected", "exit_maker_terminal"])
def test_exit_maker_notice_reports_remaining_size_and_conditional_fallback(kind):
    notice = render_notification(kind, "", example_context(), {"remaining_quantity": "0.04"})
    assert "0.04 ETH" in notice.text
    assert "Market-fallback deadline" in notice.text
    assert "after fresh ownership checks" in notice.text
    assert notice.silent is (kind == "exit_maker_terminal")


def test_configuration_changes_show_actual_changes_not_only_risk():
    context = example_context()
    before = deepcopy(context["config"])
    after = {**before, "atr_period": 36, "maker_wait_seconds": 1800, "version": 4}
    context["config"] = after
    notice = render_notification("configuration", "", context, {"before": before, "after": after})
    assert "ETH ATR (4h bars): 24 → <b>36</b>" in notice.text
    assert "Maker entry wait: 60 min → <b>30 min</b>" in notice.text
    assert "Planned stop risk:" not in notice.text
    assert "New entries are paused" in notice.text


def test_configuration_diffs_are_bounded_to_six_changes():
    context = example_context()
    before = {key: None for key in context["config"]}
    notice = render_notification("configuration", "", context, {"before": before, "after": context["config"]})
    assert notice.text.count("• ") == 6
    assert "more changed parameters" in notice.text


def test_preview_describes_current_state_without_executing_anything():
    notice = render_notification("notification_update", "", example_context())
    assert "Current snapshot only" in notice.text
    assert "does not submit orders or change trading settings" in notice.text
    assert "Account unrealized P&amp;L" in notice.text


def test_html_is_escaped_and_secret_fields_never_rendered():
    context = example_context()
    context.update(api_key="context-secret", password="context-password")
    message = '<script>alert("x")</script> API_KEY="actual-api-secret" password=actual-password https://api.telegram.org/bot123456:actual-token/sendMessage Authorization: Bearer real-bearer'
    notice = render_notification("error", message, context)
    assert "&lt;script&gt;" in notice.text and "<script>" not in notice.text
    for secret in ("context-secret", "context-password", "actual-api-secret", "actual-password", "actual-token", "real-bearer"):
        assert secret not in notice.text
    assert "[redacted]" in notice.text
    TelegramHTML().validate(notice.text)


def test_long_unicode_content_stays_within_telegram_limit_without_breaking_html():
    details = {"reasons": ["<&>😀" * 2000] * 100}
    notice = render_notification("entry_skipped", "", example_context(), details)
    assert len(notice.text.encode("utf-16-le")) // 2 <= 4000
    assert "<b>Next:</b>" in notice.text and "MSK" in notice.text
    TelegramHTML().validate(notice.text)


@pytest.mark.parametrize("value", [None, True, False, "NaN", "Infinity", "", [], {}, float("nan")])
def test_invalid_account_numbers_stay_unknown(value):
    context = flat_context()
    context["account"]["equity"] = value
    notice = render_notification("notification_update", "", context)
    assert "unknown USDT" in notice.text
    assert "0.00 USDT" not in notice.text


def test_malformed_direction_and_unpaired_surrogate_do_not_break_formatter():
    context = example_context()
    context["execution"]["position"]["direction"] = ["invalid"]
    context["signal"]["direction"] = {}
    notice = render_notification("error", "bad UTF \ud800 and <tag>", context)
    assert "direction unknown" in notice.text
    TelegramHTML().validate(notice.text)
    assert render_notification("notification_update", "", context)


def test_missing_timestamp_does_not_consult_wall_clock():
    notice = render_notification("notification_update", "", {})
    assert notice.text.endswith("time unknown")


def test_explicit_event_timestamp_wins_over_context_time():
    notice = render_notification("service_start", "", example_context(), timestamp=NOW - 3600_000)
    assert notice.text.endswith("10 Nov 2026 · 10:15 MSK")


def test_stop_price_missing_cannot_generate_no_action_needed_message():
    context = example_context()
    context["execution"]["position"].pop("stop")
    notice = render_notification("position_opened", "", context)
    assert "No action needed" not in notice.text
    assert "Inspect the ETH position" in notice.text


def test_repair_event_missing_protection_evidence_stays_unverified():
    context = example_context()
    context["protection_verified"] = None
    context["execution"]["position"].pop("protected")
    notice = render_notification("protection_repaired", "", context)
    assert "Protective stop verified" not in notice.text
    assert "Stop status is unknown" in notice.text


def test_off_but_pending_order_heartbeat_is_quiet_and_not_suppressed():
    context = flat_context()
    context["execution"].update(live_enabled=False, pending=pending_entry())
    notice = render_notification("heartbeat", "", context)
    assert notice is not None and notice.silent
    assert "Live entries off" in notice.text
