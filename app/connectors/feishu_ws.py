"""Feishu WebSocket transport backed by an isolated official-SDK process.

The official SDK's ``Client.start()`` blocks on a process-global asyncio loop.
Running it in a child process keeps that global state isolated from FastAPI,
makes shutdown deterministic, and prevents embedded app instances from
corrupting each other's event loops.
"""
from __future__ import annotations

import asyncio
import json
import logging
import multiprocessing
import os
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


def envelope_from_event(event: Any) -> dict[str, Any]:
    """Convert the SDK's typed event into the bridge's existing v2 envelope."""
    header = getattr(event, "header", None)
    raw_event = getattr(event, "event", {}) or {}
    if not isinstance(raw_event, dict):
        from lark_oapi.core.json import JSON

        raw_event = json.loads(JSON.marshal(raw_event))
    return {
        "schema": "2.0",
        "header": {
            "event_id": getattr(header, "event_id", "") or "",
            "event_type": "im.message.receive_v1",
            "token": getattr(header, "token", "") or "",
        },
        "event": raw_event,
    }


def _safe_error(exc: Exception, app_secret: str) -> str:
    """Keep SDK errors useful without ever echoing the App Secret."""
    message = str(exc) or "飞书长连接异常"
    if app_secret:
        message = message.replace(app_secret, "[REDACTED]")
    return message


