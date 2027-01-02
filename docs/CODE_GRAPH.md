# Code graph

Mermaid diagrams of how the code fits together. Each diagram is small so it renders on GitHub.

## How this was made

- **Read directly from code:** module imports (`from . import ...`, `from .x import ...`), FastAPI routes and middleware in `app/main.py`, the scheduler setup, the thread launches, the MongoDB collection names in `app/db.py`, the outbound HTTP calls, the environment variables read, and the Docker/CI files.
- **Inferred (marked "inferred" below):** which module writes to which collection beyond the calls I opened (`app/tracker.py`, `app/db.py`, `app/slicktrip.py`, `app/actions.py`), how route groups in `app/main.py` are categorised, and the bridge-to-app callback path, which comes from docstrings and not from a full read.
- **Not covered:** the contents of `config.yaml`, `.env` and `user-data/`. Only their role is described, never their values. Tests and the static frontend (`app/static/`) are left out.
- This is a snapshot. Re-check the file names against the code if the code has moved.

Legend: solid arrows are code-level imports or calls. Dashed arrows are network calls, file I/O or inferred links.

## 1. Deployment view

From `Dockerfile`, `docker-compose.yml` and `.github/workflows/image.yml` (read directly).

```mermaid
flowchart LR
    Browser["Browser dashboard"]
    subgraph Container["flight-tracker container, port 8000 published as 8085"]
        Uvicorn["uvicorn app.main:app"]
    end
    Mongo[("MongoDB")]
    CfgFile["config.yaml mounted at /config"]
    UserData["user-data/ mounted at /data"]
    Bridge["bridge/claude_bridge.py on a separate host"]
    CI["GitHub Actions image.yml"]
    GHCR["ghcr.io image"]

    Browser -->|"HTTP"| Uvicorn
    Uvicorn -.->|"MONGO_URI"| Mongo
    Uvicorn -.->|"reads"| CfgFile
    Uvicorn -.->|"reads and writes"| UserData
    Uvicorn -.->|"HTTP to BRIDGE_URL"| Bridge
    CI -->|"build and push"| GHCR
    GHCR -.->|"pulled via TAG"| Container
```

The `mongo` service in `docker-compose.yml` is optional (profile `with-mongo`).

## 2. Module dependency graph

Arrows mean "imports". Taken from the import lines of each file in `app/` (read directly).

```mermaid
flowchart TD
    main["app/main.py"]
    tracker["app/tracker.py"]
    plans["app/plans.py"]
    searches["app/searches.py"]
    config["app/config.py"]
    db["app/db.py"]
    alerts["app/alerts.py"]
    prov["app/providers/__init__.py"]
    google["app/providers/google.py"]
    serpapi["app/providers/serpapi.py"]
    assistant["app/assistant.py"]
    slicktrip["app/slicktrip.py"]
    auth["app/auth.py"]
    mcp["app/mcp.py"]
    actions["app/actions.py"]
    bookings["app/bookings.py"]
    importer["app/importer.py"]

    main --> tracker
    main --> plans
    main --> searches
    main --> config
    main --> db
    main --> assistant
    main --> slicktrip
    main --> auth
    main --> mcp
    main --> actions
    main --> bookings
    main --> importer
    tracker --> db
    tracker --> alerts
    tracker --> config
    tracker --> plans
    tracker --> prov
    tracker --> google
    tracker --> serpapi
    tracker --> searches
    plans --> config
    plans --> searches
    searches --> config
    alerts --> config
    slicktrip --> assistant
    slicktrip --> db
    slicktrip --> config
    assistant --> auth
    actions --> db
    bookings --> db
    bookings --> config
    prov --> searches
    google --> prov
    google --> searches
    serpapi --> searches
```

Notes:

- `app/main.py` also imports `yaml`, APScheduler and FastAPI, so it holds the HTTP layer, the scheduler and the config-file edits.
- `app/mcp.py` imports nothing from the app. `app/main.py` supplies the tool handlers.
- Standalone, with no imports from `app/`: `bridge/claude_bridge.py` (standard library only), `scripts/export_archive.py` and `scripts/import_archive.py`.

## 3. HTTP layer and middleware

From the decorators in `app/main.py` (read directly). Route groups are summarised, not exhaustive.

```mermaid
flowchart TD
    Req["Incoming request"]
    Login["middleware require_login"]
    RO["middleware read_only_when_archived"]
    Public["public paths: healthz, mcp, auth, two static files"]
    L401["401 or login.html"]
    R403["403 read-only"]
    Routes["route handlers"]

    Req --> Login
    Public -.-> Login
    Login -->|"auth disabled, public path or valid cookie"| RO
    Login -->|"no valid session"| L401
    RO -->|"archived and method is not GET"| R403
    RO -->|"allowed"| Routes
```

