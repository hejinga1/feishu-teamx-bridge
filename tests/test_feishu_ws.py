from __future__ import annotations

import asyncio
import json
import queue
import threading
from types import SimpleNamespace

import pytest
from lark_oapi.api.im.v1.model import P2ImMessageReceiveV1

from app.connectors.feishu_ws import FeishuLongConnection, envelope_from_event


class FakeProcess:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.alive = True
        self.pid = 4242
        self.terminated = False
        self.killed = False
        self.closed = False

    def is_alive(self):
        if self.closed:
            raise ValueError("process object is closed")
        return self.alive

    def start(self):
        self.alive = True

    def terminate(self):
        self.terminated = True
        self.alive = False

    def kill(self):
        self.killed = True
        self.alive = False

    def join(self, timeout=None):
        self.alive = False

    def close(self):
        self.closed = True


class FakePipe:
    def __init__(self):
        self.messages = queue.Queue()
        self.closed = False

    def put(self, message):
        self.messages.put(message)

    def recv(self):
        try:
            return self.messages.get(timeout=0.1)
        except queue.Empty:
            raise TimeoutError from None

    def send(self, message):
        self.messages.put(message)

    def close(self):
        self.closed = True
        self.messages.put(None)


def envelope(event_id="ev1", message_id="om1"):
    return {
        "schema": "2.0",
        "header": {"event_id": event_id, "event_type": "im.message.receive_v1"},
        "event": {"message": {"message_id": message_id}},
    }


async def test_typed_event_conversion():
    event = SimpleNamespace(
        header=SimpleNamespace(event_id="ev1", token="token"),
        event={"message": {"message_id": "om1"}},
    )
    assert envelope_from_event(event)["event"]["message"]["message_id"] == "om1"


async def test_reads_ready_and_event_messages_then_dispatches():
    received = []
    parent, child = FakePipe(), FakePipe()

    async def on_event(event):
        received.append(event)

    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=on_event,
        pipe_factory=lambda: (parent, child),
        process_factory=FakeProcess,
    )
    connection.start()
    process = connection._process
    assert connection._pipe_thread is not None
    await asyncio.to_thread(connection._pipe_thread.join, 0.2)
    parent.put({"type": "ready"})
    assert await connection.wait_ready(2)
    parent.put({"type": "event", "event": envelope()})
    for _ in range(30):
        if received:
            break
        await asyncio.sleep(0.01)
    assert received[0]["event"]["message"]["message_id"] == "om1"
    assert connection.status()["ready"] is True
    await connection.stop()
    assert process.terminated is True
    assert process.closed is True
    assert parent.closed is True


async def test_app_secret_is_not_passed_in_process_arguments():
    connection = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret-must-not-appear-in-argv",
        on_event=lambda event: None,
        pipe_factory=lambda: (FakePipe(), FakePipe()),
        process_factory=FakeProcess,
    )
    connection.start()
    process_args = connection._process.kwargs["args"]
    assert "secret-must-not-appear-in-argv" not in repr(process_args)
    await connection.stop()


async def test_stop_drains_queued_events_in_order():
    parent, child = FakePipe(), FakePipe()
    received = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class ClosingProcess(FakeProcess):
        def terminate(self):
            super().terminate()
            child.close()

    async def on_event(event):
        message_id = event["event"]["message"]["message_id"]
        received.append(f"start:{message_id}")
        if message_id == "om1":
            first_started.set()
            await release_first.wait()
        received.append(f"done:{message_id}")

    connection = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret",
        on_event=on_event,
        pipe_factory=lambda: (parent, child),
        process_factory=ClosingProcess,
    )
    connection.start()
    parent.put({"type": "event", "event": envelope(message_id="om1")})
    parent.put({"type": "event", "event": envelope(message_id="om2")})
    await asyncio.wait_for(first_started.wait(), 2)
    stop_task = asyncio.create_task(connection.stop())
    await asyncio.sleep(0.1)
    assert received == ["start:om1"]
    release_first.set()
    await asyncio.wait_for(stop_task, 5)
    assert received == ["start:om1", "done:om1", "start:om2", "done:om2"]


