from __future__ import annotations

from contextlib import asynccontextmanager
import csv
import io
import logging
from pathlib import Path
import threading
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .auth import verify_password
from .configuration import LiveConfig, default_config
from .performance import build_performance, stream_performance_csv
from .runtime import Runtime
from .settings import Settings
from .trade_reporting import strategy_trade

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=256)


class ControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["enable_live", "disable_live", "pause", "resume"]
    confirmation: str = ""
    expected_version: int | None = Field(default=None, ge=1)


class ConfigurationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    ema_span: int | None = Field(default=None, ge=2, le=500, strict=True)
    momentum_bars: int | None = Field(default=None, ge=1, le=500, strict=True)
    atr_period: int | None = Field(default=None, ge=2, le=500, strict=True)
    atr_multiple: float | None = Field(default=None, ge=0.1, le=20, allow_inf_nan=False)
    hold_minutes: int | None = Field(default=None, ge=1, le=43200, strict=True)
    risk_fraction: float | None = Field(default=None, ge=0.0001, le=0.10, allow_inf_nan=False)
    notional_cap: float | None = Field(default=None, ge=0.01, le=20, allow_inf_nan=False)
    fee_rate: float | None = Field(default=None, ge=0, le=0.01, allow_inf_nan=False)
    slippage: float | None = Field(default=None, ge=0, le=0.01, allow_inf_nan=False)
    entry_order_mode: Literal["maker", "market"] | None = None
    maker_wait_seconds: int | None = Field(default=None, ge=5, le=86400, strict=True)
    retry_enabled: bool | None = Field(default=None, strict=True)
    retry_interval_minutes: Literal[5, 15, 30, 60] | None = None
    retry_direction_mode: Literal["cancel_on_change", "latest", "original"] | None = None
    stop_anchor_mode: Literal["eth_1m", "eth_4h"] | None = None
    hold_clock: Literal["fill_time", "entry_minute"] | None = None
    exit_order_mode: Literal["maker_then_market", "market"] | None = None
    exit_maker_wait_seconds: int | None = Field(default=None, ge=5, le=3600, strict=True)
    stop_order_mode: Literal["market"] | None = None


class PresetBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=80)
    config: LiveConfig


class PresetUpdateBody(PresetBody):
    expected_revision: int = Field(ge=1)


class PresetDeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)


