from __future__ import annotations

import sqlite3

from app.database import SCHEMA, SCHEMA_VERSION, database_path, init_db, session


def test_v02_database_migration_preserves_webhook_mode(settings):
    path = database_path(settings)
    old_schema = SCHEMA.replace("    event_type TEXT NOT NULL DEFAULT 'websocket',\n", "")
    with sqlite3.connect(path) as conn:
        conn.executescript(old_schema)
        conn.execute(
            """INSERT INTO connections(
                   id, name, teamx_base_url, teamx_token_encrypted, teamx_workspace_id,
                   feishu_app_id, feishu_app_secret_encrypted)
               VALUES('old', 'old', 'https://teamx.example.com', 'ciphertext', 'workspace', 'cli_old', 'ciphertext')"""
        )
    init_db(settings)
    with session(settings) as conn:
        row = conn.execute("SELECT event_type FROM connections WHERE id = 'old'").fetchone()
        version = conn.execute("SELECT value FROM metadata WHERE key = 'schema_version'").fetchone()
    assert row["event_type"] == "webhook"
    assert version["value"] == str(SCHEMA_VERSION)
