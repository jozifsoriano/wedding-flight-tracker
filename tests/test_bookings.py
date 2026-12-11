import pytest
from fastapi.testclient import TestClient

from app import bookings, db, main, slicktrip, tracker
from app.config import TrackedSearch
from app.searches import build_searches
from tests.conftest import at, make_cfg


@pytest.fixture
def client(monkeypatch, cfg):
    monkeypatch.setattr(main, "cfg", cfg)
    monkeypatch.setattr(tracker, "state", {"running": False, "progress": 0, "total": 0, "current": None})
    return TestClient(main.app)


BOOKING = {
    "vendor": "Example Travel", "total_usd": 4200.5, "cabin": "business", "travelers": 2, "status": "booked",
    "booked_at": "2026-12-01", "confirmation": "ABC123", "notes": "paid by card",
    "legs": [
        {"origin": "dfw", "destination": "dad", "date": "2027-03-05", "flight_number": "xx 12", "airline": "Example Air"},
        {"origin": "DAD", "destination": "DFW", "date": "2027-03-19", "flight_number": "XX13"},
    ],
}


def test_create_list_and_delete(client):
    assert client.get("/api/bookings").json() == {
        "bookings": [], "currency": "USD", "totals": {"spent_usd": 0, "count": 0, "spent_count": 0}}
    r = client.post("/api/bookings", json=BOOKING)
    assert r.status_code == 201
    created = r.json()
    assert created["id"] and created["vendor"] == "Example Travel" and created["total_usd"] == 4200.5
    assert created["legs"][0]["origin"] == "DFW" and created["legs"][0]["flight_number"] == "XX 12"
    assert created["legs"][1]["airline"] is None and created["booked_at"] == "2026-12-01"

    listing = client.get("/api/bookings").json()
    assert [b["id"] for b in listing["bookings"]] == [created["id"]]
    assert listing["totals"] == {"spent_usd": 4200.5, "count": 1, "spent_count": 1}
    assert db.bookings.count_documents({}) == 1

    assert client.delete(f"/api/bookings/{created['id']}").json() == {"removed": created["id"]}
    assert client.get("/api/bookings").json()["bookings"] == []
    assert client.delete(f"/api/bookings/{created['id']}").status_code == 404


def test_cancelled_and_planned_bookings_are_not_counted_as_spent(client):
    for status, total in (("booked", 1000), ("flown", 500), ("planned", 700), ("cancelled", 900)):
        assert client.post("/api/bookings", json={**BOOKING, "status": status, "total_usd": total}).status_code == 201
    totals = client.get("/api/bookings").json()["totals"]
    assert totals == {"spent_usd": 1500, "count": 4, "spent_count": 2}


@pytest.mark.parametrize("change", [
    {"vendor": "  "}, {"total_usd": 0}, {"total_usd": -5}, {"cabin": "lie-flat"}, {"travelers": 0},
    {"travelers": 10}, {"status": "lost"}, {"legs": []}, {"booked_at": "yesterday"},
    {"legs": [{"origin": "DFW", "destination": "DAD", "date": "2027-13-40"}]},
    {"legs": [{"origin": "D", "destination": "DAD", "date": "2027-03-05"}]},
])
def test_invalid_bookings_are_rejected(client, change):
    assert client.post("/api/bookings", json={**BOOKING, **change}).status_code == 422
    assert db.bookings.count_documents({}) == 0


def test_status_defaults_to_booked_and_notes_are_optional(client):
    minimal = {"vendor": "Airline", "total_usd": 800, "cabin": "economy", "travelers": 1,
               "legs": [{"origin": "JFK", "destination": "LIS", "date": "2027-05-01"}]}
    created = client.post("/api/bookings", json=minimal).json()
    assert created["status"] == "booked" and created["notes"] == "" and created["confirmation"] == ""
    assert created["booked_at"] is None


def test_booking_limit(client, monkeypatch):
    monkeypatch.setattr(bookings, "MAX_BOOKINGS", 1)
    assert client.post("/api/bookings", json=BOOKING).status_code == 201
    assert client.post("/api/bookings", json=BOOKING).status_code == 409


