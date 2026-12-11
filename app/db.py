import os

from pymongo import ASCENDING, DESCENDING, MongoClient

_client = MongoClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017"), tz_aware=True)
db = _client[os.environ.get("MONGO_DB", "wedding_flights")]

quotes = db.quotes              # one doc per search per run
plan_history = db.plan_history  # best total per (destination, plan type) per run
runs = db.runs                  # run log + SerpApi usage counting
slicktrip_prices = db.slicktrip_prices  # one doc per tracked search per SlickTrip refresh
actions = db.actions            # changes Claude made + removals awaiting approval

bookings = db.bookings          # trips actually booked (vendor, cost, legs): see app/bookings.py

# Names the baseline ("primary destination only") plan was stored under before the generic rename. History rows
# written by older versions keep these values; reads translate them, nothing is rewritten in Mongo.
LEGACY_PLAN_TYPES = {"wedding": "primary_only"}
LEGACY_DESTINATION_IDS = {"wedding-only": "primary-only"}


def canonical_destination(destination_id: str) -> str:
    return LEGACY_DESTINATION_IDS.get(destination_id, destination_id)


def destination_id_variants(destination_id: str) -> list:
    """A destination id plus any older id it was stored under (for plan_history queries)."""
    canonical = canonical_destination(destination_id)
    return [canonical, *(old for old, new in LEGACY_DESTINATION_IDS.items() if new == canonical)]


def ensure_indexes() -> None:
    quotes.create_index([("key", ASCENDING), ("fetched_at", DESCENDING)])
    quotes.create_index([("run_id", ASCENDING)])
    plan_history.create_index([("destination_id", ASCENDING), ("at", ASCENDING)])
    runs.create_index([("started_at", DESCENDING)])
    slicktrip_prices.create_index([("search_id", ASCENDING), ("fetched_at", DESCENDING)])
    bookings.create_index([("created_at", DESCENDING)])
    actions.create_index([("status", ASCENDING), ("created_at", DESCENDING)])


def latest_quotes(keys) -> dict:
    """Most recent successful quote for each search key."""
    pipeline = [
        {"$match": {"key": {"$in": list(keys)}, "min_price": {"$ne": None}}},
        {"$sort": {"fetched_at": -1}},
        {"$group": {"_id": "$key", "doc": {"$first": "$$ROOT"}}},
    ]
    return {row["_id"]: row["doc"] for row in quotes.aggregate(pipeline)}
