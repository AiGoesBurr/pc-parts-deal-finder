from scripts import deploy_edge_cache_worker as deploy


def test_upsert_route_updates_existing_pattern(monkeypatch):
    calls = []

    def fake_request(method, path, token, data=None, content_type="application/json"):
        calls.append((method, path, data))
        if method == "GET":
            return {"success": True, "result": [
                {"id": "route-1", "pattern": "example.test/*",
                 "script": deploy.SCRIPT_NAME},
            ]}
        return {"success": True, "result": {"id": "route-1"}}

    monkeypatch.setattr(deploy, "_request", fake_request)
    result = deploy.upsert_route("token", "zone-1", "example.test")
    assert result["success"] is True
    methods = [method for method, _path, _data in calls]
    assert methods == ["GET", "PUT"]
    assert calls[1][1] == "/zones/zone-1/workers/routes/route-1"
    assert b'"example.test/*"' in calls[1][2]


def test_upsert_route_creates_when_pattern_is_absent(monkeypatch):
    calls = []

    def fake_request(method, path, token, data=None, content_type="application/json"):
        calls.append((method, path))
        if method == "GET":
            return {"success": True, "result": []}
        return {"success": True, "result": {"id": "route-2"}}

    monkeypatch.setattr(deploy, "_request", fake_request)
    result = deploy.upsert_route("token", "zone-1", "example.test", test=True)
    assert result["success"] is True
    assert [method for method, _path in calls] == ["GET", "POST"]
    assert calls[1][1] == "/zones/zone-1/workers/routes"
