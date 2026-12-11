import os
import re
from datetime import date
from pathlib import Path
from typing import List, Literal, Optional

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

Cabin = Literal["economy", "premium-economy", "business", "first"]

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))

# Airports of the original (Vietnam) setup. When an old config is upgraded and has no regional_airports of its
# own, hops among these keep the cheaper `vietnam_usd` penalty exactly as before.
LEGACY_REGIONAL_AIRPORTS = ["SGN", "DAD", "HAN", "PQC", "CXR", "HUI", "VCA", "DLI", "UIH", "VII", "HPH", "VDO",
                            "THD", "VCL", "TBB", "PXU", "BMV", "DIN", "VKG", "CAH", "VDH"]


def _rename(data, mapping: dict):
    """Copy of a dict with old keys renamed to new ones; a new key that is also present wins over the old one."""
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        new = mapping.get(key, key)
        if new != key and new in data:
            continue
        out[new] = value
    return out


def upgrade_legacy(data):
    """Backward-compat loader: accept the original wedding-tracker keys and map them to the neutral ones.

    home -> home_airports, wedding_city -> primary_destination, gateways -> entry_airports,
    honeymoon -> side_trips, party.adults -> party.size, dates.honeymoon_start / honeymoon_end ->
    side_trip_start / return_from, flex.honeymoon_end -> return_from, hop_penalty.vietnam_usd -> regional_usd,
    destination from_dad / march -> from_primary / season. A new key wins when both are present.
    A config that uses old top-level keys or old date keys also keeps the old defaults (home DFW, primary
    destination DAD) and the Vietnam airport list for the cheap-hop penalty."""
    if not isinstance(data, dict):
        return data
    dates = data.get("dates") if isinstance(data.get("dates"), dict) else {}
    legacy = bool({"home", "wedding_city", "gateways", "honeymoon"} & set(data)) \
        or "honeymoon_start" in dates or "honeymoon_end" in dates
    out = _rename(data, {"home": "home_airports", "wedding_city": "primary_destination",
                         "gateways": "entry_airports", "honeymoon": "side_trips"})
    if legacy:
        out.setdefault("home_airports", ["DFW"])
        out.setdefault("primary_destination", "DAD")
        if "entry_airports" not in out:
            out["entry_airports"] = [out["primary_destination"]]
        hop = dict(out["hop_penalty"]) if isinstance(out.get("hop_penalty"), dict) else {}
        hop.setdefault("regional_airports", LEGACY_REGIONAL_AIRPORTS)
        out["hop_penalty"] = hop
    return out


class Party(BaseModel):
    size: int = Field(default=2, ge=1, le=9)   # travelers on every search

    @model_validator(mode="before")
    @classmethod
    def legacy_keys(cls, data):
        return _rename(data, {"adults": "size"})


class Cabins(BaseModel):
    long_haul: Cabin = "business"
    regional: Cabin = "economy"


class Dates(BaseModel):
    outbound: List[str]                  # leave home
    side_trip_start: List[str] = []      # leave the primary destination for a side trip
    return_from: List[str]               # leave the last stop (side trip, or the primary destination) for home
    connector_offset_days: int = 2
    home_after_return_days: int = 1

    @model_validator(mode="before")
    @classmethod
    def legacy_keys(cls, data):
        return _rename(data, {"honeymoon_start": "side_trip_start", "honeymoon_end": "return_from"})


class Schedule(BaseModel):
    interval_hours: float = 12
    request_delay_seconds: float = 8
    run_on_startup: bool = True


class Providers(BaseModel):
    default: Literal["google", "serpapi"] = "google"
    multicity: Literal["serpapi"] = "serpapi"
    serpapi_monthly_budget: int = 240


class Alerts(BaseModel):
    ntfy_url: str = ""
    discord_webhook: str = ""
    min_drop_pct: float = 3
    target_total: float = 0


