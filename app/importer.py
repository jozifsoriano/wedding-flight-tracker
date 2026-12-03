"""Bulk import: turn pasted/uploaded text (JSON or CSV, usually copied from a Claude chat) into raw destination and
search dicts. Pure parsing only: no YAML, no eval, nothing is validated against the config here (main.py does that,
item by item, with the same validators the rest of the app uses)."""
import csv
import io
import json
import re

MAX_ITEMS = 200            # per kind; anything beyond is reported as skipped rather than processed
MAX_UNKNOWN_REPORTED = 50
DEST_KEYS = ("name", "country", "airports", "start_date", "end_date", "extended_stay")
SEARCH_KEYS = ("id", "name", "shape", "cabin", "travelers", "legs", "note")
LEG_KEYS = ("origin", "destination", "date")
SEARCH_CSV_KEYS = ("search_id", "name", "shape", "cabin", "travelers", "origin", "destination", "date", "note")

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f  ﻿]")
_FENCE = re.compile(r"```[ \t]*[\w+-]*[ \t]*\r?\n(.*?)```", re.DOTALL)


class ImportParseError(ValueError):
    pass


def clean_text(value: str) -> str:
    """Drop control characters (keeping tab/newline) from the whole input."""
    return _CONTROL.sub("", value)


def _clean(value):
    """Recursively strip control characters from every string (JSON strings can carry them as escapes)."""
    if isinstance(value, str):
        return _CONTROL.sub("", value).replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {_CONTROL.sub("", str(k)).strip()[:100]: _clean(v) for k, v in value.items()}
    return value


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60].strip("-")


def split_airports(value) -> list[str]:
    parts = value if isinstance(value, list) else [value]
    out = []
    for part in parts:
        out.extend(p for p in re.split(r"[;,/|\s]+", str(part)) if p)
    return out


def _find_json(text: str):
    """First JSON object/array in `text` (leading/trailing prose ignored); None if there isn't one."""
    decoder = json.JSONDecoder()
    attempts = 0
    for match in re.finditer(r"[\[{]", text):
        attempts += 1
        if attempts > 200:
            break
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, (dict, list)):
            return value
    return None


def _looks_like_csv(text: str) -> bool:
    first = next((line for line in text.splitlines() if line.strip()), "")
    cells = {c.strip().strip('"').lower() for c in re.split(r"[,\t]", first)}
    return bool(cells & {"airports", "search_id"}) or {"origin", "destination"} <= cells


def parse(raw: str) -> dict:
    """-> {"destinations": [dict], "searches": [dict], "unknown_fields": [str], "skipped": {...}, "format": str}"""
    text = clean_text(raw)
    fences = [m.group(1) for m in _FENCE.finditer(text)]
    pieces = fences or [text]
    out = {"destinations": [], "searches": [], "unknown": [], "formats": []}
    for piece in pieces:
        if not piece.strip():
            continue
        if _looks_like_csv(piece):
            _parse_csv(piece, out)
            out["formats"].append("csv")
            continue
        data = _find_json(piece)
        if data is None:
            if fences:
                continue
            raise ImportParseError("Couldn't find any JSON or CSV data in that text")
        _parse_json(data, out)
        out["formats"].append("json")
    if not out["formats"]:
        raise ImportParseError("Couldn't find any JSON or CSV data in that text")
    out["unknown"] = out["unknown"][:MAX_UNKNOWN_REPORTED]
    return out


def _note_unknown(out: dict, where: str, keys) -> None:
    for k in keys:
        if len(out["unknown"]) <= MAX_UNKNOWN_REPORTED:
            out["unknown"].append(f"{where}.{str(k)[:60]}")


def _parse_json(data, out: dict) -> None:
    if isinstance(data, list):
        dests, searches = data, []
    else:
        dests, searches = data.get("destinations"), data.get("searches")
        _note_unknown(out, "(top level)", [k for k in data if k not in ("destinations", "searches")])
    for kind, items in (("destinations", dests), ("searches", searches)):
        if items is None:
            continue
        if not isinstance(items, list):
            raise ImportParseError(f"'{kind}' must be a list")
        known = DEST_KEYS if kind == "destinations" else SEARCH_KEYS
        for i, item in enumerate(items):
            item = _clean(item)
            if not isinstance(item, dict):
                out[kind].append({"_error": "not an object", "_label": f"{kind}[{i}]"})
                continue
            _note_unknown(out, f"{kind}[{i}]", [k for k in item if k not in known])
            out[kind].append({k: v for k, v in item.items() if k in known})


def _blocks(text: str) -> list[str]:
    blocks, cur = [], []
    for line in text.splitlines():
        if line.strip():
            cur.append(line)
        elif cur:
            blocks.append("\n".join(cur))
            cur = []
    if cur:
        blocks.append("\n".join(cur))
    return blocks


def _parse_csv(text: str, out: dict) -> None:
    for block in _blocks(text):
        header = block.splitlines()[0]
        delimiter = "\t" if "\t" in header and "," not in header else ","
        reader = csv.reader(io.StringIO(block), delimiter=delimiter)
        try:
            rows = list(reader)
        except csv.Error as e:
            raise ImportParseError(f"CSV is malformed: {e}") from e
        cols = [_clean(c).lower() for c in rows[0]]
        if "airports" in cols:
            kind, known = "destinations", DEST_KEYS
        elif "search_id" in cols or {"origin", "destination"} <= set(cols):
            kind, known = "searches", SEARCH_CSV_KEYS
        else:
            raise ImportParseError("Unrecognised CSV header (expected destinations or searches columns)")
        _note_unknown(out, f"{kind} csv", [c for c in cols if c and c not in known])
        records = []
        for row in rows[1:]:
            cells = {c: _clean(v) for c, v in zip(cols, row) if c in known and _clean(v) != ""}
            if cells:
                records.append(cells)
        if kind == "destinations":
            out["destinations"].extend(records)
        else:
            out["searches"].extend(_group_legs(records))


def _group_legs(rows: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    for n, row in enumerate(rows, 1):
        key = row.get("search_id") or slug(row.get("name", "")) or f"row-{n}"
        g = groups.setdefault(key, {"legs": []})
        if "search_id" in row:
            g.setdefault("id", row["search_id"])
        for k in ("name", "shape", "cabin", "travelers", "note"):
            if k in row:
                g.setdefault(k, row[k])
        g["legs"].append({k: row[k] for k in LEG_KEYS if k in row})
    return list(groups.values())