```mermaid
flowchart LR
    Routes["app/main.py routes"]
    Read["read: overview, history, sparklines, searches, search_history, alternatives, slicktrip, actions, bookings"]
    Run["run: /api/run, /api/flex/run, /api/slicktrip/refresh"]
    Edit["edit: /api/destinations, migrate-config, reload, import"]
    Ask["assistant: /api/ask, /api/assistant"]
    Tools["/mcp tool endpoint"]
    Appr["/api/actions approve and reject"]
    Book["/api/bookings"]

    Routes --- Read
    Routes --- Run
    Routes --- Edit
    Routes --- Ask
    Routes --- Tools
    Routes --- Appr
    Routes --- Book
```

The route paths are read from the decorators. Grouping them into these categories is my own (inferred).

## 4. Price refresh flow

From `app/main.py` (`schedule_job`, `/api/run`) and `app/tracker.py` (`run_all`, `_price_searches`, `_record_plans`). Read directly.

```mermaid
sequenceDiagram
    participant S as APScheduler job refresh
    participant U as POST api run thread
    participant T as tracker.run_all
    participant SR as searches.build_searches
    participant P as providers
    participant M as MongoDB
    participant PL as plans.compute_plans
    participant A as alerts.notify

    S->>T: every schedule.interval_hours
    U->>T: manual trigger
    T->>SR: build the search list from config
    T->>M: insert into runs
    loop each search
        T->>P: google or serpapi search
        P-->>T: offers and min_price
        T->>M: insert into quotes
    end
    T->>PL: compute plans from latest quotes
    T->>M: read plan_history, insert new rows
    T->>A: notify on new low or target met
    T->>M: update runs with finish time
```

Details read from the code:

- A lock makes a second concurrent `run_all` return `None`.
- The scheduler job uses `max_instances=1` and `coalesce=True`.
- Google requests wait `schedule.request_delay_seconds` between calls. A failed Google request is retried once after 30 seconds.
- SerpApi calls are counted against `providers.serpapi_monthly_budget` by counting `quotes` documents for the month.

## 5. Flexible-date flow

`POST /api/flex/run` starts `tracker.run_flex` in a thread (`app/main.py`, `app/tracker.py`). The entry points and helper names are read directly. The step order is inferred from the helper names and the README.

```mermaid
flowchart LR
    API["POST /api/flex/run"] --> Thread["thread: tracker.run_flex"]
    Thread --> Cand["plans.flex_candidates"]
    Cand --> Grid["searches.flex_dates"]
    Grid --> Price["price with providers"]
    Price --> Quotes[("quotes")]
    Quotes --> Alt["GET /api/alternatives uses plans.alternatives"]
```

## 6. Claude assistant and MCP flow

Read directly: `app/assistant.py` (`request`, `ask`, `mint_token`, `token_valid`), `app/slicktrip.py` (`refresh`), `app/mcp.py` (`handle`), the `/mcp` route and `TOOLS` list in `app/main.py`, and the docstring of `bridge/claude_bridge.py`. The callback from Claude Code to `/mcp` is inferred from those docstrings and the bearer-token check in the `/mcp` route.

```mermaid
sequenceDiagram
    participant UI as Dashboard
    participant Main as app/main.py
    participant Asst as app/assistant.py
    participant Br as bridge/claude_bridge.py
    participant CC as claude CLI headless
    participant ST as SlickTrip MCP
    participant Act as app/actions.py

    UI->>Main: POST /api/ask
    Main->>Asst: ask with trip context
    Asst->>Br: POST /ask with bearer token
    Br->>CC: run claude with no built-in tools
    CC-->>ST: flight search, inferred from docstring
    CC-->>Main: POST /mcp with tools token, inferred
    Main->>Act: record change or pending removal
    Br-->>Asst: answer and session_id
    Asst-->>Main: answer
    Main-->>UI: answer
```

- `TOOLS` in `app/main.py` include `list_destinations`, `get_best_trips`, `add_destination`, `update_destination`, `request_remove_destination` and `refresh_prices`. There may be more that I did not list.
- Removals are stored as `pending` actions. The user approves or rejects them through `/api/actions/{id}/approve` and `/reject`.
- `slicktrip.refresh` (started by `POST /api/slicktrip/refresh`) goes through `assistant.request` and stores results in `slicktrip_prices`. The call chain inside is inferred from imports.

