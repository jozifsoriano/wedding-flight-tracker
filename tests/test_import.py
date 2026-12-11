import json

import pytest
import yaml

from app import auth, db, importer, main
from tests.test_api import client  # noqa: F401

SEOUL = {"name": "Seoul", "country": "South Korea", "airports": "ICN;GMP",
         "start_date": "2027-03-15", "end_date": "2027-03-19", "extended_stay": False}
BANGKOK = {"name": "Bangkok", "country": "Thailand", "airports": ["BKK"],
           "start_date": "2027-03-15", "end_date": "2027-03-21"}
ROUND_TRIP = {"name": "Dallas to Da Nang", "shape": "round-trip", "cabin": "business", "travelers": 2, "legs": [
    {"origin": "DFW", "destination": "DAD", "date": "2027-03-05"},
    {"origin": "DAD", "destination": "DFW", "date": "2027-03-25"}]}

DEST_CSV = """name,country,airports,start_date,end_date,extended_stay
Seoul,South Korea,ICN;GMP,2027-03-15,2027-03-19,false
"Osaka",Japan,"KIX,ITM",2027-03-15,2027-03-20,
"""
SEARCH_CSV = """search_id,name,shape,cabin,travelers,origin,destination,date,note
open-jaw,Open jaw Tokyo,multi-city,business,2,DFW,DAD,2027-03-05,from chat
open-jaw,,,,,TYOA,DFW,2027-03-19,
rt,Quick RT,round-trip,economy,1,DFW,HND,2027-04-01,
rt,,,,,HND,DFW,2027-04-10,
"""


@pytest.fixture
def imp(client, monkeypatch, cfg, tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(cfg.model_dump(), sort_keys=False))
    monkeypatch.setattr(main, "CONFIG_PATH", config_path)
    monkeypatch.delenv("GUI_DESTINATIONS_PATH", raising=False)
    monkeypatch.delenv("GUI_SEARCHES_PATH", raising=False)
    client.store = tmp_path / "user-data"
    return client


def post(c, text, dry_run=False):
    return c.post("/api/import", json={"text": text, "dry_run": dry_run})


def names(report):
    return [i["name"] for i in report["added"]]


def test_json_object_imports_both_kinds(imp):
    r = post(imp, json.dumps({"destinations": [SEOUL, BANGKOK], "searches": [ROUND_TRIP]}))
    assert r.status_code == 200, r.text
    body = r.json()
    assert names(body["destinations"]) == ["Seoul", "Bangkok"]
    assert body["destinations"]["added"][0]["airports"] == ["ICN", "GMP"]
    assert body["searches"]["added"][0]["id"] == "dallas-to-da-nang"   # slug from the name
    assert [d.id for d in main.cfg.side_trips][-2:] == ["seoul", "bangkok"]
    assert main.cfg.side_trips[-2].extended_stay is False and main.cfg.side_trips[-1].extended_stay is True
    assert [t.id for t in main.cfg.tracked_searches] == ["dallas-to-da-nang"]
    assert (imp.store / "user_destinations.yaml").exists() and (imp.store / "user_searches.yaml").exists()
    assert any(a["kind"] == "import" for a in db.actions.find({}))


def test_bare_array_is_destinations(imp):
    r = post(imp, json.dumps([SEOUL]))
    assert names(r.json()["destinations"]) == ["Seoul"] and r.json()["searches"]["added"] == []


def test_fenced_json_with_prose_and_comma_airports(imp):
    text = f"Sure! Here you go:\n\n```json\n{json.dumps({'destinations': [{**SEOUL, 'airports': 'ICN,GMP'}]}, indent=2)}\n```\n\nHope that helps {{really}}."
    r = post(imp, text)
    assert names(r.json()["destinations"]) == ["Seoul"]
    assert r.json()["destinations"]["added"][0]["airports"] == ["ICN", "GMP"]


def test_json_with_prose_but_no_fence(imp):
    r = post(imp, f"Here is the plan: {json.dumps([BANGKOK])} Enjoy")
    assert names(r.json()["destinations"]) == ["Bangkok"]


def test_unknown_fields_are_ignored_but_reported(imp):
    r = post(imp, json.dumps({"destinations": [{**SEOUL, "vibe": "neon"}], "notes": "x"})).json()
    assert names(r["destinations"]) == ["Seoul"]
    assert "destinations[0].vibe" in r["unknown_fields"] and "(top level).notes" in r["unknown_fields"]
    assert main.cfg.side_trips[-1].vibe == ""   # not copied from the input


