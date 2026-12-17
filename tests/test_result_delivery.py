import json

import httpx
import pytest

from app import service as service_module
from app.service import BridgeService
from tests.conftest import connection_payload, event_payload, signed_headers


async def test_unsupported_feishu_message_is_ignored(client):
    created = (await client.post("/admin/api/connections", json=connection_payload())).json()
    event = event_payload("om_unsupported")
    event["event"]["message"]["message_type"] = "sticker"
    event["event"]["message"]["content"] = json.dumps({"sticker_key": "img_1"})
    body = json.dumps(event).encode()
    response = await client.post(
        f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body)
    )
    assert response.json()["ignored"] is True
    assert (await client.get("/admin/api/tasks")).json() == []


async def _completed_squad_task(client, service):
    from tests.conftest import SQUAD_ID

    created = (await client.post("/admin/api/connections", json=connection_payload(
        teamx_base_url="https://teamx.example.com",
        route_mode="squad", default_agent_id=None, default_squad_id=SQUAD_ID
    ))).json()
    body = json.dumps(event_payload("om_result")).encode()
    response = await client.post(
        f"/webhook/feishu/{created['id']}", content=body, headers=signed_headers(body)
    )
    task_id = response.json()["task_id"]
    await service.process_received(task_id)
    await service.poll_task(task_id)
    return task_id, created


class ResultTeamX:
    def __init__(self, issue):
        self.issue = issue

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def find_issue_by_task(self, task_id):
        return None

    async def create_issue(self, **kwargs):
        return "issue-result"

    async def get_issue(self, issue_id):
        return self.issue


class NoFilesFeishu:
    def __init__(self):
        self.texts = []
        self.files = []

    async def send_text(self, chat_id, text, *, root_id=""):
        self.texts.append(text)

    async def download_message_file(self, *args):
        raise AssertionError("no input attachments expected")

    async def send_file(self, chat_id, path, filename, *, root_id=""):
        self.files.append(filename)

    async def close(self):
        return None


@pytest.mark.parametrize("http_status", [302, 502])
async def test_result_download_redirect_or_error_marks_reply_failed(
    client, settings, monkeypatch, http_status
):
    service = BridgeService(settings)
    client._transport.app.state.service = service
    issue = {
        "status": "completed",
        "result": "计算完成",
        "result_files": [{
            "filename": "result.zip",
            "download_url": "https://teamx.example.com/files/result.zip",
        }],
    }
    feishu = NoFilesFeishu()
    monkeypatch.setattr(service_module, "TeamXClient", lambda *a, **kw: ResultTeamX(issue))
    monkeypatch.setattr(service_module, "FeishuClient", lambda *a, **kw: feishu)
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(http_status, headers={"location": "https://evil.example.com/x"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        service_module.httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(*a, **kw, transport=httpx.MockTransport(handler)),
    )
    task_id, _ = await _completed_squad_task(client, service)
    task = service.get_task(task_id)
    assert task["status"] == "completed"
    assert task["error_code"] == "REPLY_FAILED"
    assert feishu.files == []
    assert len(seen) == 1, service.get_task(task_id)["error_message"]
    assert not any(request.url.host == "evil.example.com" for request in seen)


async def test_result_download_success_sends_file(client, settings, monkeypatch):
    service = BridgeService(settings)
    client._transport.app.state.service = service
    issue = {
        "status": "completed",
        "result": "计算完成",
        "result_files": [{
            "filename": "result.zip",
            "download_url": "https://teamx.example.com/files/result.zip",
        }],
    }
    feishu = NoFilesFeishu()
    monkeypatch.setattr(service_module, "TeamXClient", lambda *a, **kw: ResultTeamX(issue))
    monkeypatch.setattr(service_module, "FeishuClient", lambda *a, **kw: feishu)

    def handler(request: httpx.Request):
        return httpx.Response(200, content=b"RESULT-ZIP")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        service_module.httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(*a, **kw, transport=httpx.MockTransport(handler)),
    )
    task_id, _ = await _completed_squad_task(client, service)
    assert service.get_task(task_id)["status"] == "completed"
    assert service.get_task(task_id)["error_code"] is None
    assert feishu.files == ["result.zip"]


async def test_poll_failure_after_success_preserves_reply_failed(client, settings, monkeypatch):
    service = BridgeService(settings)
    client._transport.app.state.service = service
    issue = {"status": "completed", "result": "计算完成", "result_files": []}
    monkeypatch.setattr(service_module, "TeamXClient", lambda *a, **kw: ResultTeamX(issue))

    class FailingReplyFeishu(NoFilesFeishu):
        async def send_text(self, chat_id, text, *, root_id=""):
            if self.texts:
                raise RuntimeError("feishu unavailable")
            await super().send_text(chat_id, text, root_id=root_id)

    feishu = FailingReplyFeishu()
    monkeypatch.setattr(service_module, "FeishuClient", lambda *a, **kw: feishu)
    task_id, _ = await _completed_squad_task(client, service)
    await service.poll_task(task_id)
    task = service.get_task(task_id)
    assert task["status"] == "completed"
    assert task["error_code"] == "REPLY_FAILED"
    assert "feishu unavailable" in task["error_message"]
