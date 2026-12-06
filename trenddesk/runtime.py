"""One durable execution owner. Startup observes; only a user control can activate."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, fields
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import threading
import time

import httpx

from .exchange import BybitClient, ExchangeError
from .configuration import default_config, validate_config, stored_parameters
from .execution import ExecutionController
from .market import MarketHistory
from .notifications import Notification, render_notification
from .live_signals import evaluate_live_signal, evaluate_forming_signal
from .performance import account_observation
from .settings import Settings
from .store import Store
from .strategy import StrategyConfig, FOUR_HOURS_MS
from .trade_reporting import strategy_trade


def now_ms() -> int:
    return int(time.time() * 1000)


def strategy_config(values: dict) -> StrategyConfig:
    return StrategyConfig(**{f.name: values[f.name] for f in fields(StrategyConfig) if f.name in values})


def number(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (ValueError, TypeError):
        return default


def normalize_account(wallet: dict, info: dict, positions: list, eth_slots: list,
                      orders: list, fees: dict, permissions: dict, timestamp: int) -> dict:
    """Use Bybit's documented isolated derivatives available balance formula."""
    coin = next((x for x in wallet.get("coin", []) if x.get("coin") == "USDT"), {})
    fields = ["walletBalance", "totalPositionIM", "totalOrderIM", "locked", "bonus"]
    known = all(coin.get(f) not in (None, "") and math.isfinite(number(coin[f], math.nan)) and number(coin[f], -1) >= 0 for f in fields)
    no_borrow = all(coin.get(f) not in (None, "") and number(coin[f], -1) == 0 for f in ["spotBorrow", "borrowAmount", "accruedInterest"])
    isolated = info.get("marginMode") == "ISOLATED_MARGIN"
    available = max(0.0, number(coin.get("walletBalance")) - sum(number(coin.get(f)) for f in fields[1:])) if known else None
    for p in positions + eth_slots:
        if not isinstance(p, dict) or not isinstance(p.get("symbol"), str) or p.get("positionIdx") not in (0, 1, 2):
            raise ValueError("Position schema is incomplete")
        size = number(p.get("size"), math.nan)
        if not math.isfinite(size) or size < 0 or (size > 0 and p.get("side") not in ("Buy", "Sell")):
            raise ValueError("Position size or side is invalid")
    if not eth_slots or any(p.get("symbol") != "ETHUSDT" for p in eth_slots):
        raise ValueError("ETH position mode is not verified")
    modes = {p["positionIdx"] for p in eth_slots}
    one_way = modes == {0}
    slot = eth_slots[0] if len(eth_slots) == 1 else {}
    perms = permissions.get("permissions", {})
    can_trade = permissions.get("readOnly") == 0 and (
        {"Order", "Position"}.issubset(set(perms.get("ContractTrade", []))) or "DerivativesTrade" in perms.get("Derivatives", [])
    )
    return {
        "connected": True, "equity": number(coin.get("equity")),
        "equity_usd": number(wallet.get("totalEquity")), "wallet_balance": number(coin.get("walletBalance")),
        "available_balance": available,
        "available_balance_verified": bool(known and no_borrow and isolated),
        "collateral_formula": "USDT wallet - position IM - order IM - locked - bonus",
        "unrealised_pnl": number(coin.get("unrealisedPnl")),
        "margin_mode": info.get("marginMode"), "position_mode": "ONE_WAY" if one_way else "UNVERIFIED_OR_HEDGE",
        "leverage": number(slot.get("leverage")), "taker_fee": number(fees.get("takerFeeRate"), None),
        "maker_fee": number(fees.get("makerFeeRate"), None), "api_can_trade": can_trade,
        "positions": positions, "eth_slots": eth_slots, "orders": orders,
        "fetched_at": timestamp, "updated_at": timestamp,
    }


def normalize_closed_trade(row: dict) -> dict:
    if not isinstance(row, dict) or not isinstance(row.get("orderId"), str) or not row["orderId"]:
        raise ValueError("Closed trade is missing its exchange order ID")
    if row.get("symbol") != "ETHUSDT" or row.get("side") not in ("Buy", "Sell"):
        raise ValueError("Closed trade instrument or side is invalid")
    parsed = {}
    for field in ("avgEntryPrice", "avgExitPrice", "closedPnl", "createdTime", "updatedTime"):
        value = number(row.get(field), math.nan)
        if not math.isfinite(value) or (field != "closedPnl" and value <= 0):
            raise ValueError("Closed trade numeric fields are incomplete")
        parsed[field] = value
    for field in ("createdTime", "updatedTime"):
        if parsed[field] != int(parsed[field]):
            raise ValueError("Closed trade timestamp must be integer milliseconds")
    if parsed["updatedTime"] < parsed["createdTime"]:
        raise ValueError("Closed trade timestamps are reversed")
    quantity = number(row.get("closedSize", row.get("qty")), math.nan)
    if not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("Closed trade quantity is invalid")
    fee_values = [number(row.get(field), math.nan) for field in ("openFee", "closeFee")]
    fees = sum(fee_values) if all(math.isfinite(v) for v in fee_values) else None
    return {"id": row["orderId"], "symbol": row["symbol"], "side": "LONG" if row["side"] == "Sell" else "SHORT",
            "quantity": quantity, "entry_price": parsed["avgEntryPrice"], "exit_price": parsed["avgExitPrice"],
            "pnl": parsed["closedPnl"], "fees": fees, "opened_at": None, "closed_at": int(parsed["updatedTime"]),
            "status": "CLOSED", "source": "exchange", "order_created_at": int(parsed["createdTime"]),
            "provenance": "Bybit closed PnL; includes legacy/manual trades"}