class FeishuLongConnection:
    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        on_event: Callable[[dict[str, Any]], Any],
        log_level: str = "INFO",
        auto_reconnect: bool = True,
        reconnect_interval: float = 2.0,
        reconnect_max: float = 30.0,
        process_factory: Callable[..., Any] | None = None,
        pipe_factory: Callable[[], tuple[Any, Any]] | None = None,
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.on_event = on_event
        self.log_level = log_level
        self.auto_reconnect = auto_reconnect
        self.reconnect_interval = max(0.1, reconnect_interval)
        self.reconnect_max = max(self.reconnect_interval, reconnect_max)
        self._process_factory = process_factory
        self._pipe_factory = pipe_factory
        self._process: Any | None = None
        self._recv: Any | None = None
        self._inbox: queue.Queue[dict[str, Any] | None] | None = None
        self._pipe_thread: threading.Thread | None = None
        self._pipe_done = threading.Event()
        self._reader: asyncio.Task | None = None
        self._delivery_worker_task: asyncio.Task | None = None
        self._delivery_inflight = False
        self._stopping = threading.Event()
        self._drain_timeout = 30.0
        self._delivery_slots = asyncio.Queue(maxsize=32)
        self._ready = threading.Event()
        self._exited = threading.Event()
        self._error: str | None = None
        self._drain_pending = False
        self._connected_once = False
        self._disconnected_at: float | None = None
        self._started_at: float | None = None
        self._reconnect_attempts = 0

    def start(self) -> None:
        """Start the official SDK in an isolated spawned process."""
        if self._drain_pending or self._stopping.is_set():
            raise RuntimeError("飞书长连接正在停止排空，不能覆盖未处理消息；请稍后重试")
        if self._process and self._process.is_alive():
            return
        if not asyncio.get_running_loop().is_running():
            raise RuntimeError("飞书长连接必须在运行中的事件循环内启动")
        self._stopping.clear()
        self._pipe_done.clear()
        self._exited.clear()
        self._ready.clear()
        self._error = None
        self._drain_pending = False
        self._delivery_inflight = False
        self._connected_once = False
        self._disconnected_at = None
        self._started_at = time.monotonic()
        context = multiprocessing.get_context("spawn")
        if self._pipe_factory:
            self._recv, child_send = self._pipe_factory()
        else:
            self._recv, child_send = context.Pipe(duplex=False)
        secret_recv, secret_send = context.Pipe(duplex=False)
        factory = self._process_factory or context.Process
        self._process = factory(
            target=_run_feishu_worker,
            args=(
                self.app_id,
                self.log_level,
                self.auto_reconnect,
                os.getpid(),
                secret_recv,
                child_send,
            ),
            name="feishu-ws-client",
            daemon=True,
        )
        self._inbox = queue.Queue(maxsize=256)
        self._delivery_slots = asyncio.Queue(maxsize=32)
        self._pipe_done = threading.Event()
        started = False
        try:
            self._process.start()
            started = True
            # The secret crosses a dedicated local pipe, never process arguments.
            secret_send.send({"app_secret": self.app_secret})
            if not self._pipe_factory:
                child_send.close()
            self._pipe_thread = threading.Thread(
                target=self._pipe_reader,
                args=(self._recv.recv, self._inbox, self._pipe_done),
                name="feishu-ws-pipe-reader",
                daemon=True,
            )
            self._pipe_thread.start()
            self._reader = asyncio.create_task(self._read_messages(), name="feishu-ws-reader")
            self._delivery_worker_task = asyncio.create_task(
                self._delivery_worker(), name="feishu-ws-delivery-worker"
            )
        except Exception:
            if self._reader:
                self._reader.cancel()
            if self._delivery_worker_task:
                self._delivery_worker_task.cancel()
            if started and self._process.is_alive():
                self._process.terminate()
                self._process.join(3)
            try:
                self._recv.close()
                child_send.close()
            except (OSError, ValueError):
                logger.debug("启动失败时关闭飞书长连接管道", exc_info=True)
            process = self._process
            self._process = None
            self._reader = None
            self._delivery_worker_task = None
            self._pipe_thread = None
            self._recv = None
            self._inbox = None
            try:
                process.close()
            except (OSError, ValueError):
                logger.debug("启动失败时释放飞书长连接进程句柄", exc_info=True)
            raise
        finally:
            secret_send.close()
            secret_recv.close()

    def _pipe_reader(
        self,
        recv: Callable[[], Any],
        inbox: queue.Queue | None = None,
        done: threading.Event | None = None,
    ) -> None:
        inbox = inbox if inbox is not None else self._inbox
        done = done if done is not None else self._pipe_done
        assert inbox is not None
        try:
            while True:
                try:
                    message = recv()
                except TimeoutError:
                    # TimeoutError is an OSError subclass; it must be handled first.
                    if self._stopping.is_set():
                        inbox.put(None)
                        return
                    continue
                except (EOFError, OSError):
                    inbox.put(None)
                    return
                if message is None:
                    inbox.put(None)
                    return
                # A bounded queue applies backpressure to the pipe instead of
                # dropping events. The reader keeps draining while stop waits.
                inbox.put(message)
        except Exception:
            if not self._stopping.is_set():
                logger.exception("飞书长连接管道读取失败")
                inbox.put({"type": "error", "message": "飞书长连接管道读取失败"})
            inbox.put(None)
        finally:
            done.set()

    async def _read_messages(self) -> None:
        inbox = self._inbox
        if inbox is None:
            return
        try:
            while True:
                try:
                    message = inbox.get_nowait()
                except queue.Empty:
                    # During stop, keep waiting for the pipe reader's end
                    # marker; an empty queue is not end-of-stream.
                    await asyncio.sleep(0.05)
                    continue
                if message is None:
                    break
                kind = message.get("type")
                if kind == "ready":
                    self._connected_once = True
                    self._reconnect_attempts = 0
                    self._disconnected_at = None
                    self._error = None
                    if not self._stopping.is_set():
                        self._ready.set()
                        logger.info("飞书长连接已建立")
                elif kind == "reconnecting":
                    self._ready.clear()
                    self._disconnected_at = time.monotonic()
                    logger.warning("飞书长连接正在重连")
                elif kind == "disconnected":
                    self._ready.clear()
                    self._disconnected_at = time.monotonic()
                elif kind == "event":
                    await self._dispatch(message.get("event") or {})
                elif kind == "error":
                    self._ready.clear()
                    self._error = str(message.get("message") or "飞书长连接异常")
                    logger.error("飞书长连接进程报告错误：%s", self._error)
                    if self._process and self._process.is_alive():
                        self._process.terminate()
                    # Keep draining events that arrived before the failure.
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._stopping.is_set():
                self._error = "飞书长连接消息读取失败"
                logger.exception("飞书长连接消息读取失败")
        finally:
            self._ready.clear()
            self._exited.set()

    async def _dispatch(self, envelope: dict[str, Any]) -> None:
        await self._delivery_slots.put(envelope)

    async def _delivery_worker(self) -> None:
        while True:
            envelope = await self._delivery_slots.get()
            self._delivery_inflight = True
            try:
                await self._deliver(envelope)
            except Exception:
                logger.exception("处理飞书长连接消息失败")
            finally:
                self._delivery_inflight = False
                self._delivery_slots.task_done()

    async def _deliver(self, envelope: dict[str, Any]) -> None:
        result = self.on_event(envelope)
        if asyncio.iscoroutine(result):
            await result

    async def supervise(self) -> None:
        """Restart a failed or stalled SDK process with bounded backoff."""
        while not self._stopping.is_set():
            try:
                await asyncio.sleep(1)
                if self._stopping.is_set() or not self.needs_restart():
                    continue
                delay = min(
                    self.reconnect_interval * (2 ** min(self._reconnect_attempts, 16)),
                    self.reconnect_max,
                )
                self._reconnect_attempts += 1
                logger.warning(
                    "%s，%.0f 秒后重启",
                    self._error or "飞书长连接进程退出",
                    delay,
                )
                await asyncio.sleep(delay)
                if self._stopping.is_set():
                    return
                # Keep the delivery worker alive while a bounded drain times
                # out; retry until accepted messages are handled before a new
                # SDK process is started.
                while not await self.stop():
                    await asyncio.sleep(self.reconnect_interval)
                self.start()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("飞书长连接监督进程异常")
                await asyncio.sleep(self.reconnect_interval)

    async def wait_ready(self, timeout: float = 30.0) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if self._ready.is_set():
                return True
            if self._error or self._exited.is_set():
                return False
            await asyncio.sleep(0.1)
        return self._ready.is_set()

    def needs_restart(self) -> bool:
        if self._drain_pending or self._stopping.is_set():
            return False
        if self._error or self._exited.is_set():
            return True
        if not self._process or not self._process.is_alive():
            return True
        now = time.monotonic()
        if (
            not self._connected_once
            and self._started_at is not None
            and now - self._started_at > 30
        ):
            return True
        # Recover if the SDK exhausted its reconnect attempts but its blocking
        # start() remained alive in the selector wait.
        return bool(
            self._connected_once
            and self._disconnected_at is not None
            and now - self._disconnected_at > 180
        )

    def _delivery_pending(self) -> bool:
        if self._reader is not None and not self._reader.done():
            return True
        if self._delivery_inflight:
            return True
        queue = self._delivery_slots
        if queue is None:
            return False
        # join() has no non-blocking completion probe. A zero-timeout wait
        # reports both "empty" and "still in flight", which is checked above.
        return not queue.empty()

    def _has_pending_delivery(self) -> bool:
        if self._delivery_pending():
            return True
        inbox = self._inbox
        if inbox is not None:
            return not inbox.empty()
        return False

    def status(self) -> dict[str, Any]:
        alive = bool(
            not self._exited.is_set()
            and self._process is not None
            and self._process.is_alive()
        )
        return {
            "mode": "websocket",
            "process_alive": alive,
            "ready": self._ready.is_set(),
            "error": self._error,
            "drain_pending": self._drain_pending,
        }

    async def wait_status(self, timeout: float = 30.0) -> dict[str, Any]:
        await self.wait_ready(timeout)
        return self.status()

    async def stop(self) -> bool:
        """Stop receiving and drain accepted events.

        Returns ``False`` when the bounded drain expires. In that case the
        reader, in-flight callback and queued events are kept intact so a later
        stop call can finish the drain instead of silently losing messages.
        """
        if self._process is None and self._recv is None and self._reader is None:
            self._exited.set()
            self._drain_pending = False
            return True
        self._stopping.set()
        self._ready.clear()
        process = self._process
        if process and process.is_alive():
            process.terminate()
        # Drain the pipe and bounded in-process queue before joining the
        # worker. All waits share one absolute deadline instead of each getting
        # a fresh full timeout, so a stalled callback cannot multiply shutdown.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._drain_timeout
        pipe_thread = self._pipe_thread
        pipe_done = self._pipe_done
        if pipe_thread:
            remaining = max(0.0, deadline - loop.time())
            await asyncio.to_thread(pipe_done.wait, remaining)
            remaining = max(0.0, min(1.0, deadline - loop.time()))
            await asyncio.to_thread(pipe_thread.join, remaining)
            if pipe_thread.is_alive():
                self._drain_pending = True
                logger.warning("飞书长连接停止排空超时，保留管道与待处理消息")
                return False
            self._pipe_thread = None
        if self._reader:
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._reader), max(0.0, deadline - loop.time())
                )
            except TimeoutError:
                self._drain_pending = True
                logger.warning("飞书长连接停止排空超时，保留读取任务与待处理消息")
                return False
            self._reader = None
        try:
            await asyncio.wait_for(
                self._delivery_slots.join(), max(0.0, deadline - loop.time())
            )
        except TimeoutError:
            self._drain_pending = True
            logger.warning("飞书长连接停止时仍有消息未处理完，保留任务供稍后重试")
            return False
        if self._delivery_worker_task:
            self._delivery_worker_task.cancel()
            await asyncio.gather(self._delivery_worker_task, return_exceptions=True)
            self._delivery_worker_task = None
        if process and process.is_alive():
            await asyncio.to_thread(process.join, 3)
        if process and process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join, 3)
        if self._recv is not None:
            try:
                self._recv.close()
            except (OSError, ValueError):
                logger.debug("关闭飞书长连接管道时出现异常", exc_info=True)
        if process is not None:
            try:
                process.close()
            except (OSError, ValueError):
                logger.debug("释放飞书长连接进程句柄时出现异常", exc_info=True)
        self._process = None
        self._recv = None
        self._inbox = None
        self._drain_pending = False
        self._stopping.clear()
        self._exited.set()
        return True


