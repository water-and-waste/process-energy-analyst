"""Classify WIMS variables (VARDESC rows) into energy, flow and context roles using name, location and units.

The rules are deliberately transparent keyword rules, calibrated on real VARDESC names such as
"Electric Meter 1" (totalizer reading), "Electric Usage 1" (daily kWh), "Electrical Cond" (conductivity, not
energy), "Lift Station Electric Usage 1" (sub-meter) and "kWh per MG" (a plant-calculated intensity).
Every classification is a suggestion for an engineer to confirm, and the matched rule is kept for traceability.
"""

from __future__ import annotations

import re

import pandas as pd

from . import units as U

# Summaries of daily values (weekly, monthly, rolling, max/min) are not daily measurements.
SUMMARY = re.compile(
    r"(?i)\b(week|weekly|wk|month|monthly|mtd|ytd|year|annual|quarter|rolling|7[\s-]?day|30[\s-]?day|"
    r"max|maximum|min|minimum|peak|instant|inst|hour|hourly|hr avg|avg 7|avg 30|average 7|average 30|sum)\b"
)

CONDUCTIVITY = re.compile(r"(?i)cond|umho|µs|us/cm|ms/cm|siemens")
ENERGY_NAME = re.compile(r"(?i)kwh|kw-?hr|mwh|kilowatt|electric|electricity|energy|power|feeder")
ENERGY_INTENSITY_NAME = re.compile(r"(?i)kwh?r?\s*(/|per)\s*(mg|million|lbs?|#|bod|cbod|tss|nh3|kgal)")
BILLING = re.compile(r"(?i)\bbill|billing|cost|\$|demand|credit|tariff|solar")
REACTIVE = re.compile(r"(?i)kvar|power factor|\bpf\b|kva\b")
METER_READING = re.compile(r"(?i)\bmeter\b|totali[sz]er|\bread(ing)?\b|\btotal[\s_]*kwh\d*\b|_kwh\d")
USAGE = re.compile(r"(?i)usage|\buse\b|\bused\b|consum|daily kwh")
SUBMETER = re.compile(
    r"(?i)lift|\bls\s*\d|pump|blower|\bblw\b|aerat|headworks|\bips\b|\bwps\b|\brps\b|reservoir|grit|cl2|chlorin|"
    r"uv\b|ozone|digest|dewater|press|centrifug|building|bldg|lab\b|admin|well\s*\d|booster|station|phase\s*\d|"
    r"\bms\b|retention|r-\d|redbud|filter|clarifier"
)
PLANT_TOTAL = re.compile(r"(?i)\bmain\b|\bplant\b|\btotal\b|\bfacility\b|feeder|\bservice\b|\bwhole\b|less")

FLOW_UNITS_HINT = re.compile(r"(?i)^(mgd|mg|m\s*gal|mil\s*gal|gpd|gpm|kgal|kgd|cfs|gal|gallons|af|ac[\s-]?ft)$")
FLOW_NAME = re.compile(r"(?i)flow|\bmgd\b|discharge|production|produced|pumped|gallons")
INTERNAL_FLOW = re.compile(
    r"(?i)\bras\b|\bwas\b|return|recycle|recirc|backwash|\bbw\b|sludge|scum|waste|decant|filtrate|centrate|"
    r"drain|reclaim|reuse|irrigat|bypass|overflow|sso|cso|storage|tank|basin|digester|thicken|polymer|chem|"
    r"dose|feed|sample|seal|plant water|\bnpw\b|\bw3\b|utility|wash|spray|recycl|internal|\bmlr\b|\bir\b"
)
PART_FLOW = re.compile(r"(?i)(pump|train|basin|clarifier|filter|line|unit|cell|channel|ditch|reactor|sbr)\s*#?\s*\d")
INFLUENT = re.compile(r"(?i)influent|\binf\b|^inf|raw sewage|headworks|plant inflow|plant inf|\bips\b")
EFFLUENT = re.compile(r"(?i)effluent|\beff\b|^eff|final|outfall|discharge|\b00\d\b|\bdsn\b")
RAW_WATER = re.compile(r"(?i)raw water|raw flow|\braw\b|intake|source water|well field")
FINISHED_WATER = re.compile(r"(?i)finished|treated|high service|\bhs\b|produced|production|distribution|to system|delivered")

