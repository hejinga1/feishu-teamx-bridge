"""Fixtures for isolated service tests (no real credentials or network)."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.main import create_app

ADMIN_TOKEN = "test-admin-token"
ENCRYPTION_KEY = "11" * 32
VERIFY_TOKEN = "verify-token"
ENCRYPT_KEY = "encrypt-key"
AGENT_ID = "11111111-1111-4111-8111-111111111111"
SQUAD_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
SESSION_ID = "44444444-4444-4444-8444-444444444444"
TASK_ID = "55555555-5555-4555-8555-555555555555"
ISSUE_ID = "66666666-6666-4666-8666-666666666666"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{(tmp_path / 'bridge.db').as_posix()}",
        data_dir=tmp_path / "data",
        environment="test",
        encryption_key=ENCRYPTION_KEY,
        admin_token=ADMIN_TOKEN,
        worker_poll_seconds=0.05,
        request_timeout_seconds=2,
    )


@pytest.fixture
def app(settings: Settings):
    return create_app(settings, start_worker=False, start_feishu=False)


@pytest.fixture
async def client(app, settings: Settings):
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        client.headers["Authorization"] = f"Bearer {ADMIN_TOKEN}"
        yield client


def connection_payload(**overrides):
    payload = {
        "name": "研发飞书机器人",
        "teamx_base_url": "http://127.0.0.1:9999",
        "teamx_token": "teamx-secret-token",
        "teamx_workspace_id": WORKSPACE_ID,
        "feishu_app_id": "cli_test",
        "feishu_app_secret": "feishu-secret",
        "feishu_verification_token": VERIFY_TOKEN,
        "feishu_encrypt_key": ENCRYPT_KEY,
        "feishu_bot_open_id": "ou_bot",
        "feishu_bot_name": "TeamX 助手",
        "default_agent_id": AGENT_ID,
        "default_agent_name": "仿真工程师",
        "route_mode": "agent",
        "event_type": "webhook",
    }
    payload.update(overrides)
    return payload


def event_payload(message_id="om_test", text="请分析这个模型", *, file_key="", filename=""):
    content = {"text": text}
    message_type = "text"
    if file_key:
        content = {"file_key": file_key, "file_name": filename}
        message_type = "file"
    return {
        "schema": "2.0",
        "header": {"event_id": f"ev-{message_id}", "event_type": "im.message.receive_v1", "token": VERIFY_TOKEN},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_sender"}},
            "message": {
                "message_id": message_id,
                "chat_id": "oc_chat",
                "chat_type": "p2p",
                "message_type": message_type,
                "content": json.dumps(content, ensure_ascii=False),
                "mentions": [],
            },
        },
    }


def signed_headers(body: bytes):
    timestamp = str(int(time.time()))
    nonce = "nonce"
    signature = hashlib.sha256(
        timestamp.encode() + nonce.encode() + ENCRYPT_KEY.encode() + body
    ).hexdigest()
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": signature,
    }
