"""SQLite store mapping Telegram group message IDs to Gemini conversation IDs."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Optional

from common.data import gemini_db_file


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class GeminiStore:
    """Persistent mapping between Telegram messages and Gemini web conversations."""

    def __init__(self, db_path: str = gemini_db_file):
        self.db_path = db_path
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        if not self._initialized:
            conn.execute('PRAGMA journal_mode=WAL;')
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conv_id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    effort TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS message_bindings (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    conv_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_bindings_conv
                    ON message_bindings(conv_id);
                """
            )
            conn.commit()
            self._initialized = True
        return conn

    def bind(
        self,
        chat_id: int,
        conv_id: str,
        model: str,
        effort: Optional[str],
        message_roles: dict[int, str],
    ) -> None:
        """Upsert a conversation record and bind one or more Telegram message IDs to it."""
        if not conv_id:
            return
        now = _now()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO conversations (conv_id, model, effort, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conv_id) DO UPDATE SET
                    model = excluded.model,
                    effort = excluded.effort,
                    updated_at = excluded.updated_at
                """,
                (conv_id, model, effort, now, now),
            )
            for msg_id, role in message_roles.items():
                if not msg_id:
                    continue
                conn.execute(
                    """
                    INSERT INTO message_bindings (chat_id, message_id, conv_id, role, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, message_id) DO UPDATE SET
                        conv_id = excluded.conv_id,
                        role = excluded.role
                    """,
                    (chat_id, int(msg_id), conv_id, role, now),
                )
            conn.commit()

    def find_binding(self, chat_id: int, message_id: int) -> Optional[dict]:
        """Look up the Gemini conversation bound to (chat_id, message_id)."""
        if not message_id:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT b.conv_id, c.model, c.effort
                FROM message_bindings b
                JOIN conversations c ON c.conv_id = b.conv_id
                WHERE b.chat_id = ? AND b.message_id = ?
                """,
                (chat_id, int(message_id)),
            ).fetchone()
        if row is None:
            return None
        return {
            'conv_id': row['conv_id'],
            'model': row['model'],
            'effort': row['effort'],
        }


gemini_store = GeminiStore()