def test_destinations_csv(imp):
    r = post(imp, DEST_CSV).json()
    assert r["formats"] == ["csv"]
    assert names(r["destinations"]) == ["Seoul", "Osaka"]
    assert r["destinations"]["added"][1]["airports"] == ["KIX", "ITM"]


def test_searches_csv_groups_legs_in_order(imp):
    r = post(imp, SEARCH_CSV).json()
    assert [s["id"] for s in r["searches"]["added"]] == ["open-jaw", "rt"]
    jaw, rt = r["searches"]["added"]
    assert [l["origin"] for l in jaw["legs"]] == ["DFW", "TYOA"] and jaw["note"] == "from chat"
    assert rt["shape"] == "round-trip" and rt["travelers"] == 1 and rt["cabin"] == "economy"
    assert [t.id for t in main.cfg.tracked_searches] == ["open-jaw", "rt"]


def test_both_csvs_in_one_paste(imp):
    r = post(imp, DEST_CSV + "\n" + SEARCH_CSV).json()
    assert len(r["destinations"]["added"]) == 2 and len(r["searches"]["added"]) == 2


def test_dry_run_writes_nothing(imp):
    before = [d.id for d in main.cfg.side_trips]
    r = post(imp, json.dumps({"destinations": [SEOUL], "searches": [ROUND_TRIP]}), dry_run=True).json()
    assert r["dry_run"] and names(r["destinations"]) == ["Seoul"] and len(r["searches"]["added"]) == 1
    assert [d.id for d in main.cfg.side_trips] == before and main.cfg.tracked_searches == []
    assert not imp.store.exists()
    assert db.actions.count_documents({}) == 0


def test_duplicates_are_skipped_not_failed(imp):
    # tokyo is in config.yaml's honeymoon list; seoul appears twice in the paste
    tokyo = {**SEOUL, "name": "Tokyo", "country": "Japan", "airports": "HND"}
    r = post(imp, json.dumps({"destinations": [tokyo, SEOUL, SEOUL], "searches": [ROUND_TRIP, ROUND_TRIP]})).json()
    assert names(r["destinations"]) == ["Seoul"]
    assert [s["item"] for s in r["destinations"]["skipped"]] == ["Tokyo", "Seoul"]
    assert all("already tracked" in s["reason"] for s in r["destinations"]["skipped"] + r["searches"]["skipped"])
    assert len(r["searches"]["added"]) == 1 and len(r["searches"]["skipped"]) == 1
    again = post(imp, json.dumps({"searches": [ROUND_TRIP]})).json()
    assert again["searches"]["added"] == [] and "already tracked" in again["searches"]["skipped"][0]["reason"]


def test_invalid_items_are_skipped_with_reasons(imp):
    bad = [
        {**SEOUL, "name": "Backwards", "start_date": "2027-03-19", "end_date": "2027-03-15"},
        {**SEOUL, "name": "Bad airport", "airports": "ICNN"},
        {**SEOUL, "name": "No dates", "start_date": "soon"},
        {**SEOUL, "name": "x" * 200},
        "just a string",
        BANGKOK,
    ]
    searches = [
        {**ROUND_TRIP, "name": "Bad cabin", "cabin": "steerage"},
        {**ROUND_TRIP, "name": "Bad shape", "shape": "round-trip", "legs": ROUND_TRIP["legs"][:1]},
        {**ROUND_TRIP, "name": "Bad date", "legs": [{"origin": "DFW", "destination": "DAD", "date": "tomorrow"}] * 2},
        {"name": "No legs", "shape": "one-way"},
    ]
    r = post(imp, json.dumps({"destinations": bad, "searches": searches})).json()
    assert names(r["destinations"]) == ["Bangkok"]
    assert len(r["destinations"]["skipped"]) == 5 and all(s["reason"] for s in r["destinations"]["skipped"])
    assert r["searches"]["added"] == [] and len(r["searches"]["skipped"]) == 4
    reasons = {s["item"]: s["reason"] for s in r["destinations"]["skipped"] + r["searches"]["skipped"]}
    assert "after start_date" in reasons["Backwards"] and "three letters" in reasons["Bad airport"]
    assert "cabin" in reasons["Bad cabin"] and "YYYY-MM-DD" in reasons["No dates"]


def test_control_characters_are_stripped(imp):
    r = post(imp, json.dumps([{**BANGKOK, "name": "Bang\u0000kok\u0007 City", "country": "Thai\u001bland"}])).json()
    assert r["destinations"]["added"][0]["name"] == "Bangkok City"
    assert r["destinations"]["added"][0]["country"] == "Thailand"


