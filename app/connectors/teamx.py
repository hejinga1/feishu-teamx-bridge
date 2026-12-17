"""TeamX/Multica REST connector for chat and squad Issue dispatch."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any

import httpx

from ..config import Settings


class TeamXError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class TeamXClient:
    def __init__(
        self,
        settings: Settings,
        *,
        base_url: str,
        token: str,
        workspace_id: str,
        client: httpx.AsyncClient | None = None,
    ):
        self.settings = settings
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.workspace_id = workspace_id
        self._client = client

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(self.settings.request_timeout_seconds, connect=10),
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "X-Workspace-ID": self.workspace_id,
                },
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = await (await self._http()).request(method, path, **kwargs)
        try:
            payload = response.json()
        except ValueError as exc:
            raise TeamXError(
                f"TeamX 返回非 JSON（HTTP {response.status_code}）", response.status_code
            ) from exc
        if response.status_code >= 400:
            detail = payload.get("detail") or payload.get("message") or response.reason_phrase
            raise TeamXError(f"TeamX 接口失败（HTTP {response.status_code}）: {detail}", response.status_code)
        return payload

    async def discover(self) -> dict[str, Any]:
        me = await self._request("GET", "/api/me")
        agents = await self._request("GET", "/api/agents", params={"workspace_id": self.workspace_id})
        squads = await self._request("GET", "/api/squads")
        agent_items = _unwrap_list(agents, "agents")
        squad_items = _unwrap_list(squads, "squads")
        return {
            "account": me,
            "workspace_id": self.workspace_id,
            "agents": [_resource_summary(item) for item in agent_items],
            "squads": [_resource_summary(item) for item in squad_items],
        }

    async def create_session(self, agent_id: str, title: str) -> str:
        payload = await self._request(
            "POST", "/api/chat/sessions", json={"agent_id": agent_id, "title": title[:200]}
        )
        if isinstance(payload.get("data"), dict):
            payload = payload["data"]
        if "id" not in payload and isinstance(payload.get("session"), dict):
            payload = payload["session"]
        value = payload.get("id") or (payload.get("data") or {}).get("id")
        if not value:
            raise TeamXError("TeamX 创建会话响应缺少 id")
        return str(value)

    async def send_chat(self, session_id: str, content: str, submission_id: str) -> str:
        payload = await self._request(
            "POST",
            f"/api/chat/sessions/{session_id}/messages",
            json={"content": content, "submission_id": submission_id},
        )
        task_id = payload.get("task_id") or (payload.get("data") or {}).get("task_id")
        if not task_id:
            raise TeamXError("TeamX 发送消息响应缺少 task_id")
        return str(task_id)

    async def session_messages(self, session_id: str) -> list[dict[str, Any]]:
        payload = await self._request("GET", f"/api/chat/sessions/{session_id}/messages")
        return _unwrap_list(payload, "messages")

    async def upload_file(self, path: Path) -> str:
        guessed = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as handle:
            payload = await self._request(
                "POST",
                "/api/upload-file",
                files={"file": (path.name, handle, guessed)},
            )
        value = payload.get("id") or (payload.get("data") or {}).get("id")
        if not value:
            raise TeamXError("TeamX 上传附件响应缺少 id")
        return str(value)

    async def create_issue(
        self,
        *,
        squad_id: str,
        title: str,
        description: str,
        attachment_ids: list[str],
    ) -> str:
        payload = await self._request(
            "POST",
            "/api/issues",
            json={
                "title": title,
                "description": description,
                "status": "todo",
                "priority": "high",
                "assignee_type": "squad",
                "assignee_id": squad_id,
                "attachment_ids": attachment_ids,
            },
            params={"workspace_id": self.workspace_id},
        )
        value = payload.get("id") or (payload.get("data") or {}).get("id")
        if not value:
            raise TeamXError("TeamX 创建 Issue 响应缺少 id")
        return str(value)

    async def find_issue_by_task(self, task_id: str) -> str | None:
        marker = f"BRIDGE_TASK_V1:{task_id}"
        payload = await self._request(
            "GET",
            "/api/issues",
            params={"workspace_id": self.workspace_id, "q": marker, "include_closed": "true"},
        )
        for issue in _unwrap_list(payload, "issues"):
            if marker in str(issue.get("description") or ""):
                value = issue.get("id")
                if value:
                    return str(value)
        return None

    async def get_issue(self, issue_id: str) -> dict[str, Any]:
        payload = await self._request("GET", f"/api/issues/{issue_id}")
        return payload.get("data") if isinstance(payload.get("data"), dict) else payload


def _unwrap_list(payload: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for candidate in (key, "items", "data"):
            value = payload.get(candidate)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _resource_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name") or item.get("display_name") or item.get("title"),
        "description": item.get("description") or "",
        "owner_id": item.get("owner_id") or item.get("created_by"),
    }
