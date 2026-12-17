import json
import sys
from pathlib import Path
from types import SimpleNamespace

from app import server


def test_reload_is_safely_disabled_for_long_connection(monkeypatch):
    captured = {}

    class FakeServer:
        def __init__(self, config):
            captured["config"] = config

        def run(self):
            captured["ran"] = True

    monkeypatch.setattr(sys, "argv", ["app.server", "--reload", "--port", "8099"])
    monkeypatch.setattr(server.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(server.multiprocessing, "freeze_support", lambda: None)
    server.main()
    assert captured["ran"] is True
    assert captured["config"].host == "127.0.0.1"
    assert captured["config"].port == 8099
    assert captured["config"].reload is False


def test_server_wires_controlled_shutdown_to_uvicorn(monkeypatch):
    servers = []
    apps = []

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            servers.append(self)

        def run(self):
            fake_run(self)

    def fake_run(self):
        apps.append(self.config.app())
        apps[-1].state.shutdown_callback()
        assert self.should_exit is True

    monkeypatch.setattr(server.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(server, "create_app", lambda: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(sys, "argv", ["app.server", "--host", "127.0.0.1", "--port", "8099"])
    monkeypatch.setattr(server.multiprocessing, "freeze_support", lambda: None)
    server.main()
    assert len(servers) == 1


def test_dockerfile_defaults_to_loopback_bind():
    root = Path(__file__).resolve().parents[1]
    command = json.loads(next(
        line.removeprefix("CMD ") for line in (root / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.startswith("CMD ")
    ))
    assert command[command.index("--host") + 1] == "127.0.0.1"
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"127.0.0.1:8080:8080"' in compose
    assert 'command: ["python", "-m", "app.server", "--host", "0.0.0.0", "--port", "8080"]' in compose
