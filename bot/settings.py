"""Small key/value settings stored in the SQLite bot_settings table."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SETTINGS_TABLE_SQL = "CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(db_path)


def get_setting(db_path: Path, key: str, default: str | None = None) -> str | None:
    """Read one saved setting, or the default when it is missing or unreadable."""
    try:
        conn = _connect(db_path)
        try:
            with conn:
                conn.execute(SETTINGS_TABLE_SQL)
                row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return default
    return str(row[0]) if row is not None else default


def set_setting(db_path: Path, key: str, value: str | None) -> None:
    """Save one setting, or delete it when value is None."""
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(SETTINGS_TABLE_SQL)
            if value is None:
                conn.execute("DELETE FROM bot_settings WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT INTO bot_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )
    finally:
        conn.close()
