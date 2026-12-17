"""Generate local deployment secrets without printing existing credentials."""
from __future__ import annotations

import argparse
import secrets
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="生成飞书—TeamX 桥接服务的部署密钥")
    parser.add_argument("--output", default=".env", help="输出文件（默认 .env，已存在则拒绝覆盖）")
    parser.add_argument("--public-base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--force", action="store_true", help="明确允许覆盖输出文件")
    args = parser.parse_args()
    path = Path(args.output)
    if path.exists() and not args.force:
        raise SystemExit(f"拒绝覆盖已有文件：{path}；确认后使用 --force")
    content = (
        f"BRIDGE_ENCRYPTION_KEY={secrets.token_hex(32)}\n"
        f"BRIDGE_ADMIN_TOKEN={secrets.token_urlsafe(36)}\n"
        f"BRIDGE_PUBLIC_BASE_URL={args.public_base_url}\n"
        "BRIDGE_DATABASE_URL=sqlite:///./data/bridge.db\n"
        "BRIDGE_DATA_DIR=./data\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    print(f"已生成 {path.resolve()}；请妥善保管，不要提交到 Git 或发送到聊天。")


if __name__ == "__main__":
    main()