async def test_stop_reports_incomplete_drain_and_preserves_pending_events():
    parent, child = FakePipe(), FakePipe()
    received = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class ClosingProcess(FakeProcess):
        def terminate(self):
            super().terminate()
            child.close()

    async def on_event(event):
        message_id = event["event"]["message"]["message_id"]
        received.append(f"start:{message_id}")
        if message_id == "om1":
            first_started.set()
            await release_first.wait()
        received.append(f"done:{message_id}")

    connection = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret",
        on_event=on_event,
        pipe_factory=lambda: (parent, child),
        process_factory=ClosingProcess,
    )
    connection._drain_timeout = 0.3
    connection.start()
    parent.put({"type": "event", "event": envelope(message_id="om1")})
    parent.put({"type": "event", "event": envelope(message_id="om2")})
    await asyncio.wait_for(first_started.wait(), 2)

    assert await connection.stop() is False
    assert received == ["start:om1"]
    assert connection.status()["drain_pending"] is True
    assert connection._delivery_worker_task is not None

    release_first.set()
    await asyncio.wait_for(connection._delivery_slots.join(), 2)
    assert await connection.stop() is True
    assert received == ["start:om1", "done:om1", "start:om2", "done:om2"]
    assert connection.status()["drain_pending"] is False


async def test_start_failure_terminates_and_releases_child():
    class BrokenProcess(FakeProcess):
        def start(self):
            self.alive = True
            raise OSError("spawn failed after creation")

    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (FakePipe(), FakePipe()),
        process_factory=BrokenProcess,
    )
    with pytest.raises(OSError, match="spawn failed"):
        connection.start()
    assert connection._process is None
    assert connection._reader is None
    assert connection._pipe_thread is None


def test_worker_receives_secret_over_pipe(monkeypatch):
    from app.connectors import feishu_ws

    sent = []
    received = []
    closed = threading.Event()

    class Sender:
        def __init__(self):
            self.messages = sent
            self.closed = False

        def send(self, message):
            self.messages.append(message)

        def close(self):
            self.closed = True

    class SecretPipe:
        def recv(self):
            return received[0]

        def close(self):
            closed.set()

    monkeypatch.setattr(feishu_ws.os, "getppid", lambda: 123)
    monkeypatch.setattr(feishu_ws, "_parent_is_alive", lambda pid: True)
    class FakeThread:
        def __init__(self, target):
            self.target = target

        def start(self):
            if getattr(self.target, "__name__", "") != "_watch_parent":
                self.target()

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return False

    monkeypatch.setattr(
        feishu_ws.threading, "Thread",
        lambda **kwargs: FakeThread(kwargs["target"]),
    )
    import lark_oapi.ws.client as ws_client

    class FakeWSClient:
        def __init__(self, app_id, app_secret, **kwargs):
            assert app_secret == "pipe-secret"
            self._conn = None

        async def _connect(self):
            return None

        async def _disconnect(self):
            return None

        async def _receive_message_loop(self):
            return None

        def start(self):
            raise RuntimeError("fake stop")

    monkeypatch.setattr(ws_client, "Client", FakeWSClient)
    received.append({"app_secret": "pipe-secret"})
    feishu_ws._run_feishu_worker(
        app_id="cli_test",
        log_level="ERROR",
        auto_reconnect=False,
        parent_pid=123,
        secret_recv=SecretPipe(),
        sender=Sender(),
    )
    assert closed.is_set()
    assert any(item["type"] == "error" for item in sent)


def _worker_fixture(monkeypatch, ws_client, sent):
    """Install inert process/pipe adapters for direct worker tests."""
    from app.connectors import feishu_ws

    class Sender:
        def send(self, message):
            sent.append(message)

        def close(self):
            pass

    class SecretPipe:
        def recv(self):
            return {"app_secret": "pipe-secret"}

        def close(self):
            pass

    class InertThread:
        def __init__(self, target):
            self.target = target

        def start(self):
            if getattr(self.target, "__name__", "") != "_watch_parent":
                self.target()

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return False

    monkeypatch.setattr(feishu_ws.os, "getppid", lambda: 123)
    monkeypatch.setattr(feishu_ws, "_parent_is_alive", lambda pid: True)
    monkeypatch.setattr(
        feishu_ws.threading, "Thread",
        lambda **kwargs: InertThread(kwargs["target"]),
    )
    return feishu_ws, Sender(), SecretPipe(), ws_client