class HopPenalty(BaseModel):
    max_usd: float = 300       # penalty for a hop outside the regional airports; also the cap for one plan's hops
    regional_usd: float = 100  # penalty for a hop entirely between `regional_airports` (cheap local hops)
    regional_airports: List[str] = []

    @model_validator(mode="before")
    @classmethod
    def legacy_keys(cls, data):
        return _rename(data, {"vietnam_usd": "regional_usd"})


class Flex(BaseModel):
    outbound: List[str] = []
    return_from: List[str] = []
    latest_home_arrival: Optional[str] = None   # hard cap: no plan lands back home after this date
    top_candidates: int = 3                     # plan shapes per destination priced by the flex search

    @model_validator(mode="before")
    @classmethod
    def legacy_keys(cls, data):
        return _rename(data, {"honeymoon_end": "return_from"})

    @property
    def enabled(self) -> bool:
        return bool(self.outbound or self.return_from)


class Destination(BaseModel):
    id: str
    name: str
    country: str
    airports: List[str]
    start_dates: Optional[List[str]] = None
    end_dates: Optional[List[str]] = None
    extended_stay: bool = False
    fly_home_from: Optional[str] = None  # hub for the long-haul flight home in open-jaw plans
    fly_out_via: Optional[str] = None    # price side-trip flights from this hub (plus a hop from the primary destination)
    from_primary: str = ""               # how to get there from the primary destination
    season: str = ""                     # weather / season notes for your dates
    vibe: str = ""
    entry: str = ""
    tip: str = ""

    @model_validator(mode="before")
    @classmethod
    def legacy_keys(cls, data):
        return _rename(data, {"from_dad": "from_primary", "march": "season"})


Shape = Literal["round-trip", "one-way", "multi-city"]
MAX_MULTI_CITY_LEGS = 5


class TripLeg(BaseModel):
    origin: str       # IATA airport (3 letters) or city code (e.g. TYOA)
    destination: str
    date: str         # YYYY-MM-DD

    @field_validator("origin", "destination")
    @classmethod
    def place_code(cls, value: str) -> str:
        value = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3,4}", value):
            raise ValueError("airport/city codes are three or four letters")
        return value

    @field_validator("date")
    @classmethod
    def iso_date(cls, value: str) -> str:
        return date.fromisoformat(value.strip()).isoformat()


class TrackedSearch(BaseModel):
    """A flight itinerary priced through SlickTrip (via the Claude bridge). Prices are totals for all travelers."""
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,59}$")
    name: str = Field(min_length=1, max_length=80)
    shape: Shape
    cabin: Cabin = "business"
    travelers: int = Field(default=2, ge=1, le=9)
    legs: List[TripLeg]
    note: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def legs_match_shape(self):
        legs = self.legs
        if self.shape == "one-way" and len(legs) != 1:
            raise ValueError("a one-way search has exactly one leg")
        if self.shape == "round-trip":
            if len(legs) != 2 or (legs[0].origin, legs[0].destination) != (legs[1].destination, legs[1].origin):
                raise ValueError("a round trip has an outbound leg and the reverse return leg")
        if self.shape == "multi-city" and not 2 <= len(legs) <= MAX_MULTI_CITY_LEGS:
            raise ValueError(f"a multi-city search has 2-{MAX_MULTI_CITY_LEGS} legs")
        if any(a.date > b.date for a, b in zip(legs, legs[1:])):
            raise ValueError("legs must be in date order")
        return self


Mode = Literal["active", "archived"]


