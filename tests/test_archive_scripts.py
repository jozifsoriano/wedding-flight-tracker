import json
from datetime import datetime, timezone

import mongomock
import pytest
import yaml

from scripts import export_archive, import_archive
from tests.conftest import at

NOW = datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
CONFIG = """# my config
home_airports: [JFK]
primary_destination: LIS
dates: {outbound: ['2027-05-01'], return_from: ['2027-05-10']}
alerts:
  ntfy_url: https://ntfy.example.test/secret-topic
  discord_webhook: https://discord.example.test/hook
  min_drop_pct: 3
"""


def new_db(name="src"):
    return mongomock.MongoClient(tz_aware=True)[name]


@pytest.fixture
def source(tmp_path):
    database = new_db()
    database.quotes.insert_many([
        {"_id": "q1", "key": "k", "min_price": 100, "fetched_at": at(1), "offers": [{"airline": "X", "price": 100}]},
        {"_id": "q2", "key": "k", "min_price": None, "fetched_at": at(2), "error": "boom"},
    ])
    database.bookings.insert_one({"_id": "b1", "vendor": "Example", "total_usd": 123.45, "created_at": at(3),
                                  "legs": [{"origin": "JFK", "destination": "LIS", "date": "2027-05-01"}]})
    database.actions.insert_one({"_id": "a1", "kind": "import", "summary": "s", "status": "applied", "created_at": at(1)})
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    user_data = tmp_path / "user-data"
    user_data.mkdir()
    (user_data / "user_destinations.yaml").write_text("- {id: porto, name: Porto, country: Portugal, airports: [OPO]}\n")
    (user_data / "user_searches.yaml").write_text("[]\n")
    (user_data / ".hidden").write_text("ignore me")
    return database, config, user_data


def export(source, tmp_path, **kw):
    database, config, user_data = source
    return export_archive.export_archive(database, tmp_path / "out", config, user_data, now=NOW, **kw)