def test_worker_bootstrap_timeout_is_reported(monkeypatch):
    from app.connectors import feishu_ws

    sent = []
    release = threading.Event()

    def controlled_thread(*, target, **kwargs):
        if getattr(target, "__name__", "") == "_watch_parent":
            return SimpleNamespace(start=lambda: None)

        class SDKThread:
            alive = True

            def start(self):
                target()

            def join(self, timeout=None):
                if timeout is not None:
                    release.wait(2)

            def is_alive(self):
                return self.alive

        return SDKThread()

    class Sender:
        def send(self, message):
            sent.append(message)

        def close(self):
            pass

    class SecretPipe:
        def recv(self):
            return {"app_secret": "pipe-secret"}

        def close(self):
            pass

    monkeypatch.setattr(feishu_ws.os, "getppid", lambda: 123)
    monkeypatch.setattr(feishu_ws, "_parent_is_alive", lambda pid: True)
    monkeypatch.setattr(feishu_ws.threading, "Thread", controlled_thread)
    monkeypatch.setattr(
        feishu_ws.os, "_exit",
        lambda code: (_ for _ in ()).throw(SystemExit(code)),
    )
    import lark_oapi.ws.client as ws_client

    class HangingWSClient:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            return None

        async def _disconnect(self):
            return None

        async def _receive_message_loop(self):
            return None

        def start(self):
            release.wait(2)

    monkeypatch.setattr(ws_client, "Client", HangingWSClient)
    with pytest.raises(SystemExit) as exc:
        feishu_ws._run_feishu_worker(
            "cli_test", "ERROR", True, 123, SecretPipe(), Sender(),
            bootstrap_timeout=0.05,
        )
    assert exc.value.code == 1
    assert any("超时" in item.get("message", "") for item in sent)
    release.set()


def test_initial_auth_failure_is_reported(monkeypatch):
    from lark_oapi.ws.exception import ClientException

    from app.connectors import feishu_ws

    sent = []

    class Sender:
        def __init__(self):
            self.messages = sent
            self.closed = False

        def send(self, message):
            self.messages.append(message)

        def close(self):
            self.closed = True

    class SecretPipe:
        def recv(self):
            return {"app_secret": "pipe-secret"}

        def close(self):
            pass

    monkeypatch.setattr(feishu_ws.os, "getppid", lambda: 123)
    monkeypatch.setattr(feishu_ws, "_parent_is_alive", lambda pid: True)
    class FakeThread:
        def __init__(self, target):
            self.target = target

        def start(self):
            if getattr(self.target, "__name__", "") != "_watch_parent":
                self.target()

        def join(self, timeout=None):
            if timeout is None:
                raise RuntimeError("fake stop")

        def is_alive(self):
            return False

    monkeypatch.setattr(
        feishu_ws.threading, "Thread",
        lambda **kwargs: FakeThread(kwargs["target"]),
    )
    import lark_oapi.ws.client as ws_client

    class FakeWSClient:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            return None

        async def _disconnect(self):
            return None

        async def _receive_message_loop(self):
            return None

        def start(self):
            raise ClientException(1000040346, "app_id is invalid")

    monkeypatch.setattr(ws_client, "Client", FakeWSClient)
    feishu_ws._run_feishu_worker("cli_test", "ERROR", True, 123, SecretPipe(), Sender())
    assert sent == [{"type": "error", "message": "1000040346: app_id is invalid"}]