class Notifier:
    MAX_ATTEMPTS = 3
    RETRY_DELAYS = (1.0, 3.0)

    def __init__(self, settings: Settings, store: Store):
        self.settings, self.store = settings, store
        self.queue: queue.Queue = queue.Queue(maxsize=200)
        self.enabled = bool(settings.telegram_token and settings.telegram_chat)
        self.status = "configured" if self.enabled else "not_configured"
        self.last_delivery: dict | None = None
        self.stop = threading.Event()

    def send(self, message: str | Notification) -> bool:
        if self.enabled:
            try:
                self.queue.put_nowait(message)
                return True
            except queue.Full:
                self.status = "queue_full"
        return False

    def _record(self, message: str, level: str, **details) -> None:
        # Only fixed, non-secret messages and numeric delivery metadata belong
        # in the journal. A logging failure must not kill this delivery worker.
        try:
            self.store.event("notification", message, level, details=details)
        except Exception:
            pass

    def _deliver(self, client, message: str | Notification) -> None:
        outgoing = {"chat_id": self.settings.telegram_chat,
                    "text": message.text if isinstance(message, Notification) else "TrendDesk\n" + message,
                    "disable_web_page_preview": True}
        if isinstance(message, Notification):
            outgoing.update(parse_mode="HTML", disable_notification=message.silent)
        if self.settings.public_origin.startswith(("https://", "http://")):
            outgoing["reply_markup"] = {"inline_keyboard": [[{
                "text": "Open TrendDesk", "url": self.settings.public_origin.rstrip("/") + "/"}]]}
        last_status = None
        for attempt in range(self.MAX_ATTEMPTS):
            if self.stop.is_set():
                return
            payload = None
            retryable = True
            try:
                response = client.post(f"https://api.telegram.org/bot{self.settings.telegram_token}/sendMessage",
                                       json=outgoing)
                last_status = response.status_code
                try:
                    payload = response.json()
                except Exception:
                    payload = None
                if last_status == 200 and isinstance(payload, dict) and payload.get("ok") is True:
                    self.status = "connected"
                    result = payload.get("result") or {}
                    message_id = result.get("message_id") if isinstance(result, dict) else None
                    self.last_delivery = {"timestamp": now_ms(), "message_id": message_id if isinstance(message_id, int) else None}
                    if attempt:
                        self._record("Telegram delivery recovered after retry", "info", attempts=attempt + 1)
                    return
                # A definitive authentication/request rejection should not be
                # retried. Rate limiting, server errors and malformed success
                # responses can be transient. Never retain API descriptions.
                retryable = last_status in (408, 429) or last_status >= 500 or last_status == 200
                if last_status == 200 and isinstance(payload, dict):
                    code = payload.get("error_code")
                    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code < 500:
                        retryable = code in (408, 429)
            except Exception:
                # Transport exception strings/URLs can contain the bot token.
                # The delivery outcome is unknown; retries may duplicate an
                # alert, but are bounded and never run on the trading thread.
                last_status = None
                retryable = True
            if not retryable or attempt + 1 == self.MAX_ATTEMPTS:
                self.status = "delivery_failed"
                self._record("Telegram delivery failed after bounded attempts", "warning",
                             attempts=attempt + 1, http_status=last_status)
                return
            self.status = "retrying"
            delay = self.RETRY_DELAYS[attempt]
            parameters = payload.get("parameters") if isinstance(payload, dict) else None
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and math.isfinite(retry_after) and retry_after > 0:
                delay = min(30.0, max(delay, float(retry_after)))
            if self.stop.wait(delay):
                return

    def run(self) -> None:
        if not self.enabled:
            # Runtime supervises this worker; an unconfigured notifier must
            # remain idle until shutdown rather than return unexpectedly.
            while not self.stop.wait(1):
                pass
            return
        client_options = {"timeout": 10, "trust_env": False}
        if self.settings.telegram_proxy:
            client_options["proxy"] = self.settings.telegram_proxy
        else:
            # The VPS has no usable IPv6 route. Bind direct connections to IPv4
            # without changing the route of an explicitly configured proxy.
            client_options["transport"] = httpx.HTTPTransport(local_address="0.0.0.0", retries=0)
        with httpx.Client(**client_options) as client:
            while not self.stop.is_set():
                try:
                    message = self.queue.get(timeout=1)
                except queue.Empty:
                    continue
                try:
                    self._deliver(client, message)
                finally:
                    self.queue.task_done()


