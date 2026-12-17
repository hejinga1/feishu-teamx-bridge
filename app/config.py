"""Environment-backed service configuration."""
from __future__ import annotations

import json
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", env_prefix="BRIDGE_", extra="ignore"
    )
    environment: str = "production"

    database_url: str = "sqlite:///./data/bridge.db"
    data_dir: Path = Path("./data")
    encryption_key: str = ""
    admin_token: str = ""
    public_base_url: str = "http://127.0.0.1:8080"
    worker_poll_seconds: float = 2.0
    max_attachment_mb: int = 100
    max_attachments: int = 10
    allowed_attachment_suffixes: str = (
        ".step,.stp,.igs,.iges,.inp,.odb,.cae,.zip,.txt,.md,.csv,.json,"
        ".png,.jpg,.jpeg,.pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx"
    )
    feishu_base_url: str = "https://open.feishu.cn"
    feishu_reconnect_interval_seconds: float = 2.0
    feishu_reconnect_max_seconds: float = 30.0
    request_timeout_seconds: float = 30.0
    log_level: str = "INFO"

    @field_validator(
        "worker_poll_seconds",
        "request_timeout_seconds",
        "feishu_reconnect_interval_seconds",
        "feishu_reconnect_max_seconds",
    )
    @classmethod
    def positive_seconds(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("must be positive")
        return value

    @field_validator("max_attachment_mb", "max_attachments")
    @classmethod
    def positive_limit(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be positive")
        return value

    @property
    def max_attachment_bytes(self) -> int:
        return self.max_attachment_mb * 1024 * 1024

    @property
    def attachment_suffixes(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.allowed_attachment_suffixes.split(",")
            if item.strip()
        }

    @property
    def encryption_key_bytes(self) -> bytes:
        if not self.encryption_key:
            if self.environment == "production":
                raise ValueError("生产环境必须配置 BRIDGE_ENCRYPTION_KEY，禁止自动生成临时密钥")
            return secrets.token_bytes(32)
        raw = self.encryption_key.strip()
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, list) and len(decoded) == 32:
                return bytes(decoded)
        except (ValueError, TypeError):
            pass
        key = bytes.fromhex(raw)
        if len(key) != 32:
            raise ValueError("BRIDGE_ENCRYPTION_KEY must be 64 hexadecimal characters")
        return key


@lru_cache
def get_settings() -> Settings:
    return Settings()
