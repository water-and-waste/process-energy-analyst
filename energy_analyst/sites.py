"""Site identity: which databases are plants, which state each is in, and which region that state belongs to."""

from __future__ import annotations

import re
from collections import Counter

import pandas as pd

from .settings import load_toml

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
    "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
    "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
}
UNASSIGNED = "Unassigned"


def load_region_map(config: dict | None = None) -> dict[str, str]:
    """state -> region. Raises if a state is listed in two regions."""
    config = config if config is not None else load_toml("regions.toml")
    mapping: dict[str, str] = {}
    for region, states in config.get("regions", {}).items():
        for st in states:
            st = st.strip().upper()
            if st in mapping and mapping[st] != region:
                raise ValueError(f"{st} is listed in both {mapping[st]} and {region}")
            mapping[st] = region
    return mapping


def region_for(state: str | None, region_map: dict[str, str]) -> str:
    return region_map.get((state or "").upper(), UNASSIGNED)


def state_from_name(database_name: str, site_config: dict) -> str | None:
    """Two-letter state from an OPS<ST><SITE> database name, unless the name is listed as ambiguous."""
    if database_name in site_config.get("ambiguous_names", {}):
        return None
    m = re.match(r"^OPS([A-Za-z]{2})[A-Za-z0-9]", database_name)
    if m and m.group(1).upper() in US_STATES:
        return m.group(1).upper()
    return None


def state_from_locations(locations: pd.DataFrame) -> tuple[str | None, str]:
    """Most common valid LOCATION.SITESTATE value, and a short note describing what was found."""
    cols = {c.upper(): c for c in locations.columns}
    if "SITESTATE" not in cols or locations.empty:
        return None, "no SITESTATE column"
    raw = locations[cols["SITESTATE"]].dropna().astype(str).str.strip().str.upper()
    valid = [s for s in raw if s in US_STATES]
    if not valid:
        return None, "SITESTATE empty"
    counts = Counter(valid)
    top, _ = counts.most_common(1)[0]
    note = f"SITESTATE {top}" if len(counts) == 1 else "SITESTATE values " + ", ".join(f"{k}x{v}" for k, v in counts.most_common())
    return top, note


def resolve_site(database_name: str, locations: pd.DataFrame, site_config: dict, region_map: dict[str, str]) -> dict:
    """State, region, how the state was decided, and any conflict between name and LOCATION."""
    override = site_config.get("state_overrides", {}).get(database_name)
    by_name = state_from_name(database_name, site_config)
    by_loc, loc_note = state_from_locations(locations)
    flags = []
    if override:
        state, source = override.upper(), "config override"
    elif by_name:
        state, source = by_name, "database name"
        if by_loc and by_loc != by_name:
            flags.append(f"name says {by_name} but {loc_note}")
    elif by_loc:
        state, source = by_loc, f"LOCATION ({loc_note})"
    else:
        state, source = None, "not found"
        flags.append("state unknown: add to config/sites.toml [state_overrides]")
    region = region_for(state, region_map)
    if state and region == UNASSIGNED:
        flags.append(f"{state} is not in any region in config/regions.toml")
    return {"state": state, "state_source": source, "region": region, "site_flags": "; ".join(flags)}


def site_code(database_name: str) -> str:
    """Stable short identifier: the database name without the OPS prefix."""
    return re.sub(r"^OPS", "", database_name)
