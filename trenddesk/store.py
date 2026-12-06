"""Durable journal: trade intent is committed before it reaches the exchange."""
from __future__ import annotations

import hashlib
import json
import math
from contextlib import contextmanager
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import quote


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path.resolve()
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL,
                level TEXT NOT NULL, type TEXT NOT NULL, message TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '{}', dedupe TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS equity(
                time INTEGER PRIMARY KEY, value REAL NOT NULL, unrealised REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS equity_details(
                time INTEGER PRIMARY KEY, wallet_balance REAL);
            CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, expires INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS config_presets(
                id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
                config TEXT NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                revision INTEGER NOT NULL);
        """)
        self.db.commit()

    def get(self, key: str, default: Any = None) -> Any:
        with self.lock:
            row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
        with self.lock, self.db:
            self.db.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, encoded))

    def event(self, kind: str, message: str, level: str = "info", details: Any = None, dedupe: str | None = None) -> bool:
        with self.lock, self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO events(timestamp,level,type,message,details,dedupe) VALUES(?,?,?,?,?,?)",
                (int(time.time() * 1000), level, kind, message, json.dumps(details or {}, allow_nan=False), dedupe),
            )
            return bool(cur.rowcount)

    def events(self, limit: int = 100) -> list[dict]:
        with self.lock:
            return [dict(r) | {"details": json.loads(r["details"])} for r in self.db.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (min(limit, 1000),))]

    def add_equity(self, value: float, unrealised: float, wallet_balance: float | None = None,
                   *, timestamp: int | None = None) -> None:
        values = (value, unrealised) + (() if wallet_balance is None else (wallet_balance,))
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise ValueError("Account observations must contain finite numeric values")
        observed_at = time.time() if timestamp is None else timestamp
        if isinstance(observed_at, bool) or not isinstance(observed_at, (int, float)) or not math.isfinite(observed_at) or observed_at < 0:
            raise ValueError("Observation timestamp must be nonnegative Unix seconds")
        minute = int(observed_at) // 60 * 60
        with self.lock, self.db:
            # The original three-column table stays compatible with old releases.
            self.db.execute("INSERT INTO equity(time,value,unrealised) VALUES(?,?,?) ON CONFLICT(time) DO UPDATE SET value=excluded.value,unrealised=excluded.unrealised", (minute, value, unrealised))
            self.db.execute("INSERT INTO equity_details(time,wallet_balance) VALUES(?,?) ON CONFLICT(time) DO UPDATE SET wallet_balance=excluded.wallet_balance", (minute, wallet_balance))

    @contextmanager
    def equity_snapshot(self):
        """Independent WAL read snapshot; no execution/store lock held while scanning."""
        uri = "file:" + quote(str(self.path), safe="/") + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            yield connection
        finally:
            connection.close()

    def equity(self, limit: int = 2000) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM equity ORDER BY time DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in reversed(rows)]

    def session(self) -> str:
        raw = secrets.token_urlsafe(40)
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE expires < ?", (int(time.time()),))
            self.db.execute("INSERT INTO sessions VALUES(?,?)", (hashlib.sha256(raw.encode()).hexdigest(), int(time.time()) + 86400))
        return raw

    def check_session(self, raw: str) -> bool:
        with self.lock:
            return bool(self.db.execute("SELECT 1 FROM sessions WHERE token=? AND expires>?", (hashlib.sha256(raw.encode()).hexdigest(), int(time.time()))).fetchone())

    def revoke_session(self, raw: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE token=?", (hashlib.sha256(raw.encode()).hexdigest(),))

    def close(self) -> None:
        with self.lock:
            self.db.close()

    @staticmethod
    def _preset(row) -> dict:
        from .configuration import stored_parameters
        value = dict(row)
        value.pop("name_key", None)
        value["config"] = stored_parameters(json.loads(value["config"]))
        return value

    def config_presets(self) -> list[dict]:
        with self.lock:
            return [self._preset(row) for row in self.db.execute(
                "SELECT * FROM config_presets ORDER BY updated_at DESC, id")]

    def save_preset(self, name: str, config: dict, *, preset_id: str | None = None,
                    expected_revision: int | None = None) -> dict:
        # Validate here as well as at the HTTP boundary for scripts/importers.
        from .configuration import validate_config
        config = validate_config(config)
        name = name.strip()
        if not name or len(name) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("Use a configuration name of 1 to 80 characters without control characters")
        stamp = int(time.time() * 1000)
        encoded = json.dumps(config, allow_nan=False, separators=(",", ":"))
        with self.lock, self.db:
            try:
                if preset_id is None:
                    if self.db.execute("SELECT count(*) FROM config_presets").fetchone()[0] >= 50:
                        raise ValueError("You can save up to 50 configurations; delete one before adding another")
                    preset_id = secrets.token_hex(12)
                    self.db.execute("INSERT INTO config_presets VALUES(?,?,?,?,?,?,1)",
                                    (preset_id, name, name.casefold(), encoded, stamp, stamp))
                else:
                    changed = self.db.execute(
                        "UPDATE config_presets SET name=?,name_key=?,config=?,updated_at=?,revision=revision+1 WHERE id=? AND revision=?",
                        (name, name.casefold(), encoded, stamp, preset_id, expected_revision))
                    if changed.rowcount != 1:
                        raise ValueError("Saved configuration changed or was deleted; reload the list")
            except sqlite3.IntegrityError:
                raise ValueError("A saved configuration already has this name") from None
            return self._preset(self.db.execute("SELECT * FROM config_presets WHERE id=?", (preset_id,)).fetchone())

    def delete_preset(self, preset_id: str, expected_revision: int) -> None:
        with self.lock, self.db:
            changed = self.db.execute("DELETE FROM config_presets WHERE id=? AND revision=?", (preset_id, expected_revision))
            if changed.rowcount != 1:
                raise ValueError("Saved configuration changed or was deleted; reload the list")
