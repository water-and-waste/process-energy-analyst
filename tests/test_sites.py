import pandas as pd
import pytest

from energy_analyst import sites as S

SITE_CFG = {"ambiguous_names": {"OPSDCP": "", "OPSSCP": ""}, "state_overrides": {"OPSCHISH": "OK"}}
REGIONS = S.load_region_map({"regions": {"West": ["CA", "AZ"], "Central": ["TX", "OK", "AR"],
                                          "South": ["GA", "AL", "FL"], "North": ["NY", "PA"]}})
NO_LOC = pd.DataFrame()


@pytest.mark.parametrize("db,state", [
    ("OPSCABURBANK", "CA"), ("OPSTXAUSTI", "TX"), ("OPSARFAYNOLAN", "AR"), ("OPSNYNewburgh", "NY"),
    ("OPSDCP", None), ("OPSSCP", None), ("OPSCHISH", None), ("OPSTTI", None), ("master", None),
])
def test_state_from_name(db, state):
    assert S.state_from_name(db, SITE_CFG) == state


def test_regions_and_unassigned():
    assert S.resolve_site("OPSOKJENKS", NO_LOC, SITE_CFG, REGIONS)["region"] == "Central"
    r = S.resolve_site("OPSMSDESOTO", NO_LOC, SITE_CFG, REGIONS)
    assert r["region"] == "Unassigned" and "MS is not in any region" in r["site_flags"]


def test_override_and_location_fallback():
    assert S.resolve_site("OPSCHISH", NO_LOC, SITE_CFG, REGIONS)["state"] == "OK"
    loc = pd.DataFrame({"SITESTATE": ["GA", "GA", None]})
    r = S.resolve_site("OPSDCP", loc, SITE_CFG, REGIONS)
    assert (r["state"], r["region"]) == ("GA", "South")
    unknown = S.resolve_site("OPSTTI", NO_LOC, SITE_CFG, REGIONS)
    assert unknown["state"] is None and unknown["region"] == "Unassigned"


def test_name_location_conflict_is_flagged():
    loc = pd.DataFrame({"SITESTATE": ["TX"]})
    r = S.resolve_site("OPSCABURBANK", loc, SITE_CFG, REGIONS)
    assert r["state"] == "CA" and "name says CA" in r["site_flags"]


def test_state_in_two_regions_raises():
    with pytest.raises(ValueError):
        S.load_region_map({"regions": {"A": ["TX"], "B": ["TX"]}})


def test_repo_region_config_loads():
    m = S.load_region_map()
    assert m["CA"] == "West" and m["OK"] == "Central" and m["AR"] == "Central" and m["FL"] == "South"
