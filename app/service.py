"""Business logic shared by webhook, admin API and worker."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

from .config import Settings
from .connectors.feishu import FeishuClient, FeishuError, ParsedIncoming, safe_filename
from .connectors.teamx import TeamXClient, TeamXError
from .crypto import SecretBox
from .database import session
from .models import new_id, now_iso, public_connection, rows_to_dicts
from .schemas import ConnectionCreate, ConnectionUpdate, validate_base_url
from .security import connection_allows

logger = logging.getLogger(__name__)


@dataclass
class ClientBundle:
    connection: dict[str, Any]
    feishu: FeishuClient
    teamx: TeamXClient


class BridgeService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.secret_box = SecretBox(settings)
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)

    # ---------- connections ----------
    def list_connections(self) -> list[dict[str, Any]]:
        with session(self.settings) as conn:
            rows = conn.execute(
                """SELECT id, name, teamx_base_url, teamx_workspace_id,
                          feishu_app_id, feishu_bot_open_id, event_type, feishu_bot_name, default_agent_id, default_agent_name,
                          default_squad_id, default_squad_name, route_mode,
                          allowed_chat_ids_json, allowed_open_ids_json, is_active,
                          feishu_verification_token != '' AS feishu_secret_configured,
                          feishu_app_secret_encrypted != '' AS feishu_app_secret_configured,
                          created_at, updated_at
                   FROM connections ORDER BY created_at DESC"""
            ).fetchall()
            return [public_connection(row) for row in rows]

    def get_connection(self, connection_id: str) -> dict[str, Any]:
        with session(self.settings) as conn:
            row = conn.execute(
                "SELECT *, 1 AS feishu_secret_configured, 0 AS feishu_app_secret_encrypted "
                "FROM connections WHERE id = ?",
                (connection_id,),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="连接不存在")
            return public_connection(row)

    def create_connection(self, payload: ConnectionCreate) -> dict[str, Any]:
        values = self._connection_values(payload.model_dump())
        with session(self.settings) as conn:
            existing = conn.execute("SELECT id, name FROM connections").fetchall()
            if existing:
                raise HTTPException(
                    status_code=409,
                    detail="每个本地实例仅允许一个飞书—TeamX 连接；请编辑现有连接",
                )
            connection_id = new_id()
            if values["feishu_verification_token"]:
                values["feishu_verification_token"] = self.secret_box.encrypt(
                    values["feishu_verification_token"]
                )
            if values["feishu_encrypt_key"]:
                values["feishu_encrypt_key"] = self.secret_box.encrypt(values["feishu_encrypt_key"])
            conn.execute(
                """INSERT INTO connections(
                       id, name, teamx_base_url, teamx_token_encrypted, teamx_workspace_id,
                       feishu_app_id, feishu_app_secret_encrypted, feishu_verification_token,
                       feishu_encrypt_key, event_type, feishu_bot_open_id, feishu_bot_name, default_agent_id, default_agent_name,
                       default_squad_id, default_squad_name, route_mode,
                       allowed_chat_ids_json, allowed_open_ids_json, is_active)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    connection_id,
                    values["name"],
                    values["teamx_base_url"],
                    self.secret_box.encrypt(values["teamx_token"]),
                    values["teamx_workspace_id"],
                    values["feishu_app_id"],
                    self.secret_box.encrypt(values["feishu_app_secret"]),
                    values["feishu_verification_token"],
                    values["feishu_encrypt_key"],
                    values["event_type"],
                    values["feishu_bot_open_id"],
                    values["feishu_bot_name"],
                    values["default_agent_id"],
                    values["default_agent_name"],
                    values["default_squad_id"],
                    values["default_squad_name"],
                    values["route_mode"],
                    json.dumps(values["allowed_chat_ids"], ensure_ascii=False),
                    json.dumps(values["allowed_open_ids"], ensure_ascii=False),
                    int(values["is_active"]),
                ),
            )
            self._audit(conn, None, "connection_created", "创建连接配置", connection_id)
        return self.get_connection(connection_id)

    def update_connection(self, connection_id: str, payload: ConnectionUpdate) -> dict[str, Any]:
        updates = payload.model_dump(exclude_unset=True)
        # Empty credential inputs mean "keep existing" in the admin UI. Do not
        # let blank callback fields erase legacy Webhook verification settings.
        for secret_field in ("feishu_verification_token", "feishu_encrypt_key"):
            if updates.get(secret_field) == "":
                updates.pop(secret_field)
        with session(self.settings) as conn:
            current = conn.execute(
                "SELECT * FROM connections WHERE id = ?", (connection_id,)
            ).fetchone()
            if not current:
                raise HTTPException(status_code=404, detail="连接不存在")
            merged = dict(current)
            merged["feishu_verification_token"] = self.secret_box.decrypt(
                current["feishu_verification_token"]
            ) if current["feishu_verification_token"] else ""
            merged["feishu_encrypt_key"] = self.secret_box.decrypt(
                current["feishu_encrypt_key"]
            ) if current["feishu_encrypt_key"] else ""
            cleared_nullable: set[str] = set()
            for key, value in updates.items():
                if key in {"teamx_token", "feishu_app_secret"}:
                    if value:
                        merged[f"{key}_encrypted"] = self.secret_box.encrypt(value)
                elif key in {"allowed_chat_ids", "allowed_open_ids"} and value is not None:
                    merged[f"{key}_json"] = json.dumps(value, ensure_ascii=False)
                elif key == "teamx_base_url" and value is not None:
                    merged[key] = validate_base_url(value)
                elif key in {"default_agent_id", "default_squad_id"} and value in (None, ""):
                    merged[key] = None
                    cleared_nullable.add(key)
                else:
                    merged[key] = value
            route_mode = merged.get("route_mode", "agent")
            required_id = "default_agent_id" if route_mode == "agent" else "default_squad_id"
            if not merged.get(required_id):
                raise HTTPException(
                    status_code=422,
                    detail="当前路由模式必须配置对应的数字员工或数字团队 ID",
                )
            mutable = [
                "name", "teamx_base_url", "teamx_token_encrypted", "teamx_workspace_id",
                "feishu_app_id", "feishu_app_secret_encrypted",
                "event_type", "feishu_bot_open_id", "feishu_bot_name", "default_agent_id", "default_agent_name",
                "default_squad_id", "default_squad_name", "route_mode", "allowed_chat_ids_json",
                "allowed_open_ids_json", "is_active",
            ]
            for secret_key in ("feishu_verification_token", "feishu_encrypt_key"):
                merged[secret_key] = self.secret_box.encrypt(merged[secret_key]) if merged[secret_key] else ""
            secret_columns = ["feishu_verification_token", "feishu_encrypt_key"]
            assignments = ", ".join(f"{key} = ?" for key in mutable + secret_columns)
            values = [int(merged[key]) if key == "is_active" else merged[key] for key in mutable]
            values.extend([merged["feishu_verification_token"], merged["feishu_encrypt_key"]])
            if cleared_nullable:
                # Nullable TeamX fields were cleared, so use the actual null value.
                values = [None if key in cleared_nullable else value for key, value in zip(mutable, values)]
            values.extend([now_iso(), connection_id])
            conn.execute(
                f"UPDATE connections SET {assignments}, updated_at = ? WHERE id = ?", values
            )
            self._audit(conn, None, "connection_updated", "更新连接配置", connection_id)
        return self.get_connection(connection_id)

    def delete_connection(self, connection_id: str) -> None:
        with session(self.settings) as conn:
            row = conn.execute("SELECT 1 FROM connections WHERE id = ?", (connection_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="连接不存在")
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE connection_id = ? AND status IN "
                "('received','dispatching','running','retry_wait')",
                (connection_id,),
            ).fetchone()["n"]
            if active:
                raise HTTPException(status_code=409, detail="仍有执行中的任务，不能删除连接")
            task_ids = [r["id"] for r in conn.execute("SELECT id FROM tasks WHERE connection_id = ?", (connection_id,))]
            for task_id in task_ids:
                self._delete_task_files(task_id)
            conn.execute("DELETE FROM connections WHERE id = ?", (connection_id,))
            self._audit(conn, None, "connection_deleted", f"删除连接 {connection_id}")

    async def test_connection(self, connection_id: str) -> dict[str, Any]:
        connection = self._load_secret_connection(connection_id)
        async with TeamXClient(
            self.settings,
            base_url=connection["teamx_base_url"],
            token=self.secret_box.decrypt(connection["teamx_token_encrypted"]),
            workspace_id=connection["teamx_workspace_id"],
        ) as client:
            discovery = await client.discover()
        target_ids = {
            connection.get("default_agent_id"),
            connection.get("default_squad_id"),
        } - {None, ""}
        resources = discovery["agents"] + discovery["squads"]
        target_found = any(item["id"] in target_ids for item in resources)
        return {
            "items": discovery["agents"],
            "squads": discovery["squads"],
            "agents": discovery["agents"],
            "configured_target_found": target_found,
        }

    async def test_candidate(self, candidate: dict[str, Any]) -> dict[str, Any]:
        existing = self._load_secret_connection(candidate["connection_id"])
        candidate_token = candidate.get("teamx_token")
        base_url = validate_base_url(candidate.get("teamx_base_url") or existing["teamx_base_url"])
        token = (
            candidate_token
            if candidate_token is not None
            else self.secret_box.decrypt(existing["teamx_token_encrypted"])
        )
        workspace_id = candidate.get("teamx_workspace_id") or existing["teamx_workspace_id"]
        result: dict[str, Any]
        async with TeamXClient(
            self.settings,
            base_url=base_url,
            token=token,
            workspace_id=workspace_id,
        ) as client:
            result = await client.discover()
        if candidate.get("feishu_bot_open_id"):
            result["feishu_bot_open_id"] = candidate["feishu_bot_open_id"]
        elif existing.get("feishu_bot_open_id"):
            result["feishu_bot_open_id"] = existing["feishu_bot_open_id"]
        return result

    async def discover_bot(self, connection: dict[str, Any]) -> dict[str, str]:
        client = self._feishu_for(connection)
        try:
            return await client.bot_identity()
        finally:
            await client.close()

    # ---------- incoming tasks ----------
    def accept_event(self, connection_id: str, event: dict[str, Any]) -> dict[str, Any]:
        from .connectors.feishu import parse_event

        incoming = parse_event(event)
        if incoming is None:
            return {"ignored": True, "reason": "非消息事件"}
        if not incoming.message_id or not incoming.chat_id:
            raise HTTPException(status_code=422, detail="飞书事件缺少 message_id 或 chat_id")
        with session(self.settings) as conn:
            receipt = conn.execute(
                "SELECT 1 FROM webhook_receipts WHERE connection_id = ? AND event_id = ?",
                (connection_id, incoming.event_id),
            ).fetchone()
            if receipt:
                return {"ignored": True, "reason": "事件已处理"}
            connection_row = conn.execute(
                "SELECT * FROM connections WHERE id = ?", (connection_id,)
            ).fetchone()
            if not connection_row:
                raise HTTPException(status_code=404, detail="连接不存在")
            connection = dict(connection_row)
            allowed, reason = connection_allows(
                connection, incoming.chat_id, incoming.sender_open_id
            )
            if not allowed:
                conn.execute(
                    "INSERT OR IGNORE INTO webhook_receipts(connection_id, event_id) VALUES(?,?)",
                    (connection_id, incoming.event_id),
                )
                self._audit(conn, None, "access_denied", reason, connection_id)
                return {"ignored": True, "reason": reason}
            duplicate = conn.execute(
                "SELECT id FROM tasks WHERE connection_id = ? AND feishu_message_id = ?",
                (connection_id, incoming.message_id),
            ).fetchone()
            if duplicate:
                conn.execute(
                    "INSERT OR IGNORE INTO webhook_receipts(connection_id, event_id) VALUES(?,?)",
                    (connection_id, incoming.event_id),
                )
                return {"ignored": True, "reason": "消息已处理", "task_id": duplicate["id"]}
            if not incoming.text and not incoming.files:
                return {"ignored": True, "reason": "空消息"}
            if len(incoming.files) > self.settings.max_attachments:
                return {"ignored": True, "reason": f"附件数量超过 {self.settings.max_attachments} 个"}
            route_mode, target_id, target_name = self._route(connection, incoming)
            bot_open_id = connection.get("feishu_bot_open_id") or ""
            if incoming.chat_type == "group" and not bot_open_id:
                return {"ignored": True, "reason": "尚未配置机器人 open_id，拒绝处理群聊消息"}
            if incoming.chat_type == "group":
                addressed = any(item.get("open_id") == bot_open_id for item in incoming.mentions)
                if not addressed and f"@{connection.get('feishu_bot_name') or ''}" not in incoming.text:
                    return {"ignored": True, "reason": "群聊消息未@机器人"}
            task_id = new_id()
            submission_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO tasks(
                       id, connection_id, feishu_message_id, feishu_chat_id, feishu_chat_type,
                       feishu_sender_open_id, content, route_mode, target_id, target_name,
                       status, submission_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,'received',?)""",
                (
                    task_id, connection_id, incoming.message_id, incoming.chat_id,
                    incoming.chat_type, incoming.sender_open_id, incoming.text,
                    route_mode, target_id, target_name, submission_id,
                ),
            )
            for item in incoming.files:
                conn.execute(
                    """INSERT INTO attachments(
                           id, task_id, file_key, filename, content_type, size_bytes, sha256, storage_path)
                       VALUES(?,?,?,?,?,0,'','')""",
                    (new_id(), task_id, item["file_key"], item["filename"], item["resource_type"]),
                )
            conn.execute(
                "INSERT OR IGNORE INTO webhook_receipts(connection_id, event_id) VALUES(?,?)",
                (connection_id, incoming.event_id),
            )
            self._audit(conn, task_id, "task_received", f"收到飞书 {incoming.chat_type} 消息", connection_id)
        return {"accepted": True, "task_id": task_id}

    async def process_received(self, task_id: str) -> None:
        task = self._get_task(task_id)
        connection = self._load_secret_connection(task["connection_id"])
        feishu = self._feishu_for(connection)
        try:
            resuming = bool(
                (task["route_mode"] == "agent" and task["teamx_task_id"] and task["teamx_session_id"])
                or (task["route_mode"] == "squad" and task["teamx_issue_id"])
            )
            await feishu.send_text(
                task["feishu_chat_id"],
                f"{'继续等待' if resuming else '已收到，正在交给'}「{task['target_name'] or 'TeamX'}」"
                f"{'的处理结果。' if resuming else '处理。'}",
                root_id=self._reply_root(task),
            )
            if resuming:
                self._transition(task_id, "running")
                return
            await self._download_attachments(task_id, feishu)
            self._transition(task_id, "dispatching")
            await self._dispatch(task_id, connection)
        except Exception as exc:  # noqa: BLE001 - task boundary must record every upstream failure
            self._schedule_failure(task_id, exc)
        finally:
            await feishu.close()

    async def _dispatch(self, task_id: str, connection: dict[str, Any]) -> None:
        task = self._get_task(task_id)
        attachment_rows = self._attachments(task_id)
        async with TeamXClient(
            self.settings,
            base_url=connection["teamx_base_url"],
            token=self.secret_box.decrypt(connection["teamx_token_encrypted"]),
            workspace_id=connection["teamx_workspace_id"],
        ) as client:
            uploaded_ids: list[str] = []
            for attachment in attachment_rows:
                teamx_id = attachment["teamx_attachment_id"]
                if not teamx_id:
                    teamx_id = await client.upload_file(Path(attachment["storage_path"]))
                    with session(self.settings) as conn:
                        conn.execute(
                            "UPDATE attachments SET teamx_attachment_id = ?, status = 'uploaded', "
                            "updated_at = ? WHERE id = ?",
                            (teamx_id, now_iso(), attachment["id"]),
                        )
                uploaded_ids.append(teamx_id)
            content = self._compose_content(task, attachment_rows)
            if task["route_mode"] == "squad":
                issue_id = task["teamx_issue_id"]
                if not issue_id:
                    issue_id = await client.find_issue_by_task(task_id)
                if not issue_id:
                    description = content + f"\n\nBRIDGE_TASK_V1:{task_id}"
                    issue_id = await client.create_issue(
                        squad_id=task["target_id"],
                        title=self._issue_title(task),
                        description=description,
                        attachment_ids=uploaded_ids,
                    )
                with session(self.settings) as conn:
                    conn.execute(
                        "UPDATE tasks SET teamx_issue_id = ?, status = 'running', attempt_count = "
                        "attempt_count + 1, updated_at = ? WHERE id = ?",
                        (issue_id, now_iso(), task_id),
                    )
                    self._audit(conn, task_id, "teamx_issue_created", f"TeamX Issue {issue_id}")
            else:
                session_id = await client.create_session(
                    task["target_id"], self._issue_title(task)
                )
                with session(self.settings) as conn:
                    conn.execute(
                        "UPDATE tasks SET teamx_session_id = ? WHERE id = ?", (session_id, task_id)
                    )
                teamx_task_id = await client.send_chat(
                    session_id, content, task["submission_id"]
                )
                with session(self.settings) as conn:
                    conn.execute(
                        "UPDATE tasks SET teamx_task_id = ?, status = 'running', attempt_count = "
                        "attempt_count + 1, updated_at = ? WHERE id = ?",
                        (teamx_task_id, now_iso(), task_id),
                    )
                    self._audit(conn, task_id, "teamx_chat_sent", f"TeamX task {teamx_task_id}")

    async def poll_task(self, task_id: str) -> None:
        task = self._get_task(task_id)
        if task["status"] != "running":
            return
        try:
            connection = self._load_secret_connection(task["connection_id"])
            if task["route_mode"] == "squad":
                await self._poll_issue(task, connection)
            else:
                await self._poll_chat(task, connection)
        except Exception as exc:  # noqa: BLE001 - persist poll failures instead of stuck running tasks
            current = self._get_task(task_id)
            if current["status"] == "completed" and current["error_code"] == "REPLY_FAILED":
                # TeamX succeeded; only Feishu delivery failed. Keep the completed
                # state so an explicit reply retry does not recreate upstream work.
                return
            self._schedule_failure(task_id, exc)

    async def _poll_chat(self, task: dict[str, Any], connection: dict[str, Any]) -> None:
        async with TeamXClient(
            self.settings,
            base_url=connection["teamx_base_url"],
            token=self.secret_box.decrypt(connection["teamx_token_encrypted"]),
            workspace_id=connection["teamx_workspace_id"],
        ) as client:
            messages = await client.session_messages(task["teamx_session_id"])
        relevant = [
            item for item in messages
            if str(item.get("task_id") or "") == str(task["teamx_task_id"] or "")
            and item.get("role") == "assistant"
            if (item.get("message_kind") or "") in {"", "message", "progress"}
            and str(item.get("status") or "").lower()
            not in {"running", "processing", "pending", "accepted", "streaming"}
        ]
        if not relevant:
            with session(self.settings) as conn:
                conn.execute("UPDATE tasks SET poll_count = poll_count + 1 WHERE id = ?", (task["id"],))
            return
        # TeamX can append multiple assistant messages for the same task. Prefer a
        # terminal message; otherwise use the first non-running candidate.
        latest = next(
            (
                item for item in relevant
                if str(item.get("status") or "").lower()
                in {"failed", "error", "cancelled", "completed", "complete", "done", "success", "succeeded"}
                or item.get("failure_reason")
            ),
            relevant[0],
        )
        status = str(latest.get("status") or "").lower()
        if latest.get("failure_reason"):
            status = "failed"
        elif not status and latest.get("content"):
            # Observed TeamX assistant messages can omit status; an assistant message
            # for the exact current task is the final reply.
            status = "completed"
        with session(self.settings) as conn:
            conn.execute(
                "UPDATE tasks SET result_text = ?, poll_count = poll_count + 1 WHERE id = ?",
                (str(latest.get("content") or ""), task["id"]),
            )
        if status in {"failed", "error", "cancelled"}:
            failure = latest.get("failure_reason") or latest.get("content") or status
            raise RuntimeError(f"TeamX 执行失败: {failure}")
        if status in {"completed", "complete", "done", "success", "succeeded"}:
            await self._complete(task["id"], str(latest.get("content") or ""))

    async def _poll_issue(self, task: dict[str, Any], connection: dict[str, Any]) -> None:
        async with TeamXClient(
            self.settings,
            base_url=connection["teamx_base_url"],
            token=self.secret_box.decrypt(connection["teamx_token_encrypted"]),
            workspace_id=connection["teamx_workspace_id"],
        ) as client:
            issue = await client.get_issue(task["teamx_issue_id"])
        status = str(issue.get("status") or "").lower()
        with session(self.settings) as conn:
            conn.execute(
                "UPDATE tasks SET poll_count = poll_count + 1, result_text = COALESCE(?, result_text) "
                "WHERE id = ?",
                (issue.get("result") or issue.get("summary"), task["id"]),
            )
        if status in {"failed", "error", "cancelled"}:
            raise RuntimeError(f"TeamX Issue 执行失败（{status}）")
        if status in {"completed", "complete", "done", "closed", "resolved"}:
            await self._complete(
                task["id"],
                str(issue.get("result") or issue.get("summary") or issue.get("description") or "已完成"),
                issue,
            )

    async def _complete(
        self, task_id: str, text: str, issue: dict[str, Any] | None = None, *, force: bool = False
    ) -> None:
        with session(self.settings) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row or (row["status"] == "completed" and not force):
                return
            task = dict(row)
            conn.execute(
                "UPDATE tasks SET status = 'completed', result_text = ?, completed_at = ?, "
                "error_code = NULL, error_message = NULL, next_retry_at = NULL, updated_at = ? "
                "WHERE id = ?",
                (text, now_iso(), now_iso(), task_id),
            )
            self._audit(conn, task_id, "task_completed", "TeamX 任务完成")
        connection = self._load_secret_connection(task["connection_id"])
        feishu = self._feishu_for(connection)
        try:
            chunks = _split_text(text, max_chars=3500)
            for chunk in chunks or ["任务已完成。"]:
                await feishu.send_text(
                    task["feishu_chat_id"], chunk, root_id=self._reply_root(task)
                )
            files = self._result_files(issue)
            for item in files:
                local_path = Path(item.get("storage_path") or "")
                if local_path.is_file():
                    await feishu.send_file(
                        task["feishu_chat_id"],
                        local_path,
                        item["filename"],
                        root_id=self._reply_root(task),
                    )
                    continue
                url = item["download_url"]
                if not _safe_result_url(url, teamx_base_url=connection["teamx_base_url"]):
                    continue
                async with httpx.AsyncClient(
                    timeout=self.settings.request_timeout_seconds, follow_redirects=False
                ) as http:
                    response = await http.get(url)
                if response.status_code != 200:
                    raise FeishuError(f"TeamX 产物下载失败（HTTP {response.status_code}）")
                if len(response.content) > self.settings.max_attachment_bytes:
                    raise FeishuError("TeamX 产物超过允许大小")
                directory = self.settings.data_dir / "results" / task_id
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"{new_id()}-{safe_filename(item['filename'])}"
                path.write_bytes(response.content)
                await feishu.send_file(
                    task["feishu_chat_id"], path, item["filename"], root_id=self._reply_root(task)
                )
        except Exception as exc:
            # Delivery failure is separate from TeamX execution success.
            with session(self.settings) as conn:
                conn.execute(
                    "UPDATE tasks SET error_code = 'REPLY_FAILED', error_message = ?, "
                    "updated_at = ? WHERE id = ?",
                    (str(exc), now_iso(), task_id),
                )
                self._audit(conn, task_id, "reply_failed", str(exc))
            raise

    async def retry_task(self, task_id: str) -> dict[str, Any]:
        task = self._get_task(task_id)
        if task["status"] == "completed" and task["error_code"] == "REPLY_FAILED":
            return await self.retry_reply(task_id)
        if task["status"] != "failed":
            raise HTTPException(status_code=409, detail="仅失败或结果回传失败的任务可重试")
        with session(self.settings) as conn:
            conn.execute(
                "UPDATE tasks SET status = 'received', error_code = NULL, error_message = NULL, "
                "next_retry_at = NULL, attempt_count = 0, updated_at = ? WHERE id = ?",
                (now_iso(), task_id),
            )
        return self.get_task(task_id)

    async def retry_reply(self, task_id: str) -> dict[str, Any]:
        task = self._get_task(task_id)
        if task["status"] != "completed":
            raise HTTPException(status_code=409, detail="任务尚未完成")
        await self._complete(task_id, task["result_text"] or "任务已完成。", force=True)
        with session(self.settings) as conn:
            conn.execute(
                "UPDATE tasks SET error_code = NULL, error_message = NULL WHERE id = ?", (task_id,)
            )
        return self.get_task(task_id)

    # ---------- views ----------
    def list_tasks(self, limit: int = 50, offset: int = 0, status: str = "") -> list[dict[str, Any]]:
        where, params = "", []
        if status:
            where = "WHERE status = ?"
            params.append(status)
        params.extend([limit, offset])
        with session(self.settings) as conn:
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC LIMIT ? OFFSET ?", params
            ).fetchall()
            return [self._task_view(dict(row)) for row in rows]

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._task_view(self._get_task(task_id))

    def list_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with session(self.settings) as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return rows_to_dicts(rows)

    def task_attachment_path(self, task_id: str, attachment_id: str) -> tuple[Path, str]:
        with session(self.settings) as conn:
            row = conn.execute(
                "SELECT * FROM attachments WHERE id = ? AND task_id = ?", (attachment_id, task_id)
            ).fetchone()
            if not row or not row["storage_path"]:
                raise HTTPException(status_code=404, detail="附件不存在")
            path = Path(row["storage_path"])
            if not path.is_file():
                raise HTTPException(status_code=404, detail="附件文件已不存在")
            return path, row["filename"]

    # ---------- helpers ----------
    def _connection_values(self, data: dict[str, Any]) -> dict[str, Any]:
        values = dict(data)
        values["teamx_base_url"] = validate_base_url(values["teamx_base_url"])
        values.setdefault("feishu_verification_token", "")
        values.setdefault("feishu_encrypt_key", "")
        values.setdefault("event_type", "websocket")
        values.setdefault("feishu_bot_open_id", "")
        values.setdefault("default_agent_id", None)
        values.setdefault("default_agent_name", "")
        values.setdefault("default_squad_id", None)
        values.setdefault("default_squad_name", "")
        values.setdefault("allowed_chat_ids", [])
        values.setdefault("allowed_open_ids", [])
        route_mode = values.get("route_mode", "agent")
        required = "default_agent_id" if route_mode == "agent" else "default_squad_id"
        if not values.get(required):
            raise HTTPException(status_code=422, detail="必须配置路由目标对应的 TeamX ID")
        return values

    def _load_secret_connection(self, connection_id: str) -> dict[str, Any]:
        with session(self.settings) as conn:
            row = conn.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="连接不存在")
            result = dict(row)
        for key in ("feishu_verification_token", "feishu_encrypt_key"):
            if result.get(key):
                result[key] = self.secret_box.try_decrypt_legacy(result[key]) or result[key]
        return result

    def _feishu_for(self, connection: dict[str, Any]) -> FeishuClient:
        return FeishuClient(
            self.settings,
            app_id=connection["feishu_app_id"],
            app_secret=self.secret_box.decrypt(connection["feishu_app_secret_encrypted"]),
        )

    def _route(
        self, connection: dict[str, Any], incoming: ParsedIncoming
    ) -> tuple[str, str, str]:
        mode = connection["route_mode"]
        if mode == "squad":
            if not connection.get("default_squad_id"):
                raise HTTPException(status_code=409, detail="团队路由未配置默认数字团队")
            return "squad", connection["default_squad_id"], connection.get("default_squad_name", "")
        if not connection.get("default_agent_id"):
            raise HTTPException(status_code=409, detail="员工路由未配置默认数字员工")
        return "agent", connection["default_agent_id"], connection.get("default_agent_name", "")

    async def _download_attachments(self, task_id: str, feishu: FeishuClient) -> None:
        rows = self._attachments(task_id)
        task = self._get_task(task_id)
        for attachment in rows:
            if attachment["status"] == "downloaded" and Path(attachment["storage_path"]).is_file():
                continue
            filename = safe_filename(attachment["filename"])
            suffix = Path(filename).suffix.lower()
            if suffix and suffix not in self.settings.attachment_suffixes:
                raise ValueError(f"不允许的附件类型: {suffix}")
            data, actual_name, content_type = await feishu.download_message_file(
                task["feishu_message_id"],
                attachment["file_key"],
                attachment["content_type"],
            )
            if not data:
                raise ValueError(f"附件 {filename} 内容为空")
            if len(data) > self.settings.max_attachment_bytes:
                raise ValueError(f"附件 {filename} 超过 {self.settings.max_attachment_mb} MiB 限制")
            digest = hashlib.sha256(data).hexdigest()
            directory = self.settings.data_dir / "attachments" / task_id
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{attachment['id']}-{safe_filename(actual_name or filename)}"
            path.write_bytes(data)
            with session(self.settings) as conn:
                conn.execute(
                    "UPDATE attachments SET filename = ?, content_type = ?, size_bytes = ?, "
                    "sha256 = ?, storage_path = ?, status = 'downloaded', error_message = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (safe_filename(actual_name or filename), content_type, len(data), digest,
                     str(path.resolve()), now_iso(), attachment["id"]),
                )

    def _compose_content(self, task: dict[str, Any], attachments: list[dict[str, Any]]) -> str:
        lines = [
            f"飞书任务来自：{task['feishu_sender_open_id']}",
            f"飞书会话：{task['feishu_chat_id']}（{task['feishu_chat_type']}）",
            f"飞书消息 ID：{task['feishu_message_id']}",
            "",
            task["content"] or "（用户仅发送了附件）",
        ]
        if attachments:
            lines.extend(["", "随任务上传的附件："])
            for item in attachments:
                lines.append(
                    f"- {item['filename']}（{item['size_bytes']} bytes, "
                    f"SHA256 {item['sha256']}）"
                )
        return "\n".join(lines)

    def _issue_title(self, task: dict[str, Any]) -> str:
        first_line = next((line.strip() for line in task["content"].splitlines() if line.strip()), "")
        return (first_line or "飞书任务")[:120]

    def _get_task(self, task_id: str) -> dict[str, Any]:
        with session(self.settings) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="任务不存在")
            return dict(row)

    def _attachments(self, task_id: str) -> list[dict[str, Any]]:
        with session(self.settings) as conn:
            return rows_to_dicts(
                conn.execute("SELECT * FROM attachments WHERE task_id = ? ORDER BY created_at", (task_id,)).fetchall()
            )

    def _transition(self, task_id: str, status: str) -> None:
        with session(self.settings) as conn:
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_iso(), task_id),
            )
            self._audit(conn, task_id, "status_changed", status)

    def _schedule_failure(self, task_id: str, exc: Exception) -> None:
        retryable = isinstance(exc, (httpx.TransportError, TimeoutError)) or (
            isinstance(exc, (FeishuError, TeamXError))
            and getattr(exc, "code", getattr(exc, "status_code", None)) in {429, 500, 502, 503, 504}
        )
        with session(self.settings) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            task = dict(row)
            attempts = task["attempt_count"]
            can_retry = retryable and attempts < 3
            delay = min(300, 2 ** max(0, attempts) * 10)
            retry_at = (
                (datetime.now(UTC) + timedelta(seconds=delay)).isoformat().replace("+00:00", "Z")
                if can_retry else None
            )
            code = "UPSTREAM_TEMPORARY" if can_retry else (
                "UPSTREAM_PERMANENT" if isinstance(exc, (FeishuError, TeamXError)) else "INTERNAL"
            )
            message = str(exc)[:2000]
            conn.execute(
                "UPDATE tasks SET status = ?, error_code = ?, error_message = ?, next_retry_at = ?, "
                "updated_at = ? WHERE id = ?",
                ("retry_wait" if can_retry else "failed", code, message, retry_at, now_iso(), task_id),
            )
            self._audit(conn, task_id, "task_failed", f"{code}: {message}")

    def _audit(
        self, conn: sqlite3.Connection, task_id: str | None, event_type: str, message: str,
        connection_id: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO events(task_id, connection_id, event_type, message) VALUES(?,?,?,?)",
            (task_id, connection_id, event_type, message[:4000]),
        )

    def _task_view(self, task: dict[str, Any]) -> dict[str, Any]:
        task["attachments"] = [
            {key: item[key] for key in (
                "id", "filename", "content_type", "size_bytes", "sha256", "status",
                "teamx_attachment_id", "error_message", "created_at"
            )}
            for item in self._attachments(task["id"])
        ]
        return task

    def _delete_task_files(self, task_id: str) -> None:
        for directory in (
            self.settings.data_dir / "attachments" / task_id,
            self.settings.data_dir / "results" / task_id,
        ):
            if directory.exists():
                import shutil

                shutil.rmtree(directory)

    @staticmethod
    def _reply_root(task: dict[str, Any]) -> str:
        # Reply in the source thread when the incoming message had a root.
        return ""  # root_id is not persisted yet; chat-level reply is the safe default.

    @staticmethod
    def _result_files(issue: dict[str, Any] | None) -> list[dict[str, str]]:
        if not issue:
            return []
        files: list[dict[str, str]] = []
        for key in ("result_files", "attachments", "output_files"):
            for item in issue.get(key) or []:
                if isinstance(item, dict) and item.get("download_url") and item.get("filename"):
                    files.append(item)
        return files


def _safe_result_url(url: str, *, teamx_base_url: str = "") -> bool:
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        if not teamx_base_url:
            return False
        allowed = urlsplit(teamx_base_url)
        if parsed.scheme != allowed.scheme or parsed.hostname.lower() != allowed.hostname.lower():
            return False
        allowed_port = allowed.port or (443 if allowed.scheme == "https" else 80)
        actual_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return actual_port == allowed_port
    except ValueError:
        return False


def _split_text(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    current = ""
    for paragraph in text.split("\n"):
        while len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(paragraph[:max_chars])
            paragraph = paragraph[max_chars:]
        if len(current) + len(paragraph) + 1 > max_chars:
            chunks.append(current)
            current = paragraph
        else:
            current = f"{current}\n{paragraph}" if current else paragraph
    if current:
        chunks.append(current)
    return chunks
