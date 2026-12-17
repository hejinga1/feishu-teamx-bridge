

async def test_create_app_and_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_admin_page_available_without_token(client):
    response = await client.get("/admin/")
    assert response.status_code == 200
    assert "飞书—TeamX" in response.text
