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


def test_stop_requests_authenticated_graceful_shutdown(sandbox, monkeypatch):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    (sandbox / ".env").write_text("BRIDGE_ADMIN_TOKEN=local-secret\n")
    seen = {}
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: {"status": "ok"})
    monkeypatch.setattr(onboard.time, "sleep", lambda seconds: None)

    def fake_request(host, port, token, timeout=3):
        seen.update(host=host, port=port, token=token, timeout=timeout)
        return 202

    monkeypatch.setattr(onboard, "_request_shutdown", fake_request, raising=False)
    alive = iter([True, False])
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: next(alive))
    result = onboard.stop(port=18087)
    assert result["stopped"] is True
    assert result["method"] == "graceful"
    assert seen == {
        "host": "127.0.0.1", "port": 18087,
        "token": "local-secret", "timeout": 100.2,
    }
    assert "local-secret" not in json.dumps(result)


def test_stop_reports_incomplete_drain_without_killing(sandbox, monkeypatch):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    (sandbox / ".env").write_text("BRIDGE_ADMIN_TOKEN=local-secret\n")
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: {"status": "ok"})
    monkeypatch.setattr(onboard, "_request_shutdown", lambda *args, **kwargs: 409, raising=False)
    monkeypatch.setattr(
        onboard.os, "kill", lambda *args: pytest.fail("排空未完成时不得发送终止信号")
    )

    result = onboard.stop(port=18087)

    assert result["stopped"] is False
    assert result["method"] == "graceful"
    assert "尚未处理完" in result["reason"]


def test_stop_refuses_authentication_failure_without_killing(sandbox, monkeypatch):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    (sandbox / ".env").write_text("BRIDGE_ADMIN_TOKEN=local-secret\n")
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: {"status": "ok"})
    monkeypatch.setattr(onboard, "_request_shutdown", lambda *args, **kwargs: 401, raising=False)
    monkeypatch.setattr(
        onboard.os, "kill", lambda *args: pytest.fail("认证失败时不得强制停止服务")
    )
    result = onboard.stop(port=18087)
    assert result["stopped"] is False
    assert "认证" in result["reason"]


def test_stop_falls_back_to_signal_for_legacy_service(sandbox, monkeypatch):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    (sandbox / ".env").write_text("BRIDGE_ADMIN_TOKEN=local-secret\n")
    sent = []
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: {"status": "ok"})
    monkeypatch.setattr(onboard, "_request_shutdown", lambda *args, **kwargs: 404, raising=False)
    monkeypatch.setattr(onboard.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(onboard.time, "sleep", lambda seconds: None)
    alive = iter([True, False])
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: next(alive))
    result = onboard.stop(port=18087)
    assert result["stopped"] is True
    assert result["method"] == "legacy_signal"
    assert sent == [(12345, 15)]


def test_stop_does_not_force_kill_after_graceful_timeout(sandbox, monkeypatch):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    (sandbox / ".env").write_text("BRIDGE_ADMIN_TOKEN=local-secret\n")
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: {"status": "ok"})
    monkeypatch.setattr(onboard, "_request_shutdown", lambda *args, **kwargs: 202, raising=False)
    monkeypatch.setattr(
        onboard.os, "kill", lambda *args: pytest.fail("优雅关机超时后不得强杀服务")
    )
    result = onboard.stop(port=18087, timeout=0)
    assert result["stopped"] is False
    assert "超时" in result["reason"]


def test_stop_command_returns_nonzero_when_drain_is_incomplete(sandbox, monkeypatch, capsys):
    (sandbox / "data" / "bridge.pid").write_text("12345")
    (sandbox / ".env").write_text("BRIDGE_ADMIN_TOKEN=local-secret\n")
    monkeypatch.setattr(onboard, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(onboard, "_read_health", lambda host, port: {"status": "ok"})
    monkeypatch.setattr(onboard, "_request_shutdown", lambda *args, **kwargs: 409)

    exit_code = onboard.main(["stop"])

    assert exit_code == 1
    output = json.loads(capsys.readouterr().out)
    assert output["stopped"] is False
    assert "尚未处理完" in output["reason"]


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
