"""FastAPI application factory and HTTP routes."""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import Settings, get_settings
from .connectors.feishu_callback import FeishuCallbackError, decode_callback, verify_signature
from .database import init_db, session
from .feishu_manager import FeishuConnectionManager
from .schemas import ConnectionCreate, ConnectionTest, ConnectionUpdate
from .security import require_admin
from .service import BridgeService
from .worker import BridgeWorker

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None, *, start_worker: bool = True, start_feishu: bool = True
) -> FastAPI:
    settings = settings or get_settings()
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(settings)
        app.state.service = BridgeService(settings)
        app.state.worker = BridgeWorker(settings, app.state.service)
        app.state.feishu = FeishuConnectionManager()
        feishu_task = None
        if start_feishu:
            feishu_task = asyncio.create_task(
                app.state.feishu.supervision_loop(settings, app.state.service)
            )
        worker_task = None
        if start_worker:
            worker_task = asyncio.create_task(app.state.worker.run())
        try:
            yield
        finally:
            if feishu_task:
                feishu_task.cancel()
                await asyncio.gather(feishu_task, return_exceptions=True)
            while not await app.state.feishu.stop():
                logger.warning("飞书消息尚未处理完，服务继续运行并等待排空；可稍后重试停止")
                await asyncio.sleep(1)
            app.state.worker.stop()
            if worker_task:
                await worker_task

    app = FastAPI(
        title="飞书—TeamX 数字员工桥接服务",
        version="0.3.4",
        description="个人本地运行版：飞书机器人接入 TeamX 数字员工/数字团队",
        lifespan=lifespan,
    )
    app.state.settings = settings
    if settings.environment == "production" and not settings.encryption_key:
        raise RuntimeError("生产环境必须配置固定的 BRIDGE_ENCRYPTION_KEY，否则重启后无法解密已保存凭证")
    if settings.environment == "production" and not settings.admin_token:
        raise RuntimeError("生产环境必须配置 BRIDGE_ADMIN_TOKEN")
    app.state.service = BridgeService(settings)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        if request.url.path.startswith("/admin"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    async def health(request: Request):
        with session(settings) as conn:
            db_ok = conn.execute("SELECT 1").fetchone()[0] == 1
        connections = request.app.state.service.list_connections()
        event_type = connections[0].get("event_type") if connections else None
        return {
            "status": "ok" if db_ok else "degraded",
            "database": "ok" if db_ok else "error",
            "version": app.version,
            "feishu_event_type": event_type,
            "feishu_long_connection": getattr(request.app.state.feishu, "status", lambda: {"mode": "disabled"})(),
        }

    @app.post("/webhook/feishu/{connection_id}")
    async def feishu_webhook(connection_id: str, request: Request):
        connection = load_connection_body_for_webhook(settings, connection_id)
        if connection.get("event_type") == "websocket":
            raise HTTPException(status_code=409, detail="当前连接使用 WebSocket 长连接，不接收 Webhook")
        body = await request.body()
        secret_box = request.app.state.service.secret_box
        for secret_key in ("feishu_verification_token", "feishu_encrypt_key"):
            if connection.get(secret_key):
                connection[secret_key] = (
                    secret_box.try_decrypt_legacy(connection[secret_key])
                    or connection[secret_key]
                )
        key = connection["feishu_encrypt_key"]
        try:
            payload = decode_callback(body, key)
        except FeishuCallbackError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        is_challenge = "challenge" in payload or payload.get("type") == "url_verification"
        if is_challenge:
            token = payload.get("token")
            if connection["feishu_verification_token"] and (
                not token or not _constant_eq(str(token), connection["feishu_verification_token"])
            ):
                raise HTTPException(status_code=403, detail="Verification Token 不匹配")
            return {"challenge": payload.get("challenge", "")}
        if key:
            try:
                verify_signature(
                    request.headers.get("X-Lark-Request-Timestamp"),
                    request.headers.get("X-Lark-Request-Nonce"),
                    key,
                    body,
                    request.headers.get("X-Lark-Signature"),
                )
            except FeishuCallbackError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
        elif connection["feishu_verification_token"]:
            # A configured verification token is still checked when encryption is off.
            token = payload.get("token")
            if not token or not _constant_eq(str(token), connection["feishu_verification_token"]):
                raise HTTPException(status_code=403, detail="Verification Token 不匹配")
        else:
            raise HTTPException(status_code=503, detail="飞书回调凭证未配置，拒绝未验签请求")
        header_event_id = request.headers.get("X-Lark-Event-Id", "")
        if not payload.get("event_id") and header_event_id:
            payload["event_id"] = header_event_id
        result = request.app.state.service.accept_event(connection_id, payload)
        return result

    admin = APIRouter(prefix="/admin/api", dependencies=[Depends(require_admin)])

    @admin.get("/connections")
    async def connections(request: Request):
        return request.app.state.service.list_connections()

    @admin.post("/connections", status_code=201)
    async def create_connection(payload: ConnectionCreate, request: Request):
        return request.app.state.service.create_connection(payload)

    @admin.patch("/connections/{connection_id}")
    async def update_connection(connection_id: str, payload: ConnectionUpdate, request: Request):
        return request.app.state.service.update_connection(connection_id, payload)

    @admin.delete("/connections/{connection_id}", status_code=204)
    async def delete_connection(connection_id: str, request: Request):
        request.app.state.service.delete_connection(connection_id)
        return Response(status_code=204)

    @admin.post("/connections/{connection_id}/test")
    async def test_connection(connection_id: str, request: Request):
        try:
            return await request.app.state.service.test_connection(connection_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @admin.post("/connections/{connection_id}/test-candidate")
    async def test_candidate(
        connection_id: str, payload: ConnectionTest, request: Request
    ):
        try:
            return await request.app.state.service.test_candidate(
                {"connection_id": connection_id, **payload.model_dump(exclude_unset=True)}
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @admin.post("/connections/{connection_id}/discover-bot")
    async def discover_bot(connection_id: str, request: Request):
        connection = request.app.state.service._load_secret_connection(connection_id)
        try:
            identity = await request.app.state.service.discover_bot(connection)
            if identity.get("open_id"):
                connection = request.app.state.service.update_connection(
                    connection_id, ConnectionUpdate(feishu_bot_open_id=identity["open_id"])
                )
            request.app.state.feishu._key = ""
            return {**identity, "saved": bool(identity.get("open_id"))}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @admin.get("/feishu/status")
    async def feishu_status(request: Request):
        await request.app.state.feishu.reconcile(request.app.state.settings, request.app.state.service)
        return request.app.state.feishu.status()

    @admin.post("/feishu/restart")
    async def feishu_restart(request: Request):
        return await request.app.state.feishu.restart(request.app.state.settings, request.app.state.service)

    @admin.post("/shutdown", status_code=202)
    async def shutdown_service(request: Request):
        if request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            raise HTTPException(status_code=403, detail="关机接口仅允许本机访问")
        shutdown_callback = getattr(request.app.state, "shutdown_callback", None)
        if not callable(shutdown_callback):
            raise HTTPException(status_code=503, detail="当前服务未启用受控关机接口")
        if not await request.app.state.feishu.stop():
            raise HTTPException(
                status_code=409,
                detail="飞书消息尚未处理完，服务保持运行；请稍后重试停止",
            )
        shutdown_callback()
        return {"shutdown_requested": True}

    @admin.get("/tasks")
    async def tasks(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
        status: str = "",
    ):
        return request.app.state.service.list_tasks(limit, offset, status)

    @admin.get("/tasks/{task_id}")
    async def task(task_id: str, request: Request):
        return request.app.state.service.get_task(task_id)

    @admin.post("/tasks/{task_id}/retry")
    async def retry_task(task_id: str, request: Request):
        return await request.app.state.service.retry_task(task_id)

    @admin.post("/tasks/{task_id}/retry-reply")
    async def retry_reply(task_id: str, request: Request):
        return await request.app.state.service.retry_reply(task_id)

    @admin.get("/tasks/{task_id}/attachments/{attachment_id}")
    async def attachment(task_id: str, attachment_id: str, request: Request):
        path, filename = request.app.state.service.task_attachment_path(task_id, attachment_id)
        return FileResponse(
            path,
            filename=filename,
            content_disposition_type="attachment",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @admin.get("/events")
    async def events(
        request: Request, limit: Annotated[int, Query(ge=1, le=500)] = 100
    ):
        return request.app.state.service.list_events(limit)

    app.include_router(admin)

    web_dir = Path(__file__).parent / "web"
    app.mount("/admin", StaticFiles(directory=web_dir, html=True), name="admin")
    return app


def load_connection_body_for_webhook(settings: Settings, connection_id: str):
    with session(settings) as conn:
        row = conn.execute(
            "SELECT id, event_type, feishu_verification_token, feishu_encrypt_key, is_active "
            "FROM connections WHERE id = ?",
            (connection_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="连接不存在")
        return dict(row)


def _constant_eq(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a, b)


app: FastAPI | None = None

if os.getenv("BRIDGE_ENCRYPTION_KEY") or os.getenv("BRIDGE_ENVIRONMENT") == "test":
    app = create_app()
