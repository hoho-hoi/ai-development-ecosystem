"""One module's sessions, their history, and messages not yet handled (SQLite)."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, origin_url TEXT NOT NULL, origin_session TEXT NOT NULL, origin_name TEXT NOT NULL,
  workspace TEXT NOT NULL, acp_id TEXT, harness TEXT, version TEXT NOT NULL, forked_from TEXT,
  state TEXT NOT NULL, turns INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL,
  first_request TEXT NOT NULL DEFAULT '', last_output TEXT NOT NULL DEFAULT '',
  model TEXT, model_calls INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
  cached_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, work_seconds REAL NOT NULL DEFAULT 0,
  mcps TEXT NOT NULL DEFAULT '{}', improve INTEGER NOT NULL DEFAULT 1, improved_turns INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS sessions_origin ON sessions(origin_session);
CREATE TABLE IF NOT EXISTS entries (
  id INTEGER PRIMARY KEY, session TEXT NOT NULL, turn INTEGER NOT NULL, ts REAL NOT NULL,
  kind TEXT NOT NULL, text TEXT NOT NULL, data TEXT);
CREATE INDEX IF NOT EXISTS entries_session ON entries(session, turn);
CREATE TABLE IF NOT EXISTS inbox (
  id INTEGER PRIMARY KEY, session TEXT NOT NULL, sender TEXT NOT NULL, sender_session TEXT NOT NULL,
  body TEXT NOT NULL, taken INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, session TEXT NOT NULL, turn INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS improvements (
  id TEXT PRIMARY KEY, sessions TEXT NOT NULL, created REAL NOT NULL);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        if "harness" not in {c["name"] for c in self.db.execute("PRAGMA table_info(sessions)")}:
            self.db.execute("ALTER TABLE sessions ADD COLUMN harness TEXT")  # a database from before it was kept

    def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        return next(iter(self.rows(sql, *args)), None)

    def insert(self, table: str, **values: Any) -> int:
        marks = ", ".join("?" * len(values))
        cur = self.db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})", tuple(values.values()))
        return cur.lastrowid or 0

    def session(self, sid: str) -> dict[str, Any]:
        s = self.one("SELECT * FROM sessions WHERE id = ?", sid)
        if s is None:
            raise ValueError(f"no session {sid!r} here")
        return s

    def update_session(self, sid: str, **values: Any) -> None:
        values["updated"] = time.time()
        sets = ", ".join(f"{k} = ?" for k in values)
        self.db.execute(f"UPDATE sessions SET {sets} WHERE id = ?", (*values.values(), sid))

    def record(self, sid: str, turn: int, kind: str, text: str, data: Any = None, touch: bool = True) -> int:
        if touch:  # something happened in the session, not only about it
            self.update_session(sid)
        return self.insert("entries", session=sid, turn=turn, ts=time.time(), kind=kind, text=text,
                           data=None if data is None else json.dumps(data, ensure_ascii=False))

    def rewrite(self, entry: int, text: str, data: Any) -> None:
        self.db.execute("UPDATE entries SET text = ?, data = ? WHERE id = ?",
                        (text, json.dumps(data, ensure_ascii=False), entry))
