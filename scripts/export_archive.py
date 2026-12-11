#!/usr/bin/env python3
"""Dump everything the tracker knows into one timestamped folder, so the app can be retired and the data kept.

    python scripts/export_archive.py --out ./archives

Creates  <out>/trip-archive-YYYYMMDDTHHMMSSZ/  with

    manifest.json          format version, creation time, per-file counts and SHA-256 checksums
    mongo/<collection>.jsonl   every document of every collection (MongoDB extended JSON, one per line)
    config/config.yaml     the config file as it is on disk
    user-data/*            the app-managed YAML stores (user_destinations.yaml, user_searches.yaml, ...)

Connection settings come from the same environment variables as the app (MONGO_URI, MONGO_DB, CONFIG_PATH,
GUI_DESTINATIONS_PATH) and can be overridden with flags. The archive holds personal trip data (bookings,
confirmation numbers) and, unless --redact-secrets is used, any ntfy / Discord webhook URLs from the config:
keep it private. Restore with scripts/import_archive.py.
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from bson import json_util

FORMAT_VERSION = 1
JSON_OPTIONS = json_util.JSONOptions(json_mode=json_util.JSONMode.CANONICAL, tz_aware=True, tzinfo=timezone.utc)
SECRET_KEYS = {"alerts": ("ntfy_url", "discord_webhook")}   # config values blanked by --redact-secrets
DEFAULT_DB = "wedding_flights"                               # same default as app/db.py (existing data keeps its name)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def user_data_dir_for(config_path: Path) -> Path:
    """Where the app keeps user_destinations.yaml: next to GUI_DESTINATIONS_PATH, else <config dir>/user-data."""
    configured = os.environ.get("GUI_DESTINATIONS_PATH")
    return Path(configured).parent if configured else config_path.parent / "user-data"


def redacted_config(text: str) -> str:
    data = yaml.safe_load(text) or {}
    for section, keys in SECRET_KEYS.items():
        if isinstance(data.get(section), dict):
            for key in keys:
                if data[section].get(key):
                    data[section][key] = ""
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def export_archive(database, out_dir: Path, config_path: Path, user_data_dir: Path | None = None,
                   redact_secrets: bool = False, now: datetime | None = None) -> Path:
    """Write the archive folder and return its path. `database` is a pymongo Database (or mongomock's)."""
    now = now or datetime.now(timezone.utc)
    root = Path(out_dir) / f"trip-archive-{now.strftime('%Y%m%dT%H%M%SZ')}"
    root.mkdir(parents=True, exist_ok=False)
    manifest = {"format_version": FORMAT_VERSION, "created_at": now.isoformat(), "database": database.name,
                "redacted_secrets": redact_secrets, "collections": {}, "files": {}}

    (root / "mongo").mkdir()
    for name in sorted(database.list_collection_names()):
        if name.startswith("system."):
            continue
        path = root / "mongo" / f"{name}.jsonl"
        count = 0
        with path.open("w", encoding="utf-8") as f:
            for doc in database[name].find({}).sort("_id", 1):
                f.write(json_util.dumps(doc, json_options=JSON_OPTIONS) + "\n")
                count += 1
        manifest["collections"][name] = {"file": f"mongo/{name}.jsonl", "count": count, "sha256": sha256_file(path)}

    if config_path.is_file():
        (root / "config").mkdir()
        text = config_path.read_text(encoding="utf-8")
        (root / "config" / "config.yaml").write_text(redacted_config(text) if redact_secrets else text,
                                                     encoding="utf-8")
        manifest["files"]["config/config.yaml"] = {"sha256": sha256_file(root / "config" / "config.yaml")}

    user_data_dir = user_data_dir if user_data_dir is not None else user_data_dir_for(config_path)
    if user_data_dir.is_dir():
        (root / "user-data").mkdir()
        for src in sorted(user_data_dir.iterdir()):
            if src.is_file() and not src.name.startswith("."):
                dest = root / "user-data" / src.name
                dest.write_bytes(src.read_bytes())
                manifest["files"][f"user-data/{src.name}"] = {"sha256": sha256_file(dest)}

    (root / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return root


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Export all tracker data (Mongo + config + user-data) to a folder.")
    parser.add_argument("--out", type=Path, default=Path("archives"), help="parent folder for the archive (default ./archives)")
    parser.add_argument("--mongo-uri", default=os.environ.get("MONGO_URI", "mongodb://localhost:27017"))
    parser.add_argument("--db", default=os.environ.get("MONGO_DB", DEFAULT_DB))
    parser.add_argument("--config", type=Path, default=Path(os.environ.get("CONFIG_PATH", "config.yaml")))
    parser.add_argument("--user-data", type=Path, default=None, help="folder with user_destinations.yaml etc.")
    parser.add_argument("--redact-secrets", action="store_true", help="blank ntfy / Discord webhook URLs in the config copy")
    args = parser.parse_args(argv)

    from pymongo import MongoClient
    client = MongoClient(args.mongo_uri, tz_aware=True, serverSelectionTimeoutMS=10_000)
    root = export_archive(client[args.db], args.out, args.config, args.user_data, args.redact_secrets)
    manifest = json.loads((root / "manifest.json").read_text())
    docs = sum(c["count"] for c in manifest["collections"].values())
    print(f"Wrote {root}: {len(manifest['collections'])} collections ({docs} documents), {len(manifest['files'])} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
