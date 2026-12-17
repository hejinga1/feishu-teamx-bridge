"""Row access helpers; no secret values are returned by list operations."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_id() -> str:
    return str(uuid.uuid4())


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def public_connection(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    for key in (
        "teamx_token_encrypted",
        "feishu_app_secret_encrypted",
        "feishu_verification_token",
        "feishu_encrypt_key",
    ):
        item.pop(key, None)
    for key in ("allowed_chat_ids_json", "allowed_open_ids_json"):
        value = item.get(key)
        if value is not None:
            try:
                item[key.removesuffix("_json")] = json.loads(value)
            except (ValueError, TypeError):
                item[key.removesuffix("_json")] = []
            item.pop(key, None)
    item["is_active"] = bool(item.get("is_active"))
    item["feishu_credentials_configured"] = bool(item.get("feishu_app_secret_encrypted"))
    # The line above always sees the encrypted field; list queries supply a marker.
    if "feishu_secret_configured" in item:
        item["feishu_credentials_configured"] = bool(item.pop("feishu_secret_configured"))
    if "feishu_app_secret_configured" in item:
        item["feishu_credentials_configured"] = bool(item.pop("feishu_app_secret_configured"))
    return item
