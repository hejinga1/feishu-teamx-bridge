"""Lifecycle manager for the Feishu long-connection transport."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from .connectors.feishu_ws import FeishuLongConnection

logger = logging.getLogger(__name__)


class FeishuConnectionManager:
    def __init__(self):
        self._client: FeishuLongConnection | None = None
        self._key = ""
        self._mode = "disabled"
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._supervisor: asyncio.Task | None = None

    async def reconcile(self, settings, service) -> dict[str, Any]:
        async with self._lock:
            return await self._reconcile_locked(settings, service)

    async def _reconcile_locked(self, settings, service) -> dict[str, Any]:
        connections = service.list_connections()
        if not connections or not connections[0].get("is_active"):
            if not await self._stop_locked():
                return self.status()
            self._mode = "disabled"
            return {"mode": "disabled", "ready": False}
        public = connections[0]
        if public.get("event_type") != "websocket":
            if not await self._stop_locked():
                return self.status()
            self._mode = "webhook"
            return {"mode": "webhook", "ready": False}
        self._mode = "websocket"
        secret = service._load_secret_connection(public["id"])
        key = f"{secret['feishu_app_id']}:{secret['feishu_app_secret_encrypted']}:{public['id']}"
        if self._client and self._key != key:
            if not await self._stop_locked():
                return self.status()
            self._mode = "websocket"
        if not self._client:
            self._key = key
            self._client = FeishuLongConnection(
                app_id=secret["feishu_app_id"],
                app_secret=service.secret_box.decrypt(secret["feishu_app_secret_encrypted"]),
                on_event=lambda event: service.accept_event(public["id"], event),
                log_level=settings.log_level,
                auto_reconnect=True,
                reconnect_interval=settings.feishu_reconnect_interval_seconds,
                reconnect_max=settings.feishu_reconnect_max_seconds,
            )
            try:
                self._client.start()
            except Exception:
                logger.exception("飞书长连接启动失败")
                await self._stop_locked()
                raise
            if not self._supervisor:
                self._supervisor = asyncio.create_task(self._client.supervise(), name="feishu-ws-supervisor")
        status = self._client.status()
        return {**status, "ready": status["ready"]}

    def status(self) -> dict[str, Any]:
        if self._client:
            return self._client.status()
        return {"mode": self._mode, "ready": False}

    async def restart(self, settings, service) -> dict[str, Any]:
        async with self._lock:
            if not await self._stop_locked():
                return self.status()
            result = await self._reconcile_locked(settings, service)
            if self._client:
                return await self._client.wait_status(10)
            return result

    async def stop(self) -> bool:
        async with self._lock:
            return await self._stop_locked()

    async def _stop_locked(self) -> bool:
        if self._task:
            self._task.cancel()
            self._task = None
        if self._client:
            if not await self._client.stop():
                # Keep the client, key, supervisor and delivery worker intact
                # so a retry can finish accepted messages without losing the
                # automatic recovery path.
                return False
            if self._supervisor:
                self._supervisor.cancel()
                await asyncio.gather(self._supervisor, return_exceptions=True)
                self._supervisor = None
            self._client = None
            self._key = ""
            self._mode = "disabled"
        elif self._supervisor:
            self._supervisor.cancel()
            await asyncio.gather(self._supervisor, return_exceptions=True)
            self._supervisor = None
        return True

    async def supervision_loop(self, settings, service) -> None:
        while True:
            try:
                await self.reconcile(settings, service)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("飞书长连接状态检查失败")
            await asyncio.sleep(10)