def test_export_layout_and_manifest(source, tmp_path):
    root = export(source, tmp_path)
    assert root.name == "trip-archive-20270102T030405Z"
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["format_version"] == 1 and manifest["database"] == "src"
    assert manifest["created_at"] == NOW.isoformat() and manifest["redacted_secrets"] is False
    assert {n: c["count"] for n, c in manifest["collections"].items()} == {"quotes": 2, "bookings": 1, "actions": 1}
    assert set(manifest["files"]) == {"config/config.yaml", "user-data/user_destinations.yaml", "user-data/user_searches.yaml"}
    lines = (root / "mongo" / "quotes.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["_id"] == "q1"           # one JSON document per line
    assert (root / "config" / "config.yaml").read_text() == CONFIG             # copied verbatim, comments included
    assert not (root / "user-data" / ".hidden").exists()
    assert "mongodb://" not in json.dumps(manifest)                            # no connection strings in the manifest


def test_roundtrip_restores_documents_types_and_files(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    config_dest, data_dest = tmp_path / "restored" / "config.yaml", tmp_path / "restored" / "user-data"
    result = import_archive.import_archive(target, root, config_dest, data_dest)
    assert result["collections"]["quotes"]["restored"] == 2
    for name in ("quotes", "bookings", "actions"):
        assert list(target[name].find({}).sort("_id", 1)) == list(source[0][name].find({}).sort("_id", 1))
    assert target.quotes.find_one({"_id": "q1"})["fetched_at"] == at(1)        # tz-aware datetimes survive
    assert target.bookings.find_one()["total_usd"] == 123.45
    assert config_dest.read_text() == CONFIG
    assert yaml.safe_load((data_dest / "user_destinations.yaml").read_text())[0]["id"] == "porto"


def test_redact_secrets_blanks_webhooks_only(source, tmp_path):
    root = export(source, tmp_path, redact_secrets=True)
    cfg = yaml.safe_load((root / "config" / "config.yaml").read_text())
    assert cfg["alerts"]["ntfy_url"] == "" and cfg["alerts"]["discord_webhook"] == ""
    assert cfg["alerts"]["min_drop_pct"] == 3 and cfg["primary_destination"] == "LIS"
    assert json.loads((root / "manifest.json").read_text())["redacted_secrets"] is True


def test_export_without_config_or_user_data(tmp_path):
    database = new_db()
    database.runs.insert_one({"_id": "r", "started_at": at(1)})
    root = export_archive.export_archive(database, tmp_path / "out", tmp_path / "missing.yaml",
                                         tmp_path / "no-user-data", now=NOW)
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["files"] == {} and manifest["collections"]["runs"]["count"] == 1


def test_export_refuses_to_overwrite_an_existing_archive(source, tmp_path):
    export(source, tmp_path)
    with pytest.raises(FileExistsError):
        export(source, tmp_path)


def test_import_refuses_non_empty_collections_and_existing_files(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    target.quotes.insert_one({"_id": "other"})
    with pytest.raises(import_archive.ArchiveError, match="quotes already has 1 documents"):
        import_archive.import_archive(target, root, tmp_path / "c.yaml", tmp_path / "ud")
    assert target.bookings.count_documents({}) == 0 and not (tmp_path / "c.yaml").exists()   # nothing half-written

    clean = new_db("clean")
    (tmp_path / "c.yaml").write_text("keep me")
    with pytest.raises(import_archive.ArchiveError, match="already exists"):
        import_archive.import_archive(clean, root, tmp_path / "c.yaml", tmp_path / "ud")
    assert (tmp_path / "c.yaml").read_text() == "keep me" and clean.quotes.count_documents({}) == 0
    import_archive.import_archive(clean, root, tmp_path / "c.yaml", tmp_path / "ud", force=True)
    assert (tmp_path / "c.yaml").read_text() == CONFIG


def test_merge_keeps_existing_and_adds_missing(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    target.quotes.insert_many([{"_id": "q1", "min_price": 1}, {"_id": "extra"}])
    result = import_archive.import_archive(target, root, tmp_path / "c.yaml", tmp_path / "ud", merge=True)
    assert result["collections"]["quotes"]["restored"] == 1
    assert target.quotes.find_one({"_id": "q1"})["min_price"] == 1             # existing document untouched
    assert {d["_id"] for d in target.quotes.find()} == {"q1", "q2", "extra"}


def test_replace_drops_then_restores(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    target.quotes.insert_one({"_id": "extra"})
    import_archive.import_archive(target, root, tmp_path / "c.yaml", tmp_path / "ud", replace=True)
    assert {d["_id"] for d in target.quotes.find()} == {"q1", "q2"}


def test_merge_and_replace_conflict(source, tmp_path):
    root = export(source, tmp_path)
    with pytest.raises(import_archive.ArchiveError):
        import_archive.import_archive(new_db("d"), root, tmp_path / "c.yaml", merge=True, replace=True)


def test_dry_run_writes_nothing(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    result = import_archive.import_archive(target, root, tmp_path / "c.yaml", tmp_path / "ud", dry_run=True)
    assert result["dry_run"] is True and result["collections"]["quotes"]["archived"] == 2
    assert target.list_collection_names() == [] and not (tmp_path / "c.yaml").exists()


def test_partial_restore_flags(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    import_archive.import_archive(target, root, tmp_path / "c.yaml", tmp_path / "ud", restore_files=False)
    assert target.quotes.count_documents({}) == 2 and not (tmp_path / "c.yaml").exists()
    other = new_db("other")
    import_archive.import_archive(other, root, tmp_path / "c.yaml", tmp_path / "ud", restore_mongo=False)
    assert other.list_collection_names() == [] and (tmp_path / "c.yaml").exists()


def test_tampered_archives_are_rejected_before_anything_is_written(source, tmp_path):
    root = export(source, tmp_path)
    target = new_db("dst")
    with (root / "mongo" / "quotes.jsonl").open("a") as f:
        f.write('{"_id": "evil"}\n')
    with pytest.raises(import_archive.ArchiveError, match="checksum mismatch"):
        import_archive.import_archive(target, root, tmp_path / "c.yaml", tmp_path / "ud")
    assert target.list_collection_names() == []


def test_manifest_paths_cannot_escape_the_destination(source, tmp_path):
    root = export(source, tmp_path)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["files"]["user-data/../../evil.txt"] = {"sha256": "0"}
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(import_archive.ArchiveError, match="unexpected file entry"):
        import_archive.import_archive(new_db("d"), root, tmp_path / "c.yaml", tmp_path / "ud")
    manifest["files"].pop("user-data/../../evil.txt")
    manifest["collections"]["../x"] = {"file": "mongo/../x.jsonl", "count": 0, "sha256": "0"}
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(import_archive.ArchiveError, match="unsafe collection name"):
        import_archive.import_archive(new_db("d"), root, tmp_path / "c.yaml", tmp_path / "ud")


def test_not_an_archive(tmp_path):
    with pytest.raises(import_archive.ArchiveError, match="no manifest.json"):
        import_archive.import_archive(new_db(), tmp_path, tmp_path / "c.yaml")
    (tmp_path / "manifest.json").write_text(json.dumps({"format_version": 99}))
    with pytest.raises(import_archive.ArchiveError, match="unsupported"):
        import_archive.import_archive(new_db(), tmp_path, tmp_path / "c.yaml")


def test_cli_roundtrip(source, tmp_path, monkeypatch, capsys):
    client = mongomock.MongoClient(tz_aware=True)
    client["trip"].quotes.insert_one({"_id": "q", "min_price": 5, "fetched_at": at(1)})
    monkeypatch.setattr("pymongo.MongoClient", lambda *a, **k: client)
    monkeypatch.delenv("GUI_DESTINATIONS_PATH", raising=False)
    assert export_archive.main(["--out", str(tmp_path / "arch"), "--db", "trip", "--config", str(source[1]),
                                "--user-data", str(source[2])]) == 0
    archive = next((tmp_path / "arch").iterdir())
    assert "1 collections (1 documents)" in capsys.readouterr().out
    client.drop_database("trip")
    code = import_archive.main([str(archive), "--db", "trip", "--config-dest", str(tmp_path / "new.yaml"),
                                "--user-data-dest", str(tmp_path / "new-data")])
    assert code == 0 and client["trip"].quotes.find_one({"_id": "q"})["min_price"] == 5
    assert import_archive.main([str(archive), "--db", "trip", "--config-dest", str(tmp_path / "new.yaml")]) == 1
    assert "error:" in capsys.readouterr().err


def test_user_data_dir_follows_gui_destinations_path(tmp_path, monkeypatch):
    monkeypatch.setenv("GUI_DESTINATIONS_PATH", str(tmp_path / "data" / "user_destinations.yaml"))
    assert export_archive.user_data_dir_for(tmp_path / "config.yaml") == tmp_path / "data"
    monkeypatch.delenv("GUI_DESTINATIONS_PATH")
    assert export_archive.user_data_dir_for(tmp_path / "config.yaml") == tmp_path / "user-data"