RAIN = re.compile(r"(?i)(?<![a-z])rain|precip")  # not "Train 1"
TEMPERATURE = re.compile(r"(?i)temp")
NOT_PROCESS_TEMP = re.compile(r"(?i)refrig|fridge|cooler|ambient|\bair\b|incubat|oven|bath")
TEMP_UNITS = re.compile(r"(?i)^(°?\s*[fc]|deg\.?\s*[fc]?|degrees?\s*[fc]?|°)$")
# Electricity cost and tariff variables ($, $/kWh) and time-of-use periods.
COST = re.compile(r"(?i)\$|\bcost|dollar|\bcents?\b|invoice|amount billed|charge|budget|\bbgt\b|\bbdg\b")
COST_UNITS = re.compile(r"(?i)\$|dollar|\bcents?\b")
ELECTRIC_HINT = re.compile(r"(?i)elec|power|energy|kwh|\bkw\b|utility|utilities|\baps\b")
PER_KWH = re.compile(r"(?i)(\$|dollars?|cents?)\s*/\s*kw\s*-?\s*h|(per|/)\s*kw\s*-?\s*h|cost\s*/\s*kw\b")
TOU_PERIODS = (  # most specific first
    ("super_off_peak", re.compile(r"(?i)super[\s_-]?off")),
    ("off_peak", re.compile(r"(?i)\boff[\s_-]?pe?a?k")),
    ("mid_peak", re.compile(r"(?i)mid[\s_-]?peak|partial[\s_-]?peak|shoulder")),
    ("on_peak", re.compile(r"(?i)\bon[\s_-]?pe?a?k")),
    ("peak_demand", re.compile(r"(?i)\bpeak\b")),  # highest demand in the period; TOU window not stated
)
STAT_KINDS = (
    ("peak_2hr", re.compile(r"(?i)\b2[\s-]?h(ou)?r\b.*\bpeak|\bpeak\b.*\b2[\s-]?h(ou)?r\b")),
    ("peak", re.compile(r"(?i)\bpeak\b")),
    ("max", re.compile(r"(?i)\bmax(imum)?\b|\bhigh\b")),
    ("min", re.compile(r"(?i)\bmin(imum)?\b|\blow\b")),
)
LOADING = re.compile(r"(?i)\b(?:c?bod5?|cod|tss|nh3|ammonia|tkn)\b")

WASTEWATER_HINT = re.compile(r"(?i)\b(?:c?bod5?|mlss|mlvss|\bras\b|\bwas\b|svi|clarifier|aeration|sludge|fecal|e\.?\s*coli|nh3)\b")
WATER_HINT = re.compile(r"(?i)turbid|finished|raw water|chlorine residual|free chlorine|filter|backwash|coagul|fluorid|ntu|distribution")


def _text(row: pd.Series, *cols: str) -> str:
    return " ".join(str(row.get(c) or "") for c in cols)


def standardize_vardesc(vardesc: pd.DataFrame, locations: pd.DataFrame) -> pd.DataFrame:
    """Return VarID, name, units, statistic, vartype, location, is_active from heterogeneous VARDESC/LOCATION tables."""
    v = vardesc.copy()
    v.columns = [c.upper() for c in v.columns]
    out = pd.DataFrame({
        "VARID": pd.to_numeric(v["VARID"], errors="coerce").astype("Int64"),
        "name": v.get("NAME", pd.Series("", index=v.index)).fillna("").astype(str).str.strip(),
        "description": v.get("DESCRIPTION", pd.Series("", index=v.index)).fillna("").astype(str).str.strip(),
        "units": v.get("UNITS", pd.Series("", index=v.index)).fillna("").astype(str).str.strip(),
        "statistic": v.get("STATISTIC", pd.Series("", index=v.index)).fillna("").astype(str).str.strip(),
        "vartype": v.get("VARTYPE", pd.Series("", index=v.index)).fillna("").astype(str).str.strip(),
        "is_active": v["ISACTIVE"] if "ISACTIVE" in v else pd.Series(pd.NA, index=v.index),
        "LOCID": v.get("LOCID", pd.Series(pd.NA, index=v.index)),
    })
    loc = locations.copy()
    loc.columns = [c.upper() for c in loc.columns]
    if "LOCID" in loc and len(loc):
        label_col = next((c for c in ("PATH", "LOCATION", "DESCRIPTION") if c in loc), None)
        if label_col:
            labels = loc.set_index("LOCID")[label_col].fillna("").astype(str).str.strip()
            labels = labels[~labels.index.duplicated()]
            out["location"] = out["LOCID"].map(labels).fillna("")
    if "location" not in out:
        out["location"] = ""
    out = out.dropna(subset=["VARID"]).drop(columns=["LOCID"])
    out["VARID"] = out["VARID"].astype("int64")
    return out


