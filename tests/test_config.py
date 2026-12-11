import pytest
import yaml
from pydantic import ValidationError

from app.config import LEGACY_REGIONAL_AIRPORTS, Config, is_archived, load_config, upgrade_legacy
from tests.conftest import ROOT

NEW_MINIMAL = {
    "home_airports": ["JFK"], "primary_destination": "LIS",
    "dates": {"outbound": ["2027-05-01"], "return_from": ["2027-05-10"]},
}


def test_bundled_config_yaml_loads_with_legacy_keys():
    """The shipped config.yaml still uses the original wedding keys; the compat loader maps them."""
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.home_airports == ["DFW"] and cfg.home == "DFW"
    assert cfg.primary_destination == "DAD"
    assert cfg.entry_airports == ["DAD", "SGN"]
    assert cfg.cabins.long_haul == "business"
    assert cfg.hop_penalty.regional_usd == 100 and "SGN" in cfg.hop_penalty.regional_airports
    assert cfg.dates.side_trip_start == ["2027-03-15", "2027-03-16"] and cfg.dates.return_from == ["2027-03-19"]
    assert cfg.flex.return_from and cfg.flex.latest_home_arrival == "2027-03-21"
    ids = [d.id for d in cfg.side_trips]
    assert len(ids) == len(set(ids)), "destination ids must be unique"
    for d in cfg.side_trips:
        assert d.airports
    tokyo = next(d for d in cfg.side_trips if d.id == "tokyo")
    assert tokyo.from_primary.startswith("Direct DAD") and tokyo.season.startswith("Cool")
    for destination_id, airport in (("seoul", "ICN"), ("saigon", "SGN")):
        dest = next(d for d in cfg.side_trips if d.id == destination_id)
        assert dest.airports == [airport]
        assert dest.start_dates == ["2027-03-15"]
        assert dest.end_dates == ["2027-03-19"]
        assert dest.extended_stay is True


@pytest.mark.parametrize("name", ["config.wedding.example.yaml", "config.example.yaml"])
def test_example_configs_load_with_new_keys(name):
    raw = yaml.safe_load((ROOT / name).read_text())
    assert not {"home", "wedding_city", "gateways", "honeymoon"} & set(raw)
    cfg = load_config(ROOT / name)
    assert cfg.home_airports and cfg.primary_destination and cfg.entry_airports


def test_wedding_example_matches_the_legacy_config():
    """The sample is the same setup as config.yaml, only spelled with the neutral keys."""
    old, new = load_config(ROOT / "config.yaml"), load_config(ROOT / "config.wedding.example.yaml")
    assert old.model_dump(exclude={"name"}) == new.model_dump(exclude={"name"})


def test_minimal_new_config_gets_defaults(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(NEW_MINIMAL))
    cfg = load_config(p)
    assert cfg.party.size == 2
    assert cfg.currency == "USD"
    assert cfg.entry_airports == ["LIS"]            # defaults to the primary destination
    assert cfg.cabins.regional == "economy"
    assert cfg.dates.side_trip_start == [] and cfg.dates.connector_offset_days == 2
    assert cfg.dates.home_after_return_days == 1
    assert cfg.schedule.interval_hours == 12
    assert cfg.providers.default == "google"
    assert cfg.alerts.target_total == 0
    assert cfg.side_trips == [] and cfg.mode == "active"
    assert cfg.hop_penalty.regional_airports == []   # no regional assumptions in the generic schema


def test_single_airport_strings_become_lists():
    cfg = Config.model_validate({**NEW_MINIMAL, "home_airports": "JFK", "entry_airports": "LIS"})
    assert cfg.home_airports == ["JFK"] and cfg.entry_airports == ["LIS"]


def test_multiple_home_airports_keep_the_first_as_main():
    cfg = Config.model_validate({**NEW_MINIMAL, "home_airports": ["JFK", "EWR"]})
    assert cfg.home == "JFK" and cfg.home_airports == ["JFK", "EWR"]


