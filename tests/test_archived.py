import pytest
from fastapi.testclient import TestClient

from app import actions, db, main, tracker
from tests.conftest import at, make_cfg


@pytest.fixture
def client(monkeypatch, cfg):
    monkeypatch.setattr(main, "cfg", cfg)
    monkeypatch.setattr(tracker, "state", {"running": False, "progress": 0, "total": 0, "current": None})
    return TestClient(main.app)


@pytest.fixture
def archived(monkeypatch):
    monkeypatch.setenv("TRACKER_MODE", "archived")


def test_dashboard_stays_readable_when_archived(client, archived):
    assert client.get("/").status_code == 200
    assert client.get("/healthz").json() == {"ok": True}
    body = client.get("/api/overview").json()
    assert body["trip"]["archived"] is True
    assert body["status"]["next_run"] is None
    for path in ("/api/sparklines", "/api/searches", "/api/bookings", "/api/slicktrip", "/api/actions",
                 "/api/history?destination_id=tokyo", "/api/alternatives?destination_id=tokyo"):
        assert client.get(path).status_code == 200, path
    assert client.get("/api/assistant").json() == {"enabled": False, "can_manage": False}
    assert client.get("/api/slicktrip").json()["enabled"] is False


def test_overview_is_not_archived_by_default(client):
    assert client.get("/api/overview").json()["trip"]["archived"] is False


def test_config_mode_archived_works_without_the_env_var(monkeypatch):
    monkeypatch.setattr(main, "cfg", make_cfg(mode="archived"))
    c = TestClient(main.app)
    assert c.get("/api/overview").json()["trip"]["archived"] is True
    assert c.post("/api/run").status_code == 403


def test_env_overrides_config_mode(monkeypatch):
    monkeypatch.setattr(main, "cfg", make_cfg(mode="archived"))
    monkeypatch.setenv("TRACKER_MODE", "active")
    assert TestClient(main.app).get("/api/overview").json()["trip"]["archived"] is False


@pytest.mark.parametrize("method,path", [
    ("post", "/api/run"), ("post", "/api/reload"), ("post", "/api/flex/run?destination_id=tokyo"),
    ("post", "/api/slicktrip/refresh"), ("post", "/api/ask"), ("post", "/mcp"), ("post", "/api/import"),
    ("post", "/api/destinations"), ("post", "/api/migrate-config"), ("post", "/api/bookings"),
    ("delete", "/api/bookings/abc"), ("post", "/api/actions/abc/approve"), ("post", "/api/actions/abc/reject"),
])
def test_every_mutating_route_is_refused_when_archived(client, archived, monkeypatch, method, path):
    def boom(*a, **k):
        raise AssertionError("must not run when archived")
    monkeypatch.setattr(tracker, "run_all", boom)
    monkeypatch.setattr(tracker, "run_flex", boom)
    monkeypatch.setattr(main.slicktrip, "refresh", boom)
    r = client.request(method.upper(), path, json={})
    assert r.status_code == 403
    assert "archived" in r.json()["detail"].lower()


def test_archived_mode_writes_nothing(client, archived):
    before = {n: db.db[n].count_documents({}) for n in ("quotes", "runs", "bookings", "actions", "plan_history")}
    client.post("/api/run")
    client.post("/api/bookings", json={"vendor": "x", "total_usd": 5, "cabin": "economy", "travelers": 1,
                                       "legs": [{"origin": "AAA", "destination": "BBB", "date": "2027-01-01"}]})
    after = {n: db.db[n].count_documents({}) for n in before}
    assert before == after


def test_login_endpoints_still_work_when_archived(client, archived, monkeypatch):
    from app import auth
    monkeypatch.setattr(auth, "enabled", lambda: False)
    assert client.post("/api/auth/logout").status_code == 200
    assert client.post("/api/auth/login", json={"password": "x"}).status_code == 404   # login not configured


def test_lifespan_starts_no_scheduler_and_no_refresh_when_archived(monkeypatch, archived, cfg):
    monkeypatch.setattr(main, "cfg", cfg)
    started = []

    def boom(*a, **k):
        started.append(1)
        raise AssertionError("scheduler or refresh started in archived mode")
    monkeypatch.setattr(main.scheduler, "start", boom)
    monkeypatch.setattr(tracker, "run_all", boom)
    monkeypatch.setattr(db, "ensure_indexes", boom)
    with TestClient(main.app) as c:   # runs the lifespan
        assert c.get("/healthz").status_code == 200
        assert c.get("/api/overview").status_code == 200
    assert not started and not main.scheduler.running


def test_lifespan_schedules_when_active(monkeypatch, cfg):
    monkeypatch.setattr(main, "cfg", cfg)
    calls = []
    monkeypatch.setattr(main.scheduler, "start", lambda: calls.append("start"))
    monkeypatch.setattr(main.scheduler, "shutdown", lambda wait=False: calls.append("shutdown"))
    monkeypatch.setattr(main, "schedule_job", lambda run_now: calls.append(("schedule", run_now)))
    with TestClient(main.app):
        pass
    assert calls == ["start", ("schedule", cfg.schedule.run_on_startup), "shutdown"]


def test_existing_data_still_shows_when_archived(client, archived, cfg):
    db.plan_history.insert_one({"run_id": "r", "at": at(1), "destination_id": "tokyo", "type": "rt_side",
                                "total": 1234, "plan_id": "p"})
    actions.record("add_destination", "Added Tokyo", {"id": "tokyo"})
    assert client.get("/api/history?destination_id=tokyo").json()["rt_side"][0]["total"] == 1234
    assert client.get("/api/actions").json()["recent"][0]["summary"] == "Added Tokyo"
