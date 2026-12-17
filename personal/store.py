"""Durable, owner-only assistant state; independent of the club database.

The caller supplies the path (normally ``/data/personal.sqlite3``). External
effects are tracked separately from commands: a restart never retries an effect
whose outcome is uncertain.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _stable_id(action_key: str) -> str:
    if not isinstance(action_key, str) or not action_key.strip():
        raise ValueError("action_key must not be empty")
    return hashlib.sha256(action_key.encode("utf-8")).hexdigest()[:16]


def _limit(value: int, maximum: int = 100) -> int:
    return max(0, min(int(value), maximum))


class NoteNotFoundError(ValueError):
    """The owner-visible note no longer exists."""


class NoteConflictError(ValueError):
    """A note changed since it was read; never overwrite the newer version."""


def _note(row) -> dict:
    result = dict(row)
    result["revision"] = hashlib.sha256(_json([result["title"], result["body"]]).encode()).hexdigest()
    return result


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        self._closed = False
        self._db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.create_function("casefold", 1, lambda s: str(s or "").casefold(), deterministic=True)
        if self.path != ":memory:":
            os.chmod(self.path, 0o600)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA busy_timeout=30000")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS commands (
                update_id INTEGER PRIMARY KEY, update_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS commands_status_id ON commands(status, update_id);
            CREATE TABLE IF NOT EXISTS actions (
                key TEXT PRIMARY KEY, tool TEXT NOT NULL, args_json TEXT NOT NULL,
                status TEXT NOT NULL, result_json TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL,
                content_json TEXT NOT NULL, created_at TEXT NOT NULL,
                conversation TEXT NOT NULL DEFAULT 'telegram'
            );
            CREATE TABLE IF NOT EXISTS notes (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
                action_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, due TEXT,
                status TEXT NOT NULL DEFAULT 'open', action_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS targets (
                alias_key TEXT NOT NULL, platform TEXT NOT NULL, alias TEXT NOT NULL,
                chat_id TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (alias_key, platform)
            );
        """)
        # Existing installations predate the web transport. Keep every old
        # message in Telegram's history; do not copy it into a browser session.
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self._db.execute("PRAGMA table_info(messages)")}
            if "conversation" not in columns:
                self._db.execute("ALTER TABLE messages ADD COLUMN conversation TEXT NOT NULL DEFAULT 'telegram'")
            self._db.execute("CREATE INDEX IF NOT EXISTS messages_conversation_id ON messages(conversation,id)")
        self._db.commit()

    def get_state(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._db.execute("SELECT value_json FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value_json"]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        encoded = _json(value)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO state(key,value_json,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (key, encoded, _now()),
            )

    def enqueue_update(self, update: dict) -> bool:
        update_id = update.get("update_id")
        if isinstance(update_id, bool) or not isinstance(update_id, int):
            raise ValueError("Telegram update_id must be an integer")
        encoded = _json(update)
        now = _now()
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO commands(update_id,update_json,status,created_at,updated_at) "
                "VALUES(?,?,'queued',?,?)", (update_id, encoded, now, now),
            )
            return cur.rowcount == 1

    def next_command(self) -> dict | None:
        """Atomically claim the oldest queued update, including across processes."""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT update_id,update_json FROM commands WHERE status='queued' ORDER BY update_id LIMIT 1"
            ).fetchone()
            if not row:
                return None
            self._db.execute(
                "UPDATE commands SET status='processing',updated_at=? WHERE update_id=?",
                (_now(), row["update_id"]),
            )
            return {"update_id": row["update_id"], "update": json.loads(row["update_json"]), "status": "processing"}

    def set_command_status(self, update_id: int, status: str, detail: str = "") -> None:
        if not isinstance(status, str) or not status.strip():
            raise ValueError("status must not be empty")
        with self._lock, self._db:
            self._db.execute(
                "UPDATE commands SET status=?,detail=?,updated_at=? WHERE update_id=?",
                (status, str(detail), _now(), update_id),
            )

    def recover_interrupted(self) -> list[int]:
        """Call once before starting workers; uncertain actions are never retried."""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            rows = self._db.execute(
                "SELECT update_id FROM commands WHERE status='processing' ORDER BY update_id"
            ).fetchall()
            now = _now()
            self._db.execute(
                "UPDATE commands SET status='unknown', detail=?,updated_at=? WHERE status='processing'",
                ("Выполнение прервано перезапуском. Результат требует проверки.", now),
            )
            self._db.execute(
                "UPDATE actions SET status='unknown',updated_at=? WHERE status='running'", (now,)
            )
            return [r["update_id"] for r in rows]

    def start_action(self, key: str, tool: str, args: dict) -> dict:
        _stable_id(key)  # Validate the deduplication key without exposing it.
        encoded = _json(args)
        now = _now()
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO actions(key,tool,args_json,status,created_at,updated_at) "
                "VALUES(?,?,?,'running',?,?)", (key, tool, encoded, now, now),
            )
            if cur.rowcount == 1:
                return {"status": "new", "result": None}
            row = self._db.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
            if row["tool"] != tool or json.loads(row["args_json"]) != args:
                raise ValueError("Action key already belongs to a different tool or arguments")
            return {"status": row["status"], "result": json.loads(row["result_json"]) if row["result_json"] is not None else None}

    def finish_action(self, key: str, status: str, result: dict) -> None:
        if status not in {"succeeded", "failed", "unknown"}:
            raise ValueError("Invalid terminal action status")
        encoded = _json(result)
        with self._lock, self._db:
            cur = self._db.execute(
                "UPDATE actions SET status=?,result_json=?,updated_at=? WHERE key=?",
                (status, encoded, _now(), key),
            )
            if cur.rowcount != 1:
                raise KeyError("Action must be started before it can finish")

    def save_message(self, role: str, content: Any, *, conversation: str = "telegram") -> None:
        if not isinstance(conversation, str) or not conversation or len(conversation) > 100:
            raise ValueError("Invalid conversation")
        encoded = _json(content)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO messages(role,content_json,created_at,conversation) VALUES(?,?,?,?)",
                (role, encoded, _now(), conversation),
            )

    def history(self, limit: int = 12, *, conversation: str = "telegram") -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT role,content_json FROM messages WHERE conversation=? ORDER BY id DESC LIMIT ?",
                (conversation, _limit(limit)),
            ).fetchall()
        return [{"role": r["role"], "content": json.loads(r["content_json"])} for r in reversed(rows)]

    def add_note(self, title: str, body: str, action_key: str) -> dict:
        note_id, now = _stable_id(action_key), _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO notes(id,title,body,action_key,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (note_id, title, body, action_key, now, now),
            )
            row = self._db.execute(
                "SELECT id,title,body,created_at,updated_at FROM notes WHERE id=?", (note_id,)
            ).fetchone()
            return _note(row)

    def find_notes(self, query: str = "") -> list[dict]:
        escaped = str(query).strip().casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._lock:
            rows = self._db.execute(
                "SELECT id,title,body,created_at,updated_at FROM notes "
                "WHERE casefold(title || ' ' || body) LIKE ? ESCAPE '\\' ORDER BY updated_at DESC,id LIMIT 20",
                ("%" + escaped + "%",),
            ).fetchall()
        return [_note(r) for r in rows]

    def get_note(self, note_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id,title,body,created_at,updated_at FROM notes WHERE id=?", (note_id,)
            ).fetchone()
        return _note(row) if row else None

    def update_note(self, note_id: str, title: str, body: str, expected_revision: str,
                    *, birthday_metadata: list[dict] | None = None) -> dict:
        """Compare-and-set one note; optional enrichment metadata commits with it."""
        if not isinstance(title, str) or not title.strip() or len(title) > 500 or "\x00" in title:
            raise ValueError("Укажи название заметки длиной до 500 символов.")
        if not isinstance(body, str) or len(body) > 16000 or "\x00" in body:
            raise ValueError("Текст заметки должен быть короче 16 000 символов.")
        if not isinstance(expected_revision, str) or len(expected_revision) != 64:
            raise NoteConflictError("Обнови заметку перед изменением: нужна её текущая версия.")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT id,title,body,created_at,updated_at FROM notes WHERE id=?", (note_id,)
            ).fetchone()
            if not row:
                raise NoteNotFoundError("Заметка не найдена.")
            current = _note(row)
            if current["revision"] != expected_revision:
                raise NoteConflictError("Заметка уже изменилась. Открой её заново; новые данные сохранены.")
            now = _now()
            if title != current["title"] or body != current["body"]:
                self._db.execute("UPDATE notes SET title=?,body=?,updated_at=? WHERE id=?",
                                 (title, body, now, note_id))
            if birthday_metadata is not None:
                self._db.execute(
                    "INSERT INTO state(key,value_json,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                    (f"birthdays:note:{note_id}", _json(birthday_metadata), now),
                )
            row = self._db.execute(
                "SELECT id,title,body,created_at,updated_at FROM notes WHERE id=?", (note_id,)
            ).fetchone()
            return _note(row)

    def add_task(self, title: str, due: str | None, action_key: str) -> dict:
        task_id, now = _stable_id(action_key), _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO tasks(id,title,due,status,action_key,created_at,updated_at) "
                "VALUES(?,?,?,'open',?,?,?)", (task_id, title, due, action_key, now, now),
            )
            row = self._db.execute(
                "SELECT id,title,due,status,created_at,updated_at FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            return dict(row)

    def list_tasks(self, status: str = "open") -> list[dict]:
        with self._lock:
            if status == "all":
                rows = self._db.execute(
                    "SELECT id,title,due,status,created_at,updated_at FROM tasks "
                    "ORDER BY (due IS NULL),due,created_at LIMIT 100"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT id,title,due,status,created_at,updated_at FROM tasks WHERE status=? "
                    "ORDER BY (due IS NULL),due,created_at LIMIT 100", (status,)
                ).fetchall()
        return [dict(r) for r in rows]

    def complete_task(self, task_id: str) -> dict:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE tasks SET status='completed',updated_at=? WHERE id=? AND status!='completed'", (_now(), task_id)
            )
            row = self._db.execute(
                "SELECT id,title,due,status,created_at,updated_at FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            return dict(row) if row else {"ok": False, "error": "Задача не найдена"}

    def bind_target(self, alias: str, platform: str, chat_id: str | int) -> dict:
        alias = str(alias).strip()
        platform = str(platform).strip().casefold()
        chat_id = str(chat_id).strip()
        if not alias or not platform or not chat_id:
            raise ValueError("alias, platform and chat_id must not be empty")
        now = _now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO targets(alias_key,platform,alias,chat_id,created_at,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(alias_key,platform) DO UPDATE SET alias=excluded.alias,chat_id=excluded.chat_id,updated_at=excluded.updated_at",
                (alias.casefold(), platform, alias, chat_id, now, now),
            )
            return self.resolve_target(alias, platform)

    def resolve_target(self, alias: str, platform: str = "telegram") -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT alias,platform,chat_id,created_at,updated_at FROM targets WHERE alias_key=? AND platform=?",
                (str(alias).strip().casefold(), str(platform).strip().casefold()),
            ).fetchone()
        return dict(row) if row else None

    def list_targets(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT alias,platform,chat_id,created_at,updated_at FROM targets ORDER BY platform,alias_key"
            ).fetchall()
        return [dict(r) for r in rows]

    def remove_target(self, alias: str, platform: str = "telegram") -> bool:
        """Revoke a registered destination without affecting another platform."""
        with self._lock, self._db:
            cur = self._db.execute(
                "DELETE FROM targets WHERE alias_key=? AND platform=?",
                (str(alias).strip().casefold(), str(platform).strip().casefold()),
            )
            return cur.rowcount == 1

    def recent_commands(self, limit: int = 8) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT update_id,status,detail,created_at,updated_at FROM commands ORDER BY created_at DESC,update_id DESC LIMIT ?",
                (_limit(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True