def test_legacy_minimal_config_gets_the_old_defaults(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("dates:\n  outbound: ['2027-03-05']\n  honeymoon_start: ['2027-03-15']\n  honeymoon_end: ['2027-03-19']\n")
    cfg = load_config(p)
    assert cfg.party.size == 2 and cfg.home == "DFW" and cfg.primary_destination == "DAD"
    assert cfg.entry_airports == ["DAD"]
    assert cfg.hop_penalty.regional_airports == LEGACY_REGIONAL_AIRPORTS
    assert cfg.side_trips == []


def test_legacy_keys_map_to_new_ones():
    old = {
        "party": {"adults": 3}, "home": "ORD", "wedding_city": "HAN", "gateways": ["HAN", "SGN"],
        "dates": {"outbound": ["2027-03-05"], "honeymoon_start": ["2027-03-15"], "honeymoon_end": ["2027-03-19"]},
        "flex": {"honeymoon_end": ["2027-03-20"]},
        "hop_penalty": {"max_usd": 250, "vietnam_usd": 60},
        "honeymoon": [{"id": "x", "name": "X", "country": "Y", "airports": ["BKK"], "from_dad": "1h", "march": "dry"}],
    }
    cfg = Config.model_validate(old)    # the model itself accepts old keys, not only load_config
    assert (cfg.party.size, cfg.home_airports, cfg.primary_destination) == (3, ["ORD"], "HAN")
    assert cfg.entry_airports == ["HAN", "SGN"]
    assert cfg.dates.side_trip_start == ["2027-03-15"] and cfg.dates.return_from == ["2027-03-19"]
    assert cfg.flex.return_from == ["2027-03-20"] and cfg.flex.enabled
    assert cfg.hop_penalty.regional_usd == 60 and cfg.hop_penalty.max_usd == 250
    assert cfg.side_trips[0].from_primary == "1h" and cfg.side_trips[0].season == "dry"


def test_new_keys_win_over_old_ones():
    out = upgrade_legacy({"home": "ORD", "home_airports": ["BOS"], "primary_destination": "LIS",
                          "dates": {"outbound": [], "return_from": []}})
    assert out["home_airports"] == ["BOS"] and "home" not in out


def test_legacy_gui_destination_store_still_loads(tmp_path):
    """user-data/user_destinations.yaml entries written by older versions use from_dad / march."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(NEW_MINIMAL))
    store = tmp_path / "user-data" / "user_destinations.yaml"
    store.parent.mkdir()
    store.write_text(yaml.safe_dump([{"id": "seoul", "name": "Seoul", "country": "Korea", "airports": ["ICN"],
                                      "from_dad": "direct", "march": "cool"}]))
    cfg = load_config(cfg_path)
    assert cfg.side_trips[0].from_primary == "direct" and cfg.side_trips[0].season == "cool"


def test_legacy_migrated_store_replaces_config_list(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump({**NEW_MINIMAL, "side_trips": [
        {"id": "a", "name": "A", "country": "X", "airports": ["AAA"]}]}))
    store = tmp_path / "user-data" / "user_destinations.yaml"
    store.parent.mkdir()
    store.write_text(yaml.safe_dump({"migrated": True, "destinations": [
        {"id": "b", "name": "B", "country": "X", "airports": ["BBB"]}]}))
    assert [d.id for d in load_config(cfg_path).side_trips] == ["b"]


def test_dates_are_required(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("home_airports: [JFK]\nprimary_destination: LIS\n")
    with pytest.raises(ValidationError):
        load_config(p)


def test_home_and_primary_are_required_in_the_new_schema():
    with pytest.raises(ValidationError):
        Config.model_validate({"dates": NEW_MINIMAL["dates"]})


def test_unknown_cabin_is_rejected():
    with pytest.raises(ValidationError):
        Config.model_validate({**NEW_MINIMAL, "cabins": {"long_haul": "lie-flat"}})


def test_serpapi_key_comes_from_env(monkeypatch, cfg):
    assert cfg.serpapi_key == ""
    monkeypatch.setenv("SERPAPI_KEY", "test-key")
    assert cfg.serpapi_key == "test-key"


def test_archived_flag_from_config_and_env(monkeypatch, cfg):
    assert is_archived(cfg) is False and cfg.archived is False
    assert Config.model_validate({**NEW_MINIMAL, "mode": "archived"}).archived is True
    monkeypatch.setenv("TRACKER_MODE", "archived")
    assert is_archived(cfg) is True
    monkeypatch.setenv("TRACKER_MODE", "active")   # the environment overrides the config file
    assert is_archived(Config.model_validate({**NEW_MINIMAL, "mode": "archived"})) is False
