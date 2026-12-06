"""Pure Telegram HTML rendering; this module never sends messages or reads state.

Runtime supplies event-time evidence. A stale saved ``position.protected`` flag
is not proof of current protection for status messages: those require the
runtime's explicit ``protection_verified`` flag. Numeric unknowns stay unknown.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html import escape
import re
from typing import Any
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Notification:
    text: str
    silent: bool = False


_MSK = ZoneInfo("Europe/Moscow")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_FOUR_HOURS = 14_400_000
_MAX_UTF16 = 4000
_SUPPRESSED = {"activation", "control", "neutral_signal", "maker_cancel_acknowledged",
               "fill_time_unconfirmed", "retry_skipped", "notification"}
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:x-bapi-api-key|x-bapi-sign|api[_ -]?(?:key|secret)|password|passwd|"
    r"token|authorization|signature|secret)\b[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
_BOT_TOKEN = re.compile(r"(?i)(/bot)\d{3,}:[A-Za-z0-9_-]+")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        result = Decimal(str(value)) if not isinstance(value, str) or len(value) <= 128 else Decimal("NaN")
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _format(value: Any, places: int = 2, *, signed: bool = False, trim: bool = False) -> str:
    number = _number(value)
    if number is None:
        return "unknown"
    if number.copy_abs() >= Decimal("1e14"):
        result = f"{number:.2E}"
    else:
        result = f"{number:,.{places}f}"
        if trim:
            result = result.rstrip("0").rstrip(".") if "." in result else result
    return "+" + result if signed and number > 0 else result


def _plain(value: Any, limit: int = 300) -> str:
    if not isinstance(value, str):
        return ""
    # Values from exception messages are untrusted. Never copy arbitrary state
    # dictionaries, credentials, raw request headers, or tokens into alerts.
    value = _BOT_TOKEN.sub(r"\1[redacted]", value)
    value = _BEARER.sub("Bearer [redacted]", value)
    value = _SECRET_ASSIGNMENT.sub(r"\1[redacted]", value)
    value = " ".join(value.encode("utf-8", "replace").decode("utf-8").split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _html(value: Any, limit: int = 300) -> str:
    return escape(_plain(value, limit), quote=False)


def _timestamp(value: Any) -> int | None:
    value = _number(value)
    if value is None or value < 0 or value > Decimal("253402290000000"):
        return None
    return int(value)


def _when(value: Any, *, seconds: bool = False) -> str:
    stamp = _timestamp(value)
    if stamp is None:
        return "time unknown"
    try:
        dt = datetime.fromtimestamp(stamp / 1000, timezone.utc).astimezone(_MSK)
        clock = dt.strftime("%H:%M:%S" if seconds else "%H:%M")
        return f"{dt.day:02d} {_MONTHS[dt.month - 1]} {dt.year} · {clock} MSK"
    except (ValueError, OverflowError, OSError):
        return "time unknown"


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _card(title: str, lines: list[str], action: str, stamp: int | None, *, silent: bool = False) -> Notification:
    header = f"<b>{title}</b>"
    footer = f"\n\n<b>Next:</b> {action}\n\n{_when(stamp)}"
    body = header
    for line in lines:
        candidate = body + "\n" + line
        if _units(candidate + footer) > _MAX_UTF16:
            body += "\nMore detail is available in TrendDesk."
            break
        body = candidate
    # Every dynamic value is bounded before HTML escaping. Dropping whole lines
    # also preserves complete HTML tags/entities if an unusually large input arrives.
    while _units(body + footer) > _MAX_UTF16 and "\n" in body:
        body = body.rsplit("\n", 1)[0]
    return Notification(body + footer, silent)


def _direction(row: dict) -> str:
    direction = row.get("direction") or row.get("side")
    return {"Buy": "LONG", "Sell": "SHORT", "LONG": "LONG", "SHORT": "SHORT"}.get(direction, "direction unknown") if isinstance(direction, str) else "direction unknown"


def _mode(execution: dict) -> str:
    if _mapping(execution.get("api_outage")).get("execution_hold"):
        return "Account verification · automatic recovery"
    if execution.get("halted") is True:
        return "Blocked · review required"
    if execution.get("order_recovery"):
        return "Verifying original order · new entries on hold"
    if execution.get("api_outage"):
        return "API recovery · new entries blocked"
    if execution.get("live_enabled") is False:
        return "Live entries off"
    if execution.get("live_enabled") is True:
        if execution.get("entries_paused") is True:
            return "New entries paused"
        if execution.get("entries_paused") is False:
            return "Live entries enabled"
    return "Entry status unknown"


def _protection(context: dict, position: dict, *, event_confirmed: bool = False) -> str:
    proof = context.get("protection_verified")
    if event_confirmed and isinstance(position.get("protected"), bool):
        proof = position["protected"]
    stop = _number(position.get("stop"))
    if position.get("stop_state_unknown") is True:
        proof = None
    if proof is True and stop is not None and stop > 0:
        return f"Stop verified: <b>{_format(stop)} USDT</b> · market / LastPrice"
    if proof is False:
        return "⚠️ Expected stop is not verified. Inspect Bybit."
    return "Stop status is unknown; verify it on Bybit."


def _account_line(context: dict, stamp: int | None) -> str:
    account = _mapping(context.get("account"))
    fetched = _timestamp(account.get("fetched_at"))
    fresh = stamp is not None and fetched is not None and 0 <= stamp - fetched <= 60_000
    label = "Equity" if fresh else "Last observed equity"
    return f"{label}: <b>{_format(account.get('equity'))} USDT</b>" + (f" · as of {_when(fetched)}" if not fresh and fetched is not None else "")


def _position_lines(context: dict, stamp: int | None, *, event_confirmed: bool = False) -> list[str]:
    execution, account = _mapping(context.get("execution")), _mapping(context.get("account"))
    position = _mapping(execution.get("position"))
    if position:
        lines = [f"<b>{_direction(position)} ETHUSDT</b> · {_format(position.get('quantity'), 8, trim=True)} ETH",
                 f"Entry: {_format(position.get('entry_price'))} USDT",
                 _protection(context, position, event_confirmed=event_confirmed)]
        if _number(account.get("unrealised_pnl")) is not None:
            lines.append(f"Account unrealized P&amp;L, last snapshot: {_format(account['unrealised_pnl'], signed=True)} USDT")
        lines.extend(_deadline_lines(position))
        return lines
    positions = account.get("positions")
    fetched = _timestamp(account.get("fetched_at"))
    fresh = stamp is not None and fetched is not None and 0 <= stamp - fetched <= 60_000
    if fresh and isinstance(positions, list):
        sizes = [_number(row.get("size")) if isinstance(row, dict) else None for row in positions]
        if all(size is not None and size >= 0 for size in sizes):
            if any(size > 0 for size in sizes):
                return ["An exchange position is open outside this tracked strategy position. Inspect Bybit."]
            return ["Exchange snapshot: no open USDT-linear position."]
    return ["Exchange position status is not recently verified."]


def _deadline_lines(position: dict) -> list[str]:
    deadline = position.get("deadline")
    prefix = "Conservative exit deadline" if position.get("deadline_conservative") is True else "Planned exit starts"
    lines = [f"{prefix}: <b>{_when(deadline, seconds=True)}</b>"]
    if position.get("deadline_conservative") is True:
        lines.append("This conservative deadline may precede the full holding period; check the recorded fill-time evidence.")
    if position.get("exit_order_mode") == "maker_then_market":
        wait = _number(position.get("exit_maker_wait_seconds"))
        duration = _format(wait / 60, 2, trim=True) if wait is not None else "unknown"
        lines.append(f"Exit: maker for {duration} min, then market for the verified remainder.")
    elif position.get("exit_order_mode") == "market":
        lines.append("Exit: market order at the planned deadline.")
    else:
        lines.append("Exit policy is unavailable in this snapshot.")
    return lines


def _next_step(context: dict, stamp: int | None) -> str:
    state, cfg = _mapping(context.get("execution")), _mapping(context.get("config"))
    if _mapping(state.get("api_outage")).get("execution_hold"):
        return "TrendDesk keeps checking the account. Once the account and execution checks pass, entries can resume on schedule."
    if state.get("halted") is True:
        return "Inspect the position, orders and stop in Bybit; review the error in TrendDesk before enabling new entries."
    if state.get("order_recovery"):
        return "TrendDesk is checking Bybit automatically. Position management continues."
    if state.get("api_outage"):
        return "The bot retries automatically. Two fresh account and order checks must pass before new entries become eligible. Owner pauses and manual-review blocks stay in effect."
    if state.get("position") and context.get("protection_verified") is False:
        return "Inspect the ETH position and protective stop on Bybit now; review the details in TrendDesk."
    if state.get("position") or state.get("pending"):
        return "The bot continues tracking this position or order. Check TrendDesk for its confirmed outcome."
    if state.get("live_enabled") is False:
        return "Live entries remain off. Review the dashboard when you want to change that."
    if state.get("entries_paused") is True:
        return "Review the settings in TrendDesk; new entries stay paused until you resume them."
    if state.get("live_enabled") is not True or state.get("entries_paused") is not False:
        return "Check the current execution status in TrendDesk."
    cancelled = _mapping(state.get("retry_cancelled"))
    origin = _timestamp(cancelled.get("signal_time"))
    if origin is not None and stamp is not None and origin + _FOUR_HOURS > stamp:
        return f"No retry in either direction before the next normal 4h decision: {_when(origin + _FOUR_HOURS)}."
    retry = _mapping(state.get("retry"))
    interval = _number(cfg.get("retry_interval_minutes"))
    origin = _timestamp(retry.get("signal_time"))
    if cfg.get("retry_enabled") is True and retry and interval in {5, 15, 30, 60} and origin is not None and stamp is not None:
        step = int(interval) * 60_000
        missed = _timestamp(retry.get("missed_at"))
        checked = _timestamp(retry.get("last_decision_time"))
        baseline = max(missed or 0, checked or 0)
        candidate = (baseline // step + 1) * step
        if candidate < stamp - 60_000:
            candidate = (stamp // step + 1) * step
        if candidate < origin + _FOUR_HOURS:
            timing = "due now" if candidate <= stamp else f"at {_when(candidate)}"
            return f"A forming-BTC retry check is {timing}; an entry still needs a valid signal and fresh risk checks."
    future = _timestamp(state.get("next_entry_after"))
    if stamp is not None:
        future = max(future or 0, (stamp // _FOUR_HOURS + 1) * _FOUR_HOURS)
    return f"No action needed. The next normal 4h decision is {_when(future)}."


def _human_reason(value: Any) -> str:
    raw = _plain(value, 240)
    lower = raw.lower()
    replacements = (
        ("full research quantity", "Free USDT margin is too small for the required order size and fees."),
        ("account data must", "Account data is stale or unavailable."),
        ("last and mark prices must", "Market prices are stale or unavailable."),
        ("existing positions must", "Another account position is already open."),
        ("existing open orders must", "The account already has working orders."),
        ("completed, contiguous", "Completed candle history is not ready."),
        ("stop must precede", "The protective stop is too close to the estimated liquidation level."),
        ("available usdt collateral", "Available USDT margin could not be verified."),
        ("current best bid and ask", "The current bid/ask quote is unavailable or invalid."),
        ("rounded quantity must meet", "The calculated order is below the exchange minimum size."),
        ("rounded notional must meet", "The calculated order is below the exchange minimum value."),
    )
    return next((friendly for needle, friendly in replacements if needle in lower), raw or "A required execution check did not pass.")


def _trade(details: dict, state: dict, stamp: int | None) -> dict:
    explicit = _mapping(details.get("trade"))
    if explicit:
        return explicit
    trades = state.get("closed_trades")
    if isinstance(trades, list) and stamp is not None:
        for row in reversed(trades):
            if isinstance(row, dict) and _timestamp(row.get("exit_confirmed_at")) == stamp:
                return row
    return {}


def _parameter_value(key: str, value: Any) -> str:
    choices = {
        "entry_order_mode": {"maker": "post-only maker", "market": "market"},
        "exit_order_mode": {"maker_then_market": "maker, then market", "market": "market"},
        "retry_direction_mode": {"cancel_on_change": "cancel on neutral/opposite", "latest": "follow latest direction", "original": "wait for original direction"},
        "stop_anchor_mode": {"eth_1m": "ETH 1m close", "eth_4h": "ETH 4h close (legacy)"},
        "hold_clock": {"fill_time": "exact first fill", "entry_minute": "entry-minute floor (legacy)"},
        "stop_order_mode": {"market": "market"},
    }
    if key in choices:
        return choices[key].get(value, "unknown") if isinstance(value, str) else "unknown"
    if key == "retry_enabled":
        return "on" if value is True else "off" if value is False else "unknown"
    number = _number(value)
    if number is None:
        return "unknown"
    if key in {"risk_fraction", "fee_rate", "slippage"}:
        return _format(number * 100, 4, trim=True) + "%"
    if key in {"maker_wait_seconds", "exit_maker_wait_seconds"}:
        return (_format(number / 60, 2, trim=True) + " min") if number >= 60 else (_format(number, 0) + " sec")
    if key == "hold_minutes":
        return _format(number / 60, 2, trim=True) + " h"
    if key == "notional_cap":
        return _format(number, 2, trim=True) + "×"
    if key == "retry_interval_minutes":
        return _format(number, 0) + " min"
    return _format(number, 4, trim=True)


def _configuration_changes(details: dict) -> list[str]:
    before, after = _mapping(details.get("before")), _mapping(details.get("after"))
    if not before or not after:
        return []
    labels = {
        "risk_fraction": "Planned stop risk", "notional_cap": "Entry notional cap",
        "ema_span": "BTC EMA (4h bars)", "momentum_bars": "BTC momentum (4h bars)",
        "atr_period": "ETH ATR (4h bars)", "atr_multiple": "Fixed stop ATR multiple",
        "entry_order_mode": "Entry execution", "maker_wait_seconds": "Maker entry wait",
        "retry_enabled": "New retries", "retry_interval_minutes": "BTC check interval",
        "retry_direction_mode": "Signal-change rule", "stop_anchor_mode": "Stop anchor",
        "hold_clock": "Holding clock", "hold_minutes": "Planned holding period",
        "exit_order_mode": "Planned exit", "exit_maker_wait_seconds": "Maker exit wait",
        "stop_order_mode": "Protective stop", "fee_rate": "Research fee assumption",
        "slippage": "Modeled slippage",
    }
    changed = [key for key in labels if key in after and before.get(key) != after[key]]
    lines = [f"• {labels[key]}: {_parameter_value(key, before.get(key))} → <b>{_parameter_value(key, after[key])}</b>" for key in changed[:6]]
    if len(changed) > 6:
        lines.append(f"{len(changed) - 6} more changed parameters are listed in TrendDesk.")
    return lines or ["Parameter values are unchanged; a new configuration version was saved."]


def render_notification(kind: str, message: str, context: dict, details: dict | None = None,
                        timestamp: int | None = None) -> Notification | None:
    """Render one event using supplied evidence, or suppress journal-only noise.

    ``timestamp`` and ``context.now_ms`` are UTC Unix milliseconds. This pure
    function never consults the wall clock. Unknown event kinds are suppressed.
    Runtime owns delivery, deduplication, HTML parse mode, and dashboard buttons.
    """
    if not isinstance(kind, str) or kind in _SUPPRESSED:
        return None
    context, details = _mapping(context), _mapping(details)
    stamp = _timestamp(timestamp if timestamp is not None else context.get("now_ms"))
    state, cfg = _mapping(context.get("execution")), _mapping(context.get("config"))
    position = _mapping(state.get("position"))
    pending = _mapping(state.get("pending")) or _mapping(details.get("pending"))
    proposal, params = _mapping(pending.get("proposal")), _mapping(pending.get("params"))
    next_step = _next_step(context, stamp)

    if kind == "user_control":
        action = details.get("action")
        if action not in ("enable_live", "pause", "resume", "disable_live"):
            match = re.fullmatch(r"Owner control:\s*(enable_live|pause|resume|disable_live)\.?", message.strip()) if isinstance(message, str) else None
            action = match.group(1) if match else None
        titles = {"enable_live": "🟢 Live trading enabled", "pause": "⏸ New entries paused",
                  "resume": "▶️ New entries resumed", "disable_live": "⏹ Live entries disabled"}
        if not isinstance(action, str) or action not in titles:
            return None
        lines = [f"Configuration: v{_format(cfg.get('version'), 0)}", _account_line(context, stamp)]
        if action in {"pause", "disable_live"}:
            lines.append("No new entries. Any owned position keeps its stop and planned-exit management.")
            if pending.get("kind") == "entry":
                lines.append("The unfilled entry is being cancelled; final fill status still needs reconciliation.")
            if position:
                lines.append(_protection(context, position))
        else:
            lines.append(f"First eligible normal decision: <b>{_when(state.get('next_entry_after'))}</b>")
            lines.append(f"Entry risk: {_format((_number(cfg.get('risk_fraction')) * 100) if _number(cfg.get('risk_fraction')) is not None else None)}% of equity · entry notional cap {_format(cfg.get('notional_cap'), 2, trim=True)}×")
        return _card(titles[action], lines, next_step, stamp)

    if kind == "order_acknowledged":
        if not pending:
            return _card("📝 Order accepted", ["Bybit acknowledged the order. A fill has not yet been confirmed."],
                         "Wait for reconciliation; check TrendDesk for the order outcome.", stamp)
        exit_order = pending.get("kind") == "exit"
        maker = (pending.get("exit_order_mode") == "maker") if exit_order else pending.get("entry_order_mode") == "maker"
        lines = ["Bybit accepted the order; this is not a fill confirmation.",
                 f"<b>{_direction(position if exit_order else proposal)} ETHUSDT</b> · {'closing' if exit_order else 'opening'} {_format(params.get('qty', proposal.get('quantity')), 8, trim=True)} ETH",
                 f"Execution: {'post-only maker' if maker else 'market / taker'}"]
        if maker:
            lines.append(f"Limit: <b>{_format(params.get('price', proposal.get('limit_price')))} USDT</b> · deadline {_when(pending.get('expires_at'), seconds=True)}")
        if exit_order:
            lines.append(_protection(context, position))
            action = "Wait for the confirmed exit result. A market fallback needs cancellation and remaining-size checks." if maker else "Wait for the exchange to confirm the remaining position is closed."
        else:
            lines.append(f"Requested stop: {_format(params.get('stopLoss', proposal.get('stop')))} USDT · protection is verified after a fill.")
            action = "No action needed. The bot tracks the order; an unfilled maker entry never falls back to market." if maker else "Wait for the fill and protective-stop confirmation."
        return _card("📝 Exit order accepted" if exit_order else "📝 Entry order accepted", lines, action, stamp)

    if kind == "position_opened":
        owned = {**position, **{key: details[key] for key in ("quantity", "entry_price", "stop") if key in details}}
        local = {**context, "execution": {**state, "position": owned}}
        lines = _position_lines(local, stamp, event_confirmed=True)
        lines.insert(2, f"Price risk to stop: <b>{_format(owned.get('actual_price_risk'))} USDT</b> · fees and gaps excluded")
        lines.append(_account_line(context, stamp))
        action = "No action needed. The bot monitors the position and its planned exit." if _protection(local, owned, event_confirmed=True).startswith("Stop verified:") else "Inspect the ETH position and protective stop on Bybit now."
        return _card("📌 Position opened", lines, action, stamp)

    if kind in {"position_closed", "trade_result_confirmed"}:
        trade = _trade(details, state, stamp)
        lines = ["The strategy's ETH position is confirmed flat." if kind == "position_closed" else "Bybit's matched trade result is now available."]
        if trade:
            lines.extend([f"<b>{_direction(trade)} ETHUSDT</b> · {_format(trade.get('quantity'), 8, trim=True)} ETH",
                          f"Entry: {_format(trade.get('entry_price'))} USDT"])
        confirmed = details.get("pnl_confirmed") is True and _number(details.get("realized_pnl")) is not None
        if confirmed:
            lines.append(f"Net realized P&amp;L (Bybit): <b>{_format(details['realized_pnl'], signed=True)} USDT</b>")
            lines.append(f"Exit average: {_format(details.get('exit_price'))} USDT · fees: {_format(details.get('fees'))} USDT")
        elif kind == "trade_result_confirmed":
            return None
        else:
            lines.append("Realized P&amp;L: pending exchange reconciliation. It is not yet a confirmed profit or loss.")
        reason = details.get("reason", trade.get("exit_reason"))
        lines.append("Exit: planned holding-period close." if reason == "timeout" else "Exit cause is not confirmed by the position snapshot; see exchange history.")
        lines.append(_account_line(context, stamp))
        return _card("🏁 Position closed" if kind == "position_closed" else "🧾 Trade result confirmed", lines, next_step, stamp)

    if kind in {"entry_unfilled", "order_rejected"}:
        if kind == "order_rejected" and position:
            # Exit rejection is followed by a specific exit alert or an error.
            return None
        cancelled = _mapping(state.get("retry_cancelled"))
        reason = details.get("reason") or _mapping(pending.get("cancel_intent")).get("reason")
        explanations = {"maker_deadline": "The maker entry expired without a fill.",
                        "owner_pause": "The entry was cancelled after new entries were paused.",
                        "owner_disable": "The entry was cancelled after live entries were disabled.",
                        "signal_changed": "The BTC signal changed before this entry filled.",
                        "btc_signal_changed": "The BTC signal changed before this entry filled."}
        explanation = "Bybit rejected the entry order." if kind == "order_rejected" else explanations.get(reason if isinstance(reason, str) else "", "The entry finished without a fill; no market entry was substituted.")
        lines = [explanation]
        if kind == "order_rejected":
            lines.append(_html(_human_reason(message)))
        if cancelled:
            lines.append("The BTC signal-change rule has ended this retry sequence.")
        return _card("⚠️ Entry order rejected" if kind == "order_rejected" else "⏳ Entry not filled", lines, next_step, stamp, silent=kind == "entry_unfilled")

    if kind == "retry_sequence_ended":
        cancelled = _mapping(state.get("retry_cancelled"))
        current = details.get("direction", cancelled.get("direction"))
        original = details.get("original_direction") or proposal.get("direction") or _mapping(state.get("retry")).get("original_direction")
        if original not in ("LONG", "SHORT"):
            original = "previous direction"
        changed = "NEUTRAL" if current == "NEUTRAL" else current if current in ("LONG", "SHORT") else "a different signal"
        lines = [f"Forming BTC: <b>{original} → {changed}</b>.",
                 "This entry sequence has ended. It cannot enter the opposite direction or restart if the original signal returns."]
        if pending.get("kind") == "entry":
            lines.append("The pending maker entry is being cancelled; any fill racing cancellation still needs reconciliation.")
        if position:
            lines.append("Any filled position continues its protective and planned-exit management.")
            lines.append(_protection(context, position))
        boundary = _timestamp(cancelled.get("signal_time"))
        action = f"Wait for a new normal 4h decision: {_when(boundary + _FOUR_HOURS if boundary is not None else None)}. Track cancellation in TrendDesk."
        return _card("🛑 Entry sequence stopped", lines, action, stamp)

    if kind == "entry_skipped":
        reasons = details.get("reasons")
        reasons = reasons if isinstance(reasons, list) else [message]
        lines = ["No entry order was submitted because required checks did not pass."]
        lines.extend("• " + _html(_human_reason(reason)) for reason in reasons[:3])
        if len(reasons) > 3:
            lines.append(f"{len(reasons) - 3} more checks are listed in TrendDesk.")
        return _card("⏭ Entry skipped", lines, next_step, stamp, silent=True)

    if kind in {"order_reconciling", "order_recovery_attention", "order_reconciled"}:
        titles = {"order_reconciling": "🔎 Verifying order on Bybit",
                  "order_recovery_attention": "⚠️ Check the Bybit order",
                  "order_reconciled": "✅ Order reconciled"}
        lines = [_html(message), f"Entries: <b>{_mode(state)}</b>"]
        link = details.get("order_link_id")
        if link:
            lines.append("Order: " + _html(link))
        if position:
            lines.append(_protection(context, position))
        action = ("Inspect the order, position size and protective stop on Bybit. TrendDesk continues checking."
                  if kind == "order_recovery_attention" else next_step)
        return _card(titles[kind], lines, action, stamp, silent=kind != "order_recovery_attention")

    if kind == "api_outage":
        outage = _mapping(state.get("api_outage"))
        lines = ["Exchange data is temporarily unavailable. New entries are blocked while the bot retries.",
                 f"Entries: <b>{_mode(state)}</b>"]
        if details.get("diagnosis"):
            lines.append(_html(details["diagnosis"]))
        for name, label in (("http_status", "HTTP"), ("code", "Bybit code")):
            if type(details.get(name)) is int:
                lines.append(f"{label} {details[name]}")
        deadlines = [_timestamp(_mapping(source).get("next_retry_at")) for source in _mapping(outage.get("sources")).values()]
        deadlines = [value for value in deadlines if value is not None]
        if deadlines:
            lines.append(f"Next recovery attempt: {_when(max(deadlines), seconds=True)}")
        if position:
            lines.extend([f"Tracked position: {_direction(position)} · {_format(position.get('quantity'), 8, trim=True)} ETH",
                          "Exchange-hosted stops do not depend on this connection. Their current state cannot be verified during the outage."])
        if pending:
            lines.append("The pending order will be reconciled before any replacement is considered.")
        return _card("🔄 Temporary API outage", lines, next_step, stamp, silent=True)

    if kind in {"error", "service_error", "management_error", "worker_failed"}:
        titles = {"error": "⚠️ Trading needs attention", "service_error": "⚠️ Data refresh failed",
                  "management_error": "⚠️ Position management needs attention", "worker_failed": "🚨 Trading service worker stopped"}
        lines = [_html(message or "An execution or service check failed.", 500), f"Entries: <b>{_mode(state)}</b>"]
        if position:
            lines.extend([f"Tracked position: {_direction(position)} · {_format(position.get('quantity'), 8, trim=True)} ETH",
                          _protection(context, position)])
        else:
            lines.append("Verify the actual position and working orders directly on Bybit.")
        if pending:
            lines.append("An order outcome is still being reconciled. Do not assume it failed or submit a duplicate.")
        if _mapping(state.get("api_outage")).get("execution_hold") and kind != "worker_failed":
            if not position or position.get("protected"):
                lines = [_html(message, 500), f"Entries: <b>{_mode(state)}</b>"]
                return _card("🔎 Checking execution", lines, next_step, stamp, silent=True)
        return _card(titles[kind], lines, "Open Bybit now: check ETH position size, working orders and the protective stop. Then inspect the error in TrendDesk.", stamp)

    if kind in {"protection_acknowledged", "protection_repaired"}:
        repaired = kind == "protection_repaired"
        lines = [_protection(context, position, event_confirmed=repaired) if repaired else "Bybit accepted the stop-repair request. The stop has not yet been verified.",
                 f"Requested fixed stop: {_format(position.get('stop'))} USDT"]
        verified = repaired and lines[0].startswith("Stop verified:")
        return _card("🛡 Protective stop verified" if verified else "🛡 Stop repair update" if repaired else "🛡 Stop repair accepted", lines,
                     next_step if verified else "Check Bybit until the protective stop is confirmed; acknowledgement alone is not protection.", stamp)

    if kind == "fill_time_confirmed":
        lines = [f"First exchange fill: <b>{_when(details.get('entry_time', position.get('entry_time')), seconds=True)}</b>",
                 f"Planned exit starts: <b>{_when(details.get('deadline', position.get('deadline')), seconds=True)}</b>",
                 "The holding clock now uses the confirmed first-fill timestamp."]
        return _card("🕒 Fill time confirmed", lines, "No action needed. The bot has updated the previously provisional deadline.", stamp, silent=True)

    if kind in {"exit_maker_rejected", "exit_maker_terminal"}:
        lines = ["The maker exit was rejected; the position is still being tracked." if kind == "exit_maker_rejected" else "The maker exit is finished; a position remainder is still open.",
                 f"Remaining size: <b>{_format(details.get('remaining_quantity', position.get('quantity')), 8, trim=True)} ETH</b>",
                 _protection(context, position),
                 f"Market-fallback deadline: {_when(position.get('exit_maker_deadline'), seconds=True)}"]
        return _card("⏳ Maker exit ended", lines,
                     "The bot may submit a market exit for the verified remainder at the deadline, after fresh ownership checks. Track the final result in TrendDesk.", stamp,
                     silent=kind == "exit_maker_terminal")

    if kind == "configuration":
        risk = _number(cfg.get("risk_fraction"))
        lines = [f"Applied configuration: <b>v{_format(cfg.get('version'), 0)}</b>"]
        changes = _configuration_changes(details)
        lines.extend(changes or [f"Planned stop risk: {_format(risk * 100 if risk is not None else None)}% · entry notional cap {_format(cfg.get('notional_cap'), 2, trim=True)}×",
                                 f"Entry: {_parameter_value('entry_order_mode', cfg.get('entry_order_mode'))}"])
        lines.append("New entries are paused. Existing positions retain their original stop, size, holding clock and exit policy.")
        return _card("⚙️ Configuration updated", lines, next_step, stamp)

    if kind in {"service_start", "service_ready", "service_recovered", "api_recovered", "heartbeat", "notification_update"}:
        if kind == "heartbeat" and state.get("live_enabled") is not True and not position and not pending:
            return None
        titles = {"service_start": "🔄 TrendDesk service started", "service_ready": "✅ Market and account ready",
                  "service_recovered": "✅ Data connection restored", "api_recovered": "✅ API recovery verified", "heartbeat": "📊 Strategy status",
                  "notification_update": "🔔 TrendDesk notifications updated"}
        lines = [f"Entries: <b>{_mode(state)}</b>"]
        if kind == "service_start":
            lines.append("Restoring account state and market history; readiness is still being checked.")
            return _card(titles[kind], lines, "Wait for the readiness update; inspect Bybit if a position needs immediate attention.", stamp, silent=True)
        if kind == "notification_update":
            lines.append("Current snapshot only. This notification does not submit orders or change trading settings.")
        lines.append(_account_line(context, stamp))
        direction = _mapping(context.get("signal")).get("direction")
        lines.append(f"Completed BTC signal: {direction if direction in ('LONG', 'SHORT', 'NEUTRAL') else 'unknown'}")
        lines.extend(_position_lines(context, stamp))
        if kind == "service_recovered":
            lines.append("Fresh data is available. Account and order reconciliation must finish before the temporary entry block clears. Owner pauses remain in effect.")
        if kind == "api_recovered":
            lines.append("Two fresh account and order checks passed. The temporary API block is cleared; owner pauses and manual-review blocks remain in effect.")
        return _card(titles[kind], lines, next_step, stamp, silent=kind in {"heartbeat", "service_ready", "service_recovered", "api_recovered"})

    return None