class Config(BaseModel):
    name: str = "Flight Tracker"       # shown in the dashboard header
    mode: Mode = "active"              # "archived" (or env TRACKER_MODE=archived): read-only dashboard, no refreshes
    party: Party = Field(default_factory=Party)
    currency: str = "USD"
    home_airports: List[str]           # where you fly from / back to (the first is the main one)
    primary_destination: str           # airport or city code every plan reaches (the reason for the trip)
    entry_airports: List[str] = []     # long-haul arrival airports to compare; default [primary_destination]
    cabins: Cabins = Field(default_factory=Cabins)
    dates: Dates
    schedule: Schedule = Field(default_factory=Schedule)
    providers: Providers = Field(default_factory=Providers)
    alerts: Alerts = Field(default_factory=Alerts)
    hop_penalty: HopPenalty = Field(default_factory=HopPenalty)
    flex: Flex = Field(default_factory=Flex)
    side_trips: List[Destination] = []           # optional side-trip destinations / stops
    tracked_searches: List[TrackedSearch] = []   # priced via SlickTrip (config.yaml ones are read-only)

    @model_validator(mode="before")
    @classmethod
    def legacy_keys(cls, data):
        return upgrade_legacy(data)

    @field_validator("home_airports", "entry_airports", mode="before")
    @classmethod
    def airport_list(cls, value):
        return [value] if isinstance(value, str) else value

    @model_validator(mode="after")
    def default_entry_airports(self):
        if not self.home_airports:
            raise ValueError("home_airports needs at least one airport")
        if not self.entry_airports:
            self.entry_airports = [self.primary_destination]
        return self

    @property
    def home(self) -> str:
        """The main home airport (the first of home_airports)."""
        return self.home_airports[0]

    @property
    def archived(self) -> bool:
        return is_archived(self)

    @model_validator(mode="after")
    def unique_search_ids(self):
        ids = [t.id for t in self.tracked_searches]
        if len(ids) != len(set(ids)):
            raise ValueError("tracked_searches ids must be unique")
        return self

    @property
    def serpapi_key(self) -> str:
        return os.environ.get("SERPAPI_KEY", "")


def gui_destinations_path(config_path: Path = CONFIG_PATH) -> Path:
    default_path = config_path.parent / "user-data" / "user_destinations.yaml"
    return Path(os.environ.get("GUI_DESTINATIONS_PATH", default_path))


def read_store(path: Path) -> tuple[list[dict], bool]:
    """App-managed destinations: (destinations, migrated). The file is a YAML list (legacy) or
    {migrated: true, destinations: [...]}; once migrated, the side-trip list in config.yaml is ignored."""
    if not path.exists():
        return [], False
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or []
    if isinstance(data, dict):
        return list(data.get("destinations") or []), bool(data.get("migrated"))
    if isinstance(data, list):
        return data, False
    raise ValueError("destinations file must contain a YAML list or a mapping")


def gui_searches_path(config_path: Path = CONFIG_PATH) -> Path:
    default_path = gui_destinations_path(config_path).with_name("user_searches.yaml")
    return Path(os.environ.get("GUI_SEARCHES_PATH", default_path))


def read_search_store(path: Path) -> list[dict]:
    """App-managed SlickTrip searches (YAML list); missing file = none."""
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or []
    if not isinstance(data, list):
        raise ValueError("searches file must contain a YAML list")
    return data


def is_archived(cfg: Optional[Config] = None) -> bool:
    """Archived mode: TRACKER_MODE=archived in the environment (it wins), or `mode: archived` in the config."""
    env = os.environ.get("TRACKER_MODE", "").strip().lower()
    if env:
        return env == "archived"
    return bool(cfg and cfg.mode == "archived")


def read_raw_config(path: Path = CONFIG_PATH) -> dict:
    """The config file as a dict, legacy keys upgraded to the current ones (GUI stores not merged in)."""
    with open(path) as f:
        return upgrade_legacy(yaml.safe_load(f) or {})


def load_config(path: Path = CONFIG_PATH) -> Config:
    data = read_raw_config(path)
    data["tracked_searches"] = [*(data.get("tracked_searches") or []), *read_search_store(gui_searches_path(path))]
    stored, migrated = read_store(gui_destinations_path(path))
    data["side_trips"] = stored if migrated else [*(data.get("side_trips") or []), *stored]
    return Config.model_validate(data)
