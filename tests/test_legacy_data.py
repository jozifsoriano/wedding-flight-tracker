"""Mongo documents and ids written by the wedding-specific version must stay readable."""
import pytest
from fastapi.testclient import TestClient

from app import actions, db, main, slicktrip, tracker
from app.config import TrackedSearch
from app.plans import compute_plans
from app.searches import build_searches
from tests.conftest import at, make_cfg, priced, quote


@pytest.fixture
def client(monkeypatch, cfg):
    monkeypatch.setattr(main, "cfg", cfg)
    monkeypatch.setattr(tracker, "state", {"running": False, "progress": 0, "total": 0, "current": None})
    return TestClient(main.app)


def seed_legacy_history():
    db.plan_history.insert_many([
        {"run_id": "r1", "at": at(1), "destination_id": "wedding-only", "type": "wedding", "total": 1000, "plan_id": "x"},
        {"run_id": "r1", "at": at(1), "destination_id": "tokyo", "type": "rt_side", "total": 2000, "plan_id": "y"},
        {"run_id": "r2", "at": at(2), "destination_id": "primary-only", "type": "primary_only", "total": 900, "plan_id": "z"},
    ])


def test_history_merges_old_and_new_baseline_rows(client):
    seed_legacy_history()
    for destination_id in ("primary-only", "wedding-only"):   # the old id is still accepted
        series = client.get("/api/history", params={"destination_id": destination_id}).json()
        assert list(series) == ["primary_only"]
        assert [p["total"] for p in series["primary_only"]] == [1000, 900]
    assert list(client.get("/api/history", params={"destination_id": "tokyo"}).json()) == ["rt_side"]


def test_sparklines_use_the_new_baseline_id(client):
    seed_legacy_history()
    sp = client.get("/api/sparklines").json()
    assert set(sp) == {"primary-only", "tokyo"}
    assert [p["total"] for p in sp["primary-only"]] == [1000, 900]


def test_alternatives_accepts_the_old_baseline_id(client):
    assert client.get("/api/alternatives", params={"destination_id": "wedding-only"}).status_code == 200
    assert client.get("/api/alternatives", params={"destination_id": "nope"}).status_code == 404


def test_old_quotes_with_old_kinds_still_price_plans(client, cfg):
    """Quotes are matched by search key, not kind, so documents stored as 'honeymoon_ow' still count."""
    for s in build_searches(cfg):
        kind = s.kind.replace("side_", "honeymoon_")
        db.quotes.insert_one({**s.to_doc(), "kind": kind, "min_price": 100, "fetched_at": at(1), "offers": []})
    assert any(d["kind"].startswith("honeymoon_") for d in db.quotes.find())
    plans = compute_plans(cfg, db.latest_quotes({s.key for s in build_searches(cfg)}))
    assert all(p["total"] is not None for p in plans)
    rows = client.get("/api/searches").json()
    assert rows and all(r["last"] and r["last"]["min_price"] == 100 for r in rows)


def test_new_low_alert_compares_with_old_baseline_history(monkeypatch, cfg):
    """A baseline plan at 1010 is only a 1% drop against the old 'wedding-only' row, so no alert fires."""
    sent = []
    monkeypatch.setattr(tracker, "notify", lambda *a, **k: sent.append(a))
    db.plan_history.insert_one({"run_id": "old", "at": at(1), "destination_id": "wedding-only",
                                "type": "wedding", "total": 1010, "plan_id": "x"})
    searches = build_searches(cfg)
    for s in searches:
        db.quotes.insert_one({**s.to_doc(), "min_price": 100, "fetched_at": at(2), "offers": []})
    plans = compute_plans(cfg, db.latest_quotes({s.key for s in searches}))
    base = next(p for p in plans if p["type"] == "primary_only")
    db.plan_history.update_one({"run_id": "old"}, {"$set": {"total": base["total"] + 1}})   # <3% above
    tracker._record_plans(cfg, "new")
    assert not [a for a in sent if "Primary destination only" in a[0]]


def test_old_slicktrip_prices_and_actions_stay_readable(client, monkeypatch):
    search = TrackedSearch.model_validate({
        "id": "dfw-dad-ow", "name": "old", "shape": "one-way", "legs": [{"origin": "DFW", "destination": "DAD", "date": "2027-03-05"}]})
    monkeypatch.setattr(main, "cfg", make_cfg(tracked_searches=[search.model_dump()]))
    db.slicktrip_prices.insert_one({
        "_id": "a", "search_id": "dfw-dad-ow", "source": "slicktrip", "fetched_at": at(1), "status": "ok",
        "shape": "one-way", "cabin": "business", "travelers": 2, "currency": "USD", "price_scope": "total",
        "legs": [], "total_usd": 4000.0, "url": None, "note": "", "error": None, "flags": []})
    assert slicktrip.summarize(search)["total"] == 4000.0
    db.actions.insert_one({"_id": "z", "kind": "add_destination", "summary": "Added Seoul", "payload": {"id": "seoul"},
                           "status": "applied", "created_at": at(1)})
    assert actions.list_recent()["recent"][0]["summary"] == "Added Seoul"
    assert client.get("/api/slicktrip").status_code == 200


def test_plan_ids_and_types_use_the_new_names(cfg):
    plans = compute_plans(cfg, priced(build_searches(cfg)))
    base = next(p for p in plans if p["type"] == "primary_only")
    assert base["destination_id"] == "primary-only" and base["id"].startswith("primary_only:none:")
    assert "entry_airport" in base and "gateway" not in base
