"""Bookings: trips you actually planned or bought, kept next to the tracked prices so you can see what you
paid against what the tracker says is the best price now."""
import uuid
from datetime import date, datetime, timezone
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from . import db
from .config import Cabin, TripLeg

Status = Literal["planned", "booked", "ticketed", "flown", "cancelled"]
SPENT_STATUSES = ("booked", "ticketed", "flown")   # money actually committed (cancelled and planned are not)
MAX_BOOKINGS = 200


class BookingLeg(TripLeg):
    flight_number: str = Field(default="", max_length=10)
    airline: Optional[str] = Field(default=None, max_length=60)

    @field_validator("flight_number")
    @classmethod
    def clean_flight_number(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("airline")
    @classmethod
    def clean_airline(cls, value: Optional[str]) -> Optional[str]:
        value = (value or "").strip()
        return value or None


class BookingIn(BaseModel):
    vendor: str = Field(min_length=1, max_length=80)
    total_usd: float = Field(gt=0, le=1_000_000)   # for all travelers together
    cabin: Cabin
    travelers: int = Field(ge=1, le=9)
    status: Status = "booked"
    booked_at: Optional[date] = None
    confirmation: str = Field(default="", max_length=40)
    notes: str = Field(default="", max_length=1000)
    legs: List[BookingLeg] = Field(min_length=1, max_length=12)

    @field_validator("vendor", "confirmation", "notes")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("vendor")
    @classmethod
    def vendor_not_blank(cls, value: str) -> str:
        if not value:
            raise ValueError("must not be blank")
        return value


def _now() -> datetime:
    return datetime.now(timezone.utc)


def public(doc: dict) -> dict:
    return {**{k: v for k, v in doc.items() if k not in ("_id", "created_at")},
            "id": doc["_id"], "created_at": doc["created_at"].isoformat()}


def create(booking: BookingIn) -> dict:
    data = booking.model_dump(mode="json")   # dates as ISO strings, so the stored doc is plain JSON
    doc = {"_id": uuid.uuid4().hex, **data, "created_at": _now()}
    db.bookings.insert_one(doc)
    return doc


def count() -> int:
    return db.bookings.count_documents({})


def list_all() -> List[dict]:
    return list(db.bookings.find({}).sort("created_at", -1))


def delete(booking_id: str) -> bool:
    return db.bookings.delete_one({"_id": booking_id}).deleted_count == 1


def _route(legs) -> list:
    return [(l["origin"], l["destination"]) for l in legs]


def compare(booking: dict, searches: List[dict], best_plan: Optional[dict], plan_party: int) -> Optional[dict]:
    """Booked cost vs. the best price the tracker has now, scaled to the booking's traveler count.

    Prefers a tracked SlickTrip search with the same route and cabin (a like-for-like fare). Without one it falls
    back to the cheapest complete plan (`comparable: False`: a plan can include other legs). `delta_usd` is
    booked minus tracked, so a positive number means the tracked price is lower than what was paid."""
    travelers = booking["travelers"]
    matches = [s for s in searches
               if s.get("total") and s["cabin"] == booking["cabin"] and _route(s["legs"]) == _route(booking["legs"])]
    if matches:
        best = min(matches, key=lambda s: s["total"] / s["travelers"])
        tracked = round(best["total"] / best["travelers"] * travelers, 2)
        source = {"source": "slicktrip", "label": best["name"], "comparable": True}
    elif best_plan and best_plan.get("total"):
        tracked = round(best_plan["total"] / plan_party * travelers, 2)
        source = {"source": "plan", "label": f"{best_plan['destination']} ({best_plan['type_label']})",
                  "comparable": False}
    else:
        return None
    return {**source, "best_tracked_usd": tracked, "delta_usd": round(booking["total_usd"] - tracked, 2)}