def create_app(settings: Settings | None = None, runtime: Runtime | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    service = runtime or Runtime(settings)

    @asynccontextmanager
    async def lifespan(app):
        service.start()
        yield
        service.stop()

    app = FastAPI(title="TrendDesk", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.runtime = service
    attempts: dict[str, list[float]] = {}
    attempts_lock = threading.Lock()

    @app.middleware("http")
    async def protection(request: Request, call_next):
        path = request.url.path
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            origin = request.headers.get("origin")
            if origin and origin != settings.public_origin:
                return JSONResponse({"detail": "Origin is not allowed"}, status_code=403)
            if request.headers.get("x-requested-with") != "TrendDesk":
                return JSONResponse({"detail": "Missing request verification header"}, status_code=403)
            if "application/json" not in request.headers.get("content-type", ""):
                return JSONResponse({"detail": "JSON is required"}, status_code=415)
        if path.startswith("/api/") and path != "/api/login":
            if not service.store.check_session(request.cookies.get("trenddesk_session", "")):
                return JSONResponse({"detail": "Sign in to continue"}, status_code=401)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        return response

    @app.exception_handler(ValueError)
    async def invalid_value(request: Request, error: ValueError):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.post("/api/login")
    def login(body: LoginBody, request: Request, response: Response):
        ip = request.client.host if request.client else "unknown"
        with attempts_lock:
            recent = [t for t in attempts.get(ip, []) if time.monotonic() - t < 900]
            attempts[ip] = recent
            if len(recent) >= 8:
                raise HTTPException(429, "Too many attempts. Try again in 15 minutes.")
            recent.append(time.monotonic())
        if not settings.password_hash:
            raise HTTPException(503, "Dashboard password is not configured")
        if not verify_password(body.password, settings.password_hash):
            raise HTTPException(401, "Incorrect password")
        with attempts_lock:
            attempts.pop(ip, None)
        token = service.store.session()
        response.set_cookie("trenddesk_session", token, httponly=True, secure=settings.secure_cookies, samesite="strict", max_age=86400, path="/")
        service.store.event("login", "Owner signed in")
        return {"ok": True}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        service.store.revoke_session(request.cookies.get("trenddesk_session", ""))
        response.delete_cookie("trenddesk_session", path="/", secure=settings.secure_cookies, httponly=True, samesite="strict")
        return {"ok": True}

    @app.get("/api/state")
    def state():
        return service.snapshot()

    @app.get("/api/performance")
    def performance(range: Literal["24h", "7d", "30d", "all"] = "24h"):
        return build_performance(service.store, range)

    @app.get("/api/performance.csv")
    def performance_csv(range: Literal["24h", "7d", "30d", "all"] = "24h"):
        return StreamingResponse(
            stream_performance_csv(service.store, range, now=int(time.time())),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="trenddesk-account-{range}.csv"'},
        )

    @app.get("/api/config")
    def config():
        with service.lock:
            return {"config": dict(service.config), "version": service.config["version"]}

    @app.put("/api/config")
    def save_config(body: ConfigurationBody):
        changes = body.model_dump(exclude_none=True)
        version = changes.pop("expected_version")
        if not changes:
            raise HTTPException(422, "No parameters supplied")
        return service.update_config(changes, version)

    @app.post("/api/control")
    def control(body: ControlBody):
        return service.control(body.action, body.confirmation, body.expected_version)

    @app.get("/api/config-presets")
    def config_presets():
        return {"presets": service.store.config_presets(), "default_config": default_config()}

    @app.post("/api/config-presets", status_code=201)
    def create_preset(body: PresetBody):
        preset = service.store.save_preset(body.name, body.config.model_dump())
        service.store.event("configuration_preset", "Saved named configuration", details={"id": preset["id"], "name": preset["name"]})
        return {"preset": preset}

    @app.put("/api/config-presets/{preset_id}")
    def update_preset(preset_id: str, body: PresetUpdateBody):
        preset = service.store.save_preset(body.name, body.config.model_dump(), preset_id=preset_id,
                                          expected_revision=body.expected_revision)
        service.store.event("configuration_preset", "Updated named configuration", details={"id": preset["id"], "revision": preset["revision"]})
        return {"preset": preset}

    @app.delete("/api/config-presets/{preset_id}")
    def delete_preset(preset_id: str, body: PresetDeleteBody):
        service.store.delete_preset(preset_id, body.expected_revision)
        service.store.event("configuration_preset", "Deleted named configuration", details={"id": preset_id})
        return {"ok": True}

    @app.get("/api/candles")
    def candles(symbol: Literal["BTCUSDT", "ETHUSDT"] = "BTCUSDT", interval: Literal["1", "15", "60", "240"] = "240"):
        try:
            result = service.market.chart(symbol, interval, service.config["ema_span"])
        except Exception:
            raise HTTPException(503, "Market candles are temporarily unavailable")
        if symbol == "ETHUSDT":
            result = dict(result)
            result["position"] = service.execution.get("position")
        return result

    @app.get("/api/trades")
    def trades(source: Literal["exchange", "strategy"] = "exchange"):
        rows = service.store.get("exchange_trades", [])
        if source == "strategy":
            state = service.store.get("execution", {})
            by_id = {r.get("id"): r for r in rows}
            strategy_rows = []
            for trade in state.get("closed_trades", []):
                strategy_rows.append(strategy_trade(trade, by_id))
            rows = list(reversed(strategy_rows))
        return {"trades": rows, "source": source, "scope": "ETHUSDT closed PnL, last 90 days; includes pre-existing trades for exchange view", "updated_at": service.last_trades}

    @app.get("/api/trades.csv")
    def export_trades():
        rows = service.store.get("exchange_trades", [])
        output = io.StringIO()
        fields = ["id", "symbol", "side", "quantity", "entry_price", "exit_price", "pnl", "fees", "opened_at", "closed_at", "source"]
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return Response(output.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=trenddesk-trades.csv"})

    @app.get("/api/events")
    def events():
        return {"events": service.store.events(150)}

    @app.get("/api/research")
    def research():
        return service.research()

    @app.get("/health")
    def health():
        good = service.healthy()
        return JSONResponse({"status": "ok" if good else "unhealthy", "version": "1.0.0"}, status_code=200 if good else 503)

    static = Path(__file__).resolve().parent.parent / "static"
    static.mkdir(exist_ok=True)
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    return app


# uvicorn uses --factory so importing this module never starts a service.