def test_sdk_try_connect_fails_when_handshake_has_no_connection(monkeypatch):
    import lark_oapi.ws.client as ws_client

    sent = []
    feishu_ws, sender, secret_pipe, _ = _worker_fixture(monkeypatch, ws_client, sent)
    instances = []

    class NoConnectionClient(ws_client.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # The SDK starts a cache cleanup task on the worker loop. Cancel it
            # while that loop is still open; __del__ later runs after close.
            self._cache._cron.cancel()
            self._cache._cron = SimpleNamespace(cancel=lambda: None)
            self.try_result = None
            instances.append(self)

        async def _connect(self):
            # A completed await with _conn=None is not a successful handshake.
            return None

        async def _disconnect(self):
            self._conn = None

        async def _receive_message_loop(self):
            return None

        def start(self):
            self.try_result = asyncio.get_event_loop().run_until_complete(
                self._try_connect(0)
            )

    monkeypatch.setattr(ws_client, "Client", NoConnectionClient)
    feishu_ws._run_feishu_worker(
        "cli_test", "ERROR", True, 123, secret_pipe, sender,
        bootstrap_timeout=0.05,
    )
    assert len(instances) == 1
    assert instances[0].try_result is False
    assert any(item["type"] == "error" for item in sent)


def test_post_ready_sdk_failure_is_not_a_bootstrap_error(monkeypatch):
    import lark_oapi.ws.client as ws_client

    sent = []
    feishu_ws, sender, secret_pipe, _ = _worker_fixture(monkeypatch, ws_client, sent)

    class PostReadyFailureClient:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            self._conn = object()

        async def _disconnect(self):
            return None

        async def _receive_message_loop(self):
            return None

        def start(self):
            asyncio.get_event_loop().run_until_complete(self._connect())
            raise RuntimeError("post-ready sdk exit")

    monkeypatch.setattr(ws_client, "Client", PostReadyFailureClient)
    feishu_ws._run_feishu_worker(
        "cli_test", "ERROR", True, 123, secret_pipe, sender,
        bootstrap_timeout=0.05,
    )
    assert sent == [{"type": "ready"}]


def test_worker_ready_does_not_time_out_while_sdk_keeps_running(monkeypatch):
    import lark_oapi.ws.client as ws_client

    sent = []
    feishu_ws, sender, secret_pipe, _ = _worker_fixture(monkeypatch, ws_client, sent)

    class HealthyWSClient:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            self._conn = object()

        async def _disconnect(self):
            return None

        async def _receive_message_loop(self):
            return None

        def start(self):
            # The real SDK remains inside start() after a successful connect.
            asyncio.get_event_loop().run_until_complete(self._connect())

    monkeypatch.setattr(ws_client, "Client", HealthyWSClient)
    feishu_ws._run_feishu_worker(
        "cli_test", "ERROR", True, 123, secret_pipe, sender,
        bootstrap_timeout=0.05,
    )
    assert sent == [{"type": "ready"}]


def test_worker_reports_initial_connect_error_swallowed_by_sdk(monkeypatch):
    import lark_oapi.ws.client as ws_client

    sent = []
    feishu_ws, sender, secret_pipe, _ = _worker_fixture(monkeypatch, ws_client, sent)

    class SwallowingWSClient:
        def __init__(self, *args, **kwargs):
            self._conn = None

        async def _connect(self):
            raise RuntimeError("initial network failure")

        async def _disconnect(self):
            return None

        async def _receive_message_loop(self):
            return None

        def start(self):
            try:
                asyncio.get_event_loop().run_until_complete(self._connect())
            except Exception:  # noqa: BLE001 - mirrors SDK auto_reconnect swallowing
                # Mirrors SDK 1.9.0 auto_reconnect=True swallowing the failure.
                return

    monkeypatch.setattr(ws_client, "Client", SwallowingWSClient)
    feishu_ws._run_feishu_worker(
        "cli_test", "ERROR", True, 123, secret_pipe, sender,
        bootstrap_timeout=0.05,
    )
    assert sent == [{"type": "error", "message": "initial network failure"}]


async def test_stop_drains_events_arriving_during_shutdown():
    parent, child = FakePipe(), FakePipe()
    received = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class ClosingProcess(FakeProcess):
        def terminate(self):
            super().terminate()
            parent.put({"type": "event", "event": envelope(message_id="om-last")})
            child.close()

    async def on_event(event):
        message_id = event["event"]["message"]["message_id"]
        received.append(message_id)
        if message_id == "om1":
            first_started.set()
            await release_first.wait()

    connection = FeishuLongConnection(
        app_id="cli_test",
        app_secret="secret",
        on_event=on_event,
        pipe_factory=lambda: (parent, child),
        process_factory=ClosingProcess,
    )
    connection.start()
    parent.put({"type": "event", "event": envelope(message_id="om1")})
    await asyncio.wait_for(first_started.wait(), 2)
    stop_task = asyncio.create_task(connection.stop())
    await asyncio.sleep(0.05)
    release_first.set()
    await asyncio.wait_for(stop_task, 5)
    assert received == ["om1", "om-last"]


async def test_stop_waits_for_pipe_end_before_finishing_reader():
    received = []

    class EndControlledPipe(FakePipe):
        def __init__(self):
            super().__init__()
            self.end = threading.Event()

        def put(self, message):
            super().put(message)
            self.end.set()

        def recv(self):
            self.end.wait(5)
            try:
                return self.messages.get_nowait()
            except queue.Empty:
                raise EOFError from None

        def close(self):
            self.closed = True
            self.end.set()
            self.messages.put(None)

    parent, child = EndControlledPipe(), EndControlledPipe()

    async def on_event(event):
        received.append(event["event"]["message"]["message_id"])

    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=on_event,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    assert connection._pipe_thread is not None
    await asyncio.to_thread(connection._pipe_thread.join, 0.1)
    stop_task = asyncio.create_task(connection.stop())
    await asyncio.sleep(0.15)
    parent.put({"type": "event", "event": envelope(message_id="om-late")})
    child.close()
    await asyncio.wait_for(stop_task, 5)
    assert received == ["om-late"]


async def test_delivery_queue_is_bounded():
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (FakePipe(), FakePipe()),
        process_factory=FakeProcess,
    )
    connection.start()
    assert connection._delivery_slots.maxsize == 32
    assert connection._inbox is not None and connection._inbox.maxsize == 256
    await connection.stop()


