# Trip Flight Tracker

Self-hosted tracker for the flights of one trip. You describe the trip (home airport(s), a primary destination, optional side-trip stops, dates, cabins, party size) and it keeps pricing every route on a schedule, stores the history in MongoDB, and shows the cheapest complete trip for each side trip in a web dashboard. It can also keep a record of what you actually booked, and be switched to a read-only **archived** mode once the trip is over.

It started as a wedding-and-honeymoon flight tracker; that setup lives on as a sample ([`config.wedding.example.yaml`](config.wedding.example.yaml), see [Example: the wedding trip](#example-the-wedding-trip)).

## What it compares

For each side-trip destination, each entry airport (the primary destination itself, or another airport plus a cheap hop to it) and each date combination, it builds full trip plans:

| Plan | Flights |
|---|---|
| **Round trip + side trip** | home⇄entry-airport long-haul round trip, primary-destination⇄side-trip regional flights (round trip or two one-ways, whichever is cheaper), then home from the primary destination |
| **Open jaw** | home→entry airport, primary destination→side trip, side trip→home. No backtracking to the primary destination |
| **Multi-city** *(SerpApi only)* | Same route as open jaw, but both long-haul legs on one ticket. Often cheaper than two one-ways |
| **Primary destination only** | Baseline with no side trip, so you can see what the side trip adds |

For extended stays, the **All plans** tab compares separate home→primary-destination and destination→home tickets against those long-haul legs on one multi-city ticket. Both totals include the separately priced hop from the primary destination to the stop. Multi-city pricing requires `SERPAPI_KEY`; separate-ticket estimates are still tracked without it.

All prices are **totals for the whole party** (`party.size` travelers, which is what Google Flights returns when you search for that many adults). The dashboard also shows the per-person price.

### Avoiding hops

Every plan records its `hops` (an entry airport other than the primary destination adds a hop; so do the hop from a stop to a `fly_home_from` hub and `fly_out_via` hops), a `hop_count`, and a `hop_label` of `direct` or `hop`. `total` is always the real price. To keep the trip simple, each hop plan also gets a `rank_score = total + penalty`, and plans are sorted and the "best" trip is picked by `rank_score`. A hop entirely between the `hop_penalty.regional_airports` adds `hop_penalty.regional_usd`; any other hop adds `hop_penalty.max_usd`; a plan's total penalty is capped at `max_usd`. So a hop plan only outranks the comparable no-hop plan when it is cheaper by **more** than the penalty (ties go to no-hop). Hop plans stay listed with a "hop saves $X" / "hop costs $X more" tag against the same itinerary and dates without the hop. The dashboard has a **No-hop only** toggle (client-side, `hop_count == 0`).

### Flexible dates

The scheduled job only searches the core `dates`, so its search count doesn't change. The wider grid is on demand: **Alternatives & flexible dates → Search flexible dates** on a destination's card in the dashboard, or `POST /api/flex/run?destination_id=<id>`. It takes the destination's `flex.top_candidates` cheapest plan shapes (type + home airport + entry airport + airport) from the latest core-date prices and prices them over `flex.outbound` × `flex.return_from` (keeping that plan's side-trip start). It runs in a background thread like `/api/run` (one run at a time, `409` if busy; `422` if nothing is priced yet or the grid was priced within the last `schedule.interval_hours`), waits `request_delay_seconds` between Google requests, counts against `providers.serpapi_monthly_budget`, and stores quotes like any other run. It does not touch plan history or alerts. Searches already priced within the refresh interval are skipped.

`flex.latest_home_arrival` is enforced everywhere. Round-trip plans fly back to the primary destination on `return_from` and home `home_after_return_days` later, so a late `return_from` can exist only for open-jaw and multi-city plans (which fly home that day). Arrival is compared by calendar date; an overnight flight that lands the next day is not accounted for.

`GET /api/alternatives?destination_id=<id>` (use `primary-only` for the baseline) returns, from the latest quotes over the core and flex dates: a date `matrix` (outbound × return-from date, cheapest total and plan type per cell, `null` if unpriced), the `top` 5 plans with `delta` vs. the best, a `near_dates` flag (a cheaper plan exists within ±1 day of your core dates, with the savings), and the last flex run. Both endpoints sit behind the login like `/api/run`.

## Run it

```bash
cp .env.example .env                     # set MONGO_URI to your Mongo server
cp config.example.yaml config.yaml       # then edit: your airports, dates, party size, side trips
docker compose up -d --build
```

Then open `http://<host>:8085`. The first refresh starts 5 seconds after boot and takes several minutes, because the scraper waits between requests so Google doesn't block it. After that it refreshes every `schedule.interval_hours` (default 12).

No Mongo yet? Use the bundled one:

```bash
docker compose --profile with-mongo up -d --build   # and set MONGO_URI=mongodb://mongo:27017
```

Data goes in the `wedding_flights` database by default (a name kept from the first version so existing data stays readable; set `MONGO_DB` to use another), in the collections `quotes`, `plan_history`, `runs`, `slicktrip_prices`, `actions` (changes Claude made and removals awaiting approval) and `bookings`.

### Deployment

GitHub Actions builds and publishes the image to GHCR. Every push to `main` publishes `ghcr.io/jozifsoriano/wedding-flight-tracker:latest`, and every `v*` tag (e.g. `v1.2.0`) publishes a versioned image (`:1.2.0`). To run a published image instead of building locally, set `TAG` and pull:

```bash
TAG=latest docker compose pull flight-tracker && TAG=latest docker compose up -d
```

## Configuration (`config.yaml`)

[`config.example.yaml`](config.example.yaml) is the minimal starting point; [`config.wedding.example.yaml`](config.wedding.example.yaml) uses every option.

- **`name`**: shown in the dashboard header.
- **`party.size`**: travelers on every search (1-9).
- **`home_airports`**: where you fly from and back to (a list; every combination with the other airports is priced, the first is the main one).
- **`primary_destination`**: the airport or city code every plan reaches.
- **`entry_airports`**: long-haul arrival airports to compare (default: just the primary destination). An entry airport other than the primary destination is priced with a regional hop to it.
- **`cabins`**: `long_haul` (home ⇄ entry airport) and `regional` (hops and side-trip flights).
- **`dates`**: `outbound` (leave home), `side_trip_start` (leave the primary destination for a side trip; optional), `return_from` (leave the last stop for home). Every combination is searched, so keep each list to 1–3 dates. Destination-specific `start_dates` and `end_dates` override the side-trip dates for that stop. `connector_offset_days` and `home_after_return_days` shift the hop and the flight home.
- **`side_trips[]`**: optional destinations or extra stops (`id`, `name`, `country`, `airports`, plus optional notes `from_primary`, `season`, `vibe`, `entry`, `tip`). `extended_stay: true` means no return hop to the primary destination. **`fly_home_from`**: airports with no long-haul fares to your home airport get an open-jaw plan with a regional hop to this hub and a long-haul flight home from there. **`fly_out_via`**: price the side-trip flights from this hub when the route can't be priced as one ticket (plus a hop between the primary destination and the hub).
- **`flex`**: flexible dates, priced **on demand only** (see [Flexible dates](#flexible-dates)). `outbound` and `return_from` list the extra dates to try; `latest_home_arrival` is a hard cap on the date any plan lands back home; `top_candidates` (default 3) is how many of a destination's cheapest plan shapes get the full grid. Leave them empty to turn it off.
- **`hop_penalty`**: `max_usd` (default 300), `regional_usd` (default 100) and `regional_airports` (default none), totals for the whole party. See [Avoiding hops](#avoiding-hops).
- **`alerts`**: set `ntfy_url` and/or `discord_webhook` to get a push when a destination hits a new low (`min_drop_pct`), or when any full trip drops under `target_total`.
- **`mode`**: `active` (default) or `archived`, see [Archived mode](#archived-mode).

After editing `config.yaml`, click **Searches → Reload config.yaml** in the UI. GUI-added destinations are saved separately and reloaded immediately. Schedule changes take effect from the next run.

### Upgrading from the wedding-specific version

Old config files keep working unchanged; they are mapped to the new keys when loaded (new keys win if both are present):

| Old | New |
|---|---|
| `home: DFW` | `home_airports: [DFW]` |
| `wedding_city` | `primary_destination` |
| `gateways` | `entry_airports` |
| `honeymoon` (list) | `side_trips` |
| `party.adults` | `party.size` |
| `dates.honeymoon_start` / `honeymoon_end` | `dates.side_trip_start` / `dates.return_from` |
| `flex.honeymoon_end` | `flex.return_from` |
| `hop_penalty.vietnam_usd` | `hop_penalty.regional_usd` |
| destination `from_dad` / `march` | `from_primary` / `season` |

A config that uses the old top-level or date keys also keeps the old defaults (home `DFW`, primary destination `DAD`) and treats the Vietnamese airports as the regional set for hop penalties, so prices and rankings come out the same. `user-data/user_destinations.yaml` and `user_searches.yaml` are read the same way. Existing MongoDB collections are not modified: plan-history rows stored with the old baseline names (`wedding` / `wedding-only`) are read as `primary_only` / `primary-only`, and `/api/history`, `/api/alternatives` and the other destination endpoints still accept `wedding-only`. API fields were renamed with the schema (for example `trip.home_airports`, `trip.primary_destination`, `plan.entry_airport`, `dates.return_from`).

## Bookings

The **Bookings** tab (and `/api/bookings`) records trips you actually planned or bought, next to the tracked prices. Nothing is hard-coded: add yours through the form or the API.

```bash
curl -X POST http://localhost:8085/api/bookings -H 'Content-Type: application/json' -d '{
  "vendor": "Example Travel", "total_usd": 4200, "cabin": "business", "travelers": 2,
  "status": "booked", "booked_at": "2027-01-15", "confirmation": "ABC123", "notes": "",
  "legs": [{"origin": "JFK", "destination": "LIS", "date": "2027-05-01", "flight_number": "XX123", "airline": "Example Air"},
           {"origin": "LIS", "destination": "JFK", "date": "2027-05-10", "flight_number": "XX124"}]}'
```

- `GET /api/bookings`: all bookings (newest first), each with a `comparison`, plus totals (`spent_usd` counts the `booked`, `ticketed` and `flown` ones; `planned` and `cancelled` are listed but not counted).
- `POST /api/bookings` (201): `vendor`, `total_usd` (all travelers together), `cabin`, `travelers` and 1-12 `legs` are required; `status` is `planned`/`booked`/`ticketed`/`flown`/`cancelled` (default `booked`); `booked_at` (date), `confirmation`, `notes` are optional, and each leg may carry `flight_number` and `airline`. Up to 200 bookings.
- `DELETE /api/bookings/{id}`.
- **Booked cost vs best tracked price**: `comparison.best_tracked_usd` is scaled to the booking's traveler count. It uses the cheapest SlickTrip search with the same cabin and the same route (origin/destination of every leg) when there is one (`comparable: true`); otherwise the cheapest complete plan (`comparable: false`, because a plan can include other legs). `delta_usd` is booked minus tracked: positive means the tracker now sees a lower price than you paid. `null` when nothing is priced yet.

Bookings sit behind the login like every other `/api` route and are included in [the archive](#archive-and-restore).

## Archived mode

Once the trip is over (or booked and no longer worth tracking) the app can stay up as a record: set `TRACKER_MODE=archived` in `.env`, or `mode: archived` in `config.yaml` (the environment variable wins, and `TRACKER_MODE=active` turns it back on).

In archived mode the scheduler never starts and there is no startup refresh, nothing is written to MongoDB at startup, and **every request that is not a read (`GET`/`HEAD`) is refused with `403`**, except the login/logout endpoints. That covers refreshes (`/api/run`, `/api/flex/run`, `/api/slicktrip/refresh`, `/api/reload`), edits, imports, bookings, approvals, and the Claude features (`/api/ask`, `/mcp`; `/api/assistant` and `/api/slicktrip` report the bridge as disabled). The dashboard, price history, bookings and everything else read-only keep working, with a banner and without the buttons that would write. Login behaviour is unchanged.

## Archive and restore

`scripts/export_archive.py` dumps every Mongo collection plus `config.yaml` and the `user-data` folder into a timestamped folder; `scripts/import_archive.py` puts it back.

```bash
python scripts/export_archive.py --out ./archives            # or, in Docker:
docker compose run --rm flight-tracker python scripts/export_archive.py --out /data/archives

# archives/trip-archive-20270601T120000Z/
#   manifest.json            format version, time, per-file document counts and SHA-256 checksums
#   mongo/<collection>.jsonl one MongoDB extended-JSON document per line (types such as dates round-trip exactly)
#   config/config.yaml       the config as it is on disk
#   user-data/*.yaml         user_destinations.yaml, user_searches.yaml, ...

python scripts/import_archive.py archives/trip-archive-20270601T120000Z --dry-run
python scripts/import_archive.py archives/trip-archive-20270601T120000Z
```

Both scripts read `MONGO_URI`, `MONGO_DB`, `CONFIG_PATH` and `GUI_DESTINATIONS_PATH` like the app (flags override them: `--mongo-uri`, `--db`, `--config`, `--user-data`, `--config-dest`, `--user-data-dest`). The archive contains personal trip data (bookings, confirmation numbers) and the alert webhook URLs from the config, so keep it private; `--redact-secrets` blanks the webhook URLs in the config copy. The import verifies every checksum and count first and refuses to write anything if the archive is damaged. It also refuses to touch a collection that already has documents or a file that already exists unless you choose `--merge` (add missing documents), `--replace` (drop and restore the collection) or `--force` (overwrite files); `--no-mongo` / `--no-files` restore only one half.

## Data sources

- **`google`** (default, free): scrapes Google Flights with the [`fast-flights`](https://github.com/AWeirdDev/flights) library, directly from your server's IP. It can't price multi-city tickets. If Google changes its page markup the scraper can break until the library is updated (`pip` pin in `requirements.txt`).
- **`serpapi`** (optional, paid): put `SERPAPI_KEY` in `.env` to turn on true multi-city tickets (one set of searches per entry airport × side-trip hub). `serpapi_monthly_budget` caps usage. The free tier (~250/month) is enough for multi-city searches at a 12h interval with a few dates.

## Login

Set `APP_PASSWORD_HASH` (and `SESSION_SECRET`) in `.env` to put the whole app behind a password. Generate them with
`docker compose run --rm -it flight-tracker python -m app.auth`, paste the two lines into `.env` in single quotes, and recreate the container.
Sessions are a signed HttpOnly, SameSite=Strict cookie (7 days; `Secure` when served over HTTPS); five wrong passwords from one address lock
it out for five minutes. `/healthz` (Docker healthcheck) and `/mcp` (its own per-question token) are the only paths open without a session.
Without `APP_PASSWORD_HASH` the dashboard stays open as before, but **Ask Claude and Claude's tools stay off**.

## Managing the built-in destinations

Destinations in `config.yaml` are read-only until you click **Move built-in destinations into the app** on the *Add a city* tab. That copies
them, with every field, into `user-data/user_destinations.yaml`, which becomes the source of truth (`config.yaml`'s destination list is then
ignored and the file is never modified). After that you and Claude can edit or remove any of them. To undo it, delete the `migrated: true`
line from that file.

## Bulk import

The **Import** tab (and `POST /api/import`) adds many destinations and SlickTrip searches at once from data exported by a Claude chat. Paste into the box or load a `.json`/`.csv`/`.txt` file, click **Preview** (a dry run that writes nothing), then **Import**. The tab has a copyable prompt to paste at the end of a chat so Claude outputs the right format.

`POST /api/import` sits behind the login like every other `/api` route. Send JSON `{"text": "<pasted>", "dry_run": false}` or a multipart upload with the data in a `file` field (optional `dry_run` form field). The body is capped at 256 KB (`413`); text with no JSON/CSV in it is a `400`.

- **JSON:** `{"destinations": [...], "searches": [...]}` (either key optional; a bare array is read as destinations). A destination has `name`, `country`, `airports` (list, or `"HND;NRT"` / `"HND,NRT"`), `start_date`, `end_date` (YYYY-MM-DD) and optional `extended_stay` (default true). A search is the tracked-search shape: `id` (made from `name` if missing), `name`, `shape` (`round-trip`/`one-way`/`multi-city`), `cabin`, `travelers`, `legs` `[{origin, destination, date}]`, `note`. ```` ```json ```` fences and prose around the JSON are ignored (the first JSON object/array is used).
- **CSV** (header row required, detected from the header): destinations use `name,country,airports,start_date,end_date,extended_stay`; searches use `search_id,name,shape,cabin,travelers,origin,destination,date,note` with one row per leg, and rows sharing a `search_id` become one search (search-level fields come from the first row that has them). Both kinds can be pasted together separated by a blank line.

Every item is validated on its own with the same rules as adding it by hand. The response is `{dry_run, formats, destinations: {added, skipped: [{item, reason}]}, searches: {...}, unknown_fields}`. Duplicates (same id as anything already tracked, `config.yaml` included, or earlier in the same paste), invalid items, and items past the caps (30 app-added destinations, 20 app-added searches) are skipped with a reason rather than failing the import. Unknown keys are ignored and listed in `unknown_fields`. Each store is written once, atomically, and a real import is recorded in the actions log. Input is treated as untrusted: it is never parsed as YAML or evaluated, and control characters are stripped.

## SlickTrip prices

[SlickTrip](https://mcp.slicktrip.com/mcp) is a second price source next to Google Flights, for the exact itineraries in `tracked_searches` in `config.yaml`: round trip, one-way, or multi-city (open-jaw, or 3 legs). Each search has its own `cabin` (default `business`) and `travelers` (default `2`), and codes may be airports or city codes (`TYOA` = Tokyo). See `config.wedding.example.yaml` for a full list.

SlickTrip needs an OAuth login that lives on the bridge machine, so **the app never calls SlickTrip and holds no SlickTrip credential**. **Refresh SlickTrip prices** (SlickTrip prices tab, `POST /api/slicktrip/refresh`, or Claude's `refresh_prices` tool with `source: slicktrip`) asks Claude through the bridge, one question per search, to run `search_flights` (with `legs` for multi-city) and answer with one strict JSON object. It is on demand only, not part of the 12-hour schedule, because each search is a Claude question (about a minute each, one at a time) and uses your Claude plan. Those questions get SlickTrip only, never the app's tools.

The answer is treated as untrusted text and parsed defensively (`app/slicktrip.py`): it must be a JSON object for the right search, with the same cabin and traveler count, a finite USD `total_usd` between 0 and 250,000, and a total (not per-person) scope. Anything else is stored as `invalid` with the reason and shown in the tab, never as a price. Only `https://*.slicktrip.com` links are kept; a price that moves more than 50% is kept but flagged. Instructions inside an answer are never followed.

Each result is a document in `slicktrip_prices` with timestamp, `source: slicktrip`, `cabin`, `travelers`, `shape`, `legs`, `total_usd` and the SlickTrip `url`, so history accumulates. **Every SlickTrip price is the total for all travelers on that search, in USD, not per person.** The tab shows the change vs. the previous price (▼ down / ▲ up), a "lowest seen" badge, and the lowest price so far. `GET /api/slicktrip` returns the same data.

Searches in `config.yaml` are read-only. Searches added in the app (or by Claude's `add_destination` tool with `shape` + `legs`) are stored in `user_searches.yaml` next to `user_destinations.yaml` (override with `GUI_SEARCHES_PATH`), up to 20.

## Ask Claude (Claude Code + SlickTrip MCP)

The **Ask Claude** tab sends questions, plus your cheapest tracked trips, to a small bridge on a machine that has Claude Code
(see [`bridge/README.md`](bridge/README.md)). That machine holds the SlickTrip OAuth login (`https://mcp.slicktrip.com/mcp`), so no SlickTrip
credential lives in this app. Set `BRIDGE_URL` and `BRIDGE_TOKEN` in `.env` for chat. Follow-up questions keep their context through the bridge's `session_id` until you click **New chat**. A busy bridge (it handles one question at a time) is retried with backoff; other failures show a specific message (bad token, client not allowed, Claude error, timeout after about 3 minutes). Prompts and tokens are never logged.

Set `APP_BASE_URL` (how the bridge reaches this app) and Claude can also **manage the tracker** through the app's own MCP endpoint
(`POST /mcp`, streamable HTTP with JSON replies; tools: `list_destinations`, `get_best_trips`, `add_destination`, `update_destination`, `request_remove_destination`,
`refresh_prices`):

- Adds and edits apply immediately and are logged under **Changes by Claude** in the tab.
- **Removals never run on Claude's say-so.** `request_remove_destination` only queues a request; it stays in the tab until you click **Approve** or **Deny**.
- Claude can only change destinations and flight searches the app manages (added in the app, or destinations moved in from `config.yaml` as above), up to 30 destinations and 20 searches. `config.yaml` flight searches are always read-only.
- `/mcp` only accepts a one-question token the app mints when you ask and revokes when the answer returns (it also expires after 5 minutes). Tokens are compared in constant time, the token is checked before the body is read, and bodies over 64 KB are refused. The tools and the Ask tab require the login above.

The bridge registers the app's tools under the MCP server name `tracker` (it was `wedding` in the first version; the app doesn't care about the name, but redeploy `bridge/claude_bridge.py` to pick up the neutral system prompt, and set the optional `BRIDGE_TRIP_CONTEXT` to give Claude a one-line description of your trip).

## Environment variables

Set these in `.env` (see `.env.example`; never commit real values). Defaults are what the code uses when the variable is unset.

| Variable | Used by | Purpose |
|---|---|---|
| `MONGO_URI` | app, scripts | MongoDB connection string. Default `mongodb://localhost:27017` |
| `MONGO_DB` | app, scripts | Database name. Default `wedding_flights` (kept so existing data stays readable) |
| `TRACKER_MODE` | app | `archived` = read-only record, see [Archived mode](#archived-mode). Overrides `mode:` in the config |
| `SERPAPI_KEY` | app | Optional. Enables SerpApi multi-city searches |
| `APP_PASSWORD_HASH`, `SESSION_SECRET` | app | Optional password login (see [Login](#login)). Without the hash the app is open and the Claude features are off |
| `BRIDGE_URL`, `BRIDGE_TOKEN` | app | Enable the Ask Claude tab and SlickTrip prices (requires login). Older names `CLAUDE_BRIDGE_URL`, `CLAUDE_BRIDGE_TOKEN` still work |
| `APP_BASE_URL` | app | URL the bridge uses to reach this app; enables Claude's `/mcp` tools. Older name `APP_URL` still works |
| `GUI_SEARCHES_PATH` | app | Where app-added SlickTrip searches are stored. Default `user_searches.yaml` next to the destinations file |
| `CONFIG_PATH` | app, scripts | Path to `config.yaml`. Default `/config/config.yaml` for the app (set in the Dockerfile) |
| `GUI_DESTINATIONS_PATH` | app, scripts | Where GUI-managed destinations are stored. `docker-compose.yml` sets `/data/user_destinations.yaml` |
| `TAG` | compose | Image tag to build/pull. Default `dev` |

The bridge process has its own variables (its `BRIDGE_TOKEN` is the same secret as the app's `BRIDGE_TOKEN`; plus `BRIDGE_ALLOWED_APP_URL`, `BRIDGE_TRIP_CONTEXT`, …); see [`bridge/README.md`](bridge/README.md).
`docker-compose.yml` also sets `TZ: America/Chicago`.

## Architecture

```
config.yaml ─┐                                    ┌─ Google Flights (fast-flights)
user-data/   ├─► searches.py ─► tracker.py ──────►┤
 user_destinations.yaml ─┘      (run_all)          └─ SerpApi (multi-city, optional)
                                   │ quotes
                                   ▼
                               MongoDB ◄── plans.py (cheapest complete trips) ──► alerts.py (ntfy / Discord)
                                   ▲  ▲
 browser ──► FastAPI (main.py) ────┘  └── bookings.py          /mcp ◄── Claude bridge ◄── Ask Claude tab
             + static dashboard (app/static)
```

| Module | Role |
|---|---|
| `app/main.py` | FastAPI app: dashboard API, login middleware, archived-mode guard, APScheduler job (interval from `schedule.interval_hours`), `/healthz` |
| `app/config.py` | Pydantic models for `config.yaml`, the backward-compat loader for the old keys, archived-mode flag; merges in GUI-managed destinations |
| `app/searches.py` | Expands config dates × airports × destinations into the list of concrete `Search`es (de-duplicated by key) |
| `app/tracker.py` | `run_all`: prices each search (one run at a time, guarded by a lock), stores a quote per search, records plan history, fires alerts |
| `app/providers/` | `google.py` (fast-flights scrape), `serpapi.py` (multi-city), Google Flights deep-link builder |
| `app/plans.py` | Combines the latest successful quotes into plan types and picks the cheapest per destination |
| `app/bookings.py` | Booking models, storage and the booked-vs-tracked comparison |
| `app/alerts.py` | ntfy / Discord notifications |
| `app/slicktrip.py` | SlickTrip prices: prompt, defensive JSON parsing, price history, drop/lowest summary, refresh runner |
| `app/auth.py`, `app/assistant.py`, `app/mcp.py`, `app/actions.py` | Password login, bridge client (retry, errors, tool tokens), the `/mcp` tool endpoint, and the log/approval queue for Claude's changes |
| `scripts/` | `export_archive.py` / `import_archive.py` (see [Archive and restore](#archive-and-restore)) |
| `bridge/` | Separate service (not in the app image) that runs `claude -p` for Ask Claude |

`/api/overview` plans carry `hops`, `hop_count`, `hop_label`, `hop_penalty`, `rank_score` and `hop_note`. `tracker.run_flex` (on demand) shares the pricing loop and lock with `run_all`.

A run: the scheduler (or **Run** in the UI, `POST /api/run`) calls `run_all`. Each search is priced and inserted into `quotes` (failures are stored with an `error` and the run continues). Google searches wait `schedule.request_delay_seconds` between requests, and a failed one is retried once after 30 s. Then plans are rebuilt from the latest successful quote per search, each destination's best total per plan type is appended to `plan_history`, and alerts fire for new lows. The dashboard reads `quotes`/`plan_history` and recomputes plans on request.

## Runbook

- **Health:** `GET /healthz` (also the Docker healthcheck). Logs: `docker compose logs -f flight-tracker`.
- **Prices are empty or stale:** check the log for `search failed` lines and the `error` field on recent `quotes`/`runs` documents. A wave of Google failures usually means the scraper broke on a markup change: update the `fast-flights` pin in `requirements.txt` and rebuild. "No flights found" for a route/date/cabin is normal for some island airports (see `fly_home_from`).
- **A run seems stuck:** only one run happens at a time; `POST /api/run` returns nothing new while one is in progress. Restarting the container clears it.
- **Everything returns 403 on write:** the app is in [archived mode](#archived-mode); unset `TRACKER_MODE` / `mode: archived` and restart.
- **SerpApi budget:** usage is counted from `quotes` documents with `provider: serpapi` this calendar month against `providers.serpapi_monthly_budget`; extra searches fail with "SerpApi monthly budget used up".
- **Config edits:** `config.yaml` is mounted from the host; use **Searches → Reload config.yaml** or restart. Invalid YAML or fields fail Pydantic validation.
- **Locked out / login:** regenerate `APP_PASSWORD_HASH` and `SESSION_SECRET` with `python -m app.auth`, update `.env` and recreate the container. Changing `SESSION_SECRET` signs everyone out.
- **Ask Claude not working:** the tab needs login plus `BRIDGE_URL` and `BRIDGE_TOKEN`; check `curl <bridge>/health` and `bridge/README.md`.
- **Backups:** `scripts/export_archive.py` (see [Archive and restore](#archive-and-restore)) captures the Mongo database, `config.yaml` and `user-data/`. No schedule or retention policy is defined in the repo: run it from cron if you want one.

## Notes

- Google Flights prices change constantly and include taxes. Always confirm on the airline's site before you book. Each price in the UI links to that exact search on Google Flights.
- Award or points bookings aren't tracked, but they're worth checking for the long-haul legs.
- Entry rules in destination notes are general guidance. Check current visa and entry requirements before booking.

## Example: the wedding trip

The tracker was first written for a wedding in Da Nang (DAD) with a honeymoon side trip, flying 2 business-class tickets from DFW, and that setup is kept as [`config.wedding.example.yaml`](config.wedding.example.yaml): `home_airports: [DFW]`, `primary_destination: DAD`, `entry_airports: [DAD, SGN]` (fly in to Saigon and hop up to Da Nang, with a cheaper `regional_usd` penalty for hops inside Vietnam), ten honeymoon side trips (Tokyo, Osaka, Phu Quoc, Phuket, Koh Samui, Boracay, Palawan, the Maldives, Seoul and Saigon with notes for each), flexible dates and a list of SlickTrip itineraries. Seoul and Saigon are extended stays leaving Da Nang on March 15 and flying home March 19. Open-jaw plans mean you don't go back to Vietnam, so a single-entry e-visa is enough; a round trip that returns to Vietnam needs a multiple-entry one. The repository's own `config.yaml` is that same setup still written with the original keys, which the compat loader maps (see [Upgrading](#upgrading-from-the-wedding-specific-version)).

## Local development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
MONGO_URI=mongodb://localhost:27017 CONFIG_PATH=./config.example.yaml .venv/bin/uvicorn app.main:app --reload --port 8085
```

## Running tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The tests are hermetic: MongoDB is replaced with `mongomock`, and Google Flights (fast-flights), SerpApi and the ntfy/Discord alerts are all faked, so you don't need a network connection, a database or any API keys. They cover the config schema and the old-key compat loader, bookings, archived mode, reading Mongo data written by the older version, and the export/import scripts.
