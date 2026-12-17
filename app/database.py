"""SQLite schema and connection helpers.

SQLite is appropriate for a per-user local deployment. Run migrations
with `python -m app.database upgrade` before starting the service.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import Settings

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    teamx_base_url TEXT NOT NULL,
    teamx_token_encrypted TEXT NOT NULL,
    teamx_workspace_id TEXT NOT NULL,
    feishu_app_id TEXT NOT NULL,
    feishu_app_secret_encrypted TEXT NOT NULL,
    feishu_verification_token TEXT NOT NULL DEFAULT '',
    feishu_encrypt_key TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT 'websocket',
    feishu_bot_open_id TEXT NOT NULL DEFAULT '',
    feishu_bot_name TEXT NOT NULL DEFAULT 'TeamX 助手',
    default_agent_id TEXT,
    default_agent_name TEXT NOT NULL DEFAULT '',
    default_squad_id TEXT,
    default_squad_name TEXT NOT NULL DEFAULT '',
    route_mode TEXT NOT NULL DEFAULT 'agent',
    allowed_chat_ids_json TEXT NOT NULL DEFAULT '[]',
    allowed_open_ids_json TEXT NOT NULL DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    connection_id TEXT NOT NULL REFERENCES connections(id),
    feishu_message_id TEXT NOT NULL,
    feishu_chat_id TEXT NOT NULL,
    feishu_chat_type TEXT NOT NULL,
    feishu_sender_open_id TEXT NOT NULL,
    feishu_sender_name TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    route_mode TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    teamx_session_id TEXT,
    teamx_task_id TEXT,
    teamx_issue_id TEXT,
    submission_id TEXT,
    result_text TEXT,
    error_code TEXT,
    error_message TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    poll_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    completed_at TEXT,
    UNIQUE(connection_id, feishu_message_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_tasks_chat ON tasks(connection_id, feishu_chat_id, created_at);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    file_key TEXT NOT NULL,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    teamx_attachment_id TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(id),
    connection_id TEXT,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS webhook_receipts (
    connection_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY(connection_id, event_id)
);

CREATE TABLE IF NOT EXISTS reply_receipts (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    external_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY(task_id, kind, external_id)
);

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def database_path(settings: Settings) -> Path:
    raw = settings.database_url.removeprefix("sqlite:///")
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def connect(settings: Settings) -> sqlite3.Connection:
    conn = sqlite3.connect(database_path(settings), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(settings: Settings) -> None:
    with connect(settings) as conn:
        conn.executescript(SCHEMA)
        # Minimal forward migration for databases created by v0.1.0.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(connections)")}
        if "feishu_bot_open_id" not in columns:
            conn.execute("ALTER TABLE connections ADD COLUMN feishu_bot_open_id TEXT NOT NULL DEFAULT ''")
        if "event_type" not in columns:
            # Preserve the receive mode of existing v0.2.0 installations.
            conn.execute("ALTER TABLE connections ADD COLUMN event_type TEXT NOT NULL DEFAULT 'webhook'")
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )


@contextmanager
def session(settings: Settings) -> Iterator[sqlite3.Connection]:
    conn = connect(settings)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
