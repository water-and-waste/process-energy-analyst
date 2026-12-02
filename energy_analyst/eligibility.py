"""Decide, per site, whether kWh/MG can be calculated, and explain why not when it cannot.

These functions take plain DataFrames so they can be unit tested without a database.
A "candidate" result still needs an engineer to confirm the meter boundary (whole plant vs. part of it)
and the flow basis before the site is compared with others.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import units as U

MIN_DAYS = 292  # 80% of the last 365 days
STALE_DAYS = 45  # latest reading older than this counts as stale
KWH_PER_MG_PLAUSIBLE = (100.0, 20000.0)  # broad sanity band; outside it the pairing is probably wrong

ENERGY_DAILY_ROLES = ("usage", "usage_or_reading", "meter_reading", "unknown_units")
SCOPE_RANK = {"plant_total": 0, "unspecified": 1, "sub_meter": 2}
FLOW_PREFERENCE = {
    # Wastewater uses influent flow (the common basis for kWh/MG treated); effluent is the fallback.
    "wastewater": ("influent", "effluent"),
    "water": ("finished_water", "raw_water"),
    "both / mixed": ("influent", "effluent", "finished_water", "raw_water"),
    "unknown": ("influent", "effluent", "finished_water", "raw_water"),
}


@dataclass
class Profile:
    n_days: int
    looks_cumulative: bool
    stuck: bool
    negative_share: float
    median: float | None


def profile_series(values: pd.Series) -> Profile:
    """Shape checks on one variable's daily values (index = date)."""
    s = pd.to_numeric(values, errors="coerce").dropna().sort_index()
    n = int(s.size)
    if n == 0:
        return Profile(0, False, False, 0.0, None)
    diffs = s.diff().dropna()
    pos = diffs[diffs > 0]
    looks_cum = bool(
        n >= 30 and len(diffs) and (diffs >= 0).mean() >= 0.9 and len(pos)
        and s.median() > 20 * pos.median()
    )
    top_share = s.value_counts(normalize=True).iloc[0]
    stuck = bool(s.nunique() <= 3 or top_share >= 0.5)
    return Profile(n, looks_cum, stuck, float((s < 0).mean()), float(s.median()))


def flag(df: pd.DataFrame, col: str) -> pd.Series:
    """A column of optional True/False/None values as a plain bool mask (missing -> False)."""
    if col not in df:
        return pd.Series(False, index=df.index)
    return df[col].map(lambda v: bool(v) if pd.notna(v) else False).astype(bool)


def recent_mask(last_dates: pd.Series, as_of: pd.Timestamp) -> pd.Series:
    """True where the latest reading is within STALE_DAYS of as_of (False for missing dates)."""
    age = (as_of - pd.to_datetime(last_dates, errors="coerce")).dt.days
    return (age <= STALE_DAYS).fillna(False).astype(bool)


def usable_energy(energy: pd.DataFrame, as_of: pd.Timestamp) -> pd.DataFrame:
    """Energy variables that are daily kWh, current, not stuck and not a cumulative meter reading, best first."""
    if energy.empty:
        return energy
    e = energy[energy["role"].isin(ENERGY_DAILY_ROLES)].copy()
    e = e[e["kwh_factor"].notna() & ~flag(e, "looks_cumulative") & ~flag(e, "stuck")]
    e = e[(e["n_365"].fillna(0) > 0) & recent_mask(e["last_date"], as_of)]
    e = e[e["negative_share"].fillna(0) < 0.05]
    e["_scope"] = e["scope"].map(SCOPE_RANK).fillna(1)
    e["_role"] = (e["role"] != "usage").astype(int)
    return e.sort_values(["_scope", "_role", "n_365", "mean_365"], ascending=[True, True, False, False]).drop(
        columns=["_scope", "_role"])


def usable_flow(flow: pd.DataFrame, process_type: str, as_of: pd.Timestamp) -> pd.DataFrame:
    """Treated-flow variables with a known unit, current data and a preferred role order for the process type."""
    if flow.empty:
        return flow
    prefs = FLOW_PREFERENCE.get(process_type, FLOW_PREFERENCE["unknown"])
    f = flow[flow["role"].isin(prefs) & flow["mg_factor"].notna()].copy()
    f = f[(f["n_365"].fillna(0) > 0) & recent_mask(f["last_date"], as_of)]
    f = f[~flag(f, "stuck") & ~flag(f, "looks_cumulative")]
    f["_pref"] = f["role"].map({r: i for i, r in enumerate(prefs)})
    return f.sort_values(["_pref", "n_365"], ascending=[True, False]).drop(columns=["_pref"])


def daily_kwh_per_mg(energy_daily: pd.Series, kwh_factor: float, flow_daily: pd.Series, mg_factor: float) -> pd.Series:
    """Day-by-day kWh/MG on dates where both values exist, energy >= 0 and flow > 0."""
    df = pd.concat({"kwh": energy_daily * kwh_factor, "mg": flow_daily * mg_factor}, axis=1).dropna()
    df = df[(df["kwh"] >= 0) & (df["mg"] > 0)]
    return (df["kwh"] / df["mg"]).rename("kwh_per_mg")


