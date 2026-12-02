"""Unit normalization for energy (to kWh) and daily flow volume (to million gallons per day).

WIMS unit strings are free text ("kWh", "KWHR", "KWHr", "MWHr", "MGD", "M Gal", ...). Anything not
recognized returns None so it is reported as "unit not recognized" rather than silently converted.
"""

from __future__ import annotations

import re


def _key(units: str | None) -> str:
    return re.sub(r"[\s\.\-_]", "", (units or "")).lower()


# Energy: factor to kWh.
_ENERGY = {
    "kwh": 1.0, "kwhr": 1.0, "kwhrs": 1.0, "kwhours": 1.0, "kilowatthours": 1.0, "kwhday": 1.0, "kwh/day": 1.0,
    "mwh": 1000.0, "mwhr": 1000.0, "mwhrs": 1000.0, "megawatthours": 1000.0,
    "wh": 0.001,
}

# Flow: factor to MG for one day. A daily average rate in MGD equals the day's volume in MG.
_FLOW_MG_PER_DAY = {
    "mgd": 1.0, "mg": 1.0, "mgal": 1.0, "milgal": 1.0, "milliongallons": 1.0, "mg/d": 1.0, "mgal/d": 1.0,
    "mgpd": 1.0, "mgday": 1.0, "mg/day": 1.0,
    "kgal": 0.001, "kgd": 0.001, "kgpd": 0.001, "kgal/d": 0.001, "kgal/day": 0.001, "thousandgallons": 0.001,
    "gpd": 1e-6, "gal": 1e-6, "gallons": 1e-6, "gal/d": 1e-6, "gal/day": 1e-6,
    "gpm": 1440 * 1e-6,  # valid only when the value is a daily average rate
    "cfs": 0.646317,  # 1 cfs averaged over a day = 0.646317 MG
    "af": 0.325851, "acft": 0.325851, "acrefeet": 0.325851, "acrefoot": 0.325851,
}


def energy_factor(units: str | None) -> float | None:
    """Multiplier that converts a value in `units` to kWh, or None if the unit is not an energy quantity we know."""
    return _ENERGY.get(_key(units))


def flow_factor(units: str | None) -> float | None:
    """Multiplier that converts a daily value in `units` to million gallons for that day, or None."""
    return _FLOW_MG_PER_DAY.get(_key(units))


def is_intensity_unit(units: str | None) -> bool:
    """True for ratio units such as kWh/MG or kWh/#BOD (already-normalized metrics)."""
    k = _key(units)
    return "kwh" in k and "/" in k and k not in ("kwh/day", "kwhday")


def kwh_per_mg(kwh: float, mg: float) -> float | None:
    """kWh per million gallons; None when flow is zero, negative or missing."""
    if kwh is None or mg is None or mg <= 0 or kwh < 0:
        return None
    return kwh / mg
