import json

import httpx

from app.connectors.feishu import FeishuClient
from app.database import session
from tests.conftest import (
    ENCRYPT_KEY,
    VERIFY_TOKEN,
    connection_payload,
    event_payload,
    signed_headers,
)


async def create_connection(client):
    response = await client.post("/admin/api/connections", json=connection_payload())
    assert response.status_code == 201, response.text
    return response.json()


async def test_admin_auth_required(app, settings):
    from app.database import init_db
    init_db(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
        response = await anonymous.get("/admin/api/connections")
    assert response.status_code == 401


async def test_connection_crud_and_secret_hiding(client, settings):
    created = await create_connection(client)
    assert created["route_mode"] == "agent"
    assert "teamx_token" not in created
    assert "feishu_app_secret" not in created
    assert "feishu_encrypt_key" not in created
    assert created["feishu_credentials_configured"] is True
    listing = await client.get("/admin/api/connections")
    assert "teamx-secret-token" not in listing.text
    assert "feishu-secret" not in listing.text
    assert VERIFY_TOKEN not in listing.text
    assert ENCRYPT_KEY not in listing.text
    with session(settings) as conn:
        stored = conn.execute("SELECT feishu_verification_token, feishu_encrypt_key FROM connections").fetchone()
        assert stored["feishu_verification_token"] != VERIFY_TOKEN
        assert stored["feishu_encrypt_key"] != ENCRYPT_KEY
    updated = await client.patch(f"/admin/api/connections/{created['id']}", json={"name": "新名字", "feishu_app_secret": "", "teamx_token": ""})
    assert updated.status_code == 200
    assert updated.json()["name"] == "新名字"
    duplicate = await client.post("/admin/api/connections", json=connection_payload())
    assert duplicate.status_code == 409


async def test_update_preserves_or_replaces_callback_secrets(client, settings):
    from app.crypto import SecretBox

    created = await create_connection(client)
    box = SecretBox(settings)
    updated = await client.patch(
        f"/admin/api/connections/{created['id']}",
        json={"name": "仅修改名称"},
    )
    assert updated.status_code == 200
    with session(settings) as conn:
        stored = conn.execute(
            "SELECT feishu_verification_token, feishu_encrypt_key FROM connections"
        ).fetchone()
    assert box.decrypt(stored["feishu_verification_token"]) == VERIFY_TOKEN
    assert box.decrypt(stored["feishu_encrypt_key"]) == ENCRYPT_KEY

    replaced = await client.patch(
        f"/admin/api/connections/{created['id']}",
        json={"feishu_verification_token": "new-verify", "feishu_encrypt_key": "new-encrypt"},
    )
    assert replaced.status_code == 200
    with session(settings) as conn:
        stored = conn.execute(
            "SELECT feishu_verification_token, feishu_encrypt_key FROM connections"
        ).fetchone()
    assert box.decrypt(stored["feishu_verification_token"]) == "new-verify"
    assert box.decrypt(stored["feishu_encrypt_key"]) == "new-encrypt"


async def test_update_preserves_callback_secrets_when_fields_are_blank(client, settings):
    from app.crypto import SecretBox

    created = await create_connection(client)
    box = SecretBox(settings)
    updated = await client.patch(
        f"/admin/api/connections/{created['id']}",
        json={"name": "修改名称", "feishu_verification_token": "", "feishu_encrypt_key": ""},
    )
    assert updated.status_code == 200
    with session(settings) as conn:
        stored = conn.execute(
            "SELECT feishu_verification_token, feishu_encrypt_key FROM connections"
        ).fetchone()
    assert box.decrypt(stored["feishu_verification_token"]) == VERIFY_TOKEN
    assert box.decrypt(stored["feishu_encrypt_key"]) == ENCRYPT_KEY


async def test_webhook_mode_is_checked_for_requested_connection(client):
    created = await create_connection(client)
    response = await client.patch(
        f"/admin/api/connections/{created['id']}", json={"event_type": "websocket"}
    )
    assert response.status_code == 200
    missing = await client.post("/webhook/feishu/does-not-exist", json={"challenge": "abc"})
    assert missing.status_code == 404
    mismatch = await client.post(
        f"/webhook/feishu/{created['id']}", json={"challenge": "abc"}
    )
    assert mismatch.status_code == 409


async def test_webhook_challenge_and_bad_signature(client):
    created = await create_connection(client)
    response = await client.post(f"/webhook/feishu/{created['id']}", json={"challenge": "abc", "token": "wrong"})
    assert response.status_code == 403
    response = await client.post(f"/webhook/feishu/{created['id']}", json={"challenge": "abc", "token": "verify-token"})
    assert response.json() == {"challenge": "abc"}
    body = json.dumps(event_payload()).encode()
    response = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 401
    response = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    assert response.status_code == 200
    assert response.json()["accepted"] is True


async def test_webhook_dedup_and_allowlist(client):
    created = await create_connection(client)
    body = json.dumps(event_payload()).encode()
    first = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    second = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    assert first.json()["accepted"] is True
    assert second.json()["ignored"] is True
    assert len((await client.get("/admin/api/tasks")).json()) == 1
    await client.patch(f"/admin/api/connections/{created['id']}", json={"allowed_open_ids": ["ou_other"]})
    body2 = json.dumps(event_payload("om_denied")).encode()
    response = await client.post(f"/webhook/feishu/{created['id']}", content=body2, headers=signed_headers(body2))
    assert response.json()["ignored"] is True
    assert len((await client.get("/admin/api/tasks")).json()) == 1


async def test_group_requires_bot_mention(client):
    created = await create_connection(client)
    event = event_payload("om_group", "请大家看看")
    event["event"]["message"]["chat_type"] = "group"
    event["event"]["message"]["mentions"] = []
    body = json.dumps(event).encode()
    response = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    assert response.json()["ignored"] is True
    assert len((await client.get("/admin/api/tasks")).json()) == 0

    event["event"]["message"]["mentions"] = [{"key": "@_user_1", "name": "机器人", "id": {"open_id": "ou_bot"}}]
    event["event"]["message"]["content"] = json.dumps({"text": "@_user_1 请分析"})
    body = json.dumps(event).encode()
    response = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    assert response.json()["accepted"] is True
    assert len((await client.get("/admin/api/tasks")).json()) == 1


async def test_group_without_bot_identity_is_ignored(client):
    created = await create_connection(client)
    await client.patch(f"/admin/api/connections/{created['id']}", json={"feishu_bot_open_id": ""})
    event = event_payload("om_group")
    event["event"]["message"]["chat_type"] = "group"
    body = json.dumps(event).encode()
    response = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    assert response.json()["ignored"] is True


async def test_feishu_download_contract(settings):
    seen = {}

    def handler(request: httpx.Request):
        if request.url.path == "/auth/v3/tenant_access_token/internal":
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["type"] = request.url.params.get("type")
        return httpx.Response(200, content=b"STEP-BYTES", headers={"content-type": "application/octet-stream", "content-disposition": "attachment; filename=model.step"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://feishu.test") as http:
        connector = FeishuClient(settings, app_id="cli", app_secret="secret", client=http)
        data, filename, _content_type = await connector.download_message_file("om_1", "file_1")
    assert data == b"STEP-BYTES"
    assert filename == "model.step"
    assert seen["path"] == "/im/v1/messages/om_1/resources/file_1"
    assert seen["auth"] == "Bearer t"
    assert seen["type"] == "file"
