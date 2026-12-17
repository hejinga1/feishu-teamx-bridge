

async def test_shutdown_endpoint_requires_auth_and_loopback(client, app, settings):
    import httpx

    shutdown = {"called": 0}

    def request_shutdown():
        shutdown["called"] += 1

    app.state.shutdown_callback = request_shutdown
    transport = httpx.ASGITransport(app=app, client=("203.0.113.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as remote:
        denied = await remote.post(
            "/admin/api/shutdown",
            headers={"Authorization": f"Bearer {settings.admin_token}"},
        )
        assert denied.status_code == 403
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as anonymous:
        denied = await anonymous.post("/admin/api/shutdown")
        assert denied.status_code == 401
    response = await client.post("/admin/api/shutdown")
    assert response.status_code == 202
    assert response.json()["shutdown_requested"] is True
    assert shutdown["called"] == 1


async def test_shutdown_endpoint_reports_incomplete_drain_without_exiting(client, app, settings):
    shutdown = {"called": 0}

    def request_shutdown():
        shutdown["called"] += 1

    calls = 0

    async def incomplete_stop():
        nonlocal calls
        calls += 1
        return calls >= 2

    app.state.shutdown_callback = request_shutdown
    app.state.feishu.stop = incomplete_stop

    response = await client.post("/admin/api/shutdown")

    assert response.status_code == 409
    assert response.json()["detail"] == "飞书消息尚未处理完，服务保持运行；请稍后重试停止"
    assert shutdown["called"] == 0


async def test_shutdown_endpoint_reports_unavailable_without_server(client):
    response = await client.post("/admin/api/shutdown")
    assert response.status_code == 503


async def test_lifespan_waits_until_feishu_drain_succeeds(settings, monkeypatch):
    from app.feishu_manager import FeishuConnectionManager
    from app.main import create_app

    calls = 0

    async def fake_stop(self):
        nonlocal calls
        calls += 1
        return calls >= 2

    monkeypatch.setattr(FeishuConnectionManager, "stop", fake_stop)
    app = create_app(settings, start_worker=False, start_feishu=False)

    async with app.router.lifespan_context(app):
        pass

    assert calls == 2


async def test_create_app_and_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_admin_page_available_without_token(client):
    response = await client.get("/admin/")
    assert response.status_code == 200
    assert "飞书—TeamX" in response.text
