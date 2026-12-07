import sqlite3
from typing import Any
from config import (
    AUTO_ZIP_ENABLED_DEFAULT,
    DB_PATH,
    DEFAULT_MODEL,
    DEFAULT_SYSTEM_PROMPT,
    STREAM_ENABLED_DEFAULT,
)


class Database:
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_settings (
                    chat_id INTEGER PRIMARY KEY,
                    model TEXT NOT NULL,
                    system_prompt TEXT NOT NULL,
                    temperature REAL NOT NULL DEFAULT 0.7,
                    stream_enabled INTEGER NOT NULL DEFAULT 1,
                    auto_zip INTEGER NOT NULL DEFAULT 1,
                    last_response TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_messages_chat
                ON messages(chat_id, id);

                CREATE TABLE IF NOT EXISTS usage_stats (
                    chat_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    requests INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, model)
                );
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chat_settings)").fetchall()
            }
            if "auto_zip" not in cols:
                default_zip = 1 if AUTO_ZIP_ENABLED_DEFAULT else 0
                conn.execute(
                    f"ALTER TABLE chat_settings ADD COLUMN auto_zip INTEGER NOT NULL DEFAULT {default_zip}"
                )

    def get_settings(self, chat_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_settings WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if row:
                return dict(row)
            default_stream = 1 if STREAM_ENABLED_DEFAULT else 0
            default_zip = 1 if AUTO_ZIP_ENABLED_DEFAULT else 0
            conn.execute(
                """
                INSERT INTO chat_settings (
                    chat_id, model, system_prompt, temperature, stream_enabled, auto_zip, last_response
                )
                VALUES (?, ?, ?, ?, ?, ?, '')
                """,
                (
                    chat_id,
                    DEFAULT_MODEL,
                    DEFAULT_SYSTEM_PROMPT,
                    0.7,
                    default_stream,
                    default_zip,
                ),
            )
            return {
                "chat_id": chat_id,
                "model": DEFAULT_MODEL,
                "system_prompt": DEFAULT_SYSTEM_PROMPT,
                "temperature": 0.7,
                "stream_enabled": default_stream,
                "auto_zip": default_zip,
                "last_response": "",
            }

    def update_setting(self, chat_id: int, field: str, value: Any) -> None:
        allowed_fields = {
            "model",
            "system_prompt",
            "temperature",
            "stream_enabled",
            "auto_zip",
            "last_response",
        }
        if field not in allowed_fields:
            raise ValueError(f"Invalid setting field: {field}")
        self.get_settings(chat_id)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE chat_settings SET {field} = ? WHERE chat_id = ?",
                (value, chat_id),
            )

    def add_message(self, chat_id: int, role: str, content: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO messages (chat_id, role, content) VALUES (?, ?, ?)",
                (chat_id, role, content),
            )

    def update_last_assistant_message(self, chat_id: int, content: str) -> None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM messages
                WHERE chat_id = ? AND role = 'assistant'
                ORDER BY id DESC LIMIT 1
                """,
                (chat_id,),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE messages SET content = ? WHERE id = ?",
                    (content, row["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO messages (chat_id, role, content) VALUES (?, 'assistant', ?)",
                    (chat_id, content),
                )

    def get_history(self, chat_id: int, limit: int = 20) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content FROM (
                    SELECT id, role, content FROM messages
                    WHERE chat_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) ORDER BY id ASC
                """,
                (chat_id, limit),
            ).fetchall()
            return [{"role": r["role"], "content": r["content"]} for r in rows]

    def count_history(self, chat_id: int) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def clear_history(self, chat_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))

    def record_usage(
        self, chat_id: int, model: str, prompt_tokens: int, completion_tokens: int
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_stats (chat_id, model, requests, prompt_tokens, completion_tokens)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(chat_id, model) DO UPDATE SET
                    requests = requests + 1,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens
                """,
                (chat_id, model, prompt_tokens, completion_tokens),
            )

    def get_usage(self, chat_id: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT model, requests, prompt_tokens, completion_tokens
                FROM usage_stats
                WHERE chat_id = ?
                ORDER BY requests DESC
                """,
                (chat_id,),
            ).fetchall()
            return [dict(r) for r in rows]