def _parent_is_alive(parent_pid: int) -> bool:
    if parent_pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(parent_pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    import ctypes
    from ctypes import wintypes

    SYNCHRONIZE = 0x00100000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def _watch_parent(parent_pid: int, interval: float = 1.0) -> None:
    """Exit even when Windows forcefully terminates the bridge parent process."""
    while True:
        time.sleep(interval)
        if not _parent_is_alive(parent_pid):
            os._exit(0)  # Child-process watchdog must bypass normal cleanup.


def _run_feishu_worker(
    app_id: str,
    log_level: str,
    auto_reconnect: bool,
    parent_pid: int,
    secret_recv: Any,
    sender: Any,
    bootstrap_timeout: float = 30.0,
) -> None:
    """Child-process entry point. Imports the SDK only after receiving credentials."""
    if os.getppid() != parent_pid or not _parent_is_alive(parent_pid):
        return
    try:
        credentials = secret_recv.recv()
        app_secret = credentials.get("app_secret", "")
        secret_recv.close()
    except (EOFError, OSError):
        sender.send({"type": "error", "message": "飞书长连接凭证传递失败"})
        sender.close()
        return
    if not app_secret:
        sender.send({"type": "error", "message": "飞书 App Secret 为空"})
        sender.close()
        return
    threading.Thread(
        target=_watch_parent,
        args=(parent_pid,),
        name="feishu-parent-watchdog",
        daemon=True,
    ).start()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def send(message: dict[str, Any]) -> None:
        try:
            sender.send(message)
        except (BrokenPipeError, EOFError, OSError):
            pass

    try:
        from lark_oapi.core.enum import LogLevel
        from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
        from lark_oapi.ws.client import Client as WSClient

        levels = {
            "DEBUG": LogLevel.DEBUG,
            "WARNING": LogLevel.WARNING,
            "ERROR": LogLevel.ERROR,
        }
        handler = (
            EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(
                lambda event: send({"type": "event", "event": envelope_from_event(event)})
            )
            .build()
        )
        client = WSClient(
            app_id,
            app_secret,
            log_level=levels.get(log_level.upper(), LogLevel.INFO),
            event_handler=handler,
            auto_reconnect=auto_reconnect,
        )
        original_connect = client._connect
        original_disconnect = client._disconnect
        original_receive = client._receive_message_loop
        sdk_ready = threading.Event()
        startup_error: list[Exception] = []

        async def observed_connect() -> None:
            try:
                await original_connect()
            except Exception as exc:
                # SDK 1.9.0 swallows initial _connect() failures into an
                # unbounded reconnect loop. Surface them to this child instead.
                if not sdk_ready.is_set():
                    startup_error.append(exc)
                raise
            if client._conn is None:
                # The SDK's _try_connect() treats any normally-returned
                # _connect() as success, even when no WebSocket was created.
                # Raise so its retry loop actually continues after a failed
                # reconnect handshake.
                error = ConnectionError("飞书长连接握手未建立连接")
                if not sdk_ready.is_set():
                    startup_error.append(error)
                raise error
            sdk_ready.set()
            send({"type": "ready"})

        async def observed_disconnect() -> None:
            await original_disconnect()
            send({"type": "disconnected"})

        async def observed_receive() -> None:
            try:
                await original_receive()
            except Exception as exc:
                send({"type": "error", "message": _safe_error(exc, app_secret)})
                raise

        client._connect = observed_connect
        client._disconnect = observed_disconnect
        client._receive_message_loop = observed_receive
        client.on_reconnecting = lambda: send({"type": "reconnecting"})
        # SDK 1.9.0 performs a synchronous requests.post() with no timeout.
        # Isolate its blocking start() so a stalled bootstrap cannot hang the
        # child forever or suppress the error from the parent supervisor.
        def run_sdk() -> None:
            try:
                client.start()
            except Exception as exc:  # noqa: BLE001 - relayed to child main thread
                if not sdk_ready.is_set():
                    startup_error.append(exc)

        sdk_thread = threading.Thread(
            target=run_sdk, name="feishu-sdk-loop", daemon=True
        )
        sdk_thread.start()
        bootstrap_deadline = time.monotonic() + max(0.1, bootstrap_timeout)
        while not sdk_ready.is_set() and sdk_thread.is_alive() and not startup_error:
            remaining = bootstrap_deadline - time.monotonic()
            if remaining <= 0:
                break
            sdk_ready.wait(min(0.1, remaining))
        if not sdk_ready.is_set():
            if startup_error:
                raise startup_error[0]
            if sdk_thread.is_alive():
                send({"type": "error", "message": f"飞书长连接启动超时（{bootstrap_timeout:g} 秒）"})
                os._exit(1)
            raise RuntimeError("飞书长连接 SDK 在就绪前退出")
        # A successful SDK start() intentionally runs forever. Keep this child
        # alive until stop/restart terminates it or the parent watchdog fires.
        sdk_thread.join()
        if startup_error:
            raise startup_error[0]
    except Exception as exc:  # noqa: BLE001 - child process boundary reports startup failures
        message = _safe_error(exc, app_secret)
        send({"type": "error", "message": message})
        logger.error("飞书长连接启动失败：%s", message)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:  # best-effort child cleanup
            logger.debug("飞书长连接子进程清理时出现异常", exc_info=True)
        loop.close()
        sender.close()