async def test_start_refuses_to_replace_pending_drain():
    parent, child = FakePipe(), FakePipe()
    received = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def on_event(event):
        received.append(event["event"]["message"]["message_id"])
        first_started.set()
        await release_first.wait()

    connection = FeishuLongConnection(
        app_id="a", app_secret="b", on_event=on_event,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    original_process = connection._process
    parent.put({"type": "event", "event": envelope()})
    try:
        await asyncio.wait_for(first_started.wait(), 2)
        connection._drain_timeout = 0.02
        assert await connection.stop() is False

        with pytest.raises(RuntimeError, match="排空"):
            connection.start()

        assert connection._process is original_process
        assert connection._reader is not None
        assert connection._delivery_worker_task is not None
    finally:
        release_first.set()
        await asyncio.wait_for(connection._delivery_slots.join(), 2)
        await connection.stop()
    assert received == ["om1"]


async def test_dead_process_is_restartable():
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (FakePipe(), FakePipe()),
        process_factory=FakeProcess,
    )
    connection.start()
    connection._process.alive = False
    assert connection.needs_restart() is True
    await connection.stop()


async def test_error_message_clears_ready_and_reports_reason():
    parent, child = FakePipe(), FakePipe()
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    assert connection._pipe_thread is not None
    await asyncio.to_thread(connection._pipe_thread.join, 0.2)
    parent.put({"type": "ready"})
    assert await connection.wait_ready(2)
    parent.put({"type": "error", "message": "invalid app credentials"})
    for _ in range(30):
        if connection.status()["error"]:
            break
        await asyncio.sleep(0.01)
    assert connection.status()["ready"] is False
    assert connection.status()["error"] == "invalid app credentials"
    await connection.stop()


async def test_can_restart_after_stop():
    parent, child = FakePipe(), FakePipe()
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    first = connection._process
    await connection.stop()
    connection.start()
    assert connection._process is not first
    assert connection.status()["process_alive"] is True
    await connection.stop()


