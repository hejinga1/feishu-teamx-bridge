from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.feishu_manager import FeishuConnectionManager


@pytest.mark.asyncio
async def test_stop_preserves_client_until_drain_completes():
    class FakeClient:
        def __init__(self):
            self.stop_results = iter([False, True])
            self.pending = True

        async def stop(self):
            result = next(self.stop_results)
            if result:
                self.pending = False
            return result

        def status(self):
            return {
                "mode": "websocket",
                "process_alive": False,
                "ready": False,
                "error": None,
                "drain_pending": self.pending,
            }

    manager = FeishuConnectionManager()
    client = FakeClient()
    manager._client = client
    manager._key = "key"
    manager._mode = "websocket"

    assert await manager.stop() is False
    assert manager._client is client
    assert manager._key == "key"
    assert manager.status()["drain_pending"] is True

    assert await manager.stop() is True
    assert manager._client is None
    assert manager._key == ""


@pytest.mark.asyncio
async def test_pending_restart_keeps_supervisor_for_eventual_recovery():
    released = asyncio.Event()

    class FakeClient:
        def __init__(self):
            self.stop_results = iter([False, True])

        async def stop(self):
            return next(self.stop_results)

        async def supervise(self):
            await released.wait()

        def status(self):
            return {
                "mode": "websocket",
                "process_alive": False,
                "ready": False,
                "error": None,
                "drain_pending": True,
            }

    manager = FeishuConnectionManager()
    client = FakeClient()
    manager._client = client
    manager._key = "key"
    manager._supervisor = asyncio.create_task(client.supervise())

    assert await manager.stop() is False
    assert manager._supervisor is not None
    assert not manager._supervisor.done()

    released.set()
    assert await manager.stop() is True
    assert manager._supervisor is None


@pytest.mark.asyncio
async def test_restart_refuses_to_replace_client_with_pending_drain():
    class FakeClient:
        def __init__(self):
            self.stop_results = iter([False, True])

        async def stop(self):
            return next(self.stop_results)

        def status(self):
            return {
                "mode": "websocket",
                "process_alive": False,
                "ready": False,
                "error": None,
                "drain_pending": True,
            }

    manager = FeishuConnectionManager()
    client = FakeClient()
    manager._client = client
    manager._key = "key"

    result = await manager.restart(None, None)

    assert result["drain_pending"] is True
    assert manager._client is client
    assert manager._key == "key"
    assert await manager.stop() is True


@pytest.mark.asyncio
async def test_reconcile_refuses_config_change_with_pending_drain(monkeypatch):
    class FakeClient:
        async def stop(self):
            return False

        def status(self):
            return {
                "mode": "websocket",
                "process_alive": False,
                "ready": False,
                "error": None,
                "drain_pending": True,
            }

    monkeypatch.setattr(
        "app.feishu_manager.FeishuLongConnection",
        lambda **kwargs: pytest.fail("排空未完成时不得创建新客户端"),
    )
    public = {
        "id": "connection-2",
        "is_active": True,
        "event_type": "websocket",
        "feishu_app_id": "cli_new",
    }
    secret = {
        "feishu_app_id": "cli_new",
        "feishu_app_secret_encrypted": "new-ciphertext",
    }
    service = SimpleNamespace(
        list_connections=lambda: [public],
        _load_secret_connection=lambda connection_id: secret,
        secret_box=SimpleNamespace(decrypt=lambda value: "new-secret"),
    )
    settings = SimpleNamespace(log_level="ERROR")
    manager = FeishuConnectionManager()
    client = FakeClient()
    manager._client = client
    manager._key = "old-key"

    result = await manager.reconcile(settings, service)

    assert result["drain_pending"] is True
    assert manager._client is client
    assert manager._key == "old-key"


@pytest.mark.asyncio
async def test_failed_start_is_cleared_so_next_reconcile_can_retry(monkeypatch):
    created = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False
            self.stopped = False
            created.append(self)

        def start(self):
            if len(created) == 1:
                raise OSError("spawn failed")
            self.started = True

        def status(self):
            return {"mode": "websocket", "process_alive": self.started, "ready": False, "error": None}

        async def stop(self):
            self.stopped = True
            return True

        async def supervise(self):
            await asyncio.Event().wait()

    monkeypatch.setattr("app.feishu_manager.FeishuLongConnection", FakeClient)
    public = {
        "id": "connection-1",
        "is_active": True,
        "event_type": "websocket",
        "feishu_app_id": "cli_test",
    }
    secret = {
        "feishu_app_id": "cli_test",
        "feishu_app_secret_encrypted": "ciphertext",
    }
    service = SimpleNamespace(
        list_connections=lambda: [public],
        _load_secret_connection=lambda connection_id: secret,
        secret_box=SimpleNamespace(decrypt=lambda value: "pipe-secret"),
    )
    settings = SimpleNamespace(
        log_level="ERROR",
        feishu_reconnect_interval_seconds=2,
        feishu_reconnect_max_seconds=5,
    )
    manager = FeishuConnectionManager()

    with pytest.raises(OSError, match="spawn failed"):
        await manager.reconcile(settings, service)
    assert manager._client is None
    assert manager._key == ""
    assert manager._supervisor is None

    status = await manager.reconcile(settings, service)
    assert len(created) == 2
    assert created[0].stopped is True
    assert created[1].started is True
    assert status["mode"] == "websocket"
    await manager.stop()
    assert created[1].stopped is True
