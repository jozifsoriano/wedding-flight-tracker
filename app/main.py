import json
import logging
import os
import re
import tempfile
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from . import actions, assistant, auth, bookings, db, importer, mcp, slicktrip, tracker
from .config import (CONFIG_PATH, Config, TrackedSearch, gui_destinations_path, gui_searches_path, is_archived,
                     load_config, read_raw_config, read_search_store, read_store)
from .plans import PLAN_TYPES, PRIMARY_ONLY_ID, alternatives, best_by, compute_plans
from .searches import build_searches, flex_dates

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC = Path(__file__).parent / "static"

cfg = load_config(CONFIG_PATH)
scheduler = BackgroundScheduler(timezone="UTC")


def schedule_job(run_now: bool) -> None:
    scheduler.add_job(
        tracker.run_all, "interval", hours=cfg.schedule.interval_hours, id="refresh",
        replace_existing=True, max_instances=1, coalesce=True,
        next_run_time=datetime.now(timezone.utc) + (timedelta(seconds=5) if run_now else
                                                    timedelta(hours=cfg.schedule.interval_hours)),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if archived():   # a record only: no scheduler, no startup refresh, no writes to Mongo
        yield
        return
    db.ensure_indexes()
    scheduler.start()
    schedule_job(cfg.schedule.run_on_startup)
    yield
    scheduler.shutdown(wait=False)


def archived() -> bool:
    """True when TRACKER_MODE=archived or the config says `mode: archived`."""
    return is_archived(cfg)


app = FastAPI(title="Trip Flight Tracker", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# Reachable without a session cookie. /mcp has its own per-question bearer token; /healthz is for Docker.
PUBLIC_PATHS = {"/healthz", "/mcp", "/api/auth/status", "/api/auth/login", "/api/auth/logout",
                "/static/style.css", "/static/login.js"}


@app.middleware("http")
async def require_login(request: Request, call_next):
    if (not auth.enabled() or request.url.path in PUBLIC_PATHS
            or auth.valid_session(request.cookies.get(auth.COOKIE))):
        return await call_next(request)
    if request.url.path == "/":
        return FileResponse(STATIC / "login.html")
    return JSONResponse({"detail": "Login required"}, status_code=401)


# In archived mode every request that could change anything is refused (the login endpoints still work), so the
# dashboard stays up read-only: no refreshes, imports, edits, bookings, Claude questions or /mcp tool calls.
ARCHIVE_ALLOWED_POSTS = {"/api/auth/login", "/api/auth/logout"}


@app.middleware("http")
async def read_only_when_archived(request: Request, call_next):
    if archived() and request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in ARCHIVE_ALLOWED_POSTS:
        return JSONResponse({"detail": "This tracker is archived: the dashboard is read-only"}, status_code=403)
    return await call_next(request)


class LoginRequest(BaseModel):
    password: str = Field(max_length=500)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {"enabled": auth.enabled(), "logged_in": auth.valid_session(request.cookies.get(auth.COOKIE))}


@app.post("/api/auth/login")
def login(body: LoginRequest, request: Request):
    if not auth.enabled():
        raise HTTPException(404, "Login is not configured")
    client = request.client.host if request.client else "unknown"
    if auth.throttled(client):
        raise HTTPException(429, "Too many failed attempts; try again in a few minutes")
    if not auth.check_password(body.password):
        auth.record_failure(client)
        raise HTTPException(401, "Wrong password")
    auth.clear_failures(client)
    response = JSONResponse({"ok": True})
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.SESSION_TTL, httponly=True,
                        samesite="strict", secure=secure, path="/")
    return response


@app.post("/api/auth/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.COOKIE, path="/")
    return response


def _iso(d):
    return d.isoformat() if d else None


class AddDestinationRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    country: str = Field(min_length=1, max_length=80)
    airports: list[str] = Field(min_length=1)
    start_date: date
    end_date: date
    extended_stay: bool = True

    @field_validator("name", "country")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("airports")
    @classmethod
    def normalize_airports(cls, airports: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(a.strip().upper() for a in airports))
        if any(not re.fullmatch(r"[A-Z]{3}", airport) for airport in normalized):
            raise ValueError("airport codes must be three letters")
        return normalized

    @model_validator(mode="after")
    def dates_are_ordered(self):
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        return self


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/overview")
def overview():
    searches = build_searches(cfg)
    plans = compute_plans(cfg, db.latest_quotes({s.key for s in searches}))
    last_run = db.runs.find_one({"kind": {"$ne": "flex"}}, sort=[("started_at", -1)])
    job = scheduler.get_job("refresh")
    best_dest = sorted(best_by(plans, "destination_id").values(), key=lambda p: p["rank_score"])
    dashboard_trips = list(best_dest)
    priced_destinations = {plan["destination_id"] for plan in best_dest}
    for destination in cfg.side_trips:
        if destination.id in priced_destinations:
            continue
        placeholder = next((plan for plan in plans if plan["destination_id"] == destination.id), None)
        if placeholder:
            dashboard_trips.append(placeholder)
    dashboard_trips.sort(key=lambda p: (p["rank_score"] is None, p["rank_score"] or 0))
    return {
        "trip": {
            "name": cfg.name, "archived": archived(),
            "home_airports": cfg.home_airports, "primary_destination": cfg.primary_destination,
            "entry_airports": cfg.entry_airports,
            "party_size": cfg.party.size, "currency": cfg.currency, "cabins": cfg.cabins.model_dump(),
            "dates": cfg.dates.model_dump(),
        },
        "destinations": [d.model_dump() for d in cfg.side_trips],
        "plan_types": PLAN_TYPES,
        "best_by_destination": best_dest,
        "dashboard_trips": dashboard_trips,
        "best_by_destination_type": list(best_by(plans, "destination_id", "type").values()),
        "plans": plans,
        "status": {
            **tracker.state,
            "search_count": len(searches),
            "serpapi_enabled": bool(cfg.serpapi_key),
            "serpapi_used_this_month": tracker.serpapi_used_this_month(),
            "serpapi_budget": cfg.providers.serpapi_monthly_budget,
            "next_run": _iso(job.next_run_time) if job else None,
            "last_run": last_run and {
                "started_at": _iso(last_run["started_at"]), "finished_at": _iso(last_run.get("finished_at")),
                "ok": last_run["ok"], "errors": last_run["errors"], "searches": last_run["searches"],
            },
        },
    }


@app.get("/api/history")
def history(destination_id: str):
    """Best total for the party per plan type, per run, for one destination (older rows are read as stored)."""
    ids = db.destination_id_variants(destination_id)
    rows = db.plan_history.find({"destination_id": {"$in": ids}}, {"_id": 0}).sort("at", 1)
    series = {}
    for r in rows:
        ptype = db.LEGACY_PLAN_TYPES.get(r["type"], r["type"])
        series.setdefault(ptype, []).append({"at": _iso(r["at"]), "total": r["total"]})
    return series


@app.get("/api/sparklines")
def sparklines():
    """Cheapest plan (any type) per destination per run."""
    pipeline = [
        {"$group": {"_id": {"d": "$destination_id", "run": "$run_id"}, "at": {"$first": "$at"},
                    "total": {"$min": "$total"}}},
        {"$sort": {"at": 1}},
    ]
    out = {}
    for r in db.plan_history.aggregate(pipeline):
        out.setdefault(db.canonical_destination(r["_id"]["d"]), []).append({"at": _iso(r["at"]), "total": r["total"]})
    return {k: sorted(v, key=lambda row: row["at"] or "") for k, v in out.items()}


@app.get("/api/searches")
def searches():
    out = []
    for s in build_searches(cfg):
        last = db.quotes.find_one({"key": s.key}, {"_id": 0}, sort=[("fetched_at", -1)])
        out.append({**s.to_doc(), "last": last and {**last, "fetched_at": _iso(last["fetched_at"])}})
    return out


@app.get("/api/search_history")
def search_history(key: str):
    rows = db.quotes.find({"key": key, "min_price": {"$ne": None}}, {"_id": 0, "fetched_at": 1, "min_price": 1})
    return [{"at": _iso(r["fetched_at"]), "total": r["min_price"]} for r in rows.sort("fetched_at", 1)]


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=100)


def _best_trips() -> list[dict]:
    plans = compute_plans(cfg, db.latest_quotes({s.key for s in build_searches(cfg)}))
    return sorted(best_by(plans, "destination_id").values(), key=lambda p: p["rank_score"])


@app.get("/api/assistant")
def assistant_status():
    if archived():
        return {"enabled": False, "can_manage": False}
    return {"enabled": assistant.enabled(), "can_manage": assistant.tools_enabled()}


@app.post("/api/ask")
def ask_claude(request: AskRequest):
    try:
        return assistant.ask(request.question.strip(), assistant.trip_context(_best_trips()), request.session_id)
    except assistant.AssistantError as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/run")
def run_now():
    return _start_refresh()


def _start_refresh() -> dict:
    if tracker.state["running"]:
        raise HTTPException(409, "A refresh is already running")
    threading.Thread(target=tracker.run_all, args=(cfg,), daemon=True).start()
    return {"started": True}


def _start_slicktrip_refresh(search_ids: list[str] | None = None) -> dict:
    if not assistant.enabled():
        raise HTTPException(503, "SlickTrip prices need the Claude bridge: log in (APP_PASSWORD_HASH) and set BRIDGE_URL and BRIDGE_TOKEN")
    if slicktrip.state["running"]:
        raise HTTPException(409, "A SlickTrip refresh is already running")
    unknown = set(search_ids or []) - {t.id for t in cfg.tracked_searches}
    if unknown:
        raise HTTPException(404, f"Unknown search: {', '.join(sorted(unknown))}")
    slicktrip.state["running"] = True   # set now so a second click can't race the thread start
    threading.Thread(target=slicktrip.refresh, args=(cfg, search_ids), daemon=True).start()
    return {"started": True}


@app.get("/api/slicktrip")
def slicktrip_prices():
    """Latest SlickTrip price per tracked search with the change vs. the previous price and the lowest seen.
    Every price is a total for all travelers on that search, in USD."""
    app_ids = {d["id"] for d in _gui_searches()}
    return {"enabled": assistant.enabled() and not archived(), "running": dict(slicktrip.state), "currency": "USD",
            "price_scope": "total",
            "searches": [{**slicktrip.summarize(t), "editable": t.id in app_ids} for t in cfg.tracked_searches]}


@app.post("/api/slicktrip/refresh")
def slicktrip_refresh(search_id: str | None = None):
    return _start_slicktrip_refresh([search_id] if search_id else None)


def _known_destination(destination_id: str) -> str:
    """The canonical destination id (the baseline plan's old id 'wedding-only' still works); 404 if unknown."""
    destination_id = db.canonical_destination(destination_id)
    if destination_id != PRIMARY_ONLY_ID and not any(d.id == destination_id for d in cfg.side_trips):
        raise HTTPException(404, f"Unknown destination '{destination_id}'")
    return destination_id


@app.post("/api/flex/run")
def run_flex(destination_id: str):
    """On-demand flexible-date search: prices the flex grid for the destination's best few plans.
    Never part of the scheduled refresh."""
    destination_id = _known_destination(destination_id)
    if not cfg.flex.enabled:
        raise HTTPException(400, "No flex dates configured (see the flex section of config.yaml)")
    if tracker.state["running"]:
        raise HTTPException(409, "A refresh is already running")
    if not tracker.flex_searches(cfg, destination_id):
        raise HTTPException(422, "Nothing to search: no priced plan for this destination yet "
                                 "(run Refresh prices first) or its flex dates were priced recently")
    threading.Thread(target=tracker.run_flex, args=(cfg, destination_id), daemon=True).start()
    return {"started": True}


@app.get("/api/alternatives")
def get_alternatives(destination_id: str):
    """Date matrix, top-5 alternatives and the near-dates flag, from the latest quotes over the flex dates."""
    destination_id = _known_destination(destination_id)
    fd = flex_dates(cfg)
    keys = {s.key for s in build_searches(cfg, dates=fd)} | {s.key for s in build_searches(cfg)}
    plans = compute_plans(cfg, db.latest_quotes(keys), dates=fd)
    last = db.runs.find_one({"kind": "flex", "destination_id": destination_id}, sort=[("started_at", -1)])
    return {
        **alternatives(cfg, plans, destination_id),
        "flex": {
            "enabled": cfg.flex.enabled,
            "outbound": fd.outbound, "return_from": fd.return_from,
            "latest_home_arrival": cfg.flex.latest_home_arrival, "top_candidates": cfg.flex.top_candidates,
            "running": bool(tracker.state["running"] and tracker.state.get("mode") == "flex"),
            "last_run": last and {
                "started_at": _iso(last["started_at"]), "finished_at": _iso(last.get("finished_at")),
                "ok": last["ok"], "errors": last["errors"], "searches": last["searches"],
            },
        },
    }


@app.post("/api/destinations", status_code=201)
def add_destination(request: AddDestinationRequest):
    """Persist a destination added through the GUI and begin tracking its itinerary."""
    return _add_destination(request)


def _destination_id(name: str) -> str:
    destination_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not destination_id:
        raise HTTPException(422, "City name must contain letters or numbers")
    return destination_id


def _validate_side_trips(destinations: list) -> None:
    try:
        Config.model_validate({**cfg.model_dump(), "side_trips": destinations})
    except ValidationError as e:
        raise HTTPException(400, f"Destination is invalid: {e}") from e


def _write_gui_destinations(items: list[dict], migrated: bool | None = None) -> None:
    global cfg
    path = gui_destinations_path(CONFIG_PATH)
    if migrated is None:
        migrated = _read_store()[1]
    _atomic_write_yaml(path, {"migrated": True, "destinations": items} if migrated else items)
    cfg = load_config(CONFIG_PATH)


def _atomic_write_yaml(path: Path, document) -> None:
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as temp:
            temp_path = Path(temp.name)
            yaml.safe_dump(document, temp, sort_keys=False, allow_unicode=True)
        os.replace(temp_path, path)
    except OSError as e:
        raise HTTPException(500, f"Could not save: {e}") from e
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def _read_store() -> tuple[list[dict], bool]:
    try:
        return read_store(gui_destinations_path(CONFIG_PATH))
    except ValueError as e:
        raise HTTPException(500, str(e)) from e


def _gui_destinations() -> list[dict]:
    return _read_store()[0]


def _gui_searches() -> list[dict]:
    try:
        return read_search_store(gui_searches_path(CONFIG_PATH))
    except ValueError as e:
        raise HTTPException(500, str(e)) from e


def _add_destination(request: AddDestinationRequest) -> dict:
    destination_id = _destination_id(request.name)
    if any(d.id == destination_id for d in cfg.side_trips):
        raise HTTPException(409, f"{request.name} is already being tracked")
    destination = {
        "id": destination_id,
        "name": request.name,
        "country": request.country,
        "airports": request.airports,
        "start_dates": [request.start_date.isoformat()],
        "end_dates": [request.end_date.isoformat()],
        "extended_stay": request.extended_stay,
    }
    _validate_side_trips([*cfg.side_trips, destination])
    _write_gui_destinations([*_gui_destinations(), destination])
    return {"destination": destination, "searches": len(build_searches(cfg))}


NOT_MANAGED = ("'{id}' is not managed by the app yet. config.yaml destinations become editable after the user "
               "clicks \"Move built-in destinations into the app\" on the Add a city tab.")


def _update_destination(destination_id: str, changes: dict) -> dict:
    items = _gui_destinations()
    index = next((i for i, d in enumerate(items) if d["id"] == destination_id), None)
    if index is None:
        raise HTTPException(404, NOT_MANAGED.format(id=destination_id))
    current = items[index]
    cur_start, cur_end = (current.get("start_dates") or [None])[0], (current.get("end_dates") or [None])[0]
    start, end = changes.get("start_date", cur_start), changes.get("end_date", cur_end)
    try:   # validate with the global dates standing in when a destination has none of its own
        merged = AddDestinationRequest(
            name=changes.get("name", current["name"]), country=changes.get("country", current["country"]),
            airports=changes.get("airports", current["airports"]),
            start_date=start or (cfg.dates.side_trip_start or [None])[0], end_date=end or (cfg.dates.return_from or [None])[0],
            extended_stay=changes.get("extended_stay", current.get("extended_stay", False)))
    except ValidationError as e:
        raise HTTPException(422, f"Update is invalid: {e}") from e
    updated = {**current, "name": merged.name, "country": merged.country, "airports": merged.airports,
               "extended_stay": merged.extended_stay}
    if start:
        updated["start_dates"] = [merged.start_date.isoformat()]
    if end:
        updated["end_dates"] = [merged.end_date.isoformat()]
    others = [d for d in cfg.side_trips if d.id != destination_id]
    _validate_side_trips([*others, updated])
    items[index] = updated
    _write_gui_destinations(items)
    return {"destination": updated, "searches": len(build_searches(cfg))}


def _remove_destination(destination_id: str) -> dict:
    items = _gui_destinations()
    if not any(d["id"] == destination_id for d in items):
        raise HTTPException(404, NOT_MANAGED.format(id=destination_id))
    _write_gui_destinations([d for d in items if d["id"] != destination_id])
    return {"removed": destination_id, "searches": len(build_searches(cfg))}


SEARCH_FIELDS = ("name", "shape", "cabin", "travelers", "legs", "note")
NOT_MANAGED_SEARCH = "'{id}' is defined in config.yaml, which is read-only here. Only searches added through the app can be changed."


def _write_gui_searches(items: list[dict]) -> None:
    global cfg
    _atomic_write_yaml(gui_searches_path(CONFIG_PATH), items)
    cfg = load_config(CONFIG_PATH)


def _validate_search(item: dict) -> TrackedSearch:
    try:
        search = TrackedSearch.model_validate(item)
        others = [t for t in cfg.tracked_searches if t.id != search.id]
        Config.model_validate({**cfg.model_dump(), "tracked_searches": [*others, search.model_dump()]})
    except ValidationError as e:
        raise HTTPException(422, "Search is invalid: " + "; ".join(
            f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())) from e
    return search


def _add_search(args: dict) -> dict:
    name = str(args.get("name", "")).strip()
    search_id = _destination_id(name) if name else ""
    if not search_id:
        raise HTTPException(422, "A search needs a name")
    if any(d.id == search_id for d in cfg.side_trips) or any(t.id == search_id for t in cfg.tracked_searches):
        raise HTTPException(409, f"{name} is already being tracked")
    search = _validate_search({"id": search_id[:60], **{k: args[k] for k in SEARCH_FIELDS if k in args}, "name": name})
    _write_gui_searches([*_gui_searches(), search.model_dump()])
    return {"search": search.model_dump()}


def _update_search(search_id: str, changes: dict) -> dict:
    items = _gui_searches()
    index = next((i for i, d in enumerate(items) if d["id"] == search_id), None)
    if index is None:
        if any(t.id == search_id for t in cfg.tracked_searches):
            raise HTTPException(403, NOT_MANAGED_SEARCH.format(id=search_id))
        raise HTTPException(404, f"No tracked search '{search_id}'")
    search = _validate_search({**items[index], **{k: v for k, v in changes.items() if k in SEARCH_FIELDS}})
    items[index] = search.model_dump()
    _write_gui_searches(items)
    return {"search": items[index]}


def _remove_search(search_id: str) -> dict:
    items = _gui_searches()
    if not any(d["id"] == search_id for d in items):
        raise HTTPException(404, NOT_MANAGED_SEARCH.format(id=search_id))
    _write_gui_searches([d for d in items if d["id"] != search_id])
    return {"removed": search_id}


def _config_file_destinations() -> list[dict]:
    with open(CONFIG_PATH) as f:
        return list(read_raw_config(CONFIG_PATH).get("side_trips") or [])


def _migrate_config() -> dict:
    """Copy config.yaml's side-trip destinations (all fields) into the app store and make the store the source of truth.
    config.yaml is not modified; its side-trip list is simply ignored afterwards. Idempotent."""
    items, migrated = _read_store()
    if migrated:
        return {"migrated": 0, "already": True, "destinations": len(cfg.side_trips)}
    have = {d["id"] for d in items}
    moved = [d for d in _config_file_destinations() if d.get("id") not in have]
    _validate_side_trips([*moved, *items])
    _write_gui_destinations([*moved, *items], migrated=True)
    actions.record("migrate_config", f"Moved {len(moved)} built-in destinations into the app", {"ids": [d["id"] for d in moved]})
    return {"migrated": len(moved), "already": False, "destinations": len(cfg.side_trips)}


@app.get("/api/migration")
def migration_status():
    items, migrated = _read_store()
    have = {d["id"] for d in items}
    return {"migrated": migrated, "pending": 0 if migrated else len([d for d in _config_file_destinations() if d.get("id") not in have])}


@app.post("/api/migrate-config")
def migrate_config():
    return _migrate_config()


def _read_gui_destinations(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or []
    if not isinstance(data, list):
        raise HTTPException(500, "GUI destinations file must contain a YAML list")
    return data


@app.post("/api/reload")
def reload_config():
    global cfg
    try:
        cfg = load_config()
    except Exception as e:
        raise HTTPException(400, f"config.yaml is invalid: {e}")
    schedule_job(run_now=False)
    return {"reloaded": True, "searches": len(build_searches(cfg))}


# --- Claude's tools (MCP) and the approval queue --------------------------------------------------

MAX_APP_DESTINATIONS = 30   # each destination adds Google Flights searches; cap what a model can pile on
MAX_APP_SEARCHES = 20       # each flight search costs one Claude question per SlickTrip refresh


def _as_tool_error(fn):
    def run(args: dict):
        try:
            return fn(args)
        except HTTPException as e:
            raise mcp.ToolError(str(e.detail)) from e
        except ValidationError as e:
            raise mcp.ToolError("Invalid arguments: " + "; ".join(
                f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())) from e
    return run


def _tool_list_destinations(_args: dict):
    app_ids = {d["id"] for d in _gui_destinations()}
    search_ids = {d["id"] for d in _gui_searches()}
    destinations = [{"id": d.id, "name": d.name, "country": d.country, "airports": d.airports,
                     "leave_primary": (d.start_dates or [None])[0], "leave_destination": (d.end_dates or [None])[0],
                     "extended_stay": d.extended_stay,
                     "editable": d.id in app_ids,
                     **({} if d.id in app_ids else {"note": "config.yaml destination; user must click 'Move built-in destinations into the app' to make it editable"})}
                    for d in cfg.side_trips]
    searches = [{"id": t.id, "name": t.name, "shape": t.shape, "cabin": t.cabin, "travelers": t.travelers,
                 "legs": [l.model_dump() for l in t.legs], "editable": t.id in search_ids,
                 **{k: v for k, v in slicktrip.summarize(t, history_limit=0).items()
                    if k in ("total", "previous", "change", "lowest")}}
                for t in cfg.tracked_searches]
    return {"destinations": destinations, "slicktrip_searches": searches,
            "note": "slicktrip totals are USD for all travelers on that search, not per person"}


def _tool_best_trips(_args: dict):
    return [{"destination": p["destination"], "plan": p["type"], "total_for_party": p["total"]}
            for p in _best_trips()]


def _tool_add(args: dict):
    if "legs" in args:   # a flight itinerary priced through SlickTrip, not a side-trip destination
        if len(_gui_searches()) >= MAX_APP_SEARCHES:
            raise mcp.ToolError(f"Limit of {MAX_APP_SEARCHES} app-added flight searches reached; ask the user to remove some.")
        result = _add_search(args)
        actions.record("add_search", f"Added flight search {result['search']['name']}", result["search"])
        return result
    if len(_gui_destinations()) >= MAX_APP_DESTINATIONS:
        raise mcp.ToolError(f"Limit of {MAX_APP_DESTINATIONS} app-added destinations reached; ask the user to remove some.")
    result = _add_destination(AddDestinationRequest(**args))
    actions.record("add_destination", f"Added {result['destination']['name']}", result["destination"])
    return result


def _tool_update(args: dict):
    destination_id = str(args.get("id", ""))
    changes = {k: v for k, v in args.items() if k != "id"}
    if any(t.id == destination_id for t in cfg.tracked_searches):
        result = _update_search(destination_id, changes)
        actions.record("update_search", f"Updated flight search {result['search']['name']}", result["search"])
        return result
    result = _update_destination(destination_id, changes)
    actions.record("update_destination", f"Updated {result['destination']['name']}", result["destination"])
    return result


def _tool_request_remove(args: dict):
    """Only queues a request. Nothing here can remove anything; the user approves in the UI."""
    item_id = str(args.get("id", ""))
    search = next((d for d in _gui_searches() if d["id"] == item_id), None)
    if search is not None:
        kind, match = "remove_search", search
    elif any(t.id == item_id for t in cfg.tracked_searches):
        raise mcp.ToolError(NOT_MANAGED_SEARCH.format(id=item_id))
    else:
        kind, match = "remove_destination", next((d for d in _gui_destinations() if d["id"] == item_id), None)
        if match is None:
            raise mcp.ToolError(NOT_MANAGED.format(id=item_id))
    if not actions.pending_for(kind, item_id):
        actions.record(kind, f"Remove {match['name']}", {"id": item_id, "name": match["name"]}, status="pending")
    return (f"Removal of {match['name']} is waiting for the user to approve it in the Ask Claude tab. "
            "It has NOT been removed. Tell the user to approve it there.")


def _tool_refresh(args: dict):
    if args.get("source") == "slicktrip":
        return _start_slicktrip_refresh()   # queues behind this question on the bridge, then prices every search
    return _start_refresh()


_DEST_PROPS = {
    "name": {"type": "string", "description": "City name, e.g. Seoul"},
    "country": {"type": "string"},
    "airports": {"type": "array", "items": {"type": "string"}, "description": "3-letter IATA codes, e.g. [\"ICN\"]"},
    "start_date": {"type": "string", "description": "YYYY-MM-DD: date leaving the primary destination for this stop"},
    "end_date": {"type": "string", "description": "YYYY-MM-DD: date leaving the destination to fly home; after start_date"},
    "extended_stay": {"type": "boolean", "description": "true = no return hop to the primary destination"},
}
_SEARCH_PROPS = {
    "shape": {"type": "string", "enum": ["round-trip", "one-way", "multi-city"],
              "description": "Flight search only. round-trip = outbound leg + reverse return leg; multi-city = 2-5 legs"},
    "legs": {"type": "array", "description": "Flight search only, in date order",
             "items": {"type": "object", "required": ["origin", "destination", "date"], "properties": {
                 "origin": {"type": "string", "description": "IATA airport or city code, e.g. DFW or TYOA"},
                 "destination": {"type": "string"}, "date": {"type": "string", "description": "YYYY-MM-DD"}}}},
    "cabin": {"type": "string", "enum": ["economy", "premium-economy", "business", "first"],
              "description": "Flight search only; default business"},
    "travelers": {"type": "integer", "description": "Flight search only; default 2. Prices are totals for all travelers"},
}
TOOLS = {t.name: t for t in [
    mcp.Tool("list_destinations", "List tracked side-trip destinations and whether each can be edited.",
             {"type": "object", "properties": {}}, _as_tool_error(_tool_list_destinations), read_only=True),
    mcp.Tool("get_best_trips", "Cheapest complete trip per destination with current prices (totals for the whole party).",
             {"type": "object", "properties": {}}, _as_tool_error(_tool_best_trips), read_only=True),
    mcp.Tool("add_destination", "Start tracking a new side-trip destination (name, country, airports, start_date, "
             "end_date), OR a SlickTrip-priced flight search (name, shape, legs; optional cabin, travelers).",
             {"type": "object", "properties": {**_DEST_PROPS, **_SEARCH_PROPS}, "required": ["name"]},
             _as_tool_error(_tool_add)),
    mcp.Tool("update_destination", "Change an app-added destination (dates, airports, name, extended_stay) or "
             "flight search (name, shape, cabin, travelers, legs). Cannot edit config.yaml entries.",
             {"type": "object", "properties": {"id": {"type": "string"}, **_DEST_PROPS, **_SEARCH_PROPS},
              "required": ["id"]},
             _as_tool_error(_tool_update)),
    mcp.Tool("request_remove_destination", "Ask the user to approve removing an app-added destination or flight "
             "search. Nothing is removed until the user approves in the UI.",
             {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
             _as_tool_error(_tool_request_remove)),
    mcp.Tool("refresh_prices", "Start a price refresh now (takes several minutes). Default: the Google Flights "
             "refresh; source=slicktrip refreshes the SlickTrip flight searches (starts after this question ends).",
             {"type": "object", "properties": {"source": {"type": "string", "enum": ["google", "slicktrip"]}}},
             _as_tool_error(_tool_refresh)),
]}

MAX_MCP_BODY = 64_000   # bytes; tool calls are tiny, so anything bigger is refused before it is parsed


@app.post("/mcp")
async def mcp_endpoint(request: Request, authorization: str = Header(default="")):
    """Claude's tool endpoint. Needs the per-question token the app hands the bridge; no UI route is reachable this way."""
    if not assistant.token_valid(authorization.removeprefix("Bearer ").strip()):
        raise HTTPException(401, "Invalid or expired token")
    declared = request.headers.get("content-length") or "0"
    if not declared.isdigit():
        raise HTTPException(400, "Bad Content-Length")
    if int(declared) > MAX_MCP_BODY:
        raise HTTPException(413, "Request too large")
    raw = b""
    async for chunk in request.stream():   # content-length can lie or be absent (chunked): cap what we read
        raw += chunk
        if len(raw) > MAX_MCP_BODY:
            raise HTTPException(413, "Request too large")
    try:
        message = json.loads(raw or b"null")
    except ValueError:
        raise HTTPException(400, "Body must be JSON") from None
    reply = await run_in_threadpool(mcp.handle, message, TOOLS)
    if reply is None:
        return Response(status_code=202)
    return reply


@app.get("/api/actions")
def list_actions():
    return actions.list_recent()


@app.post("/api/actions/{action_id}/approve")
def approve_action(action_id: str):
    action = actions.claim(action_id, "approved")
    if action is None:
        raise HTTPException(404, "No pending action with that id (already handled?)")
    try:
        if action["kind"] == "remove_destination":
            _remove_destination(action["payload"]["id"])
        elif action["kind"] == "remove_search":
            _remove_search(action["payload"]["id"])
        else:
            raise HTTPException(400, f"Cannot run action kind {action['kind']}")
    except HTTPException as e:
        actions.finish(action_id, "failed", str(e.detail))
        raise
    actions.finish(action_id, "applied")
    return {"approved": action_id}


@app.post("/api/actions/{action_id}/reject")
def reject_action(action_id: str):
    if actions.claim(action_id, "rejected") is None:
        raise HTTPException(404, "No pending action with that id (already handled?)")
    return {"rejected": action_id}


# --- Bookings ---------------------------------------------------------------------------------------

@app.get("/api/bookings")
def list_bookings():
    """Bookings with booked cost vs. the best price the tracker has now (per booking), plus totals."""
    items = bookings.list_all()
    plans = _best_trips()
    best_plan = next((p for p in plans if p["total"] is not None), None)
    tracked = [slicktrip.summarize(t, history_limit=0) for t in cfg.tracked_searches]
    out = [{**bookings.public(b), "comparison": bookings.compare(b, tracked, best_plan, cfg.party.size)}
           for b in items]
    spent = [b for b in items if b["status"] in bookings.SPENT_STATUSES]
    return {"bookings": out, "currency": "USD",
            "totals": {"spent_usd": round(sum(b["total_usd"] for b in spent), 2), "count": len(items),
                       "spent_count": len(spent)}}


@app.post("/api/bookings", status_code=201)
def add_booking(booking: bookings.BookingIn):
    if bookings.count() >= bookings.MAX_BOOKINGS:
        raise HTTPException(409, f"Limit of {bookings.MAX_BOOKINGS} bookings reached; delete some first")
    return bookings.public(bookings.create(booking))


@app.delete("/api/bookings/{booking_id}")
def delete_booking(booking_id: str):
    if not bookings.delete(booking_id):
        raise HTTPException(404, "No booking with that id")
    return {"removed": booking_id}


# --- Bulk import ----------------------------------------------------------------------------------

MAX_IMPORT_BODY = 256 * 1024   # bytes, for the whole request (pasted text or multipart upload)
_import_lock = threading.Lock()


def _pydantic_reason(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors())


def _import_destination(raw: dict) -> dict:
    """One raw destination -> the dict stored in user_destinations.yaml. Raises ValueError with a reason."""
    fields = dict(raw)
    if "airports" in fields:
        fields["airports"] = importer.split_airports(fields["airports"])
    for key in ("start_date", "end_date"):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(fields.get(key, ""))):
            raise ValueError(f"{key}: must be a YYYY-MM-DD date")
    try:
        request = AddDestinationRequest(**fields)
    except ValidationError as e:
        raise ValueError(_pydantic_reason(e)) from e
    destination_id = re.sub(r"[^a-z0-9]+", "-", request.name.lower()).strip("-")
    if not destination_id:
        raise ValueError("name must contain letters or numbers")
    return {"id": destination_id, "name": request.name, "country": request.country, "airports": request.airports,
            "start_dates": [request.start_date.isoformat()], "end_dates": [request.end_date.isoformat()],
            "extended_stay": request.extended_stay}


def _import_search(raw: dict) -> dict:
    fields = dict(raw)
    if not fields.get("id"):
        name = str(fields.get("name", ""))
        if not importer.slug(name):
            raise ValueError("a search needs a name (or an id)")
        fields["id"] = importer.slug(name)
    if not isinstance(fields.get("legs"), list) or not all(isinstance(l, dict) for l in fields["legs"]):
        raise ValueError("legs: must be a list of {origin, destination, date}")
    fields["legs"] = [{k: v for k, v in leg.items() if k in importer.LEG_KEYS} for leg in fields["legs"]]
    for leg in fields["legs"]:   # pydantic would also accept other date-likes; the app only speaks YYYY-MM-DD
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(leg.get("date", ""))):
            raise ValueError("legs.date: must be a YYYY-MM-DD date")
    try:
        return _validate_search(fields).model_dump()
    except HTTPException as e:
        raise ValueError(str(e.detail).removeprefix("Search is invalid: ")) from e


def _run_import(text: str, dry_run: bool) -> dict:
    try:
        parsed = importer.parse(text)
    except importer.ImportParseError as e:
        raise HTTPException(400, str(e)) from e
    with _import_lock:
        dest_report = {"added": [], "skipped": []}
        search_report = {"added": [], "skipped": []}
        stored_dests = _gui_destinations()
        stored_searches = _gui_searches()
        taken = {d.id for d in cfg.side_trips} | {t.id for t in cfg.tracked_searches}
        new_dests, new_searches = [], []

        def skip(report, label, reason):
            report["skipped"].append({"item": label, "reason": reason})

        for n, raw in enumerate(parsed["destinations"], 1):
            if n > importer.MAX_ITEMS:
                skip(dest_report, f"destinations[{n - 1}]", f"too many items; only the first {importer.MAX_ITEMS} are read")
                break
            label = str(raw.get("name") or raw.get("_label") or f"destination #{n}")[:80]
            if "_error" in raw:
                skip(dest_report, label, raw["_error"])
                continue
            try:
                dest = _import_destination(raw)
                label = dest["name"]
                if dest["id"] in taken:
                    raise ValueError(f"already tracked (id '{dest['id']}')")
                if len(stored_dests) + len(new_dests) >= MAX_APP_DESTINATIONS:
                    raise ValueError(f"limit of {MAX_APP_DESTINATIONS} app-added destinations reached")
                _validate_side_trips([*cfg.side_trips, *new_dests, dest])
            except HTTPException as e:
                skip(dest_report, label, str(e.detail))
            except ValueError as e:
                skip(dest_report, label, str(e))
            else:
                taken.add(dest["id"])
                new_dests.append(dest)
                dest_report["added"].append(dest)

        for n, raw in enumerate(parsed["searches"], 1):
            if n > importer.MAX_ITEMS:
                skip(search_report, f"searches[{n - 1}]", f"too many items; only the first {importer.MAX_ITEMS} are read")
                break
            label = str(raw.get("name") or raw.get("id") or raw.get("_label") or f"search #{n}")[:80]
            if "_error" in raw:
                skip(search_report, label, raw["_error"])
                continue
            try:
                search = _import_search(raw)
                label = search["name"]
                if search["id"] in taken:
                    raise ValueError(f"already tracked (id '{search['id']}')")
                if len(stored_searches) + len(new_searches) >= MAX_APP_SEARCHES:
                    raise ValueError(f"limit of {MAX_APP_SEARCHES} app-added searches reached")
            except ValueError as e:
                skip(search_report, label, str(e))
            else:
                taken.add(search["id"])
                new_searches.append(search)
                search_report["added"].append(search)

        if not dry_run:
            if new_dests:
                _write_gui_destinations([*stored_dests, *new_dests])
            if new_searches:
                _write_gui_searches([*stored_searches, *new_searches])
            if new_dests or new_searches:
                actions.record("import", f"Imported {len(new_dests)} destinations and {len(new_searches)} searches",
                               {"destinations": [d["id"] for d in new_dests], "searches": [s["id"] for s in new_searches]})
        return {"dry_run": dry_run, "formats": parsed["formats"], "destinations": dest_report,
                "searches": search_report, "unknown_fields": parsed["unknown"]}


def _multipart_fields(content_type: str, body: bytes) -> dict[str, bytes]:
    """Minimal multipart/form-data reader (stdlib only), field name -> raw bytes."""
    from email import message_from_bytes
    msg = message_from_bytes(b"Content-Type: " + content_type.encode("latin-1", "replace") + b"\r\n\r\n" + body)
    if not msg.is_multipart():
        raise HTTPException(400, "Malformed multipart body")
    fields = {}
    for part in msg.get_payload():
        name = part.get_param("name", header="content-disposition")
        if name:
            fields[str(name)] = part.get_payload(decode=True) or b""
    return fields


@app.post("/api/import")
async def bulk_import(request: Request):
    """Add many destinations/searches at once from pasted or uploaded JSON/CSV. Each item is validated on its own;
    bad or duplicate ones are skipped with a reason. `dry_run` reports without writing."""
    declared = request.headers.get("content-length") or "0"
    if not declared.isdigit():
        raise HTTPException(400, "Bad Content-Length")
    if int(declared) > MAX_IMPORT_BODY:
        raise HTTPException(413, "Import is too large (256 KB max)")
    raw = b""
    async for chunk in request.stream():   # content-length can lie or be absent (chunked): cap what we read
        raw += chunk
        if len(raw) > MAX_IMPORT_BODY:
            raise HTTPException(413, "Import is too large (256 KB max)")
    content_type = request.headers.get("content-type", "")
    if content_type.lower().startswith("multipart/form-data"):
        fields = _multipart_fields(content_type, raw)
        if "file" not in fields:
            raise HTTPException(400, "Upload the data in a form field named 'file'")
        text = fields["file"].decode("utf-8-sig", errors="replace")
        dry_run = fields.get("dry_run", b"").decode("ascii", "ignore").strip().lower() in ("1", "true", "yes", "on")
    else:
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            raise HTTPException(400, 'Body must be JSON like {"text": "...", "dry_run": true}') from None
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise HTTPException(422, "Body needs a string field 'text'")
        if not isinstance(body.get("dry_run", False), bool):
            raise HTTPException(422, "'dry_run' must be true or false")
        text, dry_run = body["text"], body.get("dry_run", False)
    if not text.strip():
        raise HTTPException(400, "Nothing to import")
    return await run_in_threadpool(_run_import, text, dry_run)