def test_parent_watchdog_exits_when_parent_disappears(monkeypatch):
    from app.connectors import feishu_ws

    monkeypatch.setattr(feishu_ws.os, "getppid", lambda: 999999)
    monkeypatch.setattr(feishu_ws, "_parent_is_alive", lambda pid: False)
    finished = threading.Event()

    def exit_watchdog(code):
        finished.set()
        raise RuntimeError("watchdog exited")

    monkeypatch.setattr(feishu_ws.os, "_exit", exit_watchdog)
    with pytest.raises(RuntimeError, match="watchdog exited"):
        feishu_ws._watch_parent(999999, 0.01)
    assert finished.is_set()


def test_pipe_reader_does_not_write_into_replacement_inbox():
    from app.connectors.feishu_ws import FeishuLongConnection

    started = threading.Event()
    release = threading.Event()
    original_inbox = queue.Queue()
    replacement_inbox = queue.Queue()

    class BlockingPipe:
        def recv(self):
            started.set()
            release.wait(1)
            raise OSError("closed")

    connection = FeishuLongConnection(app_id="a", app_secret="b", on_event=lambda event: None)
    connection._inbox = original_inbox
    thread = threading.Thread(target=connection._pipe_reader, args=(BlockingPipe().recv,))
    thread.start()
    assert started.wait(1)
    connection._inbox = replacement_inbox
    release.set()
    thread.join(1)
    assert not thread.is_alive()
    assert replacement_inbox.empty()


async def test_status_does_not_report_drain_pending_during_normal_operation():
    parent, child = FakePipe(), FakePipe()
    connection = FeishuLongConnection(
        app_id="a", app_secret="b", on_event=lambda event: None,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    try:
        await asyncio.sleep(0.05)
        assert connection.status()["drain_pending"] is False
    finally:
        child.close()
        await connection.stop()


async def test_stop_without_start_is_safe():
    connection = FeishuLongConnection(app_id="a", app_secret="b", on_event=lambda event: None)
    await connection.stop()
    assert connection.status()["ready"] is False


async def test_supervisor_reconnect_delay_is_bounded(monkeypatch):
    connection = FeishuLongConnection(
        app_id="a", app_secret="b", on_event=lambda event: None,
        reconnect_interval=2, reconnect_max=5,
    )
    connection._error = "temporary failure"
    sleeps = []
    stops = 0
    ticks = 0

    async def fake_sleep(delay):
        nonlocal ticks
        sleeps.append(delay)
        if delay == 1:
            ticks += 1
            if ticks == 4:
                connection._stopping.set()

    async def fake_stop():
        nonlocal stops
        stops += 1
        return True

    monkeypatch.setattr("app.connectors.feishu_ws.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(connection, "needs_restart", lambda: True)
    monkeypatch.setattr(connection, "stop", fake_stop)
    monkeypatch.setattr(connection, "start", lambda: None)
    await connection.supervise()
    assert [delay for delay in sleeps if delay != 1] == [2, 4, 5]
    assert stops == 3


async def test_stop_uses_one_absolute_drain_deadline():
    parent, child = FakePipe(), FakePipe()
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    connection._drain_timeout = 0.8
    original_pipe_done = connection._pipe_done

    def slow_wait(timeout):
        return threading.Event().wait(timeout)

    async def slow_reader():
        await asyncio.sleep(2)

    async def slow_join():
        await asyncio.sleep(2)

    real_queue = connection._delivery_slots
    slow_queue = SimpleNamespace(join=slow_join, get=real_queue.get, task_done=real_queue.task_done)
    connection._pipe_done = SimpleNamespace(wait=slow_wait)
    connection._reader.cancel()
    connection._reader = asyncio.create_task(slow_reader())
    connection._delivery_slots = slow_queue
    assert await asyncio.wait_for(connection.stop(), 1.5) is False
    assert connection._process is not None
    assert connection.status()["drain_pending"] is True

    connection._reader.cancel()
    await asyncio.gather(connection._reader, return_exceptions=True)
    connection._reader = None
    connection._pipe_done = original_pipe_done
    connection._delivery_slots = real_queue
    child.close()
    assert await connection.stop() is True
    assert connection._process is None


def test_reconnect_backoff_uses_configured_bounds():
    connection = FeishuLongConnection(
        app_id="a", app_secret="b", on_event=lambda event: None,
        reconnect_interval=3, reconnect_max=9,
    )
    assert connection.reconnect_interval == 3
    assert connection.reconnect_max == 9
    assert connection.reconnect_interval > 0


def test_reconnect_interval_is_bounded_and_max_not_smaller():
    connection = FeishuLongConnection(
        app_id="a", app_secret="b", on_event=lambda event: None,
        reconnect_interval=0, reconnect_max=1,
    )
    assert connection.reconnect_interval == 0.1
    assert connection.reconnect_max >= connection.reconnect_interval


def test_real_sdk_event_is_converted_to_bridge_envelope():
    payload = {
        "schema": "2.0",
        "header": {"event_id": "ev1", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_id": {"open_id": "ou_sender"}},
            "message": {
                "message_id": "om1",
                "chat_id": "oc1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": "你好"}),
            },
        },
    }
    event = P2ImMessageReceiveV1(payload)
    envelope = envelope_from_event(event)
    assert envelope["event"]["message"]["message_id"] == "om1"
    assert envelope["event"]["sender"]["sender_id"]["open_id"] == "ou_sender"
    assert envelope["event"]["message"]["content"] == payload["event"]["message"]["content"]


