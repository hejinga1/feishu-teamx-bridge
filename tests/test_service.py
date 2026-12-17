import json
from pathlib import Path

import pytest

from app.service import BridgeService
from tests.conftest import (
    AGENT_ID,
    ISSUE_ID,
    SESSION_ID,
    SQUAD_ID,
    connection_payload,
    event_payload,
    signed_headers,
)


class FakeTeamX:
    async def close(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    def __init__(self, *, squad=False):
        self.squad = squad
        self.uploads = []
        self.issue = None
        self.sent_content = ""

    async def discover(self):
        return {
            "account": {"id": "account-1"},
            "agents": [{"id": AGENT_ID, "name": "仿真工程师", "owner_id": "account-1"}],
            "squads": [{"id": SQUAD_ID, "name": "CAE 数字团队", "owner_id": "account-1"}],
        }

    async def upload_file(self, path: Path):
        self.uploads.append(path.read_bytes())
        return f"attachment-{len(self.uploads)}"

    async def create_session(self, agent_id, title):
        return SESSION_ID

    async def send_chat(self, session_id, content, submission_id):
        self.sent_content = content
        return "chat-task-1"

    async def session_messages(self, session_id):
        return [
            {"id": "old", "role": "assistant", "task_id": "old-task", "content": "旧任务", "status": "completed"},
            {"id": "notice", "role": "assistant", "task_id": "chat-task-1", "content": "处理中通知", "message_kind": "progress", "status": "running"},
            {"id": "new", "role": "assistant", "task_id": "chat-task-1", "content": "真实模拟回复", "status": "completed"},
        ]

    async def create_issue(self, *, squad_id, title, description, attachment_ids):
        self.issue = {"squad_id": squad_id, "title": title, "description": description, "attachment_ids": attachment_ids}
        return ISSUE_ID

    async def find_issue_by_task(self, task_id):
        return getattr(self, "existing_issue", None)

    async def get_issue(self, issue_id):
        return {"id": issue_id, "status": "completed", "result": "团队已完成分析"}


class FakeFeishu:
    def __init__(self):
        self.texts = []
        self.files = []
        self.closed = False

    async def send_text(self, chat_id, text, *, root_id=""):
        self.texts.append(text)
        return {"code": 0}

    async def download_message_file(self, message_id, file_key, resource_type="file"):
        assert message_id == "om_file"
        return b"STEP-FILE-CONTENT", "model.step", "application/octet-stream"

    async def send_file(self, chat_id, path, filename, *, root_id=""):
        self.files.append(filename)

    async def close(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()


@pytest.fixture
def wired(app, settings, monkeypatch):
    from app import service as service_module

    service = BridgeService(settings)
    teamx = FakeTeamX()
    feishu = FakeFeishu()

    monkeypatch.setattr(service_module, "TeamXClient", lambda *a, **kw: teamx)
    monkeypatch.setattr(service_module, "FeishuClient", lambda *a, **kw: feishu)
    return service, teamx, feishu


async def test_agent_task_with_real_attachment_roundtrip(client, settings, wired):
    service, teamx, feishu = wired
    client._transport.app.state.service = service
    created = (await client.post("/admin/api/connections", json=connection_payload())).json()
    body = json.dumps(event_payload("om_file", file_key="fk", filename="model.step")).encode()
    accepted = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    task_id = accepted.json()["task_id"]
    await service.process_received(task_id)

    async def progress_messages(session_id):
        return [
            {"id": "notice", "role": "assistant", "task_id": "chat-task-1", "content": "处理中通知", "message_kind": "progress", "status": "running"},
            {"id": "summary", "role": "assistant", "task_id": "chat-task-1", "content": "阶段性摘要", "message_kind": "summary", "status": "completed"},
        ]

    teamx.session_messages = progress_messages
    await service.poll_task(task_id)
    assert "真实模拟回复" not in feishu.texts
    assert service.get_task(task_id)["status"] == "running"

    async def final_messages(session_id):
        return [
            {"id": "new", "role": "assistant", "task_id": "chat-task-1", "content": "真实模拟回复", "status": "completed"}
        ]

    teamx.session_messages = final_messages
    await service.poll_task(task_id)
    task = service.get_task(task_id)
    assert task["status"] == "completed", task["error_message"]
    assert task["teamx_task_id"] == "chat-task-1"
    assert teamx.uploads == [b"STEP-FILE-CONTENT"]
    assert "model.step" in teamx.sent_content
    assert "真实模拟回复" in feishu.texts
    assert feishu.closed is True
    attachment = task["attachments"][0]
    assert attachment["size_bytes"] == len(b"STEP-FILE-CONTENT")
    assert attachment["teamx_attachment_id"] == "attachment-1"
    download = await client.get(f"/admin/api/tasks/{task_id}/attachments/{attachment['id']}")
    assert download.content == b"STEP-FILE-CONTENT"


async def test_squad_dispatch_and_retry_dedup(client, wired):
    service, teamx, feishu = wired
    client._transport.app.state.service = service
    teamx.squad = True
    created = (await client.post("/admin/api/connections", json=connection_payload(
        route_mode="squad", default_agent_id=None, default_squad_id=SQUAD_ID, default_squad_name="CAE 数字团队"
    ))).json()
    body = json.dumps(event_payload("om_team")).encode()
    accepted = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    task_id = accepted.json()["task_id"]
    await service.process_received(task_id)
    await service.poll_task(task_id)
    task = service.get_task(task_id)
    assert task["status"] == "completed"
    assert task["teamx_issue_id"] == ISSUE_ID
    assert teamx.issue["squad_id"] == SQUAD_ID
    assert teamx.issue["attachment_ids"] == []
    assert f"BRIDGE_TASK_V1:{task_id}" in teamx.issue["description"]
    assert "团队已完成分析" in feishu.texts
    retried = await client.post(f"/admin/api/tasks/{task_id}/retry")
    assert retried.status_code == 409
    before_replies = len(feishu.texts)
    await client.post(f"/admin/api/tasks/{task_id}/retry-reply")
    assert len(feishu.texts) > before_replies
    assert service.get_task(task_id)["teamx_issue_id"] == ISSUE_ID
    assert service.get_task(task_id)["error_code"] is None


async def test_issue_retry_reuses_existing_issue(client, wired):
    service, teamx, _feishu = wired
    client._transport.app.state.service = service
    teamx.existing_issue = ISSUE_ID
    created = (await client.post("/admin/api/connections", json=connection_payload(
        route_mode="squad", default_agent_id=None, default_squad_id=SQUAD_ID
    ))).json()
    body = json.dumps(event_payload("om_recover")).encode()
    accepted = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    task_id = accepted.json()["task_id"]
    await service.process_received(task_id)
    task = service.get_task(task_id)
    assert task["status"] == "running"
    assert task["teamx_issue_id"] == ISSUE_ID
    assert teamx.issue is None, "retry must not create a duplicate Issue"


async def test_download_failure_marks_failed(client, wired):
    service, _teamx, _feishu = wired
    client._transport.app.state.service = service
    created = (await client.post("/admin/api/connections", json=connection_payload())).json()
    body = json.dumps(event_payload("om_file", file_key="fk", filename="malware.exe")).encode()
    accepted = await client.post(f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body))
    task_id = accepted.json()["task_id"]
    await service.process_received(task_id)
    task = service.get_task(task_id)
    assert task["status"] == "failed"
    assert "不允许的附件类型" in task["error_message"]


async def test_test_connection_reads_real_contract(client, wired):
    service, _teamx, _feishu = wired
    client._transport.app.state.service = service
    created = (await client.post("/admin/api/connections", json=connection_payload())).json()
    response = await client.post(f"/admin/api/connections/{created['id']}/test")
    assert response.status_code == 200
    data = response.json()
    assert data["configured_target_found"] is True
    assert data["agents"][0]["name"] == "仿真工程师"
