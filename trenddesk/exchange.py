"""Small Bybit V5 client with bounded reads and *no* write retries.

This module has no side effects on import. Secrets never appear in exceptions.
The caller owns activation and must reconcile uncertain POST results by reading
orders/positions instead of resubmitting an order.
"""
from __future__ import annotations

from collections.abc import Generator, Iterator
import hashlib
import hmac
import json
import math
import threading
import time
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode


class ExchangeError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None,
                 uncertain: bool = False, retryable: bool = False,
                 http_status: int | None = None, retry_after: float = 0,
                 not_submitted: bool = False):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain
        self.retryable = retryable
        self.http_status = http_status
        self.retry_after = retry_after
        # A local cooldown can reject a write before any HTTP attempt. This is
        # distinct from a timeout after submission, whose outcome is unknown.
        self.not_submitted = not_submitted


class OrderReadUnavailable(ExchangeError):
    """The order or execution endpoint returned an incomplete observation."""

    def __init__(self, message: str, **details):
        super().__init__(message, retryable=True, **details)


_ORDER_READ_PATHS = {"/v5/order/realtime", "/v5/order/history", "/v5/execution/list"}


class PositionReadUnavailable(ExchangeError):
    """Bybit did not provide a usable position observation for this GET."""


def validate_positions(rows: Any, expected_symbol: str | None = None) -> list:
    """Missing or malformed position values must never be interpreted as flat."""
    if not isinstance(rows, list):
        raise PositionReadUnavailable("Position list schema is invalid")
    for row in rows:
        if not isinstance(row, dict):
            raise PositionReadUnavailable("Position row schema is invalid")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            raise PositionReadUnavailable("Position symbol is missing")
        if expected_symbol and symbol != expected_symbol:
            raise ExchangeError("Position symbol differs from request")
        idx = row.get("positionIdx")
        if isinstance(idx, bool) or not isinstance(idx, int) or idx not in (0, 1, 2):
            raise PositionReadUnavailable("Position index is invalid")
        try:
            size = Decimal(str(row["size"]))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise PositionReadUnavailable("Position size is invalid") from None
        if not size.is_finite() or size < 0:
            raise PositionReadUnavailable("Position size is invalid")
        if size > 0 and row.get("side") not in ("Buy", "Sell"):
            raise PositionReadUnavailable("Open position side is invalid")
    return rows


def validate_position_slots(rows: Any, symbol: str = "ETHUSDT") -> list:
    """The symbol-filtered endpoint returns an explicit slot even when flat."""
    rows = validate_positions(rows, symbol)
    if not rows:
        raise PositionReadUnavailable("Symbol-filtered position response has no slot")
    if len({r["positionIdx"] for r in rows}) != len(rows):
        raise PositionReadUnavailable("Duplicate position slot in symbol response")
    if len(rows) != 1 or rows[0]["positionIdx"] != 0:
        raise ExchangeError("Position slots differ from expected one-way mode")
    return rows


def validate_open_orders(rows: Any, expected_symbol: str | None = None) -> list:
    if not isinstance(rows, list):
        raise ExchangeError("Open-order list schema is invalid")
    for row in rows:
        if not isinstance(row, dict):
            raise ExchangeError("Open-order row schema is invalid")
        if not isinstance(row.get("symbol"), str) or not row["symbol"] or (expected_symbol and row["symbol"] != expected_symbol):
            raise ExchangeError("Open-order symbol is missing or unexpected")
        if not isinstance(row.get("orderId"), str) or not row["orderId"] or row.get("side") not in ("Buy", "Sell"):
            raise ExchangeError("Open-order identity or side is invalid")
        if not isinstance(row.get("orderStatus"), str) or not row["orderStatus"]:
            raise ExchangeError("Open-order status is invalid")
        try:
            qty = Decimal(str(row["qty"]))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise ExchangeError("Open-order quantity is invalid") from None
        if not qty.is_finite() or qty < 0:
            raise ExchangeError("Open-order quantity is invalid")
    return rows


