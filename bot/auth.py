"""Owner authentication and per-command grants for other Telegram users."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

DOWNLOAD_COMMANDS = frozenset({"mirror", "yt", "ytaudio"})
GRANTABLE_COMMANDS = DOWNLOAD_COMMANDS | {"info", "ping"}


def resolve_owner_id(configured_owner_id: int | None, self_id: int) -> int:
    """Use the configured OWNER_ID or the signed-in account's ID."""
    if configured_owner_id is not None:
        return configured_owner_id
    return self_id


def is_owner(sender_id: int | None, owner_id: int) -> bool:
    """Check whether the message came from the account owner."""
    return sender_id is not None and sender_id == owner_id


class CommandGrants:
    """Store the configured owner's Telegram user grants in the bot database."""

    def __init__(self, db_path: Path, owner_id: int) -> None:
        self.db_path = db_path
        self.owner_id = owner_id
        self._initialized = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            if not self._initialized:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS command_grants (
                        owner_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        command TEXT NOT NULL,
                        PRIMARY KEY (owner_id, user_id, command)
                    )
                    """
                )
                self._initialized = True
            yield conn

    def allowed(self, user_id: int, command: str) -> bool:
        """Check a direct grant or access to controls for the user's own tasks."""
        if command in {"files", "select"}:
            required = {"mirror"}
        elif command in {"status", "cancel"}:
            required = DOWNLOAD_COMMANDS
        elif command in GRANTABLE_COMMANDS:
            required = {command}
        else:
            return False
        return not required.isdisjoint(self.commands_for(user_id))

    def commands_for(self, user_id: int) -> list[str]:
        if not self.db_path.is_file():
            return []
        with self._connect() as conn:
            return self._commands_for(conn, user_id)

    def _commands_for(self, conn: sqlite3.Connection, user_id: int) -> list[str]:
        rows = conn.execute(
            "SELECT command FROM command_grants WHERE owner_id = ? AND user_id = ? ORDER BY command",
            (self.owner_id, user_id),
        )
        return [command for (command,) in rows]

    def update(self, user_id: int, commands: set[str], *, grant: bool) -> list[str]:
        """Apply all changes in one transaction and return the remaining grants."""
        if not commands.issubset(GRANTABLE_COMMANDS) or (grant and not commands):
            raise ValueError("Choose commands from the grantable list.")
        with self._connect() as conn:
            if grant:
                conn.executemany(
                    "INSERT OR IGNORE INTO command_grants (owner_id, user_id, command) VALUES (?, ?, ?)",
                    [(self.owner_id, user_id, command) for command in commands],
                )
            elif commands:
                conn.executemany(
                    "DELETE FROM command_grants WHERE owner_id = ? AND user_id = ? AND command = ?",
                    [(self.owner_id, user_id, command) for command in commands],
                )
            else:
                conn.execute(
                    "DELETE FROM command_grants WHERE owner_id = ? AND user_id = ?",
                    (self.owner_id, user_id),
                )
            return self._commands_for(conn, user_id)

    def list_grants(self) -> dict[int, list[str]]:
        if not self.db_path.is_file():
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, command FROM command_grants WHERE owner_id = ? ORDER BY user_id, command",
                (self.owner_id,),
            )
            grants: dict[int, list[str]] = {}
            for user_id, command in rows:
                grants.setdefault(user_id, []).append(command)
            return grants