async def test_reconnecting_marks_not_ready_until_ready_message():
    parent, child = FakePipe(), FakePipe()
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (parent, child), process_factory=FakeProcess,
    )
    connection.start()
    assert connection._pipe_thread is not None
    await asyncio.to_thread(connection._pipe_thread.join, 0.2)
    parent.put({"type": "ready"})
    assert await connection.wait_ready(2)
    parent.put({"type": "reconnecting"})
    for _ in range(30):
        if not connection.status()["ready"]:
            break
        await asyncio.sleep(0.01)
    assert connection.status()["ready"] is False
    assert connection.needs_restart() is False
    await connection.stop()


async def test_restart_preserves_original_process_for_inspection():
    parent, child = FakePipe(), FakePipe()
    first = FakeProcess()
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (parent, child), process_factory=lambda **kwargs: first,
    )
    connection.start()
    await connection.stop()
    assert first.terminated is True
    assert first.closed is True
    assert connection.status()["process_alive"] is False


async def test_manager_reconciles_config_and_restarts_dead_process(settings, monkeypatch):
    from app.feishu_manager import FeishuConnectionManager
    from app.schemas import ConnectionCreate
    from app.service import BridgeService
    from tests.conftest import AGENT_ID, WORKSPACE_ID, connection_payload

    made = []

    def factory(**kwargs):
        parent, child = FakePipe(), FakePipe()
        process = FakeProcess()
        made.append((parent, child, process))
        return FeishuLongConnection(
            **kwargs,
            pipe_factory=lambda: (parent, child),
            process_factory=lambda **ignored: process,
        )

    monkeypatch.setattr("app.feishu_manager.FeishuLongConnection", factory)
    from app.database import init_db

    init_db(settings)
    service = BridgeService(settings)
    created = service.create_connection(ConnectionCreate(**connection_payload(
        teamx_base_url="https://teamx.example.com",
        event_type="websocket",
        default_agent_id=AGENT_ID,
        teamx_workspace_id=WORKSPACE_ID,
    )))
    connection = FeishuLongConnection(
        app_id="cli_test", app_secret="secret", on_event=lambda event: None,
        pipe_factory=lambda: (FakePipe(), FakePipe()), process_factory=FakeProcess,
    )
    manager = FeishuConnectionManager()
    manager._client = connection
    manager._key = f"{created['feishu_app_id']}:old-ciphertext:{created['id']}"
    await manager.reconcile(settings, service)
    assert manager._client is not None
    assert manager._client is not connection
    await manager.stop()