def evaluate_site(
    energy: pd.DataFrame,
    flow: pd.DataFrame,
    daily: dict[int, pd.Series],
    process_type: str,
    as_of: pd.Timestamp,
    reference_kwh_per_mg: float | None = None,
) -> dict:
    """Status ('candidate' | 'partial' | 'not_available'), a plain-language reason, and the chosen variables.

    reference_kwh_per_mg is the plant's own kWh/MG from WIMS, if any; it only helps pick between candidate pairs.
    """
    out = {
        "kwh_mg_status": "not_available", "kwh_mg_reason": "", "energy_varid": None, "energy_name": "",
        "energy_scope": "", "flow_varid": None, "flow_name": "", "flow_role": "", "overlap_days_365": 0,
        "median_kwh_per_mg": None, "p10_kwh_per_mg": None, "p90_kwh_per_mg": None,
        "n_usable_energy_vars": 0, "n_usable_flow_vars": 0,
    }
    daily_energy_roles = energy[energy["role"].isin(ENERGY_DAILY_ROLES)] if not energy.empty else energy
    if energy.empty:
        out["kwh_mg_reason"] = "No energy variables in VARDESC"
        return out
    if daily_energy_roles.empty:
        roles = ", ".join(sorted(energy["role"].unique()))
        out["kwh_mg_reason"] = f"Energy variables are only {roles} (no daily kWh)"
        return out

    e_ok = usable_energy(energy, as_of)
    f_ok = usable_flow(flow, process_type, as_of)
    out["n_usable_energy_vars"], out["n_usable_flow_vars"] = len(e_ok), len(f_ok)

    if e_ok.empty:
        reasons = []
        d = daily_energy_roles
        if (d["n_365"].fillna(0) == 0).all():
            reasons.append("no energy readings in the last 365 days")
        else:
            if d["kwh_factor"].isna().all():
                reasons.append("energy units not kWh/MWh")
            if flag(d, "looks_cumulative").any():
                reasons.append("only cumulative meter readings (daily use would have to be derived)")
            if flag(d, "stuck").any():
                reasons.append("some energy series stuck at one value")
            if not recent_mask(d["last_date"], as_of).any():
                reasons.append(f"latest energy reading older than {STALE_DAYS} days")
        out["kwh_mg_reason"] = "; ".join(reasons) or "no usable daily kWh series"
        return out
    if f_ok.empty:
        out["kwh_mg_reason"] = "Daily kWh exists but no current treated-flow variable with a recognized unit"
        out["kwh_mg_status"] = "partial"
        best = e_ok.iloc[0]
        out.update(energy_varid=int(best["VARID"]), energy_name=best["name"], energy_scope=best["scope"])
        return out

    # Score the leading energy x flow pairs. Order of preference: a plausible median; agreement with the plant's own
    # WIMS kWh/MG variable (when one exists); whole-plant meter scope; enough overlapping days; more overlap.
    lo, hi = KWH_PER_MG_PLAUSIBLE
    scored = []
    for e_rank, (_, e) in enumerate(e_ok.head(8).iterrows()):
        for f_rank, (_, f) in enumerate(f_ok.head(4).iterrows()):
            es, fs = daily.get(int(e["VARID"])), daily.get(int(f["VARID"]))
            if es is None or fs is None:
                continue
            ratio = daily_kwh_per_mg(es, e["kwh_factor"], fs, f["mg_factor"])
            med = float(ratio.median()) if len(ratio) else None
            plausible = med is not None and lo <= med <= hi
            ref_gap = abs(np.log(med / reference_kwh_per_mg)) if (med and reference_kwh_per_mg and reference_kwh_per_mg > 0) else None
            agrees = ref_gap is not None and ref_gap <= np.log(1.25)
            key = (not plausible, not agrees, SCOPE_RANK.get(e["scope"], 1), len(ratio) < MIN_DAYS,
                   -len(ratio), e_rank, f_rank)
            scored.append((key, e, f, ratio))
    if not scored:
        out["kwh_mg_reason"] = "Could not read daily values for the candidate variables"
        out["kwh_mg_status"] = "partial"
        return out

    _, e, f, ratio = min(scored, key=lambda t: t[0])
    out.update(
        energy_varid=int(e["VARID"]), energy_name=e["name"], energy_scope=e["scope"],
        flow_varid=int(f["VARID"]), flow_name=f["name"], flow_role=f["role"], overlap_days_365=int(len(ratio)),
    )
    if len(ratio):
        out.update(
            median_kwh_per_mg=float(ratio.median()),
            p10_kwh_per_mg=float(np.percentile(ratio, 10)),
            p90_kwh_per_mg=float(np.percentile(ratio, 90)),
        )
    notes = []
    if reference_kwh_per_mg and out["median_kwh_per_mg"]:
        pct = 100 * (out["median_kwh_per_mg"] / reference_kwh_per_mg - 1)
        out["vs_wims_kwh_per_mg_pct"] = round(pct, 1)
        if abs(pct) > 25:
            notes.append(f"differs {pct:+.0f}% from the plant's own WIMS kWh/MG")
    if e["scope"] == "sub_meter":
        notes.append("only sub-meters found; the plant total may need several meters summed")
    if out["overlap_days_365"] < MIN_DAYS:
        out["kwh_mg_status"] = "partial"
        notes.insert(0, f"only {out['overlap_days_365']} of 365 days have both kWh and flow (need {MIN_DAYS})")
    elif out["median_kwh_per_mg"] is not None and not (lo <= out["median_kwh_per_mg"] <= hi):
        out["kwh_mg_status"] = "partial"
        notes.insert(0, f"median {out['median_kwh_per_mg']:,.0f} kWh/MG is outside {lo:,.0f}-{hi:,.0f}; check pairing/units")
    elif e["scope"] == "sub_meter":
        out["kwh_mg_status"] = "partial"
    else:
        out["kwh_mg_status"] = "candidate"
        notes.append("confirm meter boundary and flow basis before comparing")
    out["kwh_mg_reason"] = "; ".join(notes)
    return out