def confirmed_order_fills(rows: Any, *, order: dict, side: str, allow_empty_link: bool = False) -> bool:
    """Confirm that unique Bybit trades account for the order's entire reported fill."""
    if not isinstance(rows, list) or not isinstance(order, dict) or side not in ("Buy", "Sell"):
        return False
    identity = ("orderId", "orderLinkId", "symbol", "side")
    if (any(not isinstance(order.get(key), str) or
            (not order[key] and not (allow_empty_link and key == "orderLinkId")) for key in identity)
            or order["symbol"] != "ETHUSDT" or order["side"] != side):
        return False
    try:
        expected = Decimal(str(order["cumExecQty"]))
        if not expected.is_finite() or expected < 0:
            return False
        fills = {}
        total = Decimal(0)
        for row in rows:
            if (not isinstance(row, dict) or row.get("execType") != "Trade"
                    or any(row.get(key) != order[key] for key in identity)):
                return False
            exec_id = row.get("execId")
            qty = Decimal(str(row["execQty"]))
            if not isinstance(exec_id, str) or not exec_id or not qty.is_finite() or not 0 < qty <= expected:
                return False
            economics = (qty, row.get("execPrice"), row.get("execTime"))
            if exec_id in fills:
                if fills[exec_id] != economics:
                    return False
                continue
            fills[exec_id] = economics
            total += qty
            if total > expected:
                return False
        return total == expected
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return False