async def test_manager_reports_webhook_mode_without_starting_client(settings):
    from app.database import init_db
    from app.feishu_manager import FeishuConnectionManager
    from app.schemas import ConnectionCreate
    from app.service import BridgeService
    from tests.conftest import AGENT_ID, WORKSPACE_ID, connection_payload

    init_db(settings)
    service = BridgeService(settings)
    service.create_connection(ConnectionCreate(**connection_payload(
        teamx_base_url="https://teamx.example.com",
        event_type="webhook",
        default_agent_id=AGENT_ID,
        teamx_workspace_id=WORKSPACE_ID,
    )))
    manager = FeishuConnectionManager()
    result = await manager.reconcile(settings, service)
    assert result == {"mode": "webhook", "ready": False}
    assert manager.status() == {"mode": "webhook", "ready": False}
    await manager.stop()


async def test_concurrent_reconcile_creates_only_one_client(settings, monkeypatch):
    from app.database import init_db
    from app.feishu_manager import FeishuConnectionManager
    from app.schemas import ConnectionCreate
    from app.service import BridgeService
    from tests.conftest import AGENT_ID, WORKSPACE_ID, connection_payload

    made = []

    def factory(**kwargs):
        parent, child = FakePipe(), FakePipe()
        process = FakeProcess()
        client = FeishuLongConnection(
            **kwargs,
            pipe_factory=lambda: (parent, child),
            process_factory=lambda **ignored: process,
        )
        made.append(client)
        return client

    monkeypatch.setattr("app.feishu_manager.FeishuLongConnection", factory)
    init_db(settings)
    service = BridgeService(settings)
    service.create_connection(ConnectionCreate(**connection_payload(
        teamx_base_url="https://teamx.example.com",
        event_type="websocket",
        default_agent_id=AGENT_ID,
        teamx_workspace_id=WORKSPACE_ID,
    )))
    manager = FeishuConnectionManager()
    await asyncio.gather(*(manager.reconcile(settings, service) for _ in range(5)))
    assert len(made) == 1
    await manager.stop()


async def test_restart_replaces_existing_client_without_leaking(settings, monkeypatch):
    from app.database import init_db
    from app.feishu_manager import FeishuConnectionManager
    from app.schemas import ConnectionCreate
    from app.service import BridgeService
    from tests.conftest import AGENT_ID, WORKSPACE_ID, connection_payload

    made = []

    def factory(**kwargs):
        parent, child = FakePipe(), FakePipe()
        process = FakeProcess()
        client = FeishuLongConnection(
            **kwargs,
            pipe_factory=lambda: (parent, child),
            process_factory=lambda **ignored: process,
        )
        made.append(client)
        return client

    monkeypatch.setattr("app.feishu_manager.FeishuLongConnection", factory)
    init_db(settings)
    service = BridgeService(settings)
    service.create_connection(ConnectionCreate(**connection_payload(
        teamx_base_url="https://teamx.example.com",
        event_type="websocket",
        default_agent_id=AGENT_ID,
        teamx_workspace_id=WORKSPACE_ID,
    )))
    manager = FeishuConnectionManager()
    await asyncio.gather(*(manager.reconcile(settings, service) for _ in range(5)))
    assert len(made) == 1
    first = manager._client
    await manager.restart(settings, service)
    assert len(made) == 2
    assert manager._client is not first
    assert first.status()["process_alive"] is False
    await manager.stop()


async def test_websocket_mode_rejects_webhook_and_reports_health(client):
    created = (await client.post("/admin/api/connections", json={
        "name": "ws",
        "teamx_base_url": "https://teamx.example.com",
        "teamx_token": "test-token",
        "teamx_workspace_id": "33333333-3333-4333-8333-333333333333",
        "feishu_app_id": "cli_test",
        "feishu_app_secret": "secret",
        "default_agent_id": "11111111-1111-4111-8111-111111111111",
    })).json()
    assert created["event_type"] == "websocket"
    assert created["feishu_credentials_configured"] is True
    response = await client.post(f"/webhook/feishu/{created['id']}", json={})
    assert response.status_code == 409
    health = (await client.get("/health")).json()
    assert health["feishu_event_type"] == "websocket"
    listing = await client.get("/admin/api/connections")
    assert listing.json()[0]["feishu_credentials_configured"] is True
