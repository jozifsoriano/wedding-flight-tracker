#!/usr/bin/env python3
"""Restore a folder written by scripts/export_archive.py into MongoDB and the config / user-data files.

    python scripts/import_archive.py archives/trip-archive-20270101T000000Z --dry-run
    python scripts/import_archive.py archives/trip-archive-20270101T000000Z

Nothing is written until every file in the manifest has been checked (checksums and document counts). By default
the restore refuses to touch a Mongo collection that already has documents or a file that already exists:

    --merge     add archived documents whose _id is not in the collection yet (existing ones are kept)
    --replace   drop each archived collection first, then restore it
    --force     overwrite existing config / user-data files

Use --no-mongo or --no-files to restore only one half. Connection settings come from MONGO_URI, MONGO_DB,
CONFIG_PATH and GUI_DESTINATIONS_PATH like the app, and can be overridden with flags.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import timezone
from pathlib import Path

from bson import json_util

FORMAT_VERSION = 1
JSON_OPTIONS = json_util.JSONOptions(json_mode=json_util.JSONMode.CANONICAL, tz_aware=True, tzinfo=timezone.utc)
DEFAULT_DB = "wedding_flights"   # same default as app/db.py
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class ArchiveError(Exception):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def user_data_dir_for(config_path: Path) -> Path:
    configured = os.environ.get("GUI_DESTINATIONS_PATH")
    return Path(configured).parent if configured else config_path.parent / "user-data"


def load_manifest(archive: Path) -> dict:
    path = archive / "manifest.json"
    if not path.is_file():
        raise ArchiveError(f"{archive} has no manifest.json: not an archive folder")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("format_version") != FORMAT_VERSION:
        raise ArchiveError(f"unsupported archive format {manifest.get('format_version')!r}")
    return manifest


def verify(archive: Path, manifest: dict) -> None:
    """Check names, checksums and counts for every entry. Raises ArchiveError before anything is written."""
    for name, info in manifest["collections"].items():
        if not SAFE_NAME.match(name) or name.startswith("system."):
            raise ArchiveError(f"unsafe collection name {name!r}")
        path = archive / "mongo" / f"{name}.jsonl"
        if info["file"] != f"mongo/{name}.jsonl" or not path.is_file():
            raise ArchiveError(f"collection file for {name} is missing")
        if sha256_file(path) != info["sha256"]:
            raise ArchiveError(f"checksum mismatch for mongo/{name}.jsonl (file changed since export)")
        lines = sum(1 for line in path.open(encoding="utf-8") if line.strip())
        if lines != info["count"]:
            raise ArchiveError(f"{name}: manifest says {info['count']} documents, file has {lines}")
    for rel, info in manifest["files"].items():
        parts = rel.split("/")
        ok = (parts[0] == "config" and parts[1:] == ["config.yaml"]) or (
            parts[0] == "user-data" and len(parts) == 2 and SAFE_NAME.match(parts[1]))
        if not ok:
            raise ArchiveError(f"unexpected file entry {rel!r}")
        path = archive / rel
        if not path.is_file() or sha256_file(path) != info["sha256"]:
            raise ArchiveError(f"{rel} is missing or its checksum does not match")


def read_docs(archive: Path, name: str):
    with (archive / "mongo" / f"{name}.jsonl").open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json_util.loads(line, json_options=JSON_OPTIONS)


def import_archive(database, archive_dir: Path, config_dest: Path, user_data_dest: Path | None = None,
                   merge: bool = False, replace: bool = False, force: bool = False, dry_run: bool = False,
                   restore_mongo: bool = True, restore_files: bool = True) -> dict:
    """Restore into `database` and the given destinations. Returns a summary; raises ArchiveError on any problem
    found before writing (bad archive, non-empty collection, existing file)."""
    if merge and replace:
        raise ArchiveError("--merge and --replace cannot be combined")
    archive = Path(archive_dir)
    manifest = load_manifest(archive)
    verify(archive, manifest)
    user_data_dest = user_data_dest if user_data_dest is not None else user_data_dir_for(config_dest)

    plan = {"collections": {}, "files": {}, "dry_run": dry_run}
    if restore_mongo:
        for name, info in manifest["collections"].items():
            existing = database[name].count_documents({})
            if existing and not (merge or replace):
                raise ArchiveError(f"collection {name} already has {existing} documents; use --merge or --replace")
            plan["collections"][name] = {"archived": info["count"], "existing": existing}
    if restore_files:
        for rel in manifest["files"]:
            dest = config_dest if rel == "config/config.yaml" else user_data_dest / rel.split("/", 1)[1]
            if dest.exists() and not force:
                raise ArchiveError(f"{dest} already exists; use --force to overwrite")
            plan["files"][rel] = str(dest)
    if dry_run:
        return plan

    for name in plan["collections"]:
        coll = database[name]
        if replace:
            coll.drop()
        docs = list(read_docs(archive, name))
        if merge:
            have = {d["_id"] for d in coll.find({}, {"_id": 1})}
            docs = [d for d in docs if d["_id"] not in have]
        if docs:
            coll.insert_many(docs)
        plan["collections"][name]["restored"] = len(docs)
    for rel, dest in plan["files"].items():
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((archive / rel).read_bytes())
    return plan


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Restore a trip-archive folder into Mongo and the config files.")
    parser.add_argument("archive", type=Path, help="folder written by export_archive.py")
    parser.add_argument("--mongo-uri", default=os.environ.get("MONGO_URI", "mongodb://localhost:27017"))
    parser.add_argument("--db", default=os.environ.get("MONGO_DB", DEFAULT_DB))
    parser.add_argument("--config-dest", type=Path, default=Path(os.environ.get("CONFIG_PATH", "config.yaml")),
                        help="where to write config.yaml (default $CONFIG_PATH or ./config.yaml)")
    parser.add_argument("--user-data-dest", type=Path, default=None, help="folder for the user-data files")
    parser.add_argument("--merge", action="store_true", help="add missing documents to non-empty collections")
    parser.add_argument("--replace", action="store_true", help="drop and restore each archived collection")
    parser.add_argument("--force", action="store_true", help="overwrite existing config / user-data files")
    parser.add_argument("--dry-run", action="store_true", help="check the archive and show what would happen")
    parser.add_argument("--no-mongo", action="store_true", help="skip the database")
    parser.add_argument("--no-files", action="store_true", help="skip config and user-data files")
    args = parser.parse_args(argv)

    from pymongo import MongoClient
    client = MongoClient(args.mongo_uri, tz_aware=True, serverSelectionTimeoutMS=10_000)
    try:
        result = import_archive(client[args.db], args.archive, args.config_dest, args.user_data_dest,
                                merge=args.merge, replace=args.replace, force=args.force, dry_run=args.dry_run,
                                restore_mongo=not args.no_mongo, restore_files=not args.no_files)
    except ArchiveError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    verb = "Would restore" if args.dry_run else "Restored"
    for name, info in result["collections"].items():
        print(f"{verb} {name}: {info.get('restored', info['archived'])} documents (existing: {info['existing']})")
    for rel, dest in result["files"].items():
        print(f"{verb} {rel} -> {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