def test_booked_cost_is_compared_with_the_best_plan(client, cfg):
    for s in build_searches(cfg):   # every search costs 1000 -> the cheapest complete plan is the DAD baseline
        db.quotes.insert_one({**s.to_doc(), "min_price": 1000, "fetched_at": at(1), "offers": []})
    client.post("/api/bookings", json={**BOOKING, "total_usd": 5000, "travelers": 4})
    cmp = client.get("/api/bookings").json()["bookings"][0]["comparison"]
    assert cmp["source"] == "plan" and cmp["comparable"] is False
    best = main._best_trips()[0]["total"]            # priced for the config's party of 2, scaled to 4 travelers
    assert cmp["best_tracked_usd"] == best * 2
    assert cmp["delta_usd"] == round(5000 - best * 2, 2)


def test_comparison_prefers_a_matching_slicktrip_search(monkeypatch):
    searches = [
        {"name": "other route", "cabin": "business", "travelers": 2, "total": 100,
         "legs": [{"origin": "AAA", "destination": "BBB"}]},
        {"name": "DFW-DAD RT", "cabin": "business", "travelers": 2, "total": 6000,
         "legs": [{"origin": "DFW", "destination": "DAD"}, {"origin": "DAD", "destination": "DFW"}]},
        {"name": "wrong cabin", "cabin": "economy", "travelers": 2, "total": 10,
         "legs": [{"origin": "DFW", "destination": "DAD"}, {"origin": "DAD", "destination": "DFW"}]},
    ]
    booking = {"travelers": 2, "cabin": "business", "total_usd": 7000.0,
               "legs": [{"origin": "DFW", "destination": "DAD"}, {"origin": "DAD", "destination": "DFW"}]}
    out = bookings.compare(booking, searches, None, 2)
    assert out == {"source": "slicktrip", "label": "DFW-DAD RT", "comparable": True,
                   "best_tracked_usd": 6000.0, "delta_usd": 1000.0}
    # a different party size scales the per-traveler price
    assert bookings.compare({**booking, "travelers": 1}, searches, None, 2)["best_tracked_usd"] == 3000.0
    assert bookings.compare(booking, [], None, 2) is None


def test_endpoint_uses_slicktrip_prices(client, cfg, monkeypatch):
    search = TrackedSearch.model_validate({
        "id": "rt", "name": "JFK-LIS", "shape": "round-trip", "cabin": "economy", "travelers": 2,
        "legs": [{"origin": "JFK", "destination": "LIS", "date": "2027-05-01"},
                 {"origin": "LIS", "destination": "JFK", "date": "2027-05-10"}]})
    monkeypatch.setattr(main, "cfg", make_cfg(tracked_searches=[search.model_dump()]))
    slicktrip.store(search, "ok", total_usd=1200.0)
    client.post("/api/bookings", json={
        "vendor": "Airline", "total_usd": 1500, "cabin": "economy", "travelers": 2,
        "legs": [{"origin": "JFK", "destination": "LIS", "date": "2027-05-01"},
                 {"origin": "LIS", "destination": "JFK", "date": "2027-05-10"}]})
    cmp = client.get("/api/bookings").json()["bookings"][0]["comparison"]
    assert cmp["source"] == "slicktrip" and cmp["comparable"] is True
    assert cmp["best_tracked_usd"] == 1200.0 and cmp["delta_usd"] == 300.0


def test_comparison_is_null_without_any_price(client):
    client.post("/api/bookings", json=BOOKING)
    assert client.get("/api/bookings").json()["bookings"][0]["comparison"] is None


def test_bookings_require_login_when_auth_is_on(client, monkeypatch):
    from app import auth
    monkeypatch.setattr(auth, "enabled", lambda: True)
    assert client.get("/api/bookings").status_code == 401
    assert client.post("/api/bookings", json=BOOKING).status_code == 401
    assert client.delete("/api/bookings/x").status_code == 401
