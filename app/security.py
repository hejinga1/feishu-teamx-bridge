"""Shared security checks: admin auth, Feishu signatures, access policy."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
from typing import Any

from fastapi import HTTPException, Request


def require_admin(request: Request) -> None:
    expected = request.app.state.settings.admin_token
    if not expected:
        raise HTTPException(status_code=503, detail="尚未配置 BRIDGE_ADMIN_TOKEN")
    supplied = request.headers.get("authorization", "")
    if not supplied.startswith("Bearer ") or not hmac.compare_digest(
        supplied[7:], expected
    ):
        raise HTTPException(status_code=401, detail="管理令牌无效")


def load_connection_body(conn: sqlite3.Connection, connection_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="连接不存在")
    return dict(row)


def feishu_signature_valid(
    timestamp: str | None,
    nonce: str | None,
    encrypt_key: str,
    body: bytes,
    supplied_signature: str | None = None,
) -> bool:
    if not timestamp or not nonce or not encrypt_key or not supplied_signature:
        return False
    try:
        # Feishu signs the concatenation, not a normal HMAC.
        raw = timestamp.encode() + nonce.encode() + encrypt_key.encode() + body
        expected = hashlib.sha256(raw).digest()
        supplied = base64.b64decode(supplied_signature, validate=True)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, supplied)


def check_fresh_timestamp(timestamp: str | None, tolerance_seconds: int = 300) -> bool:
    if not timestamp:
        return False
    try:
        return abs(time.time() - int(timestamp)) <= tolerance_seconds
    except (TypeError, ValueError):
        return False


def connection_allows(
    connection: dict[str, Any], chat_id: str, sender_open_id: str
) -> tuple[bool, str]:
    if not connection.get("is_active"):
        return False, "连接已停用"
    allowed_chats = json.loads(connection.get("allowed_chat_ids_json") or "[]")
    allowed_users = json.loads(connection.get("allowed_open_ids_json") or "[]")
    if allowed_chats and chat_id not in allowed_chats:
        return False, "该会话不在允许列表中"
    if allowed_users and sender_open_id not in allowed_users:
        return False, "该用户不在允许列表中"
    return True, ""
