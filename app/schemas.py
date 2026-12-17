from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

RouteMode = Literal["agent", "squad"]


def validate_base_url(value: str) -> str:
    from urllib.parse import urlsplit

    value = value.strip().rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("服务地址必须是有效的 HTTP/HTTPS URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("服务地址不能包含账号、密码、查询参数或片段")
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "http" and not loopback:
        raise ValueError("非本机地址必须使用 HTTPS")
    return value


class ConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    teamx_base_url: str
    teamx_token: str = Field(min_length=1)
    teamx_workspace_id: str = Field(min_length=1)
    feishu_app_id: str = Field(min_length=1)
    feishu_app_secret: str = Field(min_length=1)
    feishu_verification_token: str = ""
    feishu_encrypt_key: str = ""
    feishu_bot_open_id: str = ""
    feishu_bot_name: str = "TeamX 助手"
    default_agent_id: str | None = Field(default=None, min_length=1)
    default_agent_name: str = ""
    default_squad_id: str | None = Field(default=None, min_length=1)
    default_squad_name: str = ""
    route_mode: RouteMode = "agent"
    event_type: Literal["webhook", "websocket"] = "websocket"
    allowed_chat_ids: list[str] = Field(default_factory=list)
    allowed_open_ids: list[str] = Field(default_factory=list)
    is_active: bool = True

    @field_validator("teamx_base_url")
    @classmethod
    def check_base_url(cls, value: str) -> str:
        return validate_base_url(value)

    @field_validator("default_agent_id", "default_squad_id")
    @classmethod
    def optional_uuid(cls, value: str | None) -> str | None:
        if value in (None, ""):
            return None
        import uuid

        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise ValueError("TeamX ID 必须是 UUID") from exc


class ConnectionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    teamx_base_url: str | None = None
    teamx_token: str | None = None
    teamx_workspace_id: str | None = None
    feishu_app_id: str | None = None
    feishu_app_secret: str | None = None
    feishu_verification_token: str | None = None
    feishu_encrypt_key: str | None = None
    feishu_bot_open_id: str | None = None
    feishu_bot_name: str | None = None
    event_type: Literal["webhook", "websocket"] | None = None
    default_agent_id: str | None = None
    default_agent_name: str | None = None
    default_squad_id: str | None = None
    default_squad_name: str | None = None
    route_mode: RouteMode | None = None
    allowed_chat_ids: list[str] | None = None
    allowed_open_ids: list[str] | None = None
    is_active: bool | None = None


class ConnectionTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    teamx_base_url: str | None = None
    teamx_token: str | None = None
    teamx_workspace_id: str | None = None
    feishu_bot_open_id: str | None = None
    feishu_app_id: str | None = None
    feishu_app_secret: str | None = None