## 7. Background jobs and threads

| Job | Started by | Code | Notes |
|---|---|---|---|
| Scheduled price refresh | APScheduler `BackgroundScheduler`, job id `refresh`, started in `lifespan` (`app/main.py`) | `tracker.run_all` | First run 5 s after boot if `schedule.run_on_startup`. Not started in archived mode. |
| Manual refresh | `POST /api/run` | `tracker.run_all` in a daemon thread | Shares the lock with the scheduled job. |
| Flexible-date pricing | `POST /api/flex/run` | `tracker.run_flex` in a daemon thread | One run at a time. |
| SlickTrip refresh | `POST /api/slicktrip/refresh` | `slicktrip.refresh` in a daemon thread | Guarded by `slicktrip.state["running"]`. |

All four rows are read directly from `app/main.py`.

## 8. Data stores

Collections are defined in `app/db.py` (read directly). The writer links come from the call sites I opened, and the reads from `app/main.py` are inferred.

```mermaid
flowchart LR
    tracker["app/tracker.py"]
    slicktrip["app/slicktrip.py"]
    actions["app/actions.py"]
    bookings["app/bookings.py"]
    main["app/main.py"]

    quotes[("quotes")]
    hist[("plan_history")]
    runs[("runs")]
    stp[("slicktrip_prices")]
    act[("actions")]
    book[("bookings")]

    tracker --> quotes
    tracker --> hist
    tracker --> runs
    slicktrip --> stp
    actions --> act
    bookings --> book
    main -.->|"reads, inferred"| quotes
    main -.->|"reads, inferred"| hist
```

Other stores:

- `config.yaml` (path from `CONFIG_PATH`) is read by `app/config.py`.
- The app-managed destination and search YAML files live under `user-data/` (paths from `GUI_DESTINATIONS_PATH` and `GUI_SEARCHES_PATH`). They are read by `app/config.py`. Who writes them is inferred to be `app/main.py`.
- `scripts/export_archive.py` and `scripts/import_archive.py` dump and restore every collection as `mongo/<collection>.jsonl`, plus config and user-data files, with a manifest of SHA-256 hashes (from the script docstring and code).
- Older plan-type and destination ids are translated on read, not rewritten (`LEGACY_PLAN_TYPES` in `app/db.py`).

## 9. External services

Read directly from the calling code.

```mermaid
flowchart LR
    G["app/providers/google.py"] -.->|"fast_flights library"| GF["Google Flights"]
    S["app/providers/serpapi.py"] -.->|"HTTPS GET search.json"| SA["SerpApi"]
    Al["app/alerts.py"] -.->|"POST ntfy_url"| Ntfy["ntfy server"]
    Al -.->|"POST discord_webhook"| Discord["Discord webhook"]
    As["app/assistant.py"] -.->|"POST BRIDGE_URL/ask"| Br["bridge/claude_bridge.py"]
    Br -.->|"subprocess"| Claude["claude CLI"]
    Prov["app/providers/__init__.py"] -.->|"builds a link, no request"| GLink["Google Flights URL"]
```

## 10. Configuration and environment

Names only, no values. Read from `app/*.py` and `bridge/claude_bridge.py`.

| Variable | Read in | Purpose |
|---|---|---|
| `MONGO_URI`, `MONGO_DB` | `app/db.py`, `scripts/export_archive.py` | Database connection. |
| `CONFIG_PATH` | `app/config.py` | Location of `config.yaml`. |
| `GUI_DESTINATIONS_PATH`, `GUI_SEARCHES_PATH` | `app/config.py` | App-managed YAML stores. |
| `SERPAPI_KEY` | `app/config.py` | Enables SerpApi. |
| `APP_PASSWORD_HASH`, `SESSION_SECRET` | `app/auth.py` | Dashboard login. |
| `TRACKER_MODE` | `app/config.py` | `archived` makes the app read-only. |
| `BRIDGE_URL`, `BRIDGE_TOKEN`, `APP_BASE_URL` (older spellings `CLAUDE_BRIDGE_URL`, `CLAUDE_BRIDGE_TOKEN`, `APP_URL`) | `app/assistant.py` | Claude bridge client. |
| `BRIDGE_TOKEN`, `CLAUDE_BIN`, `MCP_SERVER_NAME`, `BRIDGE_ALLOWED_APP_URL`, `BRIDGE_ALLOWED_CLIENTS`, `BRIDGE_TIMEOUT` | `bridge/claude_bridge.py` | Bridge server settings. |

`.env.example` lists the expected names. `.env` itself was not opened.
