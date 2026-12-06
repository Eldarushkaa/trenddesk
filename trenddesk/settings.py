"""Process configuration. Credentials never enter an API response or source file."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os


@dataclass(frozen=True)
class Settings:
    state_dir: Path
    public_origin: str
    password_hash: str
    api_key: str = ""
    api_secret: str = ""
    testnet: bool = True
    telegram_token: str = ""
    telegram_chat: str = ""
    telegram_proxy: str = ""
    secure_cookies: bool = True
    worker_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            state_dir=Path(os.getenv("TREND_STATE_DIR", "state")),
            public_origin=os.getenv("TREND_PUBLIC_ORIGIN", "http://127.0.0.1:8000").rstrip("/"),
            password_hash=os.getenv("TREND_PASSWORD_HASH", ""),
            api_key=os.getenv("BYBIT_API_KEY", ""),
            api_secret=os.getenv("BYBIT_API_SECRET", ""),
            testnet=os.getenv("BYBIT_TESTNET", "true").lower() == "true",
            telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat=os.getenv("TELEGRAM_CHAT_ID", ""),
            telegram_proxy=os.getenv("TELEGRAM_PROXY", ""),
            secure_cookies=os.getenv("TREND_SECURE_COOKIES", "true").lower() == "true",
            worker_enabled=os.getenv("TREND_WORKER_ENABLED", "true").lower() == "true",
        )