class Runtime:
    def __init__(self, settings: Settings, client=None):
        self.settings = settings
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(settings.state_dir / "trenddesk.sqlite")
        self.lock = threading.RLock()
        self.client = client or BybitClient(settings.api_key, settings.api_secret, testnet=settings.testnet)
        self.notifier = Notifier(settings, self.store)
        self.controller = ExecutionController(self.client, persist=self.persist_execution)
        self.execution = self.store.get("execution", self.controller.new_state())
        # A process restart must not bypass an exchange-wide access cooldown.
        cooldown_deadline = max((row.get("next_retry_at", 0) for row in
                                 (self.execution.get("api_outage") or {}).get("sources", {}).values()
                                 if row.get("http_status") == 403), default=0)
        if cooldown_deadline > now_ms() and hasattr(self.client, "defer_requests"):
            self.client.defer_requests((cooldown_deadline - now_ms()) / 1000)
        self._notification_state = {key: deepcopy(self.execution.get(key)) for key in ("pending", "retry")}
        self._startup_notice_sent = False
        self._data_outage_started_at = None
        stored_config = self.store.get("config", {})
        parameters = {k: v for k, v in stored_config.items() if k != "version"}
        self.config = {**(stored_parameters(parameters) if stored_config else default_config()),
                       "version": stored_config.get("version", 1)}
        self.store.set("config", self.config)
        self.market = MarketHistory(self.client, settings.state_dir / "data")
        self.account = {"connected": False, "positions": [], "orders": []}
        self.context = {}
        self.signal = {"ready": False, "direction": "NEUTRAL", "reason": "Initializing history"}
        self.forming_signal = None
        self.entry_reference = None
        self.forming_cache_key = None
        self.readiness = {"ready": False, "reasons": ["Initializing"], "checks": []}
        self.tickers: dict = {}
        self.health: dict = {}
        self.fatal_error: str | None = None
        self.started_at = now_ms()
        self.stopping = threading.Event()
        self.last_history = 0
        self.history_retry_at = 0
        self.last_meta = 0
        self.last_trades = 0
        self.last_heartbeat = time.monotonic()
        self.instrument = {}
        self.risk_tiers = []
        self.permissions = {}
        self.fees = {}
        self.threads: list[threading.Thread] = []
        self._file_lock = None

    def persist_execution(self, state: dict) -> None:
        try:
            self.store.set("execution", state)
        except Exception:
            self.fatal_error = "Execution journal is unavailable; service restart required"
            self.controller._halt(self.execution, now_ms(), self.fatal_error)
            raise
        self.execution = deepcopy(state)
        for event in state.get("events", []):
            encoded = json.dumps(event, sort_keys=True, default=str)
            digest = hashlib.sha256(encoded.encode()).hexdigest()
            kind = event.get("kind", event.get("type", event.get("event", "execution")))
            message = event.get("message", event.get("reason", str(kind).replace("_", " ")))
            if self.store.event(str(kind), str(message), event.get("level", "info"), event, "execution:" + digest):
                self.notify_execution_event(event, state, self._notification_state)
        self._notification_state = {key: deepcopy(state.get(key)) for key in ("pending", "retry")}

    def notification_context(self, state: dict | None = None) -> dict:
        """Read a small public snapshot; formatting never refreshes the exchange."""
        with self.lock:
            current = deepcopy(state if state is not None else self.execution)
            account = deepcopy(self.account)
            timestamp = now_ms()
            position = current.get("position")
            verified = None
            if position and 0 <= timestamp - account.get("fetched_at", 0) <= 30000:
                rows = [row for row in account.get("positions", []) if row.get("symbol") == "ETHUSDT" and number(row.get("size")) > 0]
                if len(rows) == 1:
                    row = rows[0]
                    verified = (row.get("side") == position.get("side") and row.get("positionIdx") == 0
                                and abs(number(row.get("size")) - number(position.get("quantity"))) < number(position.get("quantity_step")) / 2
                                and abs(number(row.get("avgPrice")) - number(position.get("entry_price"))) < number(position.get("tick_size")) / 2
                                and number(row.get("stopLoss")) > 0
                                and abs(number(row.get("stopLoss")) - number(position.get("stop"))) < number(position.get("tick_size")) / 2)
            return {"execution": current, "account": account, "signal": deepcopy(self.signal),
                    "config": deepcopy(self.config), "health": deepcopy(self.health),
                    "now_ms": timestamp, "protection_verified": verified}

    def notify(self, kind: str, message: str = "", *, details: dict | None = None,
               state: dict | None = None, timestamp: int | None = None) -> bool:
        # A formatting/notification failure must never halt position management.
        try:
            notification = render_notification(kind, message, self.notification_context(state), details, timestamp)
            if notification is not None:
                return self.notifier.send(notification)
        except Exception:
            self.notifier._record("Notification formatting failed; inspect dashboard events", "warning")
        return False

    def notify_execution_event(self, event: dict, state: dict, previous: dict) -> None:
        try:
            details = deepcopy(event)
            marker = None
            if not state.get("pending") and previous.get("pending"):
                details["pending"] = deepcopy(previous["pending"])
            if event.get("kind") == "retry_sequence_ended":
                details["original_direction"] = (previous.get("retry") or {}).get("original_direction")
            if event.get("kind") == "position_closed":
                trade = next((row for row in reversed(state.get("closed_trades", []))
                              if row.get("exit_confirmed_at") == event.get("timestamp")), None)
                if trade:
                    result = strategy_trade(trade, {row["id"]: row for row in self.store.get("exchange_trades", [])})
                    complete = result["pnl"] is not None
                    details.update(trade=deepcopy(trade), pnl_confirmed=complete, realized_pnl=result["pnl"],
                                   fees=result["fees"], exit_price=result["exit_price"])
                    marker = ("notification_trade:" + trade["id"], {"awaiting_pnl": not complete})
            queued = self.notify(str(event.get("kind", "")), str(event.get("message", "")),
                                 details=details, state=state, timestamp=event.get("timestamp"))
            if queued and marker:
                self.store.set(*marker)
        except Exception:
            self.notifier._record("Notification context unavailable; inspect dashboard events", "warning")

    def notify_trade_results(self, trades: list[dict]) -> None:
        """Send one final result only for a trade whose closure was already notified."""
        try:
            by_id = {row["id"]: row for row in trades}
            with self.lock:
                closed = deepcopy(self.execution.get("closed_trades", []))
            for trade in closed:
                key = "notification_trade:" + trade["id"]
                if not self.store.get(key, {}).get("awaiting_pnl"):
                    continue
                result = strategy_trade(trade, by_id)
                if result["pnl"] is None:
                    continue
                if self.notify("trade_result_confirmed", details={"trade": trade, "pnl_confirmed": True,
                               "realized_pnl": result["pnl"], "fees": result["fees"], "exit_price": result["exit_price"]}):
                    self.store.set(key, {"awaiting_pnl": False})
        except Exception:
            self.notifier._record("Trade-result notification unavailable; inspect dashboard history", "warning")

    def start(self) -> None:
        if not self.settings.worker_enabled:
            return
        self._file_lock = (self.settings.state_dir / "worker.lock").open("a")
        fcntl.flock(self._file_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.store.event("service", "Service started; restoring journal and reconciling account")
        for target, name in [(self.notifier.run, "notifications"), (self.run, "market-and-account"),
                             (self.execute, "position-management"), (self.history_worker, "trade-history")]:
            thread = threading.Thread(target=lambda fn=target, label=name: self.supervised(fn, label), name=name, daemon=True)
            thread.start()
            self.threads.append(thread)
        supervisor = threading.Thread(target=self.supervise_workers, name="worker-supervisor", daemon=True)
        supervisor.start()
        self.threads.append(supervisor)
        # Notify after the first fresh account/data refresh, rather than claim
        # that a position or its stop has been verified during startup.

    def supervised(self, target, name: str) -> None:
        try:
            target()
            if not self.stopping.is_set():
                raise RuntimeError("Worker returned unexpectedly")
        except Exception as error:
            self.fatal_error = f"{name} worker failed ({type(error).__name__}); restarting service"
            self.controller._halt(self.execution, now_ms(), self.fatal_error)
            self.health["execution"] = {"status": "fatal", "updated_at": now_ms()}
            # This path must not depend on the failing journal.
            self.notify("worker_failed", self.fatal_error)

    def supervise_workers(self) -> None:
        while not self.stopping.wait(1):
            if self.fatal_error:
                # A failed daemon must not leave a healthy web process behind.
                # All write intents were journaled before the exchange call;
                # systemd restarts and reconciles that journal without retries.
                os._exit(1)

    def healthy(self) -> bool:
        if self.fatal_error:
            return False
        return not self.settings.worker_enabled or (bool(self.threads) and all(t.is_alive() for t in self.threads))

    def stop(self) -> None:
        self.stopping.set()
        self.notifier.stop.set()
        for thread in self.threads:
            thread.join(timeout=20)
        if self._file_lock and not any(thread.is_alive() for thread in self.threads):
            self._file_lock.close()
        # In-flight requests may be finishing in daemon threads on shutdown.

    def _all_pages(self, path: str, params: dict) -> list:
        rows, seen = [], set()
        cursor = ""
        for _ in range(100):
            response = self.client.get(path, params | ({"cursor": cursor} if cursor else {}))
            result = response.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("list"), list) or not all(isinstance(row, dict) for row in result["list"]):
                raise ValueError("Exchange paginated response schema is invalid")
            if "category" in result and result["category"] != params.get("category"):
                raise ValueError("Exchange product category differs from request")
            if params.get("symbol") and any(row.get("symbol") != params["symbol"] for row in result["list"]):
                raise ValueError("Exchange response symbol differs from request")
            rows.extend(result["list"])
            cursor = result.get("nextPageCursor", "")
            if not cursor:
                return rows
            if cursor in seen:
                raise ValueError("Exchange pagination did not advance")
            seen.add(cursor)
        raise ValueError("Exchange pagination exceeded audit bound")

    def refresh_metadata(self) -> None:
        offset = self.client.sync_time()
        if abs(offset) > 2000:
            raise ValueError("VPS clock differs materially from exchange time")
        instrument_result = self.client.get("/v5/market/instruments-info", {"category": "linear", "symbol": "ETHUSDT"})["result"]
        if instrument_result.get("category") != "linear" or len(instrument_result.get("list", [])) != 1 or instrument_result["list"][0].get("symbol") != "ETHUSDT":
            raise ValueError("Instrument identity is invalid")
        instrument = instrument_result["list"][0]
        self.market.set_eth_launch_time(int(instrument["launchTime"]))
        tiers = self._all_pages("/v5/market/risk-limit", {"category": "linear", "symbol": "ETHUSDT"})
        fee_rows = self.client.get("/v5/account/fee-rate", {"category": "linear", "symbol": "ETHUSDT"})["result"]["list"]
        if len(fee_rows) != 1 or fee_rows[0].get("symbol") != "ETHUSDT":
            raise ValueError("Fee record identity is invalid")
        fees = fee_rows[0]
        key = self.client.get("/v5/user/query-api")["result"]
        # Keep permissions only, never API key or other personal key metadata.
        permissions = {k: key.get(k) for k in ["readOnly", "permissions"]}
        with self.lock:
            self.instrument, self.risk_tiers, self.fees, self.permissions = instrument, tiers, fees, permissions
            self.last_meta = now_ms()

    def refresh_account(self) -> dict:
        info = self.client.get("/v5/account/info")["result"]
        # An explicit coin also requests a real zero balance; the default query
        # omits assets with zero balances. Missing fields still remain unknown.
        wallets = self.client.get("/v5/account/wallet-balance", {"accountType": "UNIFIED", "coin": "USDT"})["result"]["list"]
        if len(wallets) != 1 or wallets[0].get("accountType") != "UNIFIED":
            raise ValueError("Unified wallet identity is invalid")
        wallet = wallets[0]
        positions = self.client.positions(None)
        slots = self.client.positions("ETHUSDT")
        orders = self._all_pages("/v5/order/realtime", {"category": "linear", "settleCoin": "USDT", "limit": 50})
        account = normalize_account(wallet, info, positions, slots, orders, self.fees, self.permissions, now_ms())
        observation = account_observation(wallet)
        if observation is not None:
            self.store.add_equity(*observation, timestamp=account["fetched_at"] // 1000)
        else:
            self.store.event("account_history", "Skipped account history sample: USDT values are incomplete",
                             "warning", dedupe="account-history-invalid-values")
        return account

    def refresh_trades(self) -> None:
        # Query complete seven-day windows; the UI states the bounded 90-day scope.
        end = now_ms()
        start = end - 90 * 86400000
        seen = {str(t["id"]): t for t in self.store.get("exchange_trades", []) if t.get("closed_at", 0) >= start}
        scanned_through = self.store.get("trades_scanned_through", 0)
        if scanned_through:
            start = max(start, scanned_through - 86400000)
        elif seen:
            start = max(start, max(t.get("closed_at", 0) for t in seen.values()) - 86400000)
        while start < end:
            window_end = min(end, start + 7 * 86400000 - 1)
            rows = self._all_pages("/v5/position/closed-pnl", {"category": "linear", "symbol": "ETHUSDT", "startTime": start, "endTime": window_end, "limit": 100})
            for r in rows:
                row = normalize_closed_trade(r)
                seen[str(row["id"])] = row
            start = window_end + 1
        self.store.set("exchange_trades", sorted(seen.values(), key=lambda r: r["closed_at"], reverse=True))
        self.store.set("trades_scanned_through", end)
        self.last_trades = now_ms()
        self.notify_trade_results(list(seen.values()))

    def history_worker(self) -> None:
        while not self.stopping.is_set():
            if self.account.get("connected"):
                try:
                    self.refresh_trades()
                    with self.lock:
                        self.health["trade_history"] = {"status": "connected", "updated_at": now_ms()}
                except Exception as error:
                    with self.lock:
                        self.health["trade_history"] = {"status": "degraded", "error": type(error).__name__}
                self.stopping.wait(300)
            else:
                self.stopping.wait(2)

    def execute(self) -> None:
        """Protection and timeout processing never wait behind historical downloads."""
        while not self.stopping.is_set():
            with self.lock:
                try:
                    self.execution = self.controller.tick(self.execution, self.signal, self.config, self.context, now_ms())
                    status = ("blocked" if self.execution.get("halted") and not (self.execution.get("api_outage") or {}).get("execution_hold") else
                              "recovering" if self.execution.get("api_outage") or self.execution.get("order_recovery") else
                              "paused" if self.execution.get("entries_paused") else "running")
                    self.health["execution"] = {"status": status, "updated_at": now_ms()}
                except Exception as error:
                    self.controller._halt(self.execution, now_ms(), "Execution reconciliation failed. Checking the account before new entries")
                    self.persist_execution(self.execution)
                    self.health["execution"] = {"status": "degraded", "error": type(error).__name__, "updated_at": now_ms()}
                    if self.store.event("management_error", "Execution reconciliation failed; new entries halted", "error", dedupe=f"management:{int(time.time()) // 300}"):
                        self.notify("management_error", "Execution reconciliation failed; new entries halted", details={"error_type": type(error).__name__})
            self.stopping.wait(1)

    def _signal(self) -> dict:
        btc, eth = self.market.signal_bars()
        config = strategy_config(self.config)
        signal = evaluate_live_signal(btc, eth, config)
        signal["next_decision_at"] = (now_ms() // FOUR_HOURS_MS + 1) * FOUR_HOURS_MS
        return signal

    def _forming_candidate(self, timestamp: int) -> tuple | None:
        """Caller holds the execution lock; return the exact monitored sequence."""
        cfg, state = self.config, self.execution
        interval = cfg["retry_interval_minutes"] * 60_000
        slot = timestamp // interval * interval
        if (not state.get("live_enabled") or state.get("entries_paused") or state.get("halted")
                or state.get("api_outage")
                or state.get("disable_after_flat") or not 0 <= timestamp - slot < 60_000):
            return None
        pending = state.get("pending")
        if pending:
            if (cfg["retry_direction_mode"] != "cancel_on_change" or pending.get("kind") != "entry"
                    or pending.get("entry_order_mode") != "maker" or pending.get("cancel_intent")
                    or slot <= max(pending.get("created_at", 0), pending.get("last_signal_check_time") or 0)):
                return None
            # A working entry may cross the next normal four-hour boundary.
            # Its remaining quantity still needs provisional signal validation.
            return ("pending", pending.get("order_link_id"), slot, cfg["version"])
        retry = state.get("retry")
        if (not cfg["retry_enabled"] or not retry or state.get("position")
                or slot <= max(retry.get("last_decision_time") or 0, retry.get("missed_at", 0))
                or slot < (state.get("next_entry_after") or 0)
                or timestamp // FOUR_HOURS_MS * FOUR_HOURS_MS != retry.get("signal_time")):
            return None
        return ("retry", retry.get("signal_time"), retry.get("missed_at"), slot, cfg["version"])

    def refresh_forming_signal(self) -> None:
        """Observe working maker entries and missed-entry retries at UTC slots."""
        with self.lock:
            cfg = deepcopy(self.config)
            cache_key = self._forming_candidate(now_ms())
            if cache_key is None or cache_key == self.forming_cache_key:
                return
        try:
            observation = self.market.forming_btc()
            btc, eth = self.market.signal_bars()
            signal = evaluate_forming_signal(btc, eth, observation, now_ms=now_ms(),
                                            config=strategy_config(cfg), retry_interval_minutes=cfg["retry_interval_minutes"])
            with self.lock:
                if self._forming_candidate(now_ms()) != cache_key:
                    return
                self.forming_signal = signal
                self.context["forming_signal"] = deepcopy(signal)
                if signal.get("ready"):
                    self.forming_cache_key = cache_key
                self.health["retry_signal"] = {"status": "ready" if signal.get("ready") else "degraded",
                                                "updated_at": now_ms(), "detail": signal.get("reason", "")}
        except Exception as error:
            # A failed retry observation must not interrupt owned-position management.
            with self.lock:
                self.forming_signal = None
                self.context.pop("forming_signal", None)
                self.health["retry_signal"] = {"status": "degraded", "error": type(error).__name__, "updated_at": now_ms()}

    def refresh_entry_reference(self) -> None:
        """A public-data failure blocks fresh entries without interrupting exits."""
        try:
            reference = self.market.entry_reference()
        except Exception as error:
            with self.lock:
                self.entry_reference = None
                self.context.pop("entry_reference", None)
                self.health["entry_reference"] = {"status": "degraded", "error": type(error).__name__, "updated_at": now_ms()}
            return
        with self.lock:
            self.entry_reference = reference
            self.context["entry_reference"] = deepcopy(reference)
            self.health["entry_reference"] = {"status": "ready", "updated_at": now_ms(),
                                              "candle_time": reference["candle_time"]}

    def run(self) -> None:
        while not self.stopping.is_set():
            with self.lock:
                retry_due = self.controller.read_retry_due(self.execution, "data_refresh", now_ms())
            if not retry_due:
                self.stopping.wait(1)
                continue
            try:
                timestamp = now_ms()
                tickers = {}
                for symbol in ("BTCUSDT", "ETHUSDT"):
                    result = self.client.get("/v5/market/tickers", {"category": "linear", "symbol": symbol})["result"]
                    if result.get("category") != "linear" or len(result.get("list", [])) != 1 or result["list"][0].get("symbol") != symbol:
                        raise ValueError("Ticker identity differs from request")
                    tickers[symbol] = result["list"][0]
                market_received_at = now_ms()
                with self.lock:
                    self.tickers = tickers
                    self.health["market"] = {"status": "connected", "updated_at": now_ms()}
                if not self.last_meta or timestamp - self.last_meta > 3600000:
                    self.refresh_metadata()
                account = self.refresh_account()
                with self.lock:
                    self.account = account
                    self.health["account"] = {"status": "connected", "updated_at": now_ms()}
                boundary = timestamp // FOUR_HOURS_MS * FOUR_HOURS_MS
                if self.last_history != boundary:
                    if timestamp < self.history_retry_at:
                        self.stopping.wait(3)
                        continue
                    try:
                        self.market.update(timestamp)
                    except Exception:
                        self.history_retry_at = now_ms() + 60000
                        raise
                    self.history_retry_at = 0
                    self.last_history = boundary
                self.refresh_entry_reference()
                self.refresh_forming_signal()
                with self.lock:
                    self.signal = self._signal()
                    self.context = {"account": self.account, "instrument": self.instrument, "risk_tiers": self.risk_tiers,
                                    "forming_signal": deepcopy(self.forming_signal),
                                    "entry_reference": deepcopy(self.entry_reference),
                                    "market": {"last_price": number(tickers["ETHUSDT"].get("lastPrice")), "mark_price": number(tickers["ETHUSDT"].get("markPrice")),
                                               "bid_price": number(tickers["ETHUSDT"].get("bid1Price")), "ask_price": number(tickers["ETHUSDT"].get("ask1Price")), "received_at": market_received_at}}
                    ready = self.controller.readiness(self.signal, self.config, self.context, now_ms())
                    self.readiness = ready | {"entry_ready": bool(ready.get("ready") and ready.get("proposal")), "entry_reasons": ready.get("reasons", []),
                                              "ready": ready.get("activation_ready", ready.get("ready", False)), "reasons": ready.get("activation_reasons", ready.get("reasons", []))}
                    self.controller.record_read_success(self.execution, "data_refresh")
                    self.persist_execution(self.execution)
                    self.health["engine"] = {"status": "recovering" if self.execution.get("api_outage") or self.execution.get("order_recovery") else "running", "updated_at": now_ms()}
                if not self._startup_notice_sent:
                    self.notify("service_ready")
                    self._startup_notice_sent = True
                elif self._data_outage_started_at is not None:
                    self.notify("service_recovered", details={"outage_started_at": self._data_outage_started_at})
                self._data_outage_started_at = None
                if time.monotonic() - self.last_heartbeat > 21600:
                    if self.execution.get("live_enabled") or self.execution.get("position") or self.execution.get("pending"):
                        self.notify("heartbeat")
                    self.last_heartbeat = time.monotonic()
            except Exception as error:
                if self._data_outage_started_at is None:
                    self._data_outage_started_at = now_ms()
                error_kind = type(error).__name__
                safe_detail = str(error)[:240] if isinstance(error, (ValueError, ExchangeError)) else error_kind
                # Exchange transport errors can contain authentication material; store class only.
                with self.lock:
                    self.readiness = {"ready": False, "entry_ready": False, "reasons": [f"Data refresh failed: {safe_detail}; execution blocked until fresh checks pass"], "checks": []}
                    self.health["engine"] = {"status": "degraded", "error": safe_detail, "updated_at": now_ms()}
                    self.controller.record_read_failure(
                        self.execution, now_ms(), "data_refresh", error,
                        "Market or account refresh failed; fresh checks are required")
                    # The independent execution thread keeps reconciling owned positions.
                bucket = int(time.time()) // 300
                self.store.event("service_error", f"Data refresh failed: {safe_detail}. Retrying automatically.", "error",
                                 dedupe=f"refresh:{error_kind}:{bucket}")
            self.stopping.wait(3)

    def snapshot(self) -> dict:
        with self.lock:
            state = deepcopy(self.execution)
            enabled, paused = state.get("live_enabled", False), state.get("entries_paused", True)
            mode = "PAUSED" if enabled and paused else "LIVE" if enabled else "DISABLED"
            outage = state.get("api_outage")
            recovery = state.get("order_recovery")
            if outage or recovery:
                mode = "RECOVERING"
            if enabled and state.get("last_error") and not (outage or {}).get("execution_hold"):
                mode = "BLOCKED"
            health = deepcopy(self.health)
            health["history"] = {"status": self.market.status, "detail": self.market.progress}
            health["telegram"] = {"status": self.notifier.status, "last_delivery": deepcopy(self.notifier.last_delivery)}
            ready = deepcopy(self.readiness)
            age = now_ms() - self.account.get("fetched_at", 0)
            account = deepcopy(self.account)
            if age > 30000:
                account["connected"] = False
                ready.update(ready=False, entry_ready=False)
                ready["reasons"] = list(ready.get("reasons", [])) + ["Account snapshot is stale"]
            if self.fatal_error:
                mode = "BLOCKED"
                ready.update(ready=False, entry_ready=False, reasons=[self.fatal_error])
            if outage:
                ready.update(ready=False, entry_ready=False, activation_ready=False)
                ready["reasons"] = list(ready.get("reasons", [])) + ["Temporary API outage: waiting for two fresh account and order checks"]
            if recovery:
                ready.update(ready=False, entry_ready=False, activation_ready=False)
                ready["reasons"] = list(ready.get("reasons", [])) + ["Checking the original order, fills and account before new entries"]
            if state.get("halted"):
                ready["entry_ready"] = False
            status = state.get("last_error") or ("Verifying original order, fills and protection on Bybit" if recovery else "Temporary API outage: retrying and reconciling before new entries" if outage else "Managing current position" if state.get("position") else "Reconciling submitted order" if state.get("pending") else "New entries paused" if enabled and paused else "Waiting for the next completed four-hour decision" if enabled else "Observing; live trading disabled")
            retry = state.get("retry")
            next_retry = None
            if retry and self.config["retry_enabled"] and enabled and not paused and not state.get("halted") and not outage and not recovery:
                interval = self.config["retry_interval_minutes"] * 60_000
                after = max(retry.get("missed_at", 0), retry.get("last_decision_time") or 0)
                next_retry = max((after // interval + 1) * interval, (now_ms() // interval) * interval)
                if next_retry < now_ms() - 60_000:
                    next_retry += interval
                if next_retry >= retry["signal_time"] + FOUR_HOURS_MS:
                    next_retry = None
                state["retry"]["next_retry_at"] = next_retry
            return {"server_time": now_ms(), "version": "1.0.0", "mode": mode, "live_enabled": enabled,
                    "entries_paused": paused, "status": status,
                    "account": account, "tickers": deepcopy(self.tickers), "signal": deepcopy(self.signal),
                    "forming_signal": deepcopy(self.forming_signal), "next_retry_at": next_retry,
                    "entry_reference": deepcopy(self.entry_reference),
                    "retry_cancelled": deepcopy(state.get("retry_cancelled")),
                    "readiness": ready, "config": deepcopy(self.config), "position": state.get("position"),
                    "execution": state, "health": health, "equity_curve": self.store.equity(), "events": self.store.events(30),
                    "next_decision_at": (now_ms() // FOUR_HOURS_MS + 1) * FOUR_HOURS_MS,
                    "uptime_seconds": (now_ms() - self.started_at) // 1000, "exchange": "Bybit testnet" if self.settings.testnet else "Bybit mainnet"}

    def control(self, action: str, confirmation: str = "", expected_version: int | None = None) -> dict:
        with self.lock:
            if self.fatal_error:
                raise ValueError(self.fatal_error)
            if action == "enable_live":
                if expected_version != self.config["version"]:
                    raise ValueError("Configuration changed or was not reviewed; reopen live confirmation")
                if now_ms() - self.account.get("fetched_at", 0) > 30000:
                    raise ValueError("Wait for a fresh account snapshot")
                readiness = self.controller.readiness(self.signal, self.config, self.context, now_ms())
                self.execution = self.controller.activate(self.execution, readiness, now_ms(), confirmation=confirmation)
            elif action == "pause":
                self.execution = self.controller.pause(self.execution, now_ms())
            elif action == "resume":
                if now_ms() - self.account.get("fetched_at", 0) > 30000:
                    raise ValueError("Wait for a fresh account snapshot")
                self.execution = self.controller.resume(self.execution, now_ms())
            elif action == "disable_live":
                self.execution = self.controller.deactivate(self.execution, now_ms())
            else:
                raise ValueError("Unknown control")
            self.persist_execution(self.execution)
            if action in {"pause", "disable_live"}:
                self.forming_signal = None
                self.forming_cache_key = None
                self.context.pop("forming_signal", None)
            self.store.event("user_control", f"Owner control: {action}", details={"config_version": self.config["version"]})
            self.notify("user_control", details={"action": action, "config_version": self.config["version"]})
            return self.snapshot()

    def update_config(self, changes: dict, expected_version: int) -> dict:
        with self.lock:
            if self.config["version"] != expected_version:
                raise ValueError("Configuration changed in another session; reload before saving")
            updated = {**validate_config({**{k: v for k, v in self.config.items() if k != "version"}, **changes}),
                       "version": expected_version + 1}
            strategy_config(updated)
            before = deepcopy(self.config)
            # Pause first so a crash cannot leave new parameters active without acknowledgement.
            self.execution["retry"] = None
            self.execution = self.controller.pause(self.execution, now_ms())
            self.persist_execution(self.execution)
            self.store.set("config", updated)
            self.config = updated
            self.forming_signal = None
            self.forming_cache_key = None
            self.context.pop("forming_signal", None)
            self.signal = self._signal()
            ready = self.controller.readiness(self.signal, self.config, self.context, now_ms())
            self.readiness = ready | {"entry_ready": bool(ready.get("ready") and ready.get("proposal")), "entry_reasons": ready.get("reasons", []),
                                      "ready": ready.get("activation_ready", False), "reasons": ready.get("activation_reasons", ready.get("reasons", []))}
            self.store.event("configuration", f"Saved configuration v{updated['version']}; new entries paused", details={"before": before, "after": updated})
            self.notify("configuration", details={"before": before, "after": updated})
            return {"config": deepcopy(updated), "version": updated["version"]}

    def research(self) -> dict:
        report = self.settings.state_dir / "research" / "report.json"
        if report.exists():
            return json.loads(report.read_text())
        progress = self.settings.state_dir / "research" / "progress.json"
        downloads = json.loads(progress.read_text()) if progress.exists() else {"status": "not_started"}
        return {"status": "reproduction_pending", "profiles": [
            {"name": "Reference · 0.5% risk", "status": "PDF benchmark, not yet reproduced", "return_pct": 39.59, "max_drawdown_pct": 8.32, "trades": 609, "source": "User PDF; Binance 2022-01-01–2026-08-31"},
            {"name": "Aggressive · 10% risk", "status": "PDF benchmark, not yet reproduced", "return_pct": 3076.14, "max_drawdown_pct": 77.25, "trades": 609, "source": "PDF diagnostic; liquidation not modeled"},
            {"name": "10% risk · higher slippage", "status": "PDF benchmark, not yet reproduced", "return_pct": 390.25, "max_drawdown_pct": 83.01, "trades": 609, "source": "PDF; 0.10% adverse slippage per fill"}],
            "notes": ["The source research bundle was unavailable; reproduction starts from public raw data.",
                      "BTC is the signal; ETHUSDT is the only traded contract. Completed UTC four-hour bars only.",
                      "Bybit signals, account fees and live receipt times differ from the Binance research model.",
                      "20× is the diagnostic notional cap, not a configured exchange leverage. Infeasible orders are rejected.",
                      "Research slippage is an estimate. Actual market fills and stop gaps can exceed it.",
                      "The live execution variant uses 60-minute maker entries, forming-BTC retries and maker-first timed exits. These changes are not covered by the original PDF reproduction.",
                      "The PDF reports a 77.25% drawdown for the 10% profile and does not model exchange liquidation."],
            "downloads": downloads}