def test_destination_cap_skips_the_overflow(imp, monkeypatch):
    monkeypatch.setattr(main, "MAX_APP_DESTINATIONS", 2)
    r = post(imp, json.dumps([SEOUL, BANGKOK, {**SEOUL, "name": "Hanoi", "country": "Vietnam", "airports": "HAN"}])).json()
    assert names(r["destinations"]) == ["Seoul", "Bangkok"]
    assert "limit of 2" in r["destinations"]["skipped"][0]["reason"]


def test_search_cap_counts_existing_ones(imp, monkeypatch):
    monkeypatch.setattr(main, "MAX_APP_SEARCHES", 2)
    assert len(post(imp, json.dumps({"searches": [ROUND_TRIP]})).json()["searches"]["added"]) == 1
    two = [{**ROUND_TRIP, "name": "Second"}, {**ROUND_TRIP, "name": "Third"}]
    r = post(imp, json.dumps({"searches": two})).json()
    assert [s["id"] for s in r["searches"]["added"]] == ["second"]
    assert "limit of 2" in r["searches"]["skipped"][0]["reason"]


def test_default_caps_are_30_and_20():
    assert (main.MAX_APP_DESTINATIONS, main.MAX_APP_SEARCHES) == (30, 20)


def test_nothing_recognisable_is_a_400(imp):
    assert post(imp, "hello there, no data").status_code == 400
    assert post(imp, "   ").status_code == 400
    assert post(imp, "a,b,c\n1,2,3").status_code == 400


def test_bad_request_shapes(imp):
    assert imp.post("/api/import", json={"text": 5}).status_code == 422
    assert imp.post("/api/import", json={"text": "[]", "dry_run": "yes"}).status_code == 422
    assert imp.post("/api/import", content=b"not json").status_code == 400


def test_size_cap(imp):
    big = "x" * (main.MAX_IMPORT_BODY + 1)
    assert post(imp, big).status_code == 413
    # chunked bodies have no content-length; they are capped as they stream
    def chunks():
        yield b'{"text": "'
        for _ in range(5):
            yield b"y" * 100_000
    assert imp.post("/api/import", content=chunks(), headers={"content-type": "application/json"}).status_code == 413


def test_multipart_upload(imp):
    files = {"file": ("trip.csv", DEST_CSV.encode(), "text/csv")}
    r = imp.post("/api/import", files=files, data={"dry_run": "true"})
    assert r.status_code == 200, r.text
    assert r.json()["dry_run"] and names(r.json()["destinations"]) == ["Seoul", "Osaka"]
    assert not imp.store.exists()
    r = imp.post("/api/import", files={"file": ("trip.json", json.dumps([BANGKOK]).encode("utf-8"), "application/json")})
    assert names(r.json()["destinations"]) == ["Bangkok"]
    assert imp.post("/api/import", files={"other": ("a.txt", b"x")}).status_code == 400


def test_multipart_handles_utf8_and_bom(imp):
    text = json.dumps([{**BANGKOK, "name": "Chiang Mai – Old Town"}], ensure_ascii=False)
    r = imp.post("/api/import", files={"file": ("t.json", b"\xef\xbb\xbf" + text.encode("utf-8"))})
    assert r.json()["destinations"]["added"][0]["name"] == "Chiang Mai – Old Town"


def test_import_requires_login_when_enabled(imp, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD_HASH", auth.hash_password("pw-123456789012"))
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    assert post(imp, json.dumps([BANGKOK])).status_code == 401
    assert imp.post("/api/import", files={"file": ("a.json", b"[]")}).status_code == 401
    assert imp.post("/api/auth/login", json={"password": "pw-123456789012"}).status_code == 200
    assert post(imp, json.dumps([BANGKOK])).status_code == 200


def test_parser_never_touches_yaml_tags(imp):
    # YAML-looking input is just text with no JSON/CSV in it
    assert post(imp, "!!python/object/apply:os.system ['id']").status_code == 400


def test_import_tab_is_served(imp):
    assert 'data-tab="import"' in imp.get("/").text
    assert "/api/import" in imp.get("/static/app.js").text


def test_importer_helpers():
    assert importer.split_airports("hnd; nrt,  kix/itm") == ["hnd", "nrt", "kix", "itm"]
    assert importer.split_airports(["HND", "NRT,KIX"]) == ["HND", "NRT", "KIX"]
    assert importer.slug("Open Jaw: Tokyo!") == "open-jaw-tokyo"
