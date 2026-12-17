from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import onboard


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "requirements.txt").write_text("", encoding="utf-8")
    (root / "data").mkdir()
    monkeypatch.setattr(onboard, "ROOT", root)
    monkeypatch.setattr(onboard, "RUNTIME_DIR", root / "data")
    monkeypatch.setattr(onboard, "PID_FILE", root / "data" / "bridge.pid")
    monkeypatch.setattr(onboard, "LOG_FILE", root / "data" / "bridge.log")
    monkeypatch.setattr(onboard, "ENV_FILE", root / ".env")
    monkeypatch.setattr(onboard, "_python_info", lambda: {
        "executable": "python", "version": "3.12.0", "supported": True,
        "platform": "Test", "in_venv": False,
    })
    return root


def test_doctor_hides_secrets_and_checks_paths(sandbox):
    (sandbox / ".env").write_text(
        "BRIDGE_ENCRYPTION_KEY=super-secret-key\nBRIDGE_ADMIN_TOKEN=admin-secret\n",
        encoding="utf-8",
    )
    result = onboard.doctor()
    serialized = json.dumps(result)
    assert "super-secret-key" not in serialized
    assert "admin-secret" not in serialized
    assert result["checks"]["env_exists"] is True


def test_doctor_reports_env_presence_without_values(sandbox):
    (sandbox / ".env").write_text(
        "BRIDGE_ENCRYPTION_KEY=abc\nBRIDGE_ADMIN_TOKEN=def\n", encoding="utf-8"
    )
    env = onboard._env_status()
    assert env["encryption_key_configured"] is True
    assert env["admin_token_configured"] is True
    assert "abc" not in json.dumps(env)
    assert "def" not in json.dumps(env)


def test_install_creates_env_once_and_preserves_user_changes(sandbox, monkeypatch):
    monkeypatch.setattr(onboard, "_run_install", lambda *args: None)
    monkeypatch.setattr(
        onboard.subprocess, "run", lambda *args, **kwargs: type("R", (), {"returncode": 0})()
    )
    # Simulate successful venv creation.
    python = sandbox / ".venv" / ("Scripts/python.exe" if onboard.os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    first = onboard.install()
    assert first["env_created"] is True
    original = (sandbox / ".env").read_text(encoding="utf-8")
    assert "BRIDGE_ENCRYPTION_KEY=" in original
    assert "BRIDGE_ADMIN_TOKEN=" in original
    (sandbox / ".env").write_text(original + "BRIDGE_LOG_LEVEL=DEBUG\n", encoding="utf-8")
    second = onboard.install()
    assert second["env_created"] is False
    assert second["env_preserved"] is True
    assert "BRIDGE_LOG_LEVEL=DEBUG" in (sandbox / ".env").read_text(encoding="utf-8")


def test_start_refuses_occupied_port(sandbox, monkeypatch):
    (sandbox / ".env").write_text("BRIDGE_ENCRYPTION_KEY=x\nBRIDGE_ADMIN_TOKEN=y\n")
    monkeypatch.setattr(onboard, "_port_open", lambda host, port: True)
    with pytest.raises(onboard.OnboardError, match="端口"):
        onboard.start(background=True)


def test_stop_refuses_unhealthy_pid(sandbox, monkeypatch):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: None)
    result = onboard.stop(port=18087)
    assert result["stopped"] is False
    assert "PID" in result["reason"]


def test_start_foreground_executes_service(sandbox, monkeypatch):
    (sandbox / ".env").write_text("BRIDGE_ENCRYPTION_KEY=x\nBRIDGE_ADMIN_TOKEN=y\n")
    python = sandbox / ".venv" / ("Scripts/python.exe" if onboard.os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("")
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["cwd"] = kwargs["cwd"]
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(onboard.subprocess, "run", fake_run)
    result = onboard.start(background=False, port=9099)
    assert result == {"started": True, "exit_code": 0}
    assert "9099" in seen["command"]
    assert seen["cwd"] == sandbox
