"""Validated live parameters; research defaults remain independent."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ema_span: int = Field(default=72, ge=2, le=500)
    momentum_bars: int = Field(default=24, ge=1, le=500)
    atr_period: int = Field(default=24, ge=2, le=500)
    atr_multiple: float = Field(default=3.0, ge=.1, le=20, allow_inf_nan=False)
    hold_minutes: int = Field(default=4320, ge=1, le=43200)
    risk_fraction: float = Field(default=.10, ge=.0001, le=.10, allow_inf_nan=False)
    notional_cap: float = Field(default=20., ge=.01, le=20, allow_inf_nan=False)
    fee_rate: float = Field(default=.00055, ge=0, le=.01, allow_inf_nan=False)
    slippage: float = Field(default=.0002, ge=0, le=.01, allow_inf_nan=False)
    entry_order_mode: Literal["maker", "market"] = "maker"
    maker_wait_seconds: int = Field(default=3600, ge=5, le=86400)
    retry_enabled: bool = True
    retry_interval_minutes: Literal[5, 15, 30, 60] = 15
    retry_direction_mode: Literal["cancel_on_change", "latest", "original"] = "cancel_on_change"
    stop_anchor_mode: Literal["eth_1m", "eth_4h"] = "eth_1m"
    hold_clock: Literal["fill_time", "entry_minute"] = "fill_time"
    exit_order_mode: Literal["maker_then_market", "market"] = "maker_then_market"
    exit_maker_wait_seconds: int = Field(default=900, ge=5, le=3600)
    stop_order_mode: Literal["market"] = "market"


def default_config() -> dict:
    return LiveConfig().model_dump()


def validate_config(values: dict) -> dict:
    return LiveConfig.model_validate(values).model_dump()


def stored_parameters(values: dict) -> dict:
    """Give older saved settings explicit names for their original semantics."""
    legacy = {"stop_anchor_mode": "eth_4h", "hold_clock": "entry_minute",
              "retry_direction_mode": "latest", "retry_enabled": False,
              "exit_order_mode": "market", "maker_wait_seconds": 30}
    return validate_config({**default_config(), **legacy, **values})