class BybitClient:
    """Inject ``client`` or an httpx ``transport`` for tests; no startup calls."""

    def __init__(self, api_key: str = "", api_secret: str = "", *,
                 testnet: bool = True, client: Any = None, transport: Any = None,
                 timeout: float = 12.0, read_retries: int = 2):
        self.api_key = api_key
        self._secret = api_secret
        self.base_url = "https://api-testnet.bybit.com" if testnet else "https://api.bybit.com"
        self.read_retries = max(0, min(int(read_retries), 3))
        self.recv_window = 5000
        self.time_offset_ms = 0
        self._request_lock = threading.RLock()
        self._stop_history_scan: tuple[tuple, Generator[None, None, str | None]] | None = None
        self._stop_history_expires = 0.0
        self._request_cooldown_until = 0.0
        self._owned_client = client is None
        if client is None:
            import httpx
            client = httpx.Client(timeout=timeout, transport=transport,
                                  follow_redirects=False, trust_env=False)
        self._client = client

    def close(self) -> None:
        if self._owned_client:
            self._client.close()

    @property
    def authenticated(self) -> bool:
        return bool(self.api_key and self._secret)

    def defer_requests(self, seconds: float) -> None:
        """Restore/extend a shared cooldown without making a network request."""
        if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Cooldown must be finite nonnegative seconds")
        with self._request_lock:
            self._request_cooldown_until = max(self._request_cooldown_until, time.monotonic() + seconds)

    def request_cooldown_remaining(self) -> float:
        with self._request_lock:
            return max(0.0, self._request_cooldown_until - time.monotonic())

    @staticmethod
    def _params(params: dict | None) -> dict:
        return {k: (str(v).lower() if isinstance(v, bool) else v)
                for k, v in sorted((params or {}).items()) if v is not None}

    def _request(self, method: str, path: str, params: dict | None = None) -> dict:
        if not path.startswith("/v5/") or "?" in path or "://" in path:
            raise ValueError("Expected a Bybit V5 endpoint path")
        private = not path.startswith("/v5/market/")
        if private and not self.authenticated:
            raise ExchangeError("Account credentials are unavailable")
        values = self._params(params)
        # POST booleans must be JSON booleans, not query string values.
        body = json.dumps({k: v for k, v in (params or {}).items() if v is not None},
                          sort_keys=True, separators=(",", ":")) if method == "POST" else ""
        query = urlencode(values) if method == "GET" else ""
        attempts = 1 + (self.read_retries if method == "GET" else 0)
        for attempt in range(attempts):
            try:
                # Share the gate across all workers without holding its lock
                # over network I/O: history requests must not delay position
                # management or make a preflight-checked write wait in a queue.
                # Requests already in flight when a 403 arrives may complete;
                # subsequent attempts are rejected before reaching transport.
                with self._request_lock:
                    remaining = self.request_cooldown_remaining()
                    if remaining:
                        raise ExchangeError("Exchange access cooldown is active", retryable=True,
                                            http_status=403, retry_after=remaining, not_submitted=True)
                return self._request_once(method, path, private, query, body)
            except ExchangeError as error:
                if attempt + 1 == attempts or not error.retryable or error.retry_after > 0:
                    raise error from None
            # Never retain the gate lock while sleeping between read retries.
            time.sleep(min(0.25 * 2 ** attempt, 1.0))
        raise AssertionError("unreachable")

    def _request_once(self, method: str, path: str, private: bool, query: str, body: str) -> dict:
        """One attempt after checking the shared cooldown gate."""
        headers = {"Accept": "application/json"}
        if method == "POST":
            headers["Content-Type"] = "application/json"
        if private:
            ts = str(int(time.time() * 1000) + self.time_offset_ms)
            sign_payload = ts + self.api_key + str(self.recv_window) + (query or body)
            headers.update({"X-BAPI-API-KEY": self.api_key,
                            "X-BAPI-TIMESTAMP": ts,
                            "X-BAPI-RECV-WINDOW": str(self.recv_window),
                            "X-BAPI-SIGN": hmac.new(self._secret.encode(), sign_payload.encode(),
                                                   hashlib.sha256).hexdigest()})
        url = self.base_url + path + ("?" + query if query else "")
        try:
            response = self._client.request(method, url, headers=headers,
                                            content=body if method == "POST" else None)
        except Exception:
            raise ExchangeError("Exchange transport failed", uncertain=method == "POST",
                                retryable=True) from None
        if response.status_code != 200:
            # 403 can be an IP ban or another access failure. Conservatively
            # observe Bybit's documented ten-minute IP-ban quiet period before
            # probing again; a successful read must still pass reconciliation.
            if response.status_code == 403:
                self.defer_requests(600)
            raise ExchangeError(f"Exchange HTTP status {response.status_code}",
                                uncertain=method == "POST", http_status=response.status_code,
                                retryable=response.status_code in (403, 429) or response.status_code >= 500,
                                retry_after=600 if response.status_code == 403 else 0)
        invalid_response = PositionReadUnavailable if method == "GET" and path == "/v5/position/list" else ExchangeError
        if method == "GET" and path in _ORDER_READ_PATHS:
            invalid_response = OrderReadUnavailable
        if "application/json" not in response.headers.get("content-type", "").lower():
            raise invalid_response("Exchange returned non-JSON content", uncertain=method == "POST")
        try:
            payload = response.json()
        except Exception:
            raise invalid_response("Exchange returned invalid JSON", uncertain=method == "POST") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("retCode"), int):
            raise invalid_response("Exchange response schema is invalid", uncertain=method == "POST")
        if payload["retCode"] != 0:
            code = payload["retCode"]
            # A timeout/duplicate acknowledgement cannot establish whether a
            # submitted order exists. Reconcile it without resubmission.
            uncertain = method == "POST" and code in {10000, 10016, 10014, 110072}
            raise ExchangeError(f"Exchange rejected request (code {code})", code=code,
                                uncertain=uncertain, retryable=code in {10000, 10006, 10016})
        return payload

    def get(self, path: str, params: dict | None = None) -> dict:
        return self._request("GET", path, params)

    def post(self, path: str, params: dict | None = None) -> dict:
        """Exactly one HTTP attempt. Caller must persist its intent first."""
        return self._request("POST", path, params)

    def sync_time(self) -> int:
        started = int(time.time() * 1000)
        payload = self.get("/v5/market/time")
        finished = int(time.time() * 1000)
        result = payload.get("result", {})
        server = int(result["timeNano"]) // 1_000_000 if result.get("timeNano") else int(payload["time"])
        self.time_offset_ms = server - (started + finished) // 2
        return self.time_offset_ms

    def _list(self, path: str, params: dict | None = None, *, paginate: bool = False) -> list:
        return [row for page in self._list_pages(path, params, paginate=paginate) for row in page]

    def _list_pages(self, path: str, params: dict | None, *, paginate: bool) -> Iterator[list]:
        values = dict(params or {})
        seen: set[str] = set()
        for _ in range(30):
            result = self.get(path, values).get("result", {})
            invalid_page = PositionReadUnavailable if path == "/v5/position/list" else ExchangeError
            if path in _ORDER_READ_PATHS:
                invalid_page = OrderReadUnavailable
            if not isinstance(result, dict):
                raise invalid_page("Exchange page schema is invalid")
            if path == "/v5/position/list" and "category" in result and result["category"] != values["category"]:
                raise ExchangeError("Position category differs from request")
            if path in ("/v5/order/realtime", "/v5/order/history", "/v5/execution/list") and (
                    "category" in result and result["category"] != values["category"]):
                raise ExchangeError("Order or execution category differs from request")
            rows = result.get("list")
            if not isinstance(rows, list):
                raise invalid_page("Exchange list schema is invalid")
            yield rows
            cursor = result.get("nextPageCursor")
            if not paginate or not cursor:
                return
            if not isinstance(cursor, str):
                raise invalid_page("Exchange pagination cursor is invalid")
            if cursor in seen:
                raise invalid_page("Exchange pagination cursor repeated")
            seen.add(cursor)
            values["cursor"] = cursor
        raise invalid_page("Exchange pagination exceeded the bounded limit")

    def candles(self, symbol: str, interval: str = "240", limit: int = 1000,
                start: int | None = None, end: int | None = None) -> list:
        rows = self._list("/v5/market/kline", {"category": "linear", "symbol": symbol,
                                               "interval": str(interval), "limit": limit,
                                               "start": start, "end": end})
        return sorted(rows, key=lambda row: int(row[0]))

    def ticker(self, symbol: str = "ETHUSDT") -> dict:
        rows = self._list("/v5/market/tickers", {"category": "linear", "symbol": symbol})
        if len(rows) != 1:
            raise ExchangeError("Expected one instrument ticker")
        return rows[0]

    def instrument(self, symbol: str = "ETHUSDT") -> dict:
        rows = self._list("/v5/market/instruments-info", {"category": "linear", "symbol": symbol})
        if len(rows) != 1:
            raise ExchangeError("Expected one instrument specification")
        return rows[0]

    def risk_limits(self, symbol: str = "ETHUSDT") -> list:
        return self._list("/v5/market/risk-limit", {"category": "linear", "symbol": symbol}, paginate=True)

    def wallet(self) -> dict:
        rows = self._list("/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        if len(rows) != 1:
            raise ExchangeError("Expected one unified wallet")
        return rows[0]

    def account_info(self) -> dict:
        return self.get("/v5/account/info")["result"]

    def fees(self, symbol: str = "ETHUSDT") -> dict:
        rows = self._list("/v5/account/fee-rate", {"category": "linear", "symbol": symbol})
        if len(rows) != 1:
            raise ExchangeError("Expected one fee record")
        return rows[0]

    def positions(self, symbol: str | None = "ETHUSDT") -> list:
        rows = self._list("/v5/position/list", {"category": "linear", "symbol": symbol,
                                                "settleCoin": None if symbol else "USDT", "limit": 200},
                          # One symbol has at most three position indexes. Bybit
                          # can still return a cursor for its one-row response.
                          paginate=symbol is None)
        if symbol:
            return validate_position_slots(rows, symbol)
        unique = {}
        # A changing book can overlap page boundaries. A conflicting sample
        # for the same slot makes the whole account observation unusable.
        for row in validate_positions(rows):
            key = row["symbol"], row["positionIdx"]
            previous = unique.get(key)
            if previous and any(previous.get(field) != row.get(field)
                                for field in ("size", "side", "avgPrice", "stopLoss", "leverage")):
                raise PositionReadUnavailable("Conflicting observations for the same position slot")
            unique[key] = row
        return list(unique.values())

    def open_orders(self, symbol: str | None = "ETHUSDT") -> list:
        rows = self._list("/v5/order/realtime", {"category": "linear", "symbol": symbol,
                                                 "settleCoin": None if symbol else "USDT", "limit": 50},
                          paginate=True)
        return validate_open_orders(rows, symbol)

    def order(self, order_link_id: str) -> dict | None:
        if not isinstance(order_link_id, str) or not order_link_id:
            raise ValueError("An order link ID is required")
        params = {"category": "linear", "symbol": "ETHUSDT", "orderLinkId": order_link_id}
        for path in ("/v5/order/realtime", "/v5/order/history"):
            rows = self._list(path, params)
            if not rows:
                continue
            if len(rows) != 1:
                raise ExchangeError("Order lookup returned an unexpected identity")
            row = rows[0]
            if (not isinstance(row, dict) or any(not isinstance(row.get(key), str) or not row[key]
                                                 for key in ("symbol", "orderId", "orderLinkId"))):
                raise ExchangeError("Order identity is incomplete", retryable=True)
            if row["orderLinkId"] != order_link_id or row["symbol"] != "ETHUSDT":
                raise ExchangeError("Order lookup returned an unexpected identity")
            return row
        return None

    def executions(self, symbol: str = "ETHUSDT", limit: int = 100) -> list:
        return self._list("/v5/execution/list", {"category": "linear", "symbol": symbol, "limit": limit})

    def order_executions(self, order_id: str | None = None, order_link_id: str | None = None) -> list:
        if not order_id and not order_link_id:
            raise ValueError("An order identity is required for execution reconciliation")
        rows = self._list("/v5/execution/list", {"category": "linear", "symbol": "ETHUSDT", "orderId": order_id,
                                                "orderLinkId": order_link_id, "limit": 100}, paginate=True)
        # Bybit prioritizes orderId over orderLinkId and symbol on this endpoint.
        identity = {"symbol": "ETHUSDT", "orderId": order_id, "orderLinkId": order_link_id}
        for row in rows:
            if (not isinstance(row, dict) or any(expected and not row.get(key)
                                                 for key, expected in identity.items())):
                raise ExchangeError("Execution identity is incomplete", retryable=True)
            if any(expected and row[key] != expected for key, expected in identity.items()):
                raise ExchangeError("Execution lookup returned an unexpected identity")
        return rows

    def confirmed_stop_close(self, entry_link: str, side: str, stop: Any, quantity: Any,
                             since_ms: int, now_ms: int) -> str | None:
        """Identify a fully executed attached stop by its parent and its actual closing trades."""
        if not entry_link or side not in ("Buy", "Sell") or not 0 < since_ms <= now_ms:
            return None
        try:
            expected_qty, expected_stop = Decimal(str(quantity)), Decimal(str(stop))
            if not all(value.is_finite() and value > 0 for value in (expected_qty, expected_stop)):
                return None
        except (InvalidOperation, ValueError):
            return None
        key = (entry_link, side, expected_stop, expected_qty, since_ms)
        if (not self._stop_history_scan or self._stop_history_scan[0] != key
                or time.monotonic() >= self._stop_history_expires):
            scan = self._scan_stop_close(entry_link, side, expected_stop, expected_qty, since_ms, now_ms)
            self._stop_history_scan = (key, scan)
            self._stop_history_expires = time.monotonic() + 3600
        # The execution worker serializes calls. Freeze the scan's upper time
        # bound and spend at most two GET pages per poll, even after a long outage.
        scan = self._stop_history_scan[1]
        try:
            for _ in range(2):
                next(scan)
        except StopIteration as finished:
            self._stop_history_scan = None
            return finished.value
        except Exception:
            self._stop_history_scan = None
            raise
        return None

    def _scan_stop_close(self, entry_link: str, side: str, expected_stop: Decimal, expected_qty: Decimal,
                         since_ms: int, now_ms: int) -> Generator[None, None, str | None]:
        close_side = "Sell" if side == "Buy" else "Buy"
        candidates: dict[str, list] = {}
        candidate_trades = 0
        # A stop can be created with the entry days before a partially filled
        # exit. Search by trade time first. Bybit accepts at most 7 days per page query.
        day_ms = 86_400_000
        start = max(since_ms, now_ms - 730 * day_ms)
        while start <= now_ms:
            end = min(now_ms, start + 7 * day_ms - 1)
            params = {"category": "linear", "symbol": "ETHUSDT", "execType": "Trade",
                      "startTime": start, "endTime": end, "limit": 100}
            for trades in self._list_pages("/v5/execution/list", params, paginate=True):
                for row in trades:
                    if not isinstance(row, dict) or row.get("symbol") != "ETHUSDT":
                        return None
                    if row.get("stopOrderType") == "StopLoss" and row.get("side") == close_side:
                        order_id = row.get("orderId")
                        candidate_trades += 1
                        if not isinstance(order_id, str) or not order_id or candidate_trades > 3000:
                            return None
                        candidates.setdefault(order_id, []).append(row)
                yield
            start = end + 1

        matched = None
        for order_id, trades in candidates.items():
            params = {"category": "linear", "symbol": "ETHUSDT", "orderId": order_id}
            history = self._list("/v5/order/history", params)
            yield
            if not history:
                # Query by exact exchange ID also checks recent closed orders
                # in realtime when historical indexing has not yet caught up.
                history = self._list("/v5/order/realtime", params)
                yield
            if len(history) != 1 or not isinstance(history[0], dict) or history[0].get("orderId") != order_id:
                return None
            order = history[0]
            if order.get("parentOrderLinkId") != entry_link:
                continue
            try:
                if (matched is not None or order.get("symbol") != "ETHUSDT" or order.get("side") != close_side
                        or type(order.get("positionIdx")) is not int or order["positionIdx"] != 0
                        or order.get("orderType") != "Market" or order.get("stopOrderType") != "StopLoss"
                        or order.get("orderStatus") != "Filled" or order.get("reduceOnly") is not True
                        or order.get("closeOnTrigger") is not True or order.get("triggerBy") != "LastPrice"
                        or order.get("tpslMode") not in (None, "", "Full")
                        or Decimal(str(order["triggerPrice"])) != expected_stop
                        or Decimal(str(order["qty"])) != expected_qty or Decimal(str(order["cumExecQty"])) != expected_qty
                        or not confirmed_order_fills(trades, order=order, side=close_side, allow_empty_link=True)):
                    return None
                for fill in trades:
                    price = Decimal(str(fill["execPrice"]))
                    if (not since_ms <= int(fill["execTime"]) <= now_ms or not price.is_finite() or price <= 0
                            or fill.get("orderType") != "Market" or fill.get("isMaker") is not False
                            or (fill.get("closedSize") not in (None, "") and
                                Decimal(str(fill["closedSize"])) != Decimal(str(fill["execQty"])))):
                        return None
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return None
            matched = order_id
        return matched

    def closed_pnl(self, symbol: str = "ETHUSDT", limit: int = 100) -> list:
        return self._list("/v5/position/closed-pnl", {"category": "linear", "symbol": symbol, "limit": limit})

    def place_order(self, params: dict) -> dict:
        return self.post("/v5/order/create", params)

    def cancel_order(self, params: dict) -> dict:
        return self.post("/v5/order/cancel", params)

    def set_trading_stop(self, params: dict) -> dict:
        return self.post("/v5/position/trading-stop", params)
