def test_health_reports_app_and_db_up(client):
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"ok": True, "db": "up"}
