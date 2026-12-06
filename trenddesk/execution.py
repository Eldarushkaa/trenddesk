"""Durable, explicitly user-activated execution; no actions on import.

Every POST is preceded by a persisted intent. An uncertain outcome is reconciled
using GET calls only. Liquidation figures are estimates, not a verified exchange
liquidation simulator. Never activate this controller during automated delivery.
"""
from __future__ import annotations

import copy
import hashlib
import time
from dataclasses import asdict, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Callable

from .exchange import (ExchangeError, PositionReadUnavailable, confirmed_order_fills,
                       validate_open_orders, validate_position_slots, validate_positions)

FOUR_HOURS = 14_400_000
MINUTE = 60_000
CONFIRMATION = "ENABLE LIVE TRADING"


def dec(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (ValueError, TypeError, InvalidOperation):
        raise ValueError("A finite numeric value is required") from None
    if not result.is_finite():
        raise ValueError("A finite numeric value is required")
    return result


def number(value: Any, default: float = 0.0) -> float:
    try:
        return float(dec(value))
    except ValueError:
        return default


def floor_step(value: Any, step: Any) -> Decimal:
    value, step = dec(value), dec(step)
    if step <= 0:
        raise ValueError("Quantity step must be positive")
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def price_step(value: Any, step: Any, direction: str) -> Decimal:
    value, step = dec(value), dec(step)
    if step <= 0:
        raise ValueError("Price tick must be positive")
    rounding = ROUND_CEILING if direction == "LONG" else ROUND_FLOOR
    return (value / step).to_integral_value(rounding=rounding) * step


def decimal_text(value: Decimal) -> str:
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def stop_value(position: dict) -> Decimal | None:
    """Only an explicit finite zero proves that exchange stop protection is absent."""
    if "stopLoss" not in position:
        return None
    try:
        value = dec(position["stopLoss"])
    except ValueError:
        return None
    return value if value >= 0 else None


def _config(config: Any) -> dict:
    return asdict(config) if is_dataclass(config) else dict(config)


def new_state() -> dict:
    return {"schema_version": 1, "live_enabled": False, "entries_paused": True,
            "disable_after_flat": False, "enabled_at": None, "next_entry_after": None,
            "last_signal_time": None, "pending": None, "position": None,
            "retry": None, "retry_cancelled": None,
            "protection_pending": None, "last_exit_minute": None,
            "owned_order_ids": [], "closed_trades": [],
            "error_notifications": {},
            "halted": False, "last_error": None, "api_outage": None, "order_recovery": None, "events": [], "event_sequence": 0}


def readiness(signal: dict, config: Any, context: dict, now_ms: int) -> dict:
    """Read-only checks. Reject infeasible size instead of silently shrinking it."""
    cfg = _config(config)
    account = context.get("account") or {}
    market = context.get("market") or {}
    instrument = context.get("instrument") or {}
    tiers = context.get("risk_tiers") or []
    checks: list[dict] = []
    proposal = None

    def check(code: str, passed: bool, detail: str) -> None:
        checks.append({"code": code, "ok": bool(passed), "detail": detail})

    check("account_fresh", 0 <= now_ms - number(account.get("fetched_at"), -1e15) <= 60_000,
          "Account data must be less than 60 seconds old")
    check("market_fresh", 0 <= now_ms - number(market.get("received_at"), -1e15) <= 15_000,
          "Last and mark prices must be less than 15 seconds old")
    check("api_permissions", account.get("api_can_trade") is True,
          "The API key must have verified Order and Position permissions")
    check("margin_mode", account.get("margin_mode") == "ISOLATED_MARGIN",
          "This executor supports verified isolated USDT margin")
    check("position_mode", account.get("position_mode") == "ONE_WAY",
          "ETHUSDT must use one-way position mode")
    positions, orders = account.get("positions"), account.get("orders")
    try:
        validated_positions = validate_positions(positions)
        flat = all(dec(p["size"]) == 0 for p in validated_positions)
    except (ExchangeError, ValueError):
        flat = False
    check("account_flat", flat,
          "Existing positions must be resolved before enabling this strategy")
    check("no_open_orders", isinstance(orders, list) and len(orders) == 0,
          "Existing open orders must be resolved before enabling this strategy")
    equity, available = number(account.get("equity")), number(account.get("available_balance"))
    fee, leverage = number(account.get("taker_fee"), -1), number(account.get("leverage"))
    order_mode = cfg.get("entry_order_mode", "maker")
    maker_fee = number(account.get("maker_fee"), -1)
    maker_wait = number(cfg.get("maker_wait_seconds", 3600), -1)
    retry_interval = cfg.get("retry_interval_minutes", 15)
    exit_mode = cfg.get("exit_order_mode", "maker_then_market")
    exit_wait = number(cfg.get("exit_maker_wait_seconds", 900), -1)
    anchor_mode = cfg.get("stop_anchor_mode", "eth_1m")
    hold_clock = cfg.get("hold_clock", "fill_time")
    entry_reference = context.get("entry_reference") or {}
    check("equity", equity > 0 and account.get("equity_currency", "USDT") == "USDT",
          "Sizing requires positive USDT equity")
    check("collateral", account.get("available_balance_verified") is True and available > 0,
          "Available USDT collateral must be verified, including locked funds and liabilities")
    check("fee", 0 <= fee < .02, "A verified account taker fee is required")
    check("entry_mode", order_mode in {"maker", "market"}, "Entry order mode must be maker or market")
    check("maker_fee", order_mode != "maker" or -.01 < maker_fee < .02,
          "Maker entries require a verified account maker fee")
    check("maker_wait", 5 <= maker_wait <= 86400 and maker_wait == int(maker_wait),
          "Maker wait must be an integer from 5 to 86400 seconds")
    check("retry_configuration", isinstance(cfg.get("retry_enabled", True), bool) and
          not isinstance(retry_interval, bool) and retry_interval in {5, 15, 30, 60} and
          cfg.get("retry_direction_mode", "cancel_on_change") in {"cancel_on_change", "latest", "original"},
          "Retry interval must be 5, 15, 30 or 60 minutes and direction policy must be valid")
    check("stop_anchor_mode", anchor_mode in {"eth_1m", "eth_4h"},
          "Stop anchor must use the latest completed ETH one-minute close or the explicit legacy four-hour close")
    check("hold_clock", hold_clock in {"fill_time", "entry_minute"},
          "Holding clock must use the first fill time or the explicit legacy entry-minute clock")
    if anchor_mode == "eth_1m":
        candle_time = entry_reference.get("candle_time")
        observed_at = number(entry_reference.get("observed_at"), -1)
        exchange_time = number(entry_reference.get("exchange_time"), -1)
        check("entry_reference", entry_reference.get("symbol") == "ETHUSDT" and
              entry_reference.get("category") == "linear" and entry_reference.get("interval") == "1" and
              entry_reference.get("completed") is True and number(entry_reference.get("close")) > 0 and
              isinstance(candle_time, int) and not isinstance(candle_time, bool) and
              candle_time == now_ms // MINUTE * MINUTE - MINUTE and
              candle_time + MINUTE <= exchange_time <= observed_at <= now_ms and
              now_ms - observed_at <= 15000 and now_ms - exchange_time <= 15000,
              "Entry stop anchor requires the latest completed ETH one-minute close and observations no older than 15 seconds")
    check("exit_configuration", exit_mode in {"maker_then_market", "market"} and
          5 <= exit_wait <= 3600 and exit_wait == int(exit_wait) and cfg.get("stop_order_mode", "market") == "market",
          "Planned exit must use market or maker with market fallback; protective stops must use market")
    check("leverage", leverage >= 1, "Existing exchange leverage must be verified; it is never changed automatically")
    check("instrument", instrument.get("symbol") == "ETHUSDT" and
          instrument.get("settleCoin") == "USDT" and instrument.get("status") == "Trading" and
          instrument.get("contractType") == "LinearPerpetual",
          "ETHUSDT must be an active USDT-settled linear perpetual")
    check("risk_tiers", isinstance(tiers, list) and len(tiers) > 0,
          "Current maintenance-margin tiers are required")
    lot_filter, price_filter = instrument.get("lotSizeFilter", {}), instrument.get("priceFilter", {})
    filters_known = (number(price_filter.get("tickSize")) > 0 and
                     number(price_filter.get("minPrice")) > 0 and
                     number(price_filter.get("maxPrice")) >= number(price_filter.get("minPrice")) and
                     number(lot_filter.get("qtyStep")) > 0 and number(lot_filter.get("minOrderQty")) > 0 and
                     number(lot_filter.get("minNotionalValue"), -1) >= 0 and
                     number(lot_filter.get("maxMktOrderQty", lot_filter.get("maxMarketOrderQty"))) > 0 and
                     number(instrument.get("leverageFilter", {}).get("maxLeverage")) >= leverage)
    check("instrument_filters", filters_known, "Current price, quantity, notional and leverage filters must be verified")
    signal_ready = signal.get("ready", signal.get("readiness", False))
    if isinstance(signal_ready, dict):
        signal_ready = signal_ready.get("ready", False)
    check("indicators", signal_ready is True, "Completed, contiguous four-hour signal history must be ready")
    check("signal_history", number(signal.get("signal_time")) == now_ms // FOUR_HOURS * FOUR_HOURS,
          "Signal history must include the latest completed four-hour candle")
    if signal.get("signal_kind") == "forming":
        decision = number(signal.get("decision_time"), -1)
        check("forming_signal_fresh", 0 <= now_ms - number(signal.get("observed_at"), -1) <= 15000 and
              number(signal.get("observed_at"), -1) >= decision and 0 <= now_ms - decision < MINUTE and
              0 <= now_ms - number(signal.get("exchange_time"), -1) <= 15000 and
              decision <= number(signal.get("exchange_time"), -1) <= number(signal.get("observed_at"), -1) and
              retry_interval in {5, 15, 30, 60} and decision % (retry_interval * MINUTE) == 0,
              "Forming BTC retry must use a fresh observation in the current scheduled decision minute")
    direction = signal.get("direction", "NEUTRAL")
    check("signal_direction", direction in {"LONG", "SHORT", "NEUTRAL"}, "Signal direction must be valid")
    fraction, cap = number(cfg.get("risk_fraction"), -1), number(cfg.get("notional_cap"), -1)
    slip, hold = number(cfg.get("slippage", .0002), -1), number(cfg.get("hold_minutes", 4320), -1)
    check("configuration", 0 < fraction <= .10 and 0 < cap <= 20 and 0 <= slip <= .01 and hold >= 1,
          "Risk must be at most 10%, notional cap at most 20x, and execution settings valid")
    last, mark = number(market.get("last_price")), number(market.get("mark_price"))
    check("prices", last > 0 and mark > 0, "Positive last and mark prices are required")
    bid, ask = number(market.get("bid_price")), number(market.get("ask_price"))
    check("maker_book", order_mode != "maker" or 0 < bid < ask,
          "Maker entries require a valid current best bid and ask")
    activation_reasons = [c["detail"] for c in checks if not c["ok"]]
    if direction in {"LONG", "SHORT"} and all(c["ok"] for c in checks):
        try:
            d = 1 if direction == "LONG" else -1
            tick = instrument["priceFilter"]["tickSize"]
            if order_mode == "maker":
                rounding = ROUND_FLOOR if direction == "LONG" else ROUND_CEILING
                entry = (dec(bid if direction == "LONG" else ask) / dec(tick)).to_integral_value(rounding=rounding) * dec(tick)
            else:
                entry = dec(last) * (1 + dec(d) * dec(slip))
            anchor_close = entry_reference["close"] if anchor_mode == "eth_1m" else signal["eth_close"]
            raw_stop = dec(anchor_close) - dec(d) * dec(cfg.get("atr_multiple", 3)) * dec(signal["atr"])
            stop = price_step(raw_stop, tick, direction)
            distance = dec(d) * (entry - stop)
            check("stop_distance", distance > 0 and stop > 0,
                  "Fixed stop must be on the protective side of the estimated entry")
            check("last_price_stop", dec(d) * (dec(last) - stop) > 0,
                  "LastPrice protective stop must be on the protective side of the current last-trade price")
            check("price_limits", dec(instrument["priceFilter"]["minPrice"]) <= stop <= dec(instrument["priceFilter"]["maxPrice"]) and
                  dec(instrument["priceFilter"]["minPrice"]) <= entry <= dec(instrument["priceFilter"]["maxPrice"]),
                  "Estimated entry and stop must fit current instrument price limits")
            if distance > 0 and stop > 0:
                lot = instrument["lotSizeFilter"]
                ideal_qty = min(dec(equity) * dec(fraction) / distance, dec(equity) * dec(cap) / entry)
                qty = floor_step(ideal_qty, lot["qtyStep"])
                notional = qty * entry
                check("minimum_quantity", qty > 0 and qty >= dec(lot["minOrderQty"]), "Rounded quantity must meet exchange minimum")
                check("minimum_notional", notional >= dec(lot.get("minNotionalValue", "0")), "Rounded notional must meet exchange minimum")
                max_qty = lot.get("maxMktOrderQty", lot.get("maxMarketOrderQty"))
                check("maximum_quantity", max_qty is not None and qty <= dec(max_qty), "Quantity must fit current market-order maximum")
                eligible = [t for t in tiers if t.get("symbol", "ETHUSDT") == "ETHUSDT"
                            and number(t.get("riskLimitValue")) >= float(notional)]
                tier = min(eligible, key=lambda t: number(t.get("riskLimitValue"))) if eligible else None
                check("risk_tier_capacity", tier is not None, "Notional must fit a verified margin tier")
                max_leverage = min(number(instrument.get("leverageFilter", {}).get("maxLeverage")),
                                   number(tier.get("maxLeverage")) if tier else 0)
                check("tier_leverage", leverage <= max_leverage, "Existing leverage must fit the applicable tier")
                margin = notional / dec(leverage)
                entry_fee = maker_fee if order_mode == "maker" else fee
                fee_reserve = qty * (entry * max(dec(entry_fee), Decimal(0)) + max(entry, stop) * dec(fee))
                budget = dec(available) * dec("0.98")
                check("margin_capacity", margin + fee_reserve <= budget,
                      "Full research quantity plus estimated fees must fit margin with a 2% collateral reserve")
                liquidation = None
                basis_buffer = max(abs(mark - last) * 2, last * .002)
                if tier and qty > 0:
                    mmr, deduction = dec(tier["maintenanceMargin"]), dec(tier.get("mmDeduction") or 0)
                    check("maintenance_rate", 0 < mmr < 1 - dec(fee) and deduction >= 0,
                          "Maintenance-margin parameters must be valid")
                    if 0 < mmr < 1 - dec(fee) and deduction >= 0:
                        if direction == "LONG":
                            liquidation = (entry * (1 - 1 / dec(leverage)) - deduction / qty) / (1 - mmr - dec(fee))
                            before_liquidation = stop - dec(basis_buffer) > liquidation
                        else:
                            liquidation = (entry * (1 + 1 / dec(leverage)) + deduction / qty) / (1 + mmr + dec(fee))
                            before_liquidation = stop + dec(basis_buffer) < liquidation
                        check("stop_before_liquidation", before_liquidation,
                              "Stop must precede the liquidation estimate with a mark/last-price buffer")
                proposal = {"symbol": "ETHUSDT", "direction": direction, "side": "Buy" if d == 1 else "Sell",
                            "quantity": decimal_text(qty), "estimated_entry": float(entry), "stop": decimal_text(stop),
                            "raw_stop": float(raw_stop), "stop_trigger": "LastPrice", "stop_distance": float(distance),
                            "notional": float(notional), "notional_to_equity": float(notional / dec(equity)),
                            "planned_price_risk": float(qty * distance), "planned_risk_fraction": float(qty * distance / dec(equity)),
                            "initial_margin_estimate": float(margin), "fee_reserve": float(fee_reserve),
                            "available_collateral": available, "exchange_leverage": leverage,
                            "liquidation_estimate": float(liquidation) if liquidation is not None else None,
                            "liquidation_estimate_only": True, "mark_basis_buffer": basis_buffer,
                            "fee_rate": fee, "signal_time": signal.get("signal_time"),
                            "market_received_at": market.get("received_at"),
                            "entry_order_mode": order_mode, "entry_fee_rate": entry_fee, "exit_fee_rate": fee,
                            "limit_price": decimal_text(entry) if order_mode == "maker" else None,
                            "maker_wait_seconds": int(maker_wait), "entry_price_bounded": order_mode == "maker",
                            "exit_order_mode": exit_mode, "exit_maker_wait_seconds": int(exit_wait),
                            "signal_kind": signal.get("signal_kind", "closed"),
                            "decision_time": signal.get("decision_time", signal.get("signal_time")),
                            "signal_observed_at": signal.get("observed_at"),
                            "signal_exchange_time": signal.get("exchange_time"),
                            "retry_direction_mode": cfg.get("retry_direction_mode", "cancel_on_change"),
                            "stop_anchor_mode": anchor_mode, "stop_anchor_close": float(anchor_close),
                            "stop_anchor_time": entry_reference.get("candle_time") if anchor_mode == "eth_1m" else signal.get("signal_time", 0) - FOUR_HOURS,
                            "stop_anchor_observed_at": entry_reference.get("observed_at") if anchor_mode == "eth_1m" else None,
                            "stop_anchor_exchange_time": entry_reference.get("exchange_time") if anchor_mode == "eth_1m" else None,
                            "hold_clock": hold_clock,
                            "execution_slippage_bounded": False, "hold_minutes": int(hold),
                            "quantity_step": lot["qtyStep"], "tick_size": tick}
        except (KeyError, ValueError, TypeError, InvalidOperation, ZeroDivisionError):
            check("proposal_schema", False, "Instrument, signal, or tier values are incomplete or invalid")
    reasons = [c["detail"] for c in checks if not c["ok"]]
    return {"ready": not reasons, "reasons": reasons, "checks": checks, "proposal": proposal,
            "activation_ready": not activation_reasons, "activation_reasons": activation_reasons,
            "checked_at": now_ms,
            "notes": ["Real fills, funding, gaps, and liquidation can exceed planned stop risk.",
                      "Liquidation is estimated; actual exchange execution is not validated by this check.",
                      "Slippage tolerance is omitted because it cannot be combined with attached protective stops."]}


class ExecutionController:
    def __init__(self, exchange: Any, persist: Callable[[dict], None] | None = None):
        self.exchange = exchange
        self.persist = persist

    new_state = staticmethod(new_state)
    readiness = staticmethod(readiness)

    def _save(self, state: dict) -> None:
        if self.persist:
            self.persist(copy.deepcopy(state))

    def _event(self, state: dict, now_ms: int, kind: str, message: str, **details: Any) -> None:
        state["event_sequence"] = state.get("event_sequence", 0) + 1
        state.setdefault("events", []).append({"id": state["event_sequence"], "timestamp": now_ms,
                                               "kind": kind, "message": message,
                                               "level": "error" if kind == "error" else "info", **details})
        state["events"] = state["events"][-300:]

    def activate(self, state: dict, validation: dict, now_ms: int, confirmation: str = "") -> dict:
        if confirmation != CONFIRMATION:
            raise ValueError("Explicit live-trading confirmation is required")
        if state.get("order_recovery"):
            raise ValueError("Wait for the original order and account to be reconciled")
        if state.get("api_outage"):
            raise ValueError("Wait for API recovery and fresh account reconciliation before activation")
        if validation.get("activation_ready", validation.get("ready")) is not True or not 0 <= now_ms - validation.get("checked_at", 0) <= 15_000:
            raise ValueError("Fresh readiness checks must pass before activation")
        if state.get("pending") or state.get("position"):
            raise ValueError("An existing execution must be reconciled before activation")
        state.update(live_enabled=True, entries_paused=False, disable_after_flat=False,
                     enabled_at=now_ms, next_entry_after=(now_ms // FOUR_HOURS + 1) * FOUR_HOURS,
                     halted=False, last_error=None, api_outage=None, retry=None, retry_cancelled=None)
        self._event(state, now_ms, "activation", "Live trading enabled by dashboard owner; first entry waits for a future decision")
        self._save(state)
        return state

    def pause(self, state: dict, now_ms: int = 0) -> dict:
        state["entries_paused"] = True
        state["retry"] = None
        self._event(state, now_ms, "control", "New entries paused; existing positions remain managed")
        self._save(state)
        self._cancel_maker(state, now_ms, "owner_pause")
        return state

    def resume(self, state: dict, now_ms: int = 0) -> dict:
        if not state.get("live_enabled"):
            raise ValueError("Resume cannot activate live trading; use explicit activation")
        if state.get("halted") or state.get("pending") or state.get("order_recovery"):
            raise ValueError("Resolve execution uncertainty before resuming entries")
        state["entries_paused"] = False
        state["disable_after_flat"] = False
        state["next_entry_after"] = (now_ms // FOUR_HOURS + 1) * FOUR_HOURS
        state["retry"] = None
        self._event(state, now_ms, "control", "New entries resumed at the next decision")
        self._save(state)
        return state

    def deactivate(self, state: dict, now_ms: int = 0) -> dict:
        state["entries_paused"] = True
        state["retry"] = None
        state["disable_after_flat"] = True
        if not state.get("pending") and not state.get("position"):
            state["live_enabled"] = False
        self._event(state, now_ms, "control", "Live entries disabled; existing positions retain stop and timeout management")
        self._save(state)
        self._cancel_maker(state, now_ms, "owner_disable")
        return state

    @staticmethod
    def _owned_positions(rows: list) -> list:
        return [p for p in validate_positions(rows, "ETHUSDT") if dec(p["size"]) > 0]

    @staticmethod
    def _entry_price_matches(current: dict, owned: dict) -> bool:
        try:
            observed, expected, tick = dec(current["avgPrice"]), dec(owned["entry_price"]), dec(owned["tick_size"])
        except (KeyError, ValueError):
            return False
        # Identical quantities/sides can belong to a manual replacement trade.
        # Half a tick allows display rounding, not a materially different entry.
        return observed > 0 and expected > 0 and tick > 0 and abs(observed - expected) <= tick / 2

    @staticmethod
    def _reset_flat_confirmation(state: dict) -> None:
        for holder in (state.get("position"), state.get("pending")):
            if holder:
                holder.pop("flat_observations", None)
                holder.pop("flat_observed_at", None)

    @staticmethod
    def _confirm_flat(holder: dict, now_ms: int) -> bool:
        previous = holder.get("flat_observed_at")
        if previous is None:
            holder.update(flat_observations=1, flat_observed_at=now_ms)
            return False
        if now_ms - previous < 1000:
            return False
        holder["flat_observations"] = holder.get("flat_observations", 1) + 1
        holder["flat_observed_at"] = now_ms
        return holder["flat_observations"] >= 2

    def _halt(self, state: dict, now_ms: int, message: str, *, until_flat: bool = False, **details: Any) -> None:
        # Machine holds never write the owner's pause flag. Preserve unclassified
        # halts from older journals unless their provenance has been audited.
        if not state.get("halted") or (state.get("api_outage") or {}).get("execution_hold"):
            if not state.get("api_outage"):
                state["api_outage"] = {"started_at": now_ms, "sources": {}}
            state["api_outage"].update(execution_hold=True, last_failure_at=now_ms,
                                       recovery_observations=0, last_account_at=None)
            if until_flat:
                state["api_outage"]["until_flat"] = True
            state["retry"] = None
        state.update(halted=True, last_error=message)
        notices = state.setdefault("error_notifications", {})
        if message not in notices or now_ms - notices[message] >= 300_000:
            self._event(state, now_ms, "error", message, **details)
            notices[message] = now_ms

    @staticmethod
    def transient_read_error(error: Exception) -> bool:
        """Only classified read outages recover; permissions/schema/write doubts do not."""
        if not isinstance(error, ExchangeError) or error.uncertain:
            return False
        if isinstance(error, PositionReadUnavailable):
            return True
        if error.code in (-1, 429, 10002):
            return True  # Expired request, temporary server load, or receive-window timeout on GET.
        if error.code not in (None, 10000, 10006, 10016):
            return False
        return bool(error.retryable or getattr(error, "http_status", None) in (403, 408) or
                    (error.code is None and str(error) == "Exchange HTTP status 403"))

    @staticmethod
    def _read_diagnostic(error: Exception) -> dict:
        # Store only fixed client diagnostics and typed status codes. Raw
        # transport exceptions, response bodies, and signed URLs are private.
        known = {
            "Exchange transport failed", "Exchange access cooldown is active",
            "Exchange returned non-JSON content", "Exchange returned invalid JSON",
            "Exchange response schema is invalid", "Exchange page schema is invalid",
            "Exchange list schema is invalid", "Exchange pagination cursor repeated",
            "Exchange pagination cursor is invalid", "Exchange pagination exceeded the bounded limit",
            "Position list schema is invalid", "Position row schema is invalid",
            "Position symbol is missing", "Position symbol differs from request",
            "Position category differs from request", "Position index is invalid",
            "Position size is invalid", "Open position side is invalid",
            "Symbol-filtered position response has no slot", "Duplicate position slot in symbol response",
            "Conflicting observations for the same position slot",
            "Position slots differ from expected one-way mode", "Account credentials are unavailable",
        }
        return {"error_type": type(error).__name__,
                "diagnosis": str(error) if isinstance(error, ExchangeError) and str(error) in known else
                             "Exchange returned a status code" if getattr(error, "http_status", None) or getattr(error, "code", None)
                             else "Read failed",
                "http_status": getattr(error, "http_status", None), "code": getattr(error, "code", None)}

    @staticmethod
    def read_retry_due(state: dict, source: str, now_ms: int) -> bool:
        outage = state.get("api_outage") or {}
        sources = outage.get("sources", {})
        global_deadline = max((row.get("next_retry_at", 0) for row in sources.values()
                               if row.get("http_status") == 403), default=0)
        return now_ms >= max(global_deadline, (sources.get(source) or {}).get("next_retry_at", 0))

    @staticmethod
    def record_read_success(state: dict, source: str) -> None:
        # A successful individual endpoint cannot release the account-wide gate.
        source_state = (state.get("api_outage") or {}).get("sources", {}).get(source)
        if source_state:
            source_state.update(status="healthy", attempts=0, next_retry_at=0)

    def record_read_failure(self, state: dict, now_ms: int, source: str,
                            error: Exception, message: str) -> bool:
        if source != "data_refresh" and not self.transient_read_error(error):
            return False
        if state.get("order_recovery"):
            state["order_recovery"].update(recovery_observations=0, last_account_at=None, last_failure_at=now_ms)
        outage = state.get("api_outage")
        first = not outage
        if first:
            outage = state["api_outage"] = {"started_at": now_ms, "sources": {}}
        previous = outage["sources"].get(source, {})
        attempts = previous.get("attempts", 0) + 1
        status = getattr(error, "http_status", None)
        if status is None and str(error) == "Exchange HTTP status 403":
            status = 403
        retry_seconds = max(min(5 * 2 ** min(attempts - 1, 4), 60),
                            number(getattr(error, "retry_after", None)),
                            600 if status == 403 and not getattr(error, "not_submitted", False) else 0)
        diagnostic = self._read_diagnostic(error) | {"http_status": status}
        outage["sources"][source] = {**diagnostic, "status": "retrying", "attempts": attempts,
                                     "next_retry_at": now_ms + int(retry_seconds * 1000)}
        outage.update(last_failure_at=now_ms, recovery_observations=0,
                      last_account_at=None, next_check_at=now_ms + int(retry_seconds * 1000))
        # Drop the previous intrabar retry sequence, never the durable order intent.
        state["retry"] = None
        if first:
            self._event(state, now_ms, "api_outage", message,
                        next_retry_at=outage["next_check_at"], source=source, **diagnostic)
        elif any(previous.get(key) != value for key, value in diagnostic.items()):
            self._event(state, now_ms, "api_read_error", message, source=source, **diagnostic)
        self._save(state)
        return True

    def _read_failure(self, state: dict, now_ms: int, source: str,
                      error: Exception, message: str) -> None:
        if not self.record_read_failure(state, now_ms, source, error, message):
            if state.get("order_recovery"):
                state["order_recovery"]["recovery_observations"] = 0
            diagnostic = self._read_diagnostic(error)
            label = f"{diagnostic['error_type']}, {diagnostic['diagnosis']}"
            if diagnostic["http_status"] is not None:
                label += f", HTTP {diagnostic['http_status']}"
            if diagnostic["code"] is not None:
                label += f", Bybit {diagnostic['code']}"
            self._halt(state, now_ms, f"{message} ({label})", source=source, **diagnostic)

    def _track_order(self, state: dict, pending: dict, now_ms: int) -> dict:
        # Owner controls and manual safety halts have independent lifetimes.
        gate = state.get("order_recovery")
        if not gate:
            gate = state["order_recovery"] = {"started_at": now_ms, "orders": {}}
        link = pending["order_link_id"]
        if link not in gate["orders"]:
            gate["orders"][link] = {"kind": pending["kind"], "side": pending["params"]["side"]}
            gate.update(recovery_observations=0, last_account_at=None, last_failure_at=now_ms)
            state["retry"] = None
            self._event(state, now_ms, "order_reconciling",
                        "Checking the original order on Bybit. New entries are on hold.",
                        order_link_id=link, order_kind=pending["kind"])
        return gate["orders"][link]

    def _order_alert(self, state: dict, now_ms: int, message: str, *, immediate: bool = False) -> None:
        gate = state["order_recovery"]
        if not immediate and now_ms - gate["started_at"] < MINUTE:
            return
        notices = gate.setdefault("notices", {})
        if message not in notices or now_ms - notices[message] >= 6 * 3600_000:
            notices[message] = now_ms
            self._event(state, now_ms, "order_recovery_attention", message)

    @staticmethod
    def _matches_intent(order: dict, pending: dict) -> bool:
        params = pending["params"]
        try:
            qty, filled = dec(params["qty"]), dec(order["cumExecQty"])
            status = order["orderStatus"]
            return (order["orderLinkId"] == pending["order_link_id"] and
                    isinstance(order["orderId"], str) and bool(order["orderId"]) and
                    (not pending.get("order_id") or order["orderId"] == pending["order_id"]) and
                    order["symbol"] == params["symbol"] and order["side"] == params["side"] and
                    type(order.get("positionIdx")) is int and order["positionIdx"] == params["positionIdx"] and
                    order["reduceOnly"] is params["reduceOnly"] and order["orderType"] == params["orderType"] and
                    order["timeInForce"] == params["timeInForce"] and
                    (params["orderType"] != "Limit" or dec(order["price"]) == dec(params["price"])) and
                    dec(order["qty"]) == qty and 0 <= filled <= qty and
                    status in {"New", "PartiallyFilled", "Filled", "Cancelled", "Rejected", "PartiallyFilledCanceled", "Deactivated"} and
                    (status != "Filled" or filled == qty) and
                    (status not in {"Rejected", "Deactivated", "New"} or filled == 0) and
                    (status not in {"PartiallyFilled", "PartiallyFilledCanceled"} or 0 < filled < qty))
        except (KeyError, TypeError, ValueError):
            return False

    def _verify_order_trades(self, state: dict, proof: dict, now_ms: int) -> None:
        if proof.get("fills_confirmed") or not proof.get("terminal"):
            return
        if now_ms < proof.get("check_after", 0) or not self.read_retry_due(state, "order_fills", now_ms):
            return
        proof["check_after"] = now_ms + 3000
        order = proof["terminal"]
        try:
            rows = self.exchange.order_executions(order["orderId"], order["orderLinkId"])
        except Exception as error:
            self._read_failure(state, now_ms, "order_fills", error, "Could not verify trades for the original order")
            return
        self.record_read_success(state, "order_fills")
        proof["fills_confirmed"] = confirmed_order_fills(rows, order=order, side=proof["side"])
        if not proof["fills_confirmed"]:
            self._order_alert(state, now_ms, "Bybit trade history does not yet explain the original order quantity.")

    def _recover_entries(self, state: dict, signal: dict, config: Any, context: dict, now_ms: int) -> None:
        """Release only our transient gate, after two distinct GET-only reconciliations."""
        gate = state.get("order_recovery")
        api = state.get("api_outage")
        if gate:
            for proof in gate["orders"].values():
                self._verify_order_trades(state, proof, now_ms)
            if not all(p.get("fills_confirmed") for p in gate["orders"].values()):
                pending = state.get("pending") or {}
                waiting_maker = (pending.get("working_verified") and not pending.get("cancel_intent") and
                                 now_ms < pending.get("expires_at", 0))
                if not waiting_maker:
                    self._order_alert(state, now_ms, "The original order is still unresolved. Check its status and any ETH position on Bybit.")
                return
        outage = gate or api
        if (api or {}).get("sources", {}).get("data_refresh", {}).get("status") == "retrying":
            return
        if not gate and (api or {}).get("until_flat") and state.get("position"):
            # Management keeps running. An unresolved exit or risk violation
            # cannot be cleared merely because the same position is visible.
            return
        if (not outage or state.get("pending") or state.get("protection_pending") or
                (state.get("position") or {}).get("flat_observations") or
                now_ms < outage.get("next_check_at", 0) or
                any(now_ms < source.get("next_retry_at", 0) for source in (api or {}).get("sources", {}).values())):
            return
        account, market = context.get("account") or {}, context.get("market") or {}
        fetched = number(account.get("fetched_at"), -1)
        if (fetched <= max(outage.get("last_failure_at", 0), (api or {}).get("last_failure_at", 0)) or fetched <= (outage.get("last_account_at") or 0) or
                not 0 <= now_ms - fetched <= 15_000 or
                not 0 <= now_ms - number(market.get("received_at"), -1e15) <= 15_000):
            return
        # Activation checks validate permission, collateral, signal, instrument,
        # leverage and metadata. Owned positions are separately reconciled below.
        validation_context = copy.deepcopy(context)
        validation_context["account"]["positions"] = []
        validation_context["account"]["orders"] = []
        validation = readiness(signal, config, validation_context, now_ms)
        if not validation.get("activation_ready"):
            if gate:
                self._order_alert(state, now_ms, "Account readiness checks are delaying order recovery. See the dashboard for details.")
            outage["recovery_observations"] = 0
            return
        outage["next_check_at"] = now_ms + 3000
        began = time.monotonic()
        try:
            cached_positions = validate_positions(account.get("positions"))
            cached_orders = validate_open_orders(account.get("orders"))
            positions = validate_positions(self.exchange.positions(None))
            orders = validate_open_orders(self.exchange.open_orders(None))
            slots = validate_position_slots(self.exchange.positions("ETHUSDT"))
        except Exception as error:
            self._read_failure(state, now_ms, "recovery", error,
                               "API recovery could not verify account positions and orders")
            return
        effective_now = now_ms + int((time.monotonic() - began) * 1000)
        if (effective_now - now_ms > 5000 or effective_now - fetched > 15000 or
                effective_now - number(market.get("received_at"), -1e15) > 15000):
            outage["recovery_observations"] = 0
            return
        owned = state.get("position")

        def matches(rows: list, working: list) -> bool:
            nonzero = [p for p in rows if dec(p["size"]) > 0]
            if not owned:
                return not nonzero and not working
            if len(nonzero) != 1:
                return False
            current = nonzero[0]
            if (current["symbol"] != "ETHUSDT" or current["positionIdx"] != 0 or
                    current["side"] != owned["side"] or not self._entry_price_matches(current, owned) or
                    abs(dec(current["size"]) - dec(owned["quantity"])) > dec(owned["quantity_step"]) / 2):
                return False
            stop = stop_value(current)
            if stop is None or abs(stop - dec(owned["stop"])) >= dec(owned["tick_size"]) / 2:
                return False
            # Only the exchange-hosted full-position stop may coexist with an
            # owned position and no journaled working order.
            if (gate or (api or {}).get("execution_hold")) and (len(working) != 1 or working[0].get("triggerBy") != "LastPrice" or
                         number(working[0].get("qty"), -1) != number(owned["quantity"]) or
                         working[0].get("parentOrderLinkId") not in (None, "", owned["order_link_id"])):
                return False
            return all(order["symbol"] == "ETHUSDT" and order.get("positionIdx") == 0 and
                       order.get("stopOrderType") == "StopLoss" and order.get("orderType") == "Market" and
                       order.get("orderStatus") == "Untriggered" and order.get("reduceOnly") is True and
                       order.get("closeOnTrigger") is True and order["side"] != owned["side"] and
                       abs(number(order.get("triggerPrice"), -1) - number(owned["stop"])) < number(owned["tick_size"]) / 2
                       for order in working)

        # Order history may become terminal before the working-order list catches up.
        if gate and orders:
            terminals = [p["terminal"] for p in gate["orders"].values() if p.get("terminal")]
            stale = [row for row in orders if any(row["orderId"] == end["orderId"] and
                     row.get("orderLinkId") == end["orderLinkId"] and row["symbol"] == end["symbol"] and
                     row["side"] == end["side"] for end in terminals)]
            if stale and matches(positions, [row for row in orders if row not in stale]):
                outage["recovery_observations"] = 0
                self._order_alert(state, now_ms, "Bybit still lists the original terminal order as working. Waiting for it to disappear.")
                return
        if gate and owned and (not orders or not owned.get("protected")):
            outage["recovery_observations"] = 0
            self._order_alert(state, now_ms, "The full-position protective stop is not visible in Bybit working orders.", immediate=True)
            return
        if not matches(positions, orders) or not matches(slots, orders):
            outage["recovery_observations"] = 0
            self._halt(state, effective_now, "Account positions, orders or protection differ from the journal. Rechecking before new entries")
            return
        if not matches(cached_positions, cached_orders):
            # The independently refreshed account can briefly lag a just-filled
            # exit/entry. Require corroboration; do not invent a permanent halt
            # from that lag when the newer direct account read matches exactly.
            outage["recovery_observations"] = 0
            return
        self.record_read_success(state, "recovery")
        outage["recovery_observations"] = outage.get("recovery_observations", 0) + 1
        outage["last_account_at"] = fetched
        if outage["recovery_observations"] < 2:
            return
        started_at = outage["started_at"]
        if gate:
            state["order_recovery"] = None
        else:
            if api.get("execution_hold"):
                state.update(halted=False, last_error=None)
            state["api_outage"] = None
        state["retry"] = None
        state["next_entry_after"] = (effective_now // FOUR_HOURS + 1) * FOUR_HOURS
        if gate:
            self._event(state, effective_now, "order_reconciled",
                        "Original order, fills, positions and working orders verified. The order hold has cleared.",
                        order_link_ids=list(gate["orders"]), next_entry_after=state["next_entry_after"])
            return
        self._event(state, effective_now, "api_recovered",
                    "Fresh account and protection checks passed twice; automatic API block cleared; owner pause and live settings preserved",
                    outage_started_at=started_at, next_entry_after=state["next_entry_after"])

    def _submit(self, state: dict, pending: dict, now_ms: int) -> None:
        if self.persist is None:
            raise ValueError("Durable persistence is required before order submission")
        if pending["kind"] == "entry":
            # Cached readiness cannot establish that the owner has not placed
            # another order since polling. Recheck the entire USDT-linear account
            # directly before our one submission attempt. External concurrent
            # activity still requires exclusive account use (exchange TOCTOU).
            guard_started = time.monotonic()
            try:
                positions = validate_positions(self.exchange.positions(None))
                orders = validate_open_orders(self.exchange.open_orders(None))
            except Exception as error:
                self._read_failure(state, now_ms, "entry_preflight", error,
                                   "Entry aborted: fresh position/order preflight failed; no order was submitted")
                self._save(state)
                return
            elapsed_ms = int((time.monotonic() - guard_started) * 1000)
            effective_now = now_ms + elapsed_ms
            if any(dec(p["size"]) > 0 for p in positions) or orders:
                self._halt(state, now_ms, "Entry aborted: fresh account check found an existing position or working order")
                self._save(state)
                return
            if (elapsed_ms > 5000 or effective_now - pending.get("decision_time", pending["signal_time"]) >= MINUTE or
                    effective_now - pending["proposal"]["market_received_at"] > 15000 or
                    (pending["proposal"].get("signal_kind") == "forming" and
                     (effective_now - number(pending["proposal"].get("signal_observed_at"), -1e15) > 15000 or
                      effective_now - number(pending["proposal"].get("signal_exchange_time"), -1e15) > 15000))):
                self._halt(state, now_ms, "Entry aborted: preflight outlasted the decision or fresh-price window")
                self._save(state)
                return
            proposal = pending["proposal"]
            if proposal.get("stop_anchor_mode") == "eth_1m" and (
                    proposal.get("stop_anchor_time") != effective_now // MINUTE * MINUTE - MINUTE or
                    not 0 <= effective_now - number(proposal.get("stop_anchor_observed_at"), -1e15) <= 15000 or
                    not 0 <= effective_now - number(proposal.get("stop_anchor_exchange_time"), -1e15) <= 15000):
                self._halt(state, now_ms, "Entry aborted: ETH one-minute stop reference became stale or the minute changed during preflight")
                self._save(state)
                return
        state["pending"] = pending
        # A persistence failure escapes BEFORE the only HTTP submission attempt.
        self._save(state)

        try:
            response = self.exchange.place_order(pending["params"])
        except ExchangeError as exc:
            if getattr(exc, "not_submitted", False):
                # A shared client cooldown may begin after preflight. This is
                # proven local rejection before HTTP, never an unknown write.
                state["pending"] = None
                if pending["kind"] == "exit":
                    state["position"]["exit_maker_attempted" if pending.get("exit_order_mode") == "maker" else "exit_attempted"] = False
                self._read_failure(state, now_ms, "submission_preflight", exc,
                                   "API cooldown blocked submission locally; no order was submitted")
            elif exc.uncertain:
                pending["status"] = "unknown"
                self._track_order(state, pending, now_ms)
            else:
                pending["status"] = "rejected"
                self._event(state, now_ms, "order_rejected", str(exc), order_link_id=pending["order_link_id"])
                state["pending"] = None
                if pending["kind"] == "exit":
                    if pending.get("exit_order_mode") == "maker":
                        state["position"]["exit_maker_done"] = True
                        self._event(state, now_ms, "exit_maker_rejected", "Maker exit rejected; protected position waits for the planned market-fallback deadline")
                    else:
                        self._halt(state, now_ms, "Timeout exit was rejected; position needs attention", until_flat=True)
                else:
                    self._missed_entry(state, pending, now_ms)
        except Exception:
            pending["status"] = "unknown"
            self._track_order(state, pending, now_ms)
        else:
            result = response.get("result") if isinstance(response, dict) else None
            if (isinstance(result, dict) and isinstance(result.get("orderId"), str) and result["orderId"] and
                    result.get("orderLinkId", pending["order_link_id"]) == pending["order_link_id"]):
                pending.update(status="acknowledged", order_id=result["orderId"])
                state.setdefault("owned_order_ids", []).append(pending["order_id"])
                state["owned_order_ids"] = state["owned_order_ids"][-2000:]
                self._event(state, now_ms, "order_acknowledged", "Order acknowledged; fill and protection remain unconfirmed",
                            order_link_id=pending["order_link_id"])
            else:
                pending["status"] = "unknown"
                self._track_order(state, pending, now_ms)
        self._save(state)

    def _cancel_maker(self, state: dict, now_ms: int, reason: str, *, exit_order: bool = False) -> None:
        pending = state.get("pending")
        if not pending:
            return
        maker = (pending.get("kind") == "exit" and pending.get("exit_order_mode") == "maker") if exit_order else (
            pending.get("kind") == "entry" and pending.get("entry_order_mode") == "maker")
        if not maker:
            return
        if pending.get("cancel_intent"):
            return
        if self.persist is None:
            self._halt(state, now_ms, "Cannot cancel maker remainder without durable persistence")
            return
        params = {"category": "linear", "symbol": "ETHUSDT", "orderLinkId": pending["order_link_id"]}
        pending["cancel_intent"] = {"created_at": now_ms, "status": "intent", "reason": reason, "params": params}
        self._save(state)
        try:
            self.exchange.cancel_order(params)
        except Exception as error:
            if isinstance(error, ExchangeError) and getattr(error, "not_submitted", False):
                pending.pop("cancel_intent", None)
                self._read_failure(state, now_ms, "cancellation_preflight", error,
                                   "API cooldown blocked cancellation locally; existing order remains pending")
            else:
                pending["cancel_intent"]["status"] = "unknown"
                self._track_order(state, pending, now_ms)
        else:
            pending["cancel_intent"]["status"] = "acknowledged"
            self._event(state, now_ms, "maker_cancel_acknowledged", "Maker remainder cancellation acknowledged; final fill status is being reconciled", reason=reason)
        self._save(state)

    def _closed(self, state: dict, now_ms: int, reason: str, *, exit_order_id: str | None = None) -> None:
        position = state.get("position")
        if position:
            trade = copy.deepcopy(position)
            trade["quantity"] = position.get("initial_quantity", position["quantity"])
            trade.update(id=position["order_link_id"], status="CLOSED", exit_confirmed_at=now_ms,
                         exit_reason=reason, exit_order_id=exit_order_id,
                         exit_price=None, realized_pnl=None,
                         reconciliation="Exit confirmed flat; price and PnL require exchange execution reconciliation")
            state.setdefault("closed_trades", []).append(trade)
            state["closed_trades"] = state["closed_trades"][-2000:]
        state["position"] = None
        state["protection_pending"] = None
        state["retry"] = None
        state["last_exit_minute"] = now_ms // MINUTE
        self._event(state, now_ms, "position_closed", "Exchange position is flat", reason=reason)

    def _missed_entry(self, state: dict, pending: dict, now_ms: int) -> None:
        """Only a definitively unfilled maker attempt can open a retry window."""
        if (pending.get("entry_order_mode") != "maker" or state.get("entries_paused") or
                state.get("halted") or state.get("api_outage") or state.get("order_recovery") or state.get("disable_after_flat") or state.get("position") or
                state.get("retry_cancelled")):
            return
        if pending["signal_time"] != now_ms // FOUR_HOURS * FOUR_HOURS:
            return
        retry = state.get("retry")
        if not retry or retry.get("signal_time") != pending["signal_time"]:
            retry = {"signal_time": pending["signal_time"],
                     "original_direction": pending["proposal"]["direction"],
                     "last_decision_time": None}
        retry["missed_at"] = now_ms
        state["retry"] = retry

    @staticmethod
    def _fresh_forming(config: dict, context: dict, now_ms: int) -> dict | None:
        interval = config.get("retry_interval_minutes", 15)
        if isinstance(interval, bool) or not isinstance(interval, int) or interval not in {5, 15, 30, 60}:
            return None
        decision = now_ms // (interval * MINUTE) * (interval * MINUTE)
        forming = context.get("forming_signal") or {}
        observed = number(forming.get("observed_at"), -1)
        exchange_time = number(forming.get("exchange_time"), -1)
        if (forming.get("signal_kind") != "forming" or forming.get("ready") is not True or
                forming.get("direction") not in {"LONG", "SHORT", "NEUTRAL"} or
                forming.get("decision_time") != decision or
                forming.get("signal_time") != now_ms // FOUR_HOURS * FOUR_HOURS or
                not 0 <= now_ms - decision < MINUTE or
                not decision <= exchange_time <= observed <= now_ms or
                now_ms - observed > 15000 or now_ms - exchange_time > 15000):
            return None
        return forming

    def _end_retry_sequence(self, state: dict, forming: dict, origin_signal_time: int, now_ms: int) -> None:
        reason = "neutral" if forming["direction"] == "NEUTRAL" else "direction_changed"
        state["retry"] = None
        state["retry_cancelled"] = {
            "signal_time": forming["signal_time"], "origin_signal_time": origin_signal_time,
            "decision_time": forming["decision_time"], "direction": forming["direction"],
            "reason": reason, "cancelled_at": now_ms}
        self._event(state, now_ms, "retry_sequence_ended",
                    "BTC signal became neutral or changed direction; this entry sequence is ended until a later four-hour decision",
                    reason=reason, direction=forming["direction"])
        # Commit the block before attempting cancellation. A fill racing that
        # cancellation is still adopted and protected by ordinary reconciliation.
        self._save(state)

    def _monitor_entry_signal(self, state: dict, config: dict, context: dict, now_ms: int) -> None:
        pending = state.get("pending")
        if not pending or pending.get("kind") != "entry" or pending.get("entry_order_mode") != "maker":
            return
        cancelled = state.get("retry_cancelled")
        if cancelled:
            # Recover a crash between committing the sequence block and
            # committing its cancellation intent; never reopen that sequence.
            if cancelled.get("origin_signal_time") == pending["signal_time"]:
                self._cancel_maker(state, now_ms, "btc_signal_changed")
            return
        if config.get("retry_direction_mode", "cancel_on_change") != "cancel_on_change":
            return
        forming = self._fresh_forming(config, context, now_ms)
        if not forming:
            return
        decision = forming["decision_time"]
        if decision <= pending["created_at"] or decision <= pending.get("last_signal_check_time", 0):
            return
        pending["last_signal_check_time"] = decision
        if forming["direction"] != pending["proposal"]["direction"]:
            self._end_retry_sequence(state, forming, pending["signal_time"], now_ms)
            self._cancel_maker(state, now_ms, "btc_signal_changed")
        else:
            self._save(state)

    def _protection_issue(self, state: dict, now_ms: int, message: str) -> None:
        if state.get("order_recovery"):
            state["order_recovery"]["recovery_observations"] = 0
            self._order_alert(state, now_ms, message, immediate=True)
        else:
            self._halt(state, now_ms, message)

    def _repair_stop(self, state: dict, now_ms: int) -> None:
        position = state.get("position")
        if not position or position.get("protection_repair_attempted"):
            return
        if self.persist is None:
            self._halt(state, now_ms, "Cannot repair protection without durable persistence")
            return
        position["protection_repair_attempted"] = True
        params = {"category": "linear", "symbol": "ETHUSDT", "positionIdx": 0,
                  "stopLoss": position["stop"], "slTriggerBy": "LastPrice",
                  "tpslMode": "Full", "slOrderType": "Market"}
        state["protection_pending"] = {"created_at": now_ms, "status": "intent", "params": params}
        self._protection_issue(state, now_ms, "Expected stop is missing; one fixed-stop repair is being attempted")
        self._save(state)
        try:
            self.exchange.set_trading_stop(params)
        except Exception as error:
            if isinstance(error, ExchangeError) and getattr(error, "not_submitted", False):
                state["protection_pending"] = None
                position.pop("protection_repair_attempted", None)
                self._read_failure(state, now_ms, "protection_preflight", error,
                                   "API cooldown blocked stop repair locally; inspect the position immediately")
            else:
                state["protection_pending"]["status"] = "unknown"
                self._protection_issue(state, now_ms, "Protective-stop repair outcome is uncertain; inspect the position immediately")
        else:
            state["protection_pending"]["status"] = "acknowledged"
            self._event(state, now_ms, "protection_acknowledged", "Fixed-stop repair acknowledged; exchange verification pending")
        self._save(state)

    def _reconcile_protection(self, state: dict, now_ms: int) -> None:
        pending, position = state.get("protection_pending"), state.get("position")
        if not pending or not position:
            return
        if not self.read_retry_due(state, "protection", now_ms):
            return
        try:
            rows = self._owned_positions(self.exchange.positions("ETHUSDT"))
        except Exception as error:
            self._reset_flat_confirmation(state)
            self._read_failure(state, now_ms, "protection", error,
                               "Protective-stop verification failed; inspect the position immediately")
            return
        self.record_read_success(state, "protection")
        if rows:
            self._reset_flat_confirmation(state)
        if (len(rows) == 1 and rows[0].get("side") == position["side"] and int(rows[0].get("positionIdx", 0)) == 0
                and abs(number(rows[0].get("size")) - number(position["quantity"])) <= number(position["quantity_step"]) / 2
                and self._entry_price_matches(rows[0], position)):
            stop_ok = abs(number(rows[0].get("stopLoss")) - number(position["stop"])) < number(position["tick_size"]) / 2
            if stop_ok:
                position["protected"] = True
                state["protection_pending"] = None
                self._event(state, now_ms, "protection_repaired", "Original fixed stop confirmed after repair")
                return
        if now_ms - pending["created_at"] > 10_000:
            self._protection_issue(state, now_ms, "Expected stop remains unverified after repair; protect the position immediately")

    def _first_fill_time(self, pending: dict, order: dict, now_ms: int) -> tuple[int, str]:
        if pending.get("first_fill_source") != "execution":
            try:
                rows = self.exchange.order_executions(pending.get("order_id") or order.get("orderId"),
                                                     pending["order_link_id"])
                times = [int(row["execTime"]) for row in rows
                         if isinstance(row, dict) and row.get("execType", "Trade") == "Trade"
                         and row.get("symbol", "ETHUSDT") == "ETHUSDT"
                         and (not row.get("orderLinkId") or row["orderLinkId"] == pending["order_link_id"])
                         and (not row.get("orderId") or not (pending.get("order_id") or order.get("orderId")) or
                              row["orderId"] == (pending.get("order_id") or order.get("orderId")))
                         and number(row.get("execQty")) > 0
                         and number(row.get("execTime")) >= pending["created_at"]
                         # first_fill_observed_at is the tick-start timestamp,
                         # captured BEFORE HTTP reads. A fill returned by those
                         # reads can occur later, so that frozen value must not
                         # permanently exclude the actual fill. An execution
                         # after this tick's start is accepted on the next poll.
                         and number(row.get("execTime")) <= now_ms]
                if times:
                    pending["first_fill_at"] = min(times)
                    pending["first_fill_source"] = "execution"
            except Exception:
                pass
        if not pending.get("first_fill_at"):
            # Never use a cancellation's updatedTime as an entry timestamp.
            # Order creation is a conservative earlier bound if fills lag in API.
            pending["first_fill_at"] = int(number(order.get("createdTime"), pending["created_at"]))
            pending["first_fill_source"] = "order_creation_conservative"
        return pending["first_fill_at"], pending["first_fill_source"]

    def _adopt_fill(self, state: dict, pending: dict, order: dict, position: dict, now_ms: int) -> bool:
        proposal = pending["proposal"]
        cum_qty = number(order.get("cumExecQty"), -1)
        size = number(position.get("size"), -1)
        step = number(proposal["quantity_step"])
        if (position.get("side") != proposal["side"] or abs(size - cum_qty) > step / 2
                or size > number(proposal["quantity"]) + step / 2):
            self._halt(state, now_ms, "Filled order does not reconcile with exchange position")
            return False
        fill_price = number(position.get("avgPrice"))
        if fill_price <= 0:
            self._halt(state, now_ms, "Filled position is missing its average price")
            return False
        if not self._entry_price_matches(position, {"entry_price": order.get("avgPrice"), "tick_size": proposal["tick_size"]}):
            self._halt(state, now_ms, "Position average entry does not match the tracked order; ownership is unverified")
            return False
        prior = state.get("position")
        if prior and prior.get("order_link_id") != pending["order_link_id"]:
            self._halt(state, now_ms, "A different owned position exists during entry reconciliation")
            return False
        pending.setdefault("first_fill_observed_at", now_ms)
        filled_at, time_source = self._first_fill_time(pending, order, now_ms)
        first_observation = prior is None
        # Persisted pre-upgrade proposals retain their original minute clock.
        hold_clock = proposal.get("hold_clock", "entry_minute")
        candidate_deadline = (filled_at + proposal["hold_minutes"] * MINUTE if hold_clock == "fill_time"
                              else (filled_at // MINUTE + proposal["hold_minutes"]) * MINUTE)
        deadline = min(prior["deadline"], candidate_deadline) if prior and "deadline" in prior else candidate_deadline
        timing_recovered = (prior and prior.get("hold_clock") == "fill_time" and
                            prior.get("entry_time_source") != "execution" and time_source == "execution" and
                            not prior.get("exit_attempted") and not prior.get("exit_maker_attempted"))
        if timing_recovered:
            # Only a new-policy position with an explicitly provisional clock
            # can replace its earlier conservative bound with verified fill time.
            deadline = candidate_deadline
        owned = prior or {}
        owned.update(symbol="ETHUSDT", side=proposal["side"], direction=proposal["direction"],
                     quantity=str(position["size"]), entry_price=fill_price, stop=proposal["stop"],
                     entry_time=filled_at, entry_time_source=time_source,
                     deadline=deadline, deadline_conservative=deadline < candidate_deadline or time_source != "execution",
                     order_link_id=pending["order_link_id"], signal_time=pending["signal_time"],
                     entry_order_id=pending.get("order_id") or order.get("orderId"),
                     tick_size=proposal["tick_size"], quantity_step=proposal["quantity_step"],
                     entry_order_mode=pending.get("entry_order_mode", "market"))
        owned.setdefault("exit_attempted", False)
        owned.setdefault("hold_clock", hold_clock)
        owned.setdefault("hold_minutes", proposal["hold_minutes"])
        owned.setdefault("entry_created_at", pending["created_at"])
        owned.setdefault("first_fill_observed_at", pending["first_fill_observed_at"])
        if hold_clock == "fill_time" and time_source != "execution":
            owned.setdefault("fill_time_next_check_at", now_ms + 30000)
            if first_observation:
                self._event(state, now_ms, "fill_time_unconfirmed",
                            "First fill timestamp is not yet available; the holding deadline uses an earlier conservative bound while execution timestamps are retried")
        elif timing_recovered:
            self._event(state, now_ms, "fill_time_confirmed",
                        "First exchange fill timestamp confirmed; holding deadline now uses the exact first fill time", entry_time=filled_at, deadline=deadline)
        for key in ("stop_anchor_mode", "stop_anchor_close", "stop_anchor_time",
                    "stop_anchor_observed_at", "stop_anchor_exchange_time"):
            if key in proposal:
                owned.setdefault(key, proposal[key])
        owned["initial_quantity"] = str(position["size"])
        # Older persisted proposals/positions retain their original market exit.
        owned.setdefault("exit_order_mode", proposal.get("exit_order_mode", "market"))
        owned.setdefault("exit_maker_wait_seconds", proposal.get("exit_maker_wait_seconds", 900))
        owned["exit_maker_deadline"] = deadline + owned["exit_maker_wait_seconds"] * 1000
        state["position"] = owned
        state["retry"] = None
        observed_stop = stop_value(position)
        stop_ok = observed_stop is not None and abs(observed_stop - dec(proposal["stop"])) < dec(proposal["tick_size"]) / 2
        owned["protected"] = stop_ok
        owned["stop_state_unknown"] = observed_stop is None
        d = 1 if proposal["direction"] == "LONG" else -1
        actual_risk = size * d * (fill_price - number(proposal["stop"]))
        owned["actual_price_risk"] = actual_risk
        if observed_stop is None:
            self._protection_issue(state, now_ms, "Protective stop state is unknown; no repair was submitted; owned-position exit management remains active")
        elif not stop_ok:
            if observed_stop == 0:
                self._protection_issue(state, now_ms, "Filled position has no verified stop. Checking the fixed-stop repair.")
                self._repair_stop(state, now_ms)
            else:
                self._halt(state, now_ms, "Filled position has no verified expected stop; inspect and protect it immediately")
        if actual_risk <= 0 or actual_risk > proposal["planned_price_risk"] * 1.05:
            self._halt(state, now_ms, "Actual fill materially changed planned stop risk; fixed protection remains and new entries are halted", until_flat=True)
        elif first_observation and stop_ok:
            self._event(state, now_ms, "position_opened", "Fill and fixed stop confirmed",
                        quantity=position["size"], entry_price=fill_price, stop=proposal["stop"])
        return True

    def _warn_unresolved_maker(self, state: dict, pending: dict, now_ms: int) -> None:
        if pending.get("kind") != "entry" or pending.get("entry_order_mode") != "maker":
            return
        cancel = pending.get("cancel_intent")
        if cancel and now_ms - cancel["created_at"] >= 30_000:
            self._track_order(state, pending, now_ms)
        position = state.get("position")
        if position and now_ms >= position["deadline"]:
            self._track_order(state, pending, now_ms)
            self._order_alert(state, now_ms, "Position timeout is overdue: entry remainder remains unresolved, so safe closure cannot be completed; inspect the exchange order", immediate=True)

    def _stop_close(self, state: dict, proof: dict, now_ms: int, entry_link: str, side: str,
                    stop: str, quantity: Decimal, since_ms: int) -> bool:
        if proof.get("stop_close_id") and proof.get("stop_close_quantity") == str(quantity):
            return True
        if now_ms < proof.get("stop_check_after", 0) or not self.read_retry_due(state, "stop_history", now_ms):
            return False
        proof["stop_check_after"] = now_ms + 15000
        try:
            close_id = self.exchange.confirmed_stop_close(entry_link, side, stop, quantity, since_ms, now_ms)
        except Exception as error:
            self._read_failure(state, now_ms, "stop_history", error, "Could not verify the linked protective close")
            return False
        self.record_read_success(state, "stop_history")
        if close_id:
            proof.update(stop_close_id=close_id, stop_close_quantity=str(quantity))
        return bool(close_id)

    def _reconcile(self, state: dict, now_ms: int) -> None:
        pending = state.get("pending")
        if not pending:
            return
        cancel = pending.get("cancel_intent") or {}
        # "intent" can survive a crash on either side of the actual HTTP write.
        if (pending.get("status") in {"intent", "unknown"} or cancel.get("status") in {"intent", "unknown"} or
                (cancel and now_ms - cancel["created_at"] >= 30000)):
            self._track_order(state, pending, now_ms)
        if not self.read_retry_due(state, "order_reconciliation", now_ms):
            return
        maker = pending.get("kind") == "entry" and pending.get("entry_order_mode") == "maker"
        if maker:
            deadline_due = state.get("position") and now_ms >= state["position"]["deadline"]
            if state.get("entries_paused") or state.get("halted") or state.get("disable_after_flat"):
                self._cancel_maker(state, now_ms, "entries_paused")
            elif deadline_due:
                self._cancel_maker(state, now_ms, "position_timeout")
            elif now_ms >= pending["expires_at"]:
                self._cancel_maker(state, now_ms, "maker_deadline")
        try:
            order = self.exchange.order(pending["order_link_id"])
            slots = self.exchange.positions("ETHUSDT")
            if state.get("order_recovery"):
                slots = validate_position_slots(slots)
            positions = self._owned_positions(slots)
        except Exception as error:
            self._reset_flat_confirmation(state)
            self._read_failure(state, now_ms, "order_reconciliation", error,
                               "Could not reconcile submitted order; further orders are blocked")
            if not self.transient_read_error(error):
                self._warn_unresolved_maker(state, pending, now_ms)
            return
        self.record_read_success(state, "order_reconciliation")
        if positions:
            self._reset_flat_confirmation(state)
        if len(positions) > 1 or any(p["positionIdx"] != 0 for p in positions):
            self._halt(state, now_ms, "Unexpected position mode during reconciliation")
            return
        terminal_states = {"Filled", "Cancelled", "Rejected", "PartiallyFilledCanceled", "Deactivated"}
        proof = (state.get("order_recovery") or {}).get("orders", {}).get(pending["order_link_id"])
        if proof is not None:
            if positions and proof.get("stop_close_id"):
                self._halt(state, now_ms, "An ETH position appeared after its full protective close was verified. Ownership requires review.")
                return
            previous = proof.get("terminal")
            if order is None:
                order = previous
            if order is not None and not self._matches_intent(order, pending):
                self._order_alert(state, now_ms, "The Bybit order record does not match the saved submission. Inspect the order and protective stop.", immediate=True)
                return
            if previous and any(order.get(k) != previous.get(k) for k in ("orderId", "orderStatus", "cumExecQty", "avgPrice")):
                self._halt(state, now_ms, "Bybit returned conflicting terminal records for the original order")
                return
        terminal = order is not None and order.get("orderStatus") in terminal_states
        if proof is not None:
            pending["working_verified"] = bool(order and order.get("orderStatus") in {"New", "PartiallyFilled"})
        if proof is not None and terminal:
            if not proof.get("terminal"):
                fields = ("orderId", "orderLinkId", "symbol", "side", "qty", "price", "positionIdx",
                          "orderType", "timeInForce", "reduceOnly", "orderStatus", "cumExecQty", "avgPrice",
                          "createdTime", "updatedTime")
                proof["terminal"] = {key: order[key] for key in fields if key in order}
                self._save(state)
            self._verify_order_trades(state, proof, now_ms)
        if order and order.get("orderId") and not pending.get("order_id"):
            pending["order_id"] = order["orderId"]
            owned_ids = state.setdefault("owned_order_ids", [])
            if order["orderId"] not in owned_ids:
                owned_ids.append(order["orderId"])
                state["owned_order_ids"] = owned_ids[-2000:]
        if not terminal:
            self._reset_flat_confirmation(state)
            self._warn_unresolved_maker(state, pending, now_ms)
        if pending["kind"] == "exit":
            self._reconcile_exit(state, pending, order, positions, terminal, now_ms)
            return
        if order is None:
            self._reset_flat_confirmation(state)
            if positions and proof is not None:
                self._order_alert(state, now_ms, "Bybit shows an ETH position before its entry order can be verified. Check the position and stop.", immediate=True)
            if now_ms - pending["created_at"] > 30_000:
                self._track_order(state, pending, now_ms)
                self._warn_unresolved_maker(state, pending, now_ms)
            return
        cum_qty = number(order.get("cumExecQty"), -1)
        if cum_qty < 0:
            self._reset_flat_confirmation(state)
            self._halt(state, now_ms, "Order filled quantity is invalid; reconciliation remains pending")
            return
        if proof is not None:
            # Order and position endpoints are sampled sequentially. A delayed
            # quantity is common while fills race the API, even after cancel.
            if (positions and positions[0].get("side") == pending["params"]["side"] and
                    (abs(number(positions[0]["size"]) - cum_qty) > number(pending["proposal"]["quantity_step"]) / 2 or
                     not self._entry_price_matches(positions[0], {"entry_price": order.get("avgPrice"),
                                                                 "tick_size": pending["proposal"]["tick_size"]}))):
                self._order_alert(state, now_ms, "Bybit order fills and ETH position details disagree. Check position protection.", immediate=stop_value(positions[0]) != dec(pending["proposal"]["stop"]))
                return
            if cum_qty > 0 and not positions:
                explained = terminal and self._stop_close(state, proof, now_ms, pending["order_link_id"],
                    pending["params"]["side"], pending["proposal"]["stop"], dec(order["cumExecQty"]), pending["created_at"])
                if not explained:
                    self._order_alert(state, now_ms, "Bybit reports an entry fill but the position is flat. Checking for its linked stop execution.", immediate=True)
                    if maker and not terminal:
                        self._cancel_maker(state, now_ms, "filled_position_not_visible")
                    return
        if cum_qty <= 0:
            if positions:
                self._track_order(state, pending, now_ms)
            elif terminal:
                state["pending"] = None
                self._missed_entry(state, pending, now_ms)
                self._event(state, now_ms, "entry_unfilled", "Entry completed without a fill; signal skipped without market fallback")
            return
        if positions:
            if not self._adopt_fill(state, pending, order, positions[0], now_ms):
                return
            if terminal:
                state["pending"] = None
            elif maker:
                # Cancel the remaining quantity promptly at first partial fill.
                # Never submit an add-on order or average into the position.
                self._cancel_maker(state, now_ms, "partial_fill")
                self._warn_unresolved_maker(state, pending, now_ms)
            return
        if not terminal:
            self._reset_flat_confirmation(state)
            if maker:
                self._cancel_maker(state, now_ms, "filled_position_not_visible")
            self._track_order(state, pending, now_ms)
            return
        # An entry-minute stop may flatten a partial/full fill before polling.
        confirmed_flat = self._confirm_flat(pending, now_ms)
        if not confirmed_flat or now_ms - pending["created_at"] < 3000:
            return
        proposal = pending["proposal"]
        filled_at, time_source = self._first_fill_time(pending, order, now_ms)
        if not state.get("position"):
            state["position"] = {"order_link_id": pending["order_link_id"],
                                 "entry_order_id": pending.get("order_id"), "symbol": "ETHUSDT",
                                 "direction": proposal["direction"], "side": proposal["side"],
                                 "quantity": str(cum_qty), "entry_price": number(order.get("avgPrice")) or None,
                                 "entry_time": filled_at, "entry_time_source": time_source,
                                 "stop": proposal["stop"], "signal_time": pending["signal_time"]}
        self._closed(state, now_ms, "exchange_exit", exit_order_id=(proof or {}).get("stop_close_id"))
        state["pending"] = None

    def _check_owned_stop(self, state: dict, current: dict, now_ms: int) -> None:
        position = state["position"]
        observed_stop = stop_value(current)
        stop_ok = observed_stop is not None and abs(observed_stop - dec(position["stop"])) < dec(position["tick_size"]) / 2
        position["protected"] = stop_ok
        position["stop_state_unknown"] = observed_stop is None
        if observed_stop is None:
            self._protection_issue(state, now_ms, "Protective stop state is unknown; no repair was submitted; owned-position exit management remains active")
        elif not stop_ok:
            if observed_stop == 0:
                self._protection_issue(state, now_ms, "Expected fixed stop is missing. Checking the fixed-stop repair.")
                self._repair_stop(state, now_ms)
            else:
                self._halt(state, now_ms, "Expected fixed stop is missing or changed; inspect exchange position")

    def _refresh_fill_time(self, state: dict, now_ms: int) -> None:
        """Recover lagging execution timestamps without extending any started exit."""
        position = state["position"]
        if (position.get("hold_clock") != "fill_time" or position.get("entry_time_source") == "execution" or
                position.get("exit_attempted") or position.get("exit_maker_attempted") or
                now_ms < position.get("fill_time_next_check_at", 0)):
            return
        if not all(key in position for key in ("entry_created_at", "first_fill_observed_at", "hold_minutes")):
            return  # Pre-upgrade positions must retain their frozen clock.
        position["fill_time_next_check_at"] = now_ms + 30000
        position["fill_time_lookup_attempts"] = position.get("fill_time_lookup_attempts", 0) + 1
        tracking = {"order_id": position.get("entry_order_id"), "order_link_id": position["order_link_id"],
                    "created_at": position["entry_created_at"], "first_fill_observed_at": position["first_fill_observed_at"],
                    "first_fill_at": position["entry_time"], "first_fill_source": position["entry_time_source"]}
        filled_at, source = self._first_fill_time(tracking, {}, now_ms)
        if source != "execution":
            return
        deadline = filled_at + position["hold_minutes"] * MINUTE
        position.update(entry_time=filled_at, entry_time_source="execution", deadline=deadline,
                        deadline_conservative=False,
                        exit_maker_deadline=deadline + position.get("exit_maker_wait_seconds", 900) * 1000)
        self._event(state, now_ms, "fill_time_confirmed",
                    "First exchange fill timestamp confirmed; holding deadline now uses the exact first fill time",
                    entry_time=filled_at, deadline=deadline)

    def _reconcile_exit(self, state: dict, pending: dict, order: dict | None,
                        positions: list, terminal: bool, now_ms: int) -> None:
        """A market fallback requires a terminal maker and matching remaining size."""
        position = state.get("position")
        maker = pending.get("exit_order_mode") == "maker"
        if not position:
            self._halt(state, now_ms, "Exit has no recorded owned position; reconciliation remains pending")
            return
        if order is None:
            # The order lookup can briefly lag an acknowledged submission. Keep
            # the same grace as entries while retaining exclusive pending intent.
            # Quantity changes cannot be attributed until its fills are visible.
            if positions:
                current = positions[0]
                if (len(positions) != 1 or current.get("side") != position["side"] or
                        not self._entry_price_matches(current, position)):
                    self._halt(state, now_ms, "Exit position identity changed while its order is unresolved")
                elif abs(number(current["size"]) - number(position["quantity"])) <= number(position["quantity_step"]) / 2:
                    self._check_owned_stop(state, current, now_ms)
            if maker and (not positions or now_ms >= pending["expires_at"]):
                self._cancel_maker(state, now_ms, "position_flat" if not positions else "exit_deadline", exit_order=True)
            if now_ms - pending["created_at"] > 30000:
                self._track_order(state, pending, now_ms)
            return
        before = number(pending.get("quantity_before", pending["params"].get("qty")), -1)
        filled = number((order or {}).get("cumExecQty"), -1)
        step = number(position.get("quantity_step"))
        if order is not None and (before <= 0 or step <= 0 or filled < 0 or filled > before + step / 2):
            self._reset_flat_confirmation(state)
            self._halt(state, now_ms, "Exit filled quantity is invalid; reconciliation remains pending")
            return
        proof = (state.get("order_recovery") or {}).get("orders", {}).get(pending["order_link_id"])
        if positions:
            current = positions[0]
            if (proof is not None and len(positions) == 1 and current.get("side") == position["side"] and
                    self._entry_price_matches(current, position) and step > 0 and
                    abs(number(current["size"]) - (before - filled)) > step / 2):
                self._order_alert(state, now_ms, "The exit fills and ETH position size disagree. Checking again before any fallback.", immediate=True)
                return
            if (len(positions) != 1 or current.get("side") != position["side"] or
                    not self._entry_price_matches(current, position) or step <= 0 or
                    filled < 0 or filled > before + step / 2 or
                    abs(number(current["size"]) - (before - filled)) > step / 2):
                self._halt(state, now_ms, "Exit fills do not reconcile with the owned position; no market fallback was submitted")
                # Cancelling our reduce-only maker cannot increase exposure, but
                # an unexplained position change must never authorize a close.
                if maker and now_ms >= pending["expires_at"]:
                    self._cancel_maker(state, now_ms, "exit_deadline", exit_order=True)
                return
            position["quantity"] = str(current["size"])
            self._check_owned_stop(state, current, now_ms)
        if proof is not None and terminal:
            if not positions and filled < before - step / 2:
                remainder = dec(pending["params"]["qty"]) - dec(order["cumExecQty"])
                if not self._stop_close(state, proof, now_ms, position["order_link_id"], position["side"],
                                        position["stop"], remainder, pending["created_at"]):
                    self._order_alert(state, now_ms, "ETH is flat but the tracked exit only explains part of the close. Checking the protective stop execution.", immediate=True)
                    return
            if not proof.get("fills_confirmed"):
                return
        if not terminal:
            if maker and (not positions or now_ms >= pending["expires_at"]):
                self._cancel_maker(state, now_ms, "position_flat" if not positions else "exit_deadline", exit_order=True)
            cancellation = pending.get("cancel_intent")
            if (cancellation and now_ms - cancellation["created_at"] >= 30000) or (
                    not maker and now_ms - pending["created_at"] > 30000) or (
                    order is None and now_ms - pending["created_at"] > 30000):
                self._track_order(state, pending, now_ms)
            return
        if order is None or number(order.get("cumExecQty"), -1) < 0:
            self._halt(state, now_ms, "Exit filled quantity is invalid; reconciliation remains pending")
            return
        legs = position.setdefault("exit_orders", [])
        if not any(leg["order_link_id"] == pending["order_link_id"] for leg in legs):
            legs.append({"order_link_id": pending["order_link_id"], "order_id": pending.get("order_id"),
                         "mode": "maker" if maker else "market", "filled_quantity": order["cumExecQty"],
                         "status": order.get("orderStatus")})
        if not positions:
            if not self._confirm_flat(pending, now_ms):
                return
            reason = "exchange_exit" if filled < before - step / 2 else pending.get("reason", "timeout")
            self._closed(state, now_ms, reason, exit_order_id=(proof or {}).get("stop_close_id") or pending.get("order_id"))
            state["pending"] = None
            return
        state["pending"] = None
        if maker:
            position["exit_maker_done"] = True
            self._event(state, now_ms, "exit_maker_terminal", "Maker exit is terminal; only the confirmed remaining position can use market fallback", remaining_quantity=position["quantity"])
        else:
            self._halt(state, now_ms, "Exit did not fully close the position. Checking the remaining exposure", until_flat=True)

    def _submit_exit(self, state: dict, now_ms: int, context: dict, *, maker: bool) -> None:
        if not self.read_retry_due(state, "exit_preflight", now_ms):
            return
        guard_started = time.monotonic()
        position = state["position"]
        market = context.get("market") or {}
        price = None
        if maker:
            bid, ask = number(market.get("bid_price")), number(market.get("ask_price"))
            if not (0 <= now_ms - number(market.get("received_at"), -1e15) <= 15000 and 0 < bid < ask):
                # A delayed data refresh cannot extend the fixed exit deadline.
                return
            tick = dec(position["tick_size"])
            quote = dec(ask if position["side"] == "Buy" else bid)
            rounding = ROUND_CEILING if position["side"] == "Buy" else ROUND_FLOOR
            price = decimal_text((quote / tick).to_integral_value(rounding=rounding) * tick)
        # Re-read just before submitting, including after a maker cancellation.
        # A stop or a manual trade may have changed the position since polling.
        try:
            rows = self._owned_positions(self.exchange.positions("ETHUSDT"))
        except Exception as error:
            self._read_failure(state, now_ms, "exit_preflight", error,
                               "Exit preflight failed; no order was submitted")
            return
        self.record_read_success(state, "exit_preflight")
        if not rows:
            return
        if (len(rows) != 1 or rows[0].get("positionIdx") != 0 or rows[0].get("side") != position["side"] or
                not self._entry_price_matches(rows[0], position) or
                abs(dec(rows[0]["size"]) - dec(position["quantity"])) > dec(position["quantity_step"]) / 2):
            self._halt(state, now_ms, "Exit preflight no longer matches the owned position; no order was submitted")
            return
        elapsed_ms = int((time.monotonic() - guard_started) * 1000)
        effective_now = now_ms + elapsed_ms
        if elapsed_ms > 5000:
            self._halt(state, now_ms, "Exit preflight was too slow to verify current ownership; no order was submitted")
            return
        if maker and (effective_now - number(market.get("received_at"), -1e15) > 15000 or
                      effective_now >= position["exit_maker_deadline"]):
            return
        suffix = "-timeout-maker" if maker else "-timeout"
        order_link = "tdx-" + hashlib.sha256((position["order_link_id"] + suffix).encode()).hexdigest()[:28]
        params = {"category": "linear", "symbol": "ETHUSDT", "side": "Sell" if position["side"] == "Buy" else "Buy",
                  "orderType": "Limit" if maker else "Market", "qty": position["quantity"], "positionIdx": 0,
                  "reduceOnly": True, "timeInForce": "PostOnly" if maker else "IOC", "orderLinkId": order_link}
        if maker:
            params["price"] = price
        pending = {"kind": "exit", "reason": "timeout", "order_link_id": order_link,
                   "created_at": now_ms, "status": "intent", "params": params,
                   "exit_order_mode": "maker" if maker else "market", "quantity_before": position["quantity"]}
        if maker:
            position["exit_maker_attempted"] = True
            pending["expires_at"] = position["exit_maker_deadline"]
        else:
            position["exit_attempted"] = True
        self._submit(state, pending, now_ms)

    def _manage_position(self, state: dict, now_ms: int, context: dict) -> bool:
        position = state.get("position")
        if not position:
            return False
        if not self.read_retry_due(state, "position", now_ms):
            return True
        try:
            positions = self._owned_positions(validate_position_slots(self.exchange.positions("ETHUSDT")))
            if not positions and state.get("api_outage"):
                account_rows = validate_positions(self.exchange.positions(None))
                if any(r["symbol"] == "ETHUSDT" and dec(r["size"]) > 0 for r in account_rows):
                    self._reset_flat_confirmation(state)
                    return True
        except Exception as error:
            self._reset_flat_confirmation(state)
            self._read_failure(state, now_ms, "position", error,
                               "Position refresh failed; exchange-hosted stop remains independent of API availability")
            return True
        self.record_read_success(state, "position")
        if not positions:
            if not self._confirm_flat(position, now_ms):
                return True
            recovering_orders = (state.get("order_recovery") or {}).get("orders", {})
            close_id = None
            if recovering_orders:
                # The position may stop out between account verification samples.
                # A manual or unrelated close must never prove the tracked fill.
                proof = recovering_orders.get(position["order_link_id"]) or next(iter(recovering_orders.values()))
                if not self._stop_close(state, proof, now_ms, position["order_link_id"], position["side"],
                                        position["stop"], dec(position["quantity"]), position["entry_time"]):
                    self._order_alert(state, now_ms, "The tracked position is now flat. Checking its closing stop and fills.", immediate=True)
                    return True
                close_id = proof["stop_close_id"]
            self._closed(state, now_ms, "exchange_exit", exit_order_id=close_id)
            return True
        self._reset_flat_confirmation(state)
        proofs = (state.get("order_recovery") or {}).get("orders", {}).values()
        if any(proof.get("stop_close_id") for proof in proofs):
            self._halt(state, now_ms, "An ETH position appeared after its full protective close was verified. Ownership requires review.")
            return True
        current = positions[0]
        if len(positions) != 1 or int(current.get("positionIdx", 0)) != 0 or current.get("side") != position["side"]:
            self._halt(state, now_ms, "Exchange position no longer matches strategy position")
            return True
        if abs(number(current.get("size")) - number(position["quantity"])) > number(position["quantity_step"]) / 2:
            self._halt(state, now_ms, "Position quantity differs from the journal. Checking ownership")
            return True
        if not self._entry_price_matches(current, position):
            self._halt(state, now_ms, "Position average entry changed or is unavailable; ownership is unverified and no repair or timeout order was submitted")
            return True
        self._check_owned_stop(state, current, now_ms)
        self._refresh_fill_time(state, now_ms)
        if now_ms >= position["deadline"] and not position.get("exit_attempted"):
            if position.get("exit_order_mode", "market") == "maker_then_market":
                position.setdefault("exit_maker_deadline", position["deadline"] + position.get("exit_maker_wait_seconds", 900) * 1000)
                if now_ms >= position["exit_maker_deadline"]:
                    self._submit_exit(state, now_ms, context, maker=False)
                elif not position.get("exit_maker_attempted"):
                    self._submit_exit(state, now_ms, context, maker=True)
            else:
                self._submit_exit(state, now_ms, context, maker=False)
        return True

    def tick(self, state: dict, signal: dict, config: Any, context: dict, now_ms: int) -> dict:
        if not state.get("live_enabled") and not state.get("position") and not state.get("pending") and not state.get("api_outage") and not state.get("order_recovery"):
            return state
        cooldown = getattr(self.exchange, "request_cooldown_remaining", lambda: 0)()
        if cooldown > 0 or not self.read_retry_due(state, "management", now_ms):
            return state
        cfg = _config(config)
        if state.get("protection_pending"):
            self._reconcile_protection(state, now_ms)
        if state.get("pending"):
            self._monitor_entry_signal(state, cfg, context, now_ms)
            self._reconcile(state, now_ms)
            if not state.get("pending") and not state.get("position") and state.get("disable_after_flat"):
                state["live_enabled"] = False
            self._recover_entries(state, signal, config, context, now_ms)
            self._save(state)
            return state
        if self._manage_position(state, now_ms, context):
            if not state.get("position") and state.get("disable_after_flat"):
                state["live_enabled"] = False
            self._recover_entries(state, signal, config, context, now_ms)
            self._save(state)
            return state
        if state.get("disable_after_flat"):
            state["live_enabled"] = False
            self._recover_entries(state, signal, config, context, now_ms)
            self._save(state)
            return state
        if state.get("api_outage") or state.get("order_recovery"):
            self._recover_entries(state, signal, config, context, now_ms)
            self._save(state)
            return state
        if not state.get("live_enabled") or state.get("entries_paused") or state.get("halted"):
            return state
        if state.get("last_exit_minute") == now_ms // MINUTE:
            return state
        signal_time = int(number(signal.get("signal_time")))
        retry = state.get("retry")
        if retry and retry.get("signal_time") != now_ms // FOUR_HOURS * FOUR_HOURS:
            state["retry"] = retry = None
            self._save(state)
        primary = (signal_time > 0 and signal_time % FOUR_HOURS == 0 and
                   signal_time >= int(state.get("next_entry_after") or 0) and
                   signal_time > int(state.get("last_signal_time") or 0) and
                   0 <= now_ms - signal_time < MINUTE)
        if primary:
            cancelled = state.get("retry_cancelled")
            if cancelled and signal_time <= cancelled["signal_time"]:
                return state
            state["last_signal_time"] = signal_time
            state["retry"] = None
            state["retry_cancelled"] = None
            decision_time = signal_time
        elif retry and cfg.get("retry_enabled", True) is True:
            interval = cfg.get("retry_interval_minutes", 15)
            if isinstance(interval, bool) or interval not in {5, 15, 30, 60}:
                return state
            decision_time = now_ms // (interval * MINUTE) * (interval * MINUTE)
            if (not 0 <= now_ms - decision_time < MINUTE or
                    decision_time <= retry["missed_at"] or
                    decision_time <= int(retry.get("last_decision_time") or 0) or
                    decision_time < int(state.get("next_entry_after") or 0)):
                return state
            forming = self._fresh_forming(cfg, context, now_ms)
            # Missing/stale data may recover inside this same decision minute.
            # Do not consume the retry slot until an actual fresh signal exists.
            if not forming or forming.get("signal_time") != retry["signal_time"]:
                return state
            retry["last_decision_time"] = decision_time
            signal = forming
            signal_time = retry["signal_time"]
            policy = cfg.get("retry_direction_mode", "cancel_on_change")
            if policy == "cancel_on_change" and signal["direction"] != retry["original_direction"]:
                self._end_retry_sequence(state, forming, retry["signal_time"], now_ms)
                return state
            if policy == "original" and signal.get("direction") != retry["original_direction"]:
                self._event(state, now_ms, "retry_skipped", "Forming BTC direction no longer matches the original missed entry")
                self._save(state)
                return state
        else:
            return state
        validation = readiness(signal, config, context, now_ms)
        if not validation["ready"]:
            self._event(state, now_ms, "entry_skipped", "Entry excluded by feasibility checks", reasons=validation["reasons"])
            self._save(state)
            return state
        proposal = validation["proposal"]
        if not proposal:
            self._event(state, now_ms, "neutral_signal", "Forming BTC retry is neutral" if not primary else "Completed four-hour signal is neutral")
            self._save(state)
            return state
        identity = f"ETHUSDT:{decision_time}:{context.get('config_version', cfg.get('version', 1))}"
        order_link = "td-" + hashlib.sha256(identity.encode()).hexdigest()[:30]
        # Bybit forbids combining slippageTolerance with TP/SL. Protective stop
        # wins; configured slippage remains a sizing estimate, not a fill bound.
        params = {"category": "linear", "symbol": "ETHUSDT", "side": proposal["side"],
                  "orderType": "Market", "qty": proposal["quantity"], "positionIdx": 0,
                  "timeInForce": "IOC", "orderLinkId": order_link, "reduceOnly": False,
                  "stopLoss": proposal["stop"], "slTriggerBy": "LastPrice", "tpslMode": "Full", "slOrderType": "Market"}
        if proposal["entry_order_mode"] == "maker":
            params.update(orderType="Limit", timeInForce="PostOnly", price=proposal["limit_price"])
        pending = {"kind": "entry", "order_link_id": order_link, "created_at": now_ms,
                   "signal_time": signal_time, "status": "intent", "params": params, "proposal": proposal,
                   "decision_time": decision_time, "signal_kind": signal.get("signal_kind", "closed"),
                   "entry_order_mode": proposal["entry_order_mode"]}
        if proposal["entry_order_mode"] == "maker":
            pending["expires_at"] = now_ms + proposal["maker_wait_seconds"] * 1000
        self._submit(state, pending, now_ms)
        return state