def tou_period(name: str) -> str:
    for period, rx in TOU_PERIODS:
        if rx.search(name or ""):
            return period
    return ""


def stat_kind(name: str) -> str:
    for kind, rx in STAT_KINDS:
        if rx.search(name or ""):
            return kind
    return ""


def classify_variable(row: pd.Series) -> dict:
    """Classify one standardized variable row.

    Returns {'category', 'role', 'scope', 'rule', 'tou_period', 'stat_kind'}; category '' means not relevant.
    tou_period is set for energy variables (on/off/mid/super-off peak, or peak_demand); stat_kind marks daily
    max/min/peak summaries of flow and temperature, used as driver context.
    """
    out = _classify(row)
    name = str(row.get("name") or "")
    out["tou_period"] = tou_period(name) if out["category"] == "energy" else ""
    out["stat_kind"] = stat_kind(name) if out["role"] in ("summary", "influent_temperature_stat", "temperature_stat") else ""
    return out


def _classify(row: pd.Series) -> dict:
    name, units = str(row.get("name") or ""), str(row.get("units") or "")
    text = _text(row, "name", "location")
    is_summary = bool(SUMMARY.search(row.get("name") or ""))

    # Electricity cost / rate ($ or $/kWh). Checked first: "$/kWh" would otherwise look like an intensity.
    is_cost = bool(COST_UNITS.search(units)) or (bool(COST.search(name)) and not U.energy_factor(units))
    electric = ENERGY_NAME.search(name) or ELECTRIC_HINT.search(text) or U.energy_factor(units) is not None
    if is_cost and electric and not CONDUCTIVITY.search(name + " " + units) and not re.search(r"(?i)chem|polymer|chlor|sludge|haul", name):
        if PER_KWH.search(units) or PER_KWH.search(name):
            return {"category": "energy", "role": "rate", "scope": "", "rule": "$ per kWh"}
        return {"category": "energy", "role": "cost", "scope": "", "rule": "electricity cost ($)"}

    # Energy
    energy_named = ENERGY_NAME.search(name) or U.energy_factor(units) is not None or U.is_intensity_unit(units)
    if energy_named and not CONDUCTIVITY.search(name + " " + units):
        if U.is_intensity_unit(units) or ENERGY_INTENSITY_NAME.search(name) or re.search(r"(?i)/\s*(mg|lbs?)\b|%", units):
            return {"category": "energy", "role": "intensity", "scope": "", "rule": "kWh ratio or percent in name/units"}
        if REACTIVE.search(text) or re.fullmatch(r"(?i)kvar|kva", units.strip()):
            return {"category": "energy", "role": "reactive", "scope": "", "rule": "kVAR / power factor"}
        if BILLING.search(name):
            return {"category": "energy", "role": "billing", "scope": "", "rule": "bill / cost / demand / solar"}
        if tou_period(name) in ("on_peak", "off_peak", "mid_peak", "super_off_peak"):
            # Energy in one time-of-use window is only part of the day: never a plant-total daily kWh.
            return {"category": "energy", "role": "tou_kwh", "scope": "", "rule": "kWh in one time-of-use period"}
        if re.fullmatch(r"(?i)kw", units.strip()):
            return {"category": "energy", "role": "demand_kw", "scope": "", "rule": "units kW (power, not energy)"}
        if U.energy_factor(units) is None and not re.search(r"(?i)kwh|mwh", name):
            # Energy-sounding name with non-energy units ("Number", blank): could be a meter reading in counts.
            role = "meter_reading" if METER_READING.search(name) else "unknown_units"
            scope = "sub_meter" if SUBMETER.search(text) else ("plant_total" if PLANT_TOTAL.search(text) else "unspecified")
            return {"category": "energy", "role": role, "scope": scope, "rule": "energy name, units not kWh"}
        if is_summary:
            return {"category": "energy", "role": "summary", "scope": "", "rule": "weekly/monthly/max/min summary"}
        if USAGE.search(name):
            role = "usage"
        elif METER_READING.search(name):
            role = "meter_reading"
        else:
            role = "usage_or_reading"
        scope = "sub_meter" if SUBMETER.search(text) and not re.search(r"(?i)\btotal\b", name) else (
            "plant_total" if PLANT_TOTAL.search(text) else "unspecified")
        return {"category": "energy", "role": role, "scope": scope, "rule": f"kWh units; {role} by name"}

    # Flow
    flow_units = U.flow_factor(units) is not None or bool(FLOW_UNITS_HINT.match(units.strip()))
    if flow_units and (FLOW_NAME.search(name) or INFLUENT.search(name) or EFFLUENT.search(name)):
        if is_summary:
            return {"category": "flow", "role": "summary", "scope": "", "rule": "weekly/monthly/max/min summary"}
        if INTERNAL_FLOW.search(name):
            return {"category": "flow", "role": "internal", "scope": "", "rule": "RAS/WAS/backwash/recycle etc."}
        if PART_FLOW.search(name):
            return {"category": "flow", "role": "part_of_plant", "scope": "", "rule": "one pump/train/basin, not plant flow"}
        for role, pat in (("influent", INFLUENT), ("effluent", EFFLUENT), ("finished_water", FINISHED_WATER),
                          ("raw_water", RAW_WATER)):
            if pat.search(name):
                return {"category": "flow", "role": role, "scope": "", "rule": f"{role} keyword in name"}
        for role, pat in (("influent", INFLUENT), ("effluent", EFFLUENT), ("finished_water", FINISHED_WATER),
                          ("raw_water", RAW_WATER)):
            if pat.search(str(row.get("location") or "")):
                return {"category": "flow", "role": role, "scope": "", "rule": f"{role} keyword in location"}
        return {"category": "flow", "role": "other", "scope": "", "rule": "flow without influent/effluent keyword"}

    # Context
    if RAIN.search(name) and not is_summary and U.rain_factor(units) is not None:
        return {"category": "context", "role": "rainfall", "scope": "", "rule": "rain/precip with in/mm units"}
    if TEMPERATURE.search(name) and not NOT_PROCESS_TEMP.search(name) and U.temp_to_c(1.0, units) is not None:
        role = "influent_temperature" if INFLUENT.search(text) else "temperature"
        if is_summary:
            if not stat_kind(name):
                return {"category": "", "role": "", "scope": "", "rule": ""}
            return {"category": "context", "role": f"{role}_stat", "scope": "", "rule": "daily max/min temperature"}
        return {"category": "context", "role": role, "scope": "", "rule": "temp with °F/°C units"}
    if LOADING.search(name) and INFLUENT.search(text) and not is_summary:
        return {"category": "context", "role": "influent_quality", "scope": "", "rule": "influent BOD/COD/TSS/NH3"}
    return {"category": "", "role": "", "scope": "", "rule": ""}


def classify_all(variables: pd.DataFrame) -> pd.DataFrame:
    if variables.empty:
        return variables.assign(category="", role="", scope="", rule="", tou_period="", stat_kind="")
    cls = variables.apply(classify_variable, axis=1, result_type="expand")
    return pd.concat([variables.reset_index(drop=True), cls.reset_index(drop=True)], axis=1)


def process_type_hint(variables: pd.DataFrame, database_name: str) -> str:
    """Guess wastewater / water / both / unknown from the database name and variable names."""
    n = database_name.upper()
    if re.search(r"WWTP|WW$|WWTF|SEWER", n):
        return "wastewater"
    if re.search(r"WTP$|DW$|WATER", n):
        return "water"
    names = variables["name"].fillna("")
    ww = int(names.str.contains(WASTEWATER_HINT).sum())
    wt = int(names.str.contains(WATER_HINT).sum())
    if ww == 0 and wt == 0:
        return "unknown"
    if ww >= 3 * max(wt, 1):
        return "wastewater"
    if wt >= 3 * max(ww, 1):
        return "water"
    return "both / mixed"
