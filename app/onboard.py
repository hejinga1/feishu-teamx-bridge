"""Cross-platform local installation and diagnostics for digital employees.

This module intentionally never prints secrets. It creates local configuration
once, starts a detached service, and reports only non-sensitive status.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = ROOT / "data"
PID_FILE = RUNTIME_DIR / "bridge.pid"
LOG_FILE = RUNTIME_DIR / "bridge.log"
ENV_FILE = ROOT / ".env"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080


class OnboardError(RuntimeError):
    pass


def _python_info() -> dict[str, object]:
    return {
        "executable": sys.executable,
        "version": platform.python_version(),
        "supported": sys.version_info >= (3, 12),
        "platform": platform.system(),
        "in_venv": sys.prefix != getattr(sys, "base_prefix", sys.prefix),
    }


def _venv_python() -> Path:
    if os.name == "nt":
        candidates = [ROOT / ".venv" / "Scripts" / "python.exe"]
    else:
        candidates = [ROOT / ".venv" / "bin" / "python"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise OnboardError("虚拟环境不存在，请先执行 install")


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _read_health(host: str, port: int) -> dict[str, object] | None:
    url = f"http://{host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
        return payload if isinstance(payload, dict) else {"raw": payload}
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _env_status() -> dict[str, object]:
    status: dict[str, object] = {"exists": ENV_FILE.is_file()}
    if not ENV_FILE.is_file():
        return status
    present: set[str] = set()
    malformed = False
    try:
        for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                malformed = True
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("BRIDGE_") and value.strip():
                present.add(key)
    except OSError:
        status["readable"] = False
        return status
    status.update(
        {
            "readable": True,
            "malformed_lines": malformed,
            "encryption_key_configured": "BRIDGE_ENCRYPTION_KEY" in present,
            "admin_token_configured": "BRIDGE_ADMIN_TOKEN" in present,
            "database_configured": "BRIDGE_DATABASE_URL" in present,
        }
    )
    return status


def doctor(port: int = DEFAULT_PORT) -> dict[str, object]:
    python = _python_info()
    venv_exists = (
        (ROOT / ".venv" / "Scripts" / "python.exe").is_file()
        if os.name == "nt"
        else (ROOT / ".venv" / "bin" / "python").is_file()
    )
    checks = {
        "python_supported": bool(python["supported"]),
        "project_root_writable": os.access(ROOT, os.W_OK),
        "venv_exists": venv_exists,
        "env_exists": ENV_FILE.is_file(),
        "port_available": not _port_open(DEFAULT_HOST, port),
        "health": _read_health(DEFAULT_HOST, port),
    }
    return {
        "project_root": str(ROOT),
        "python": python,
        "checks": checks,
        "runtime": {
            "pid_file": str(PID_FILE),
            "log_file": str(LOG_FILE),
            "database_dir_writable": RUNTIME_DIR.exists() and os.access(RUNTIME_DIR, os.W_OK),
        },
        "docker_available": shutil.which("docker") is not None,
        "notes": [
            "密钥只报告是否配置，不输出内容。",
            "健康检查仅访问本机回环地址。",
        ],
    }


def _run_install(python: Path, args: list[str]) -> None:
    result = subprocess.run(
        [str(python), "-m", "pip", "install", *args],
        cwd=ROOT,
        check=False,
    )
    if result.returncode:
        raise OnboardError(f"依赖安装失败（退出码 {result.returncode}）")


def install(port: int = DEFAULT_PORT) -> dict[str, object]:
    if not _python_info()["supported"]:
        raise OnboardError("需要 Python 3.12 或更高版本")
    venv_dir = ROOT / ".venv"
    if os.name == "nt":
        python = venv_dir / "Scripts" / "python.exe"
    else:
        python = venv_dir / "bin" / "python"
    created_venv = False
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], cwd=ROOT, check=True)
        created_venv = True
    _run_install(python, ["--upgrade", "pip"])
    _run_install(python, ["-r", str(ROOT / "requirements.txt")])
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    env_created = False
    if not ENV_FILE.exists():
        content = (
            f"BRIDGE_ENCRYPTION_KEY={secrets.token_hex(32)}\n"
            f"BRIDGE_ADMIN_TOKEN={secrets.token_urlsafe(36)}\n"
            f"BRIDGE_PUBLIC_BASE_URL=http://{DEFAULT_HOST}:{port}\n"
            "BRIDGE_DATABASE_URL=sqlite:///./data/bridge.db\n"
            "BRIDGE_DATA_DIR=./data\n"
        )
        # Create exclusively so a concurrent installer cannot overwrite user input.
        with ENV_FILE.open("x", encoding="utf-8") as handle:
            handle.write(content)
        try:
            ENV_FILE.chmod(0o600)
        except OSError:
            pass
        env_created = True
    return {
        "installed": True,
        "venv_created": created_venv,
        "env_created": env_created,
        "env_preserved": not env_created,
        "env_file": str(ENV_FILE),
        "admin_page": f"http://{DEFAULT_HOST}:{port}/admin/",
        "secret_notice": "管理令牌在 .env 的 BRIDGE_ADMIN_TOKEN 中，请在本机浏览器使用，不要发送到聊天。",
    }


def _load_local_env() -> dict[str, str]:
    # Used only to launch the service; values are never printed or returned.
    values: dict[str, str] = {}
    if ENV_FILE.is_file():
        for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _service_command(port: int = DEFAULT_PORT) -> list[str]:
    python = _venv_python()
    return [
        str(python), "-m", "uvicorn", "app.main:create_app", "--factory",
        "--host", DEFAULT_HOST, "--port", str(port),
    ]


def start(background: bool = False, port: int = DEFAULT_PORT) -> dict[str, object]:
    if not ENV_FILE.is_file():
        raise OnboardError("尚未安装或未找到 .env，请先执行 install")
    existing_pid = _read_pid()
    if existing_pid and _pid_alive(existing_pid):
        return {"started": False, "already_running": True, "pid": existing_pid}
    if _port_open(DEFAULT_HOST, port):
        raise OnboardError(f"端口 {port} 已被其他进程占用，不启动第二个实例")
    env = os.environ.copy()
    env.update(_load_local_env())
    env["PYTHONPATH"] = str(ROOT)
    if background:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("ab") as log:
            process = subprocess.Popen(
                _service_command(port), cwd=ROOT, env=env,
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=(os.name != "nt"),
                creationflags=subprocess.DETACHED_PROCESS if os.name == "nt" else 0,
            )
        PID_FILE.write_text(str(process.pid), encoding="ascii")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            health = _read_health(DEFAULT_HOST, port)
            if health and health.get("status") == "ok":
                return {"started": True, "already_running": False, "pid": process.pid, "health": health}
            if process.poll() is not None:
                break
            time.sleep(0.25)
        return {
            "started": False, "pid": process.pid,
            "error": "服务未在 15 秒内通过健康检查，请查看 data/bridge.log（不要分享含敏感信息的日志）。",
        }
    result = subprocess.run(_service_command(port), cwd=ROOT, env=env, check=False)
    return {"started": result.returncode == 0, "exit_code": result.returncode}


def status(port: int = DEFAULT_PORT) -> dict[str, object]:
    pid = _read_pid()
    return {
        "pid": pid,
        "pid_alive": bool(pid and _pid_alive(pid)),
        "health": _read_health(DEFAULT_HOST, port),
        "admin_page": f"http://{DEFAULT_HOST}:{port}/admin/",
        "env": _env_status(),
    }


def stop(port: int = DEFAULT_PORT) -> dict[str, object]:
    pid = _read_pid()
    if not pid:
        return {"stopped": False, "reason": "没有本项目 PID 记录"}
    if not _pid_alive(pid):
        PID_FILE.unlink(missing_ok=True)
        return {"stopped": False, "reason": "记录的进程已不存在"}
    if _read_health(DEFAULT_HOST, port) is None:
        return {
            "stopped": False,
            "pid": pid,
            "reason": "PID 存在但本机桥接服务未通过健康检查，可能 PID 已被其他进程复用；为防误杀不自动停止",
        }
    os.kill(pid, 15)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            PID_FILE.unlink(missing_ok=True)
            return {"stopped": True, "pid": pid}
        time.sleep(0.2)
    return {"stopped": False, "pid": pid, "reason": "已发送终止信号，但进程仍在运行；请人工确认"}


def _read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        return str(pid) in (result.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="飞书—TeamX 桥接服务安装与诊断")
    parser.add_argument("command", choices=["doctor", "install", "start", "status", "stop"])
    parser.add_argument("--background", action="store_true", help="start 以后台方式运行")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            result = doctor(args.port)
        elif args.command == "install":
            result = install(args.port)
        elif args.command == "start":
            result = start(args.background, args.port)
        elif args.command == "status":
            result = status(args.port)
        else:
            result = stop(args.port)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OnboardError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
