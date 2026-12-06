"""Validated Bybit data with immutable source responses and UTC bar labels."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
import time

from .strategy import Candle, FOUR_HOURS_MS

WARMUP_START = int(datetime(2021, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


class MarketHistory:
    def __init__(self, client, directory: Path):
        self.client = client
        self.directory = directory
        self.raw = directory / "raw" / "bybit"
        self.raw.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.bars: dict[str, list[Candle]] = {}
        self.chart_cache: dict = {}
        self.status = "warming_up"
        self.progress = "Loading completed four-hour candles from January 2021"
        self.manifest: list = []
        self.source_starts = {"BTCUSDT": WARMUP_START, "ETHUSDT": WARMUP_START}
        self.eth_launch_time: int | None = None
        for symbol in ("BTCUSDT", "ETHUSDT"):
            p = directory / f"{symbol}-4h.json"
            if p.exists():
                try:
                    rows = json.loads(p.read_text())
                    self.bars[symbol] = [Candle(*r) for r in rows]
                except (ValueError, TypeError, KeyError):
                    # History corruption must not prevent startup of the independent
                    # owned-position manager. Preserve evidence, then rebuild history.
                    p.rename(p.with_suffix(f".invalid-{time.time_ns()}.json"))
                    self.bars[symbol] = []
                    self.progress = "Cached history was invalid; rebuilding from source"
            else:
                self.bars[symbol] = []

    def set_eth_launch_time(self, timestamp: int) -> None:
        if isinstance(timestamp, bool) or not isinstance(timestamp, int) or not 0 < timestamp <= int(time.time() * 1000):
            raise ValueError("ETH contract launch timestamp is invalid")
        self.eth_launch_time = timestamp
        # Do not invent pre-listing ETH candles. Its simple ATR has finite memory;
        # BTC's recursively initialized EMA still retains all January 2021 history.
        self.source_starts["ETHUSDT"] = max(WARMUP_START, ((timestamp + FOUR_HOURS_MS - 1) // FOUR_HOURS_MS) * FOUR_HOURS_MS)

    def _save_response(self, symbol: str, start: int, end: int, response: dict) -> None:
        content = json.dumps(response, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(content).hexdigest()
        filename = f"{symbol}-240-{start}-{end}-{digest[:12]}.json"
        p = self.raw / filename
        if not p.exists():
            p.write_bytes(content)
        self.manifest.append({"exchange": "Bybit", "contract": symbol, "interval_minutes": 240,
                              "start_ms": start, "end_ms": end, "sha256": digest, "file": filename})

    @staticmethod
    def response_rows(response: dict, symbol: str) -> list:
        result = response.get("result")
        if not isinstance(result, dict) or result.get("category") != "linear" or result.get("symbol") != symbol:
            raise ValueError("Candle response contract identity differs from the request")
        rows = result.get("list")
        if not isinstance(rows, list):
            raise ValueError("Candle response list is missing")
        return rows

    @staticmethod
    def parse(rows: list, interval_ms: int, closed_before: int) -> list[Candle]:
        parsed = {}
        for row in rows:
            t = int(row[0])
            if t % interval_ms:
                raise ValueError("Exchange returned a misaligned candle")
            if t + interval_ms > closed_before:
                continue
            candle = Candle(t, *map(float, row[1:6]))
            if t in parsed and parsed[t] != candle:
                raise ValueError("Conflicting duplicate candles")
            parsed[t] = candle
        return [parsed[k] for k in sorted(parsed)]

    def update(self, now_ms: int | None = None) -> None:
        now_ms = now_ms or int(time.time() * 1000)
        boundary = now_ms // FOUR_HOURS_MS * FOUR_HOURS_MS
        for symbol in ("BTCUSDT", "ETHUSDT"):
            with self.lock:
                candles = list(self.bars[symbol])
            start = candles[-1].timestamp + FOUR_HOURS_MS if candles else self.source_starts[symbol]
            while start < boundary:
                end = min(boundary, start + 1000 * FOUR_HOURS_MS) - 1
                response = self.client.get("/v5/market/kline", {"category": "linear", "symbol": symbol, "interval": "240", "start": start, "end": end, "limit": 1000})
                rows = self.response_rows(response, symbol)
                self._save_response(symbol, start, end, response)
                page = self.parse(rows, FOUR_HOURS_MS, boundary)
                expected = list(range(start, end + 1, FOUR_HOURS_MS))
                if [c.timestamp for c in page] != expected:
                    raise ValueError(f"Missing four-hour history for {symbol} from {start}; no interpolation")
                candles.extend(page)
                start = page[-1].timestamp + FOUR_HOURS_MS
                self.progress = f"{symbol}: {len(candles):,} verified four-hour candles"
                target = self.directory / f"{symbol}-4h.json"
                temp = target.with_suffix(".tmp")
                temp.write_text(json.dumps([[c.timestamp, c.open, c.high, c.low, c.close, c.volume] for c in candles]))
                temp.replace(target)
                with self.lock:
                    self.bars[symbol] = list(candles)
            if candles:
                times = [c.timestamp for c in candles]
                if times != list(range(self.source_starts[symbol], boundary, FOUR_HOURS_MS)):
                    raise ValueError(f"Invalid cached history for {symbol}")
        self.status = "ready"
        eth_start = datetime.fromtimestamp(self.source_starts["ETHUSDT"] / 1000, timezone.utc).strftime("%Y-%m-%d")
        self.progress = f"BTC EMA from January 2021; ETH history from {eth_start}; completed bars verified"
        provenance = {"exchange": "Bybit", "category": "linear", "btc_ema_start_ms": WARMUP_START,
                      "eth_contract_launch_ms": self.eth_launch_time, "eth_history_start_ms": self.source_starts["ETHUSDT"],
                      "eth_atr": "Simple rolling ATR uses only its latest window and preceding close; pre-listing ETH data are not needed or invented"}
        (self.directory / "history-provenance.json").write_text(json.dumps(provenance, indent=2))
        if self.manifest:
            p = self.directory / "bybit-manifest.jsonl"
            with p.open("a") as out:
                for record in self.manifest:
                    out.write(json.dumps(record) + "\n")
            self.manifest.clear()

    def signal_bars(self) -> tuple[list[Candle], list[Candle]]:
        with self.lock:
            return list(self.bars["BTCUSDT"]), list(self.bars["ETHUSDT"])

    def forming_btc(self, now_ms: int | None = None) -> dict:
        """Fetch the actual current BTC kline without appending it to history.

        Bybit defines an unclosed kline's close as its last traded price. The
        exchange response timestamp and local receipt are retained separately
        so the evaluator can reject stale observations and boundary crossings.
        """
        requested_at = int(time.time() * 1000) if now_ms is None else now_ms
        if isinstance(requested_at, bool) or not isinstance(requested_at, int) or requested_at < 0:
            raise ValueError("Forming candle request needs a valid timestamp")
        boundary = requested_at // FOUR_HOURS_MS * FOUR_HOURS_MS
        response = self.client.get("/v5/market/kline", {
            "category": "linear", "symbol": "BTCUSDT", "interval": "240",
            "start": boundary, "end": requested_at, "limit": 1,
        })
        received_at = int(time.time() * 1000)
        if received_at // FOUR_HOURS_MS * FOUR_HOURS_MS != boundary:
            raise ValueError("Four-hour boundary changed while fetching the forming BTC candle")
        rows = self.response_rows(response, "BTCUSDT")
        if len(rows) != 1:
            raise ValueError("Expected exactly one current forming BTC candle")
        try:
            row = rows[0]
            if not isinstance(row, list) or len(row) < 6 or any(isinstance(v, bool) for v in row[:6]):
                raise ValueError("Malformed forming BTC candle")
            # A fractional timestamp must not be silently truncated by int().
            timestamp = row[0]
            if isinstance(timestamp, bool) or str(timestamp) != str(boundary):
                raise ValueError("Forming BTC candle timestamp differs from the requested boundary")
            candle = Candle(boundary, *map(float, row[1:6]))
        except (ValueError, TypeError, IndexError):
            raise ValueError("Forming BTC candle is malformed or has an unexpected timestamp") from None
        exchange_time = response.get("time")
        if (isinstance(exchange_time, bool) or not isinstance(exchange_time, int)
                or not 0 <= received_at - exchange_time <= 15_000
                or exchange_time < requested_at - 15_000):
            raise ValueError("Forming BTC response has an invalid or stale exchange timestamp")
        return {"symbol": "BTCUSDT", "category": "linear", "candle": candle,
                "observed_at": received_at, "exchange_time": exchange_time,
                "source": "Bybit linear BTCUSDT kline, interval 240"}

    def entry_reference(self, now_ms: int | None = None) -> dict:
        """Return the actual last completed ETH minute for a new entry stop.

        A current/forming minute is never substituted. If the minute changes
        during the request, callers must fetch again rather than using a close
        which is no longer the latest completed minute.
        """
        requested_at = int(time.time() * 1000) if now_ms is None else now_ms
        if isinstance(requested_at, bool) or not isinstance(requested_at, int) or requested_at < 60_000:
            raise ValueError("Entry reference request needs a valid timestamp")
        boundary = requested_at // 60_000 * 60_000
        candle_time = boundary - 60_000
        response = self.client.get("/v5/market/kline", {
            "category": "linear", "symbol": "ETHUSDT", "interval": "1",
            "start": candle_time, "end": boundary - 1, "limit": 1,
        })
        received_at = int(time.time() * 1000)
        if received_at // 60_000 * 60_000 != boundary or received_at < requested_at:
            raise ValueError("Minute boundary changed while fetching the ETH entry reference")
        rows = self.response_rows(response, "ETHUSDT")
        if len(rows) != 1:
            raise ValueError("Expected exactly one last completed ETH minute")
        try:
            row = rows[0]
            if not isinstance(row, list) or len(row) < 6 or any(isinstance(v, bool) for v in row[:6]):
                raise ValueError("Malformed ETH minute candle")
            if str(row[0]) != str(candle_time):
                raise ValueError("ETH candle is not the last completed minute")
            candle = Candle(candle_time, *map(float, row[1:6]))
        except (ValueError, TypeError, IndexError):
            raise ValueError("ETH entry reference is malformed or is not the last completed minute") from None
        exchange_time = response.get("time")
        if (isinstance(exchange_time, bool) or not isinstance(exchange_time, int)
                or not 0 <= received_at - exchange_time <= 15_000 or exchange_time < boundary):
            raise ValueError("ETH entry reference has an invalid or stale exchange timestamp")
        return {"symbol": "ETHUSDT", "category": "linear", "interval": "1",
                "close": candle.close, "candle_time": candle.timestamp,
                "observed_at": received_at, "exchange_time": exchange_time,
                "completed": True, "source": "Bybit linear ETHUSDT; last completed one-minute candle"}

    def chart(self, symbol: str, interval: str, ema_span: int = 72) -> dict:
        key = (symbol, interval, ema_span)
        with self.lock:
            cached = self.chart_cache.get(key)
        if cached and time.monotonic() - cached[0] < 15:
            return cached[1]
        now_ms = int(time.time() * 1000)
        if interval == "240" and self.bars.get(symbol):
            with self.lock:
                source = list(self.bars[symbol])
        else:
            response = self.client.get("/v5/market/kline", {"category": "linear", "symbol": symbol, "interval": interval, "limit": 600})
            source = self.parse(self.response_rows(response, symbol), int(interval) * 60000, now_ms)
        values = []
        ema = None
        alpha = 2 / (ema_span + 1)
        for n, c in enumerate(source):
            ema = c.close if ema is None else alpha * c.close + (1-alpha) * ema
            if n + 1 >= ema_span:
                values.append({"time": c.timestamp // 1000, "value": ema})
        visible = source[-400:]
        response = {"symbol": symbol, "interval": interval, "source": "Bybit linear perpetual",
                    "completed_only": True, "candles": [{"time": c.timestamp // 1000, "open": c.open, "high": c.high, "low": c.low, "close": c.close, "volume": c.volume} for c in visible],
                    "ema": values[-400:] if interval == "240" and symbol == "BTCUSDT" else [], "updated_at": now_ms}
        with self.lock:
            self.chart_cache[key] = (time.monotonic(), response)
        return response
