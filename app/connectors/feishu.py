"""Feishu Open API connector.

Uses the documented server endpoints and event envelope. No user tokens are
stored; only the company's app credentials are encrypted in the database.
"""
from __future__ import annotations

import json
import mimetypes
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from ..config import Settings
from ..models import new_id


class FeishuError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


@dataclass
class ParsedIncoming:
    event_id: str
    message_id: str
    chat_id: str
    chat_type: str
    sender_open_id: str
    sender_name: str
    text: str
    mentions: list[dict[str, str]]
    files: list[dict[str, str]] = field(default_factory=list)
    message_type: str = "text"
    root_id: str = ""
    parent_id: str = ""


def safe_filename(name: str | None, fallback: str = "attachment.bin") -> str:
    name = Path((name or "").replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if name in {"", ".", ".."}:
        return fallback
    return name[:240]


class FeishuClient:
    def __init__(
        self,
        settings: Settings,
        *,
        base_url: str | None = None,
        app_id: str,
        app_secret: str,
        client: httpx.AsyncClient | None = None,
    ):
        self.settings = settings
        self.base_url = (base_url or settings.feishu_base_url).rstrip("/")
        self.app_id = app_id
        self.app_secret = app_secret
        self._client = client
        self._tenant_token: str | None = None
        self._token_expires_at = 0.0

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url, timeout=self.settings.request_timeout_seconds
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def tenant_access_token(self, force: bool = False) -> str:
        if not force and self._tenant_token and time.time() < self._token_expires_at - 60:
            return self._tenant_token
        response = await (await self._http()).post(
            "/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        payload = response.json()
        if response.status_code >= 400 or payload.get("code") != 0:
            raise FeishuError(
                f"获取飞书访问令牌失败（code={payload.get('code')}）", payload.get("code")
            )
        self._tenant_token = payload["tenant_access_token"]
        self._token_expires_at = time.time() + int(payload.get("expire", 7200))
        return self._tenant_token

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        token = await self.tenant_access_token()
        response = await (await self._http()).request(
            method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs
        )
        try:
            payload = response.json()
        except ValueError as exc:
            raise FeishuError(f"飞书接口返回非 JSON（HTTP {response.status_code}）") from exc
        if response.status_code >= 400 or payload.get("code") != 0:
            raise FeishuError(
                f"飞书接口失败（code={payload.get('code')}, msg={payload.get('msg', '')}）",
                payload.get("code"),
            )
        return payload

    async def bot_identity(self) -> dict[str, str]:
        payload = await self._request("GET", "/bot/v3/info")
        data = payload.get("data") or payload
        bot = data.get("bot") or data
        return {
            "open_id": str(bot.get("open_id") or ""),
            "name": str(bot.get("app_name") or bot.get("name") or ""),
        }

    async def send_text(
        self, chat_id: str, text: str, *, root_id: str = ""
    ) -> dict[str, Any]:
        content: dict[str, Any] = {"text": text}
        if root_id:
            content["root_id"] = root_id
        return await self._request(
            "POST",
            "/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps(content, ensure_ascii=False),
                "uuid": new_id(),
            },
        )

    async def download_message_file(
        self, message_id: str, file_key: str, resource_type: str = "file"
    ) -> tuple[bytes, str, str]:
        token = await self.tenant_access_token()
        response = await (await self._http()).get(
            f"/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(file_key, safe='')}",
            params={"type": resource_type},
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code >= 400:
            raise FeishuError(f"飞书附件下载失败（HTTP {response.status_code}）")
        disposition = response.headers.get("content-disposition", "")
        match = re.search(r"filename\*=UTF-8''([^;]+)", disposition)
        filename = match.group(1) if match else ""
        if filename:
            from urllib.parse import unquote

            filename = unquote(filename)
        else:
            match = re.search(r'filename="?([^";]+)', disposition)
            filename = match.group(1) if match else ""
        content_type = response.headers.get("content-type", "application/octet-stream")
        return response.content, safe_filename(filename), content_type.split(";")[0]

    async def upload_file(self, path: Path, filename: str) -> str:
        token = await self.tenant_access_token()
        guessed = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with path.open("rb") as handle:
            response = await (await self._http()).post(
                "/im/v1/files",
                headers={"Authorization": f"Bearer {token}"},
                data={"file_type": "stream", "file_name": safe_filename(filename)},
                files={"file": (safe_filename(filename), handle, guessed)},
            )
        payload = response.json()
        if response.status_code >= 400 or payload.get("code") != 0:
            raise FeishuError(f"飞书产物上传失败（code={payload.get('code')}）", payload.get("code"))
        return payload["data"]["file_key"]

    async def send_file(self, chat_id: str, path: Path, filename: str, *, root_id: str = "") -> None:
        file_key = await self.upload_file(path, filename)
        content: dict[str, Any] = {"file_key": file_key}
        if root_id:
            content["root_id"] = root_id
        return await self._request(
            "POST",
            "/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": "file",
                "content": json.dumps(content, ensure_ascii=False),
                "uuid": new_id(),
            },
        )


def _mention_text(text: str, mentions: list[dict[str, Any]]) -> str:
    for mention in mentions:
        key = mention.get("key", "")
        if not key:
            continue
        name = mention.get("name") or (mention.get("id") or {}).get("open_id") or "用户"
        text = text.replace(key, f"@{name}")
    return text


def parse_text_content(content: str) -> tuple[str, list[dict[str, Any]]]:
    data = json.loads(content or "{}")
    return str(data.get("text") or ""), data.get("mentions") or []


def parse_event(event: dict[str, Any]) -> ParsedIncoming | None:
    if event.get("type") != "im.message.receive_v1" and event.get("header", {}).get("event_type") != "im.message.receive_v1":
        return None
    envelope = event
    event = envelope.get("event", envelope)
    message = event.get("message") or {}
    sender = event.get("sender") or {}
    sender_id = sender.get("sender_id") or {}
    event_id = envelope.get("event_id") or envelope.get("header", {}).get("event_id") or message.get("message_id") or new_id()
    message_type = message.get("message_type") or "text"
    content_raw = message.get("content") or "{}"
    try:
        content = json.loads(content_raw)
    except (ValueError, TypeError):
        content = {}
    mentions = message.get("mentions") or []
    files: list[dict[str, str]] = []
    text = ""
    if message_type == "text":
        text = str(content.get("text") or "")
    elif message_type in {"file", "media", "audio"}:
        files.append(
            {
                "file_key": str(content.get("file_key") or ""),
                "filename": safe_filename(content.get("file_name"), "飞书附件"),
                "resource_type": "file" if message_type == "file" else "media",
            }
        )
        text = str(content.get("file_name") or "")
    elif message_type == "image":
        files.append(
            {
                "file_key": str(content.get("image_key") or ""),
                "filename": "image.png",
                "resource_type": "image",
            }
        )
        text = "[图片]"
    elif message_type == "post":
        # Rich-post messages are normalized to readable text plus real files.
        parts: list[str] = []
        locales = content.get("title") and [content] or list(content.values())
        if isinstance(content.get("title"), str):
            parts.append(str(content["title"]))
        for locale in locales:
            if not isinstance(locale, dict):
                continue
            for row in locale.get("content") or []:
                if not isinstance(row, list):
                    continue
                for element in row:
                    if not isinstance(element, dict):
                        continue
                    tag = element.get("tag")
                    if tag == "text":
                        parts.append(element.get("text", ""))
                    elif tag == "a":
                        parts.append(f"{element.get('text', '')} ({element.get('href', '')})")
                    elif tag == "at":
                        parts.append(f"@{element.get('user_name', '用户')}")
                    elif tag == "img":
                        files.append(
                            {
                                "file_key": str(element.get("image_key") or ""),
                                "filename": "image.png",
                                "resource_type": "image",
                            }
                        )
                        parts.append("[图片]")
                    elif tag == "media":
                        files.append(
                            {
                                "file_key": str(element.get("file_key") or ""),
                                "filename": safe_filename(element.get("file_name"), "media.bin"),
                                "resource_type": "file",
                            }
                        )
                        parts.append(f"[文件: {element.get('file_name', '附件')}]")
                    elif tag == "code_block":
                        parts.append(f"```\n{element.get('text', '')}\n```")
        text = "\n".join(part for part in parts if part)
    else:
        # Do not dispatch placeholder text for unsupported message types.
        return None
    text = _mention_text(text, mentions)
    files = [item for item in files if item["file_key"]]
    return ParsedIncoming(
        event_id=str(event_id),
        message_id=str(message.get("message_id") or ""),
        chat_id=str(message.get("chat_id") or ""),
        chat_type=str(message.get("chat_type") or "p2p"),
        sender_open_id=str(sender_id.get("open_id") or ""),
        sender_name="",
        text=text.strip(),
        mentions=[
            {
                "key": str(item.get("key") or ""),
                "name": str(item.get("name") or ""),
                "open_id": str((item.get("id") or {}).get("open_id") or ""),
            }
            for item in mentions
        ],
        files=files,
        message_type=message_type,
        root_id=str(message.get("root_id") or ""),
        parent_id=str(message.get("parent_id") or ""),
    )
