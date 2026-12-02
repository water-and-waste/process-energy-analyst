"""Daily metrics pipeline for every site with a usable energy + flow pair.

Uses the latest full inventory to choose variables (or config/site_variables.toml where an engineer has
confirmed them), reads several years of daily history from WIMS (read-only) and writes site summaries, monthly
values with seasonal baselines, wet-weather comparisons and anomaly days. Rerunning for the same date replaces
that date's folder.
"""

from __future__ import annotations

import json
import re
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import sqlalchemy as sa

from . import __version__, wims
from . import classify as C
from . import metrics as M
from . import sites as S
from . import units as U
from .settings import Settings, load_toml

HISTORY_YEARS = 6


def latest_inventory(settings: Settings, as_of: date) -> Path:
    root = settings.output_dir / "inventory"
    dated = sorted(p for p in root.glob("????-??-??") if p.is_dir() and p.name <= as_of.isoformat())
    if not dated:
        raise RuntimeError(f"No full inventory found under {root}. Run: python -m energy_analyst inventory")
    return dated[-1]


def choose_context(context: pd.DataFrame, db: str) -> tuple[dict | None, dict | None]:
    """Best current rainfall and influent-temperature variables for a site."""
    c = context[(context["database"] == db) & (context["n_365"] > 200)]
    rain = c[(c["role"] == "rainfall") & c["units"].map(U.rain_factor).notna()].sort_values("n_365", ascending=False)
    temp = c[c["role"].isin(["influent_temperature", "temperature"])
             & c["units"].map(lambda u: U.temp_to_c(1.0, u) is not None)].copy()
    if len(temp):
        temp["_inf"] = (~temp["name"].str.contains(r"(?i)inf", na=False)).astype(int)
        temp["_role"] = (temp["role"] != "influent_temperature").astype(int)
        temp = temp.sort_values(["_role", "_inf", "n_365"], ascending=[True, True, False])
    to_dict = lambda df: df.iloc[0].to_dict() if len(df) else None  # noqa: E731
    return to_dict(rain), to_dict(temp)


QUALITY_GROUPS = {  # influent concentration used as a load driver; COD stands in for BOD where BOD is missing
    "bod": re.compile(r"(?i)\bc?bod\s?5?\b"),
    "cod": re.compile(r"(?i)\bcod\b"),
    "nh3": re.compile(r"(?i)nh3|ammonia"),
}
QUALITY_SKIP = re.compile(r"(?i)mov|avg|weekly|month|\bpc\b|post|process|check|eff|load|calc|max|min|soluble|filt")
MG_PER_L = re.compile(r"(?i)^\s*mg\s*/\s*l\s*$")
MIN_QUALITY_SAMPLES = 50  # in the last 365 days (about weekly)


def facility(location) -> str:
    """Facility part of a WIMS location path ('Johnson Creek WWTP\\Effluent' -> 'johnson creek wwtp')."""
    loc = str(location) if pd.notna(location) else ""
    return loc.split("\\")[0].strip().lower() if "\\" in loc else ""


def choose_quality(context: pd.DataFrame, db: str, flow_location=None) -> dict[str, dict | None]:
    """Influent BOD (or COD) and NH3 concentration variables (mg/L), most samples first, 'influent' names preferred.

    Moving averages, primary-clarifier/post-aeration/process samples and pre-calculated loads are skipped; the
    load is recalculated from the concentration and the site's own flow so units are consistent. Where the
    database holds several facilities, only samples from the flow meter's facility are used (none rather than
    another plant's).
    """
    c = context[(context["database"] == db) & (context["role"] == "influent_quality")
                & (context["n_365"] >= MIN_QUALITY_SAMPLES)]
    c = c[~c["location"].fillna("").str.contains(r"(?i)other facilit|satellite|lift station")]
    fac = facility(flow_location)
    if fac and context.loc[context["database"] == db, "location"].map(facility).nunique() > 1:
        c = c[c["location"].map(facility) == fac]
    c = c[c["units"].fillna("").str.match(MG_PER_L) & ~c["name"].fillna("").str.contains(QUALITY_SKIP)].copy()
    c["_not_inf"] = (~c["name"].fillna("").str.contains(r"(?i)inf")).astype(int)
    c = c.sort_values(["_not_inf", "n_365"], ascending=[True, False])
    pick = {}
    for key, rx in QUALITY_GROUPS.items():
        hit = c[c["name"].fillna("").str.contains(rx)]
        pick[key] = hit.iloc[0].to_dict() if len(hit) else None
    return {"oxygen_demand": pick["bod"] or pick["cod"], "nh3": pick["nh3"]}


MIN_STAT_DAYS = 200  # daily statistics need near-daily coverage to be a driver
STREAMS = {"influent": C.INFLUENT, "effluent": C.EFFLUENT, "finished_water": C.FINISHED_WATER, "raw_water": C.RAW_WATER}


def stream_of(row) -> str:
    text = f"{row.get('name', '')} {row.get('location', '')}"
    return next((s for s, rx in STREAMS.items() if rx.search(text)), "")


def choose_stats(flow_vars: pd.DataFrame, context: pd.DataFrame, db: str, flow_row: dict,
                 temp_row: dict | None) -> dict[str, dict | None]:
    """Daily peak and minimum flow (same facility and stream as the chosen flow) and daily max/min temperature."""
    fac = facility(flow_row.get("location"))
    same_fac = lambda df: df[df["location"].map(facility) == fac] if fac else df  # noqa: E731
    f = flow_vars[(flow_vars["database"] == db) & (flow_vars["role"] == "summary")
                  & (flow_vars["n_365"] >= MIN_STAT_DAYS) & flow_vars["mg_factor"].notna()]
    f = same_fac(f)
    f = f[f.apply(stream_of, axis=1) == flow_row.get("role")]
    pick: dict[str, dict | None] = {}
    for key, kinds in (("flow_peak", ["max", "peak", "peak_2hr"]), ("flow_min", ["min"])):
        c = f[f["stat_kind"].isin(kinds)].copy()
        c["_rank"] = c["stat_kind"].map({k: i for i, k in enumerate(kinds)})
        c = c.sort_values(["_rank", "n_365"], ascending=[True, False])
        pick[key] = c.iloc[0].to_dict() if len(c) else None
    t = context[(context["database"] == db) & context["role"].isin(["influent_temperature_stat", "temperature_stat"])
                & (context["n_365"] >= MIN_STAT_DAYS)
                & context["units"].fillna("").map(lambda u: U.temp_to_c(1.0, u) is not None)]
    t = same_fac(t).copy()
    t["_role"] = (t["role"] != "influent_temperature_stat").astype(int)
    for key, kind in (("temp_max", "max"), ("temp_min", "min")):
        c = t[t["stat_kind"] == kind].sort_values(["_role", "n_365"], ascending=[True, False])
        pick[key] = c.iloc[0].to_dict() if len(c) else None
    return pick


def site_plans(inv_dir: Path, overrides: dict) -> list[dict]:
    """One plan per site with an energy + flow pair: VarIDs, unit factors and where the choice came from."""
    sites = pd.read_csv(inv_dir / "sites.csv")
    ev = pd.read_csv(inv_dir / "energy_variables.csv")
    fv = pd.read_csv(inv_dir / "flow_variables.csv")
    cv = pd.read_csv(inv_dir / "context_variables.csv")
    var = pd.concat([ev, fv], ignore_index=True).set_index(["database", "VARID"])
    plans = []
    for _, s in sites.iterrows():
        db = s["database"]
        ov = overrides.get(db)
        if ov:
            e_ids, f_id, source = [int(v) for v in ov["energy_varids"]], int(ov["flow_varid"]), "engineer override"
        elif pd.notna(s.get("energy_varid")) and pd.notna(s.get("flow_varid")):
            e_ids, f_id, source = [int(s["energy_varid"])], int(s["flow_varid"]), "inventory pick"
        else:
            continue
        try:
            e_fac = [float(var.loc[(db, v), "kwh_factor"]) for v in e_ids]
            f_fac = float(var.loc[(db, f_id), "mg_factor"])
        except KeyError as exc:
            raise RuntimeError(f"{db}: VarID {exc} not found in the inventory (check config/site_variables.toml)")
        rain, temp = choose_context(cv, db)
        plans.append({
            "database": db, "site_code": s.get("site_code"), "state": s.get("state"),
            "process_type_hint": s.get("process_type_hint"), "inventory_status": s.get("kwh_mg_status"),
            "inventory_reason": s.get("kwh_mg_reason"), "selection_source": source,
            "confirmed": bool(ov.get("confirmed", False)) if ov else False,
            "boundary": ov.get("boundary", "") if ov else "", "override_note": ov.get("note", "") if ov else "",
            "energy_varids": e_ids, "energy_factors": e_fac,
            "energy_names": "; ".join(str(var.loc[(db, v), "name"]) for v in e_ids),
            "flow_varid": f_id, "flow_factor": f_fac, "flow_name": str(var.loc[(db, f_id), "name"]),
            "flow_role": str(var.loc[(db, f_id), "role"]),
            "rain": rain, "temp": temp, "quality": choose_quality(cv, db, var.loc[(db, f_id), "location"]),
            "stats": choose_stats(fv, cv, db, {"location": var.loc[(db, f_id), "location"],
                                               "role": var.loc[(db, f_id), "role"]}, temp),
            "wims_kwh_per_mg_median_365": s.get("wims_kwh_per_mg_median_365"),
        })
    return plans


def run_site(engine: sa.Engine, plan: dict, as_of: date, start: date) -> dict:
    db = plan["database"]
    ids = list(plan["energy_varids"]) + [plan["flow_varid"]]
    if plan["rain"]:
        ids.append(int(plan["rain"]["VARID"]))
    if plan["temp"]:
        ids.append(int(plan["temp"]["VARID"]))
    quality = {k: v for k, v in plan.get("quality", {}).items() if v}
    ids += [int(v["VARID"]) for v in quality.values()]
    stats = {k: v for k, v in plan.get("stats", {}).items() if v}
    ids += [int(v["VARID"]) for v in stats.values()]
    vals = wims.daily_values(engine, db, ids, start, as_of)
    series = {int(k): g.groupby("date")["value"].mean() for k, g in vals.groupby("VARID")}
    empty = pd.Series(dtype=float)

    parts = [series.get(v, empty) * f for v, f in zip(plan["energy_varids"], plan["energy_factors"])]
    kwh = pd.concat(parts, axis=1).dropna().sum(axis=1) if parts else empty  # all meters present
    mg = series.get(plan["flow_varid"], empty) * plan["flow_factor"]
    rain = temp = None
    if plan["rain"]:
        rain = series.get(int(plan["rain"]["VARID"]), empty) * U.rain_factor(plan["rain"]["units"])
        if re.search(r"(?i)yesterday|previous day|prior day", str(plan["rain"]["name"])):
            rain = rain.shift(-1, freq="D")  # value recorded today describes yesterday
    if plan["temp"]:
        t = series.get(int(plan["temp"]["VARID"]), empty)
        temp = U.temp_to_c(t, plan["temp"]["units"])
        temp = temp.where((temp > -5) & (temp < 45))  # implausible influent temperatures dropped

    daily = M.flag_wet_weather(M.build_daily(kwh, mg, rain, temp))
    for key in ("oxygen_demand", "nh3"):  # sampled concentrations, NaN on days without a sample
        v = quality.get(key)
        s = series.get(int(v["VARID"]), empty) if v else empty
        daily[f"inf_{key}_mgl"] = s.where(s > 0).reindex(daily.index)
    avg = daily["mg"]
    for key, col in (("flow_peak", "mgd_peak"), ("flow_min", "mgd_min")):
        v = stats.get(key)
        s = (series.get(int(v["VARID"]), empty) * float(v["mg_factor"])).reindex(daily.index) if v else \
            pd.Series(np.nan, index=daily.index)
        # A daily peak below the day's average (or a minimum above it) means a unit or entry error.
        bad = (s < 0.8 * avg) | (s > 10 * avg) if key == "flow_peak" else (s > 1.2 * avg) | (s < 0)
        daily[col] = s.where(~bad.fillna(False).astype(bool))
    for key, col in (("temp_max", "temp_max_c"), ("temp_min", "temp_min_c")):
        v = stats.get(key)
        t = U.temp_to_c(series.get(int(v["VARID"]), empty), v["units"]) if v else empty
        daily[col] = t.where((t > -5) & (t < 45)).reindex(daily.index) if v else np.nan
    month = M.seasonal_baseline(M.monthly(daily))
    anom = M.anomalies(daily)
    summary = M.site_summary(daily, month, anom, pd.Timestamp(as_of))
    summary["quality_counts_last12"] = ", ".join(
        f"{k} {v}" for k, v in daily.loc[pd.Timestamp(as_of) - pd.Timedelta(days=364):, "quality"].value_counts().items())
    return {"daily": daily, "monthly": month, "anomalies": anom, "summary": summary}


def comparison_ready(plan: dict, summary: dict) -> tuple[bool, str]:
    """Whether a site's 12-month kWh/MG can sit in a regional comparison, and why not if not."""
    if plan["inventory_status"] != "candidate" and not plan["confirmed"]:
        return False, f"inventory status {plan['inventory_status']}: {plan['inventory_reason']}"
    if summary["kwh_per_mg_last12"] is None or summary["coverage_last12_pct"] < 80:
        return False, f"only {summary['coverage_last12_pct']}% of the last 12 months usable"
    if not plan["confirmed"]:
        return True, "provisional: meter boundary not yet confirmed by an engineer"
    return True, "engineer-confirmed boundary"


def run_metrics(settings: Settings, as_of: date | None = None, workers: int = 4,
                databases: list[str] | None = None) -> Path:
    as_of = as_of or date.today() - timedelta(days=1)
    start = as_of - timedelta(days=365 * HISTORY_YEARS)
    inv_dir = latest_inventory(settings, as_of)
    overrides = load_toml("site_variables.toml")
    region_map = S.load_region_map()
    plans = site_plans(inv_dir, overrides)
    if databases:
        plans = [p for p in plans if p["database"] in databases]
    engine = wims.connect(settings)
    print(f"Metrics for {len(plans)} sites, {start} to {as_of}, using inventory {inv_dir.name}")

    rows, dailies, months, anoms, errors = [], [], [], [], {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(run_site, engine, p, as_of, start): p for p in plans}
        for fut in as_completed(futs):
            p = futs[fut]
            db = p["database"]
            base = {k: p[k] for k in ("database", "site_code", "state", "process_type_hint", "inventory_status",
                                      "selection_source", "confirmed", "boundary", "energy_names", "flow_name",
                                      "flow_role", "wims_kwh_per_mg_median_365")}
            base["region"] = S.region_for(p["state"], region_map)
            base["energy_varids"] = ",".join(map(str, p["energy_varids"]))
            base["flow_varid"] = p["flow_varid"]
            base["rain_varid"] = int(p["rain"]["VARID"]) if p["rain"] else None
            base["temp_varid"] = int(p["temp"]["VARID"]) if p["temp"] else None
            for key, v in p["quality"].items():
                base[f"inf_{key}_varid"] = int(v["VARID"]) if v else None
                base[f"inf_{key}_name"] = v["name"] if v else None
            for key, v in p["stats"].items():
                base[f"{key}_varid"] = int(v["VARID"]) if v else None
                base[f"{key}_name"] = v["name"] if v else None
            try:
                res = fut.result()
                ready, why = comparison_ready(p, res["summary"])
                rows.append({**base, **res["summary"], "comparison_ready": ready, "comparison_note": why})
                for frame, bucket in ((res["daily"], dailies), (res["monthly"], months), (res["anomalies"], anoms)):
                    f = frame.reset_index()
                    f.insert(0, "database", db)
                    f.insert(1, "region", base["region"])
                    bucket.append(f)
                print(f"  {db}: {res['summary']['kwh_per_mg_last12'] or 0:,.0f} kWh/MG last 12 mo, ready={ready}")
            except Exception as exc:  # noqa: BLE001
                errors[db] = "".join(traceback.format_exception_only(type(exc), exc)).strip()
                rows.append({**base, "comparison_ready": False, "comparison_note": f"error: {errors[db][:200]}"})
                print(f"  {db}: ERROR {errors[db][:150]}")

    summary = pd.DataFrame(rows).sort_values(["region", "state", "database"], ignore_index=True)
    daily = pd.concat(dailies, ignore_index=True) if dailies else pd.DataFrame()
    monthly = pd.concat(months, ignore_index=True) if months else pd.DataFrame()
    if len(monthly):
        monthly["month"] = monthly["month"].astype(str)
    anomaly = pd.concat(anoms, ignore_index=True) if anoms else pd.DataFrame()
    out_dir = settings.output_dir / "metrics" / (as_of.isoformat() + ("-subset" if databases else ""))
    write_outputs(out_dir, summary, daily, monthly, anomaly, as_of, inv_dir, errors)
    return out_dir


def region_table(summary: pd.DataFrame) -> pd.DataFrame:
    """Distribution of 12-month kWh/MG among comparison-ready sites, by region and process type. Not a ranking."""
    s = summary[summary["comparison_ready"] == True]  # noqa: E712
    if s.empty:
        return pd.DataFrame()
    keys = ["region", "process_type_hint"]
    t = s.groupby(keys).agg(
        sites_ready=("kwh_per_mg_last12", "count"), min_kwh_per_mg=("kwh_per_mg_last12", "min"),
        median_kwh_per_mg=("kwh_per_mg_last12", "median"), max_kwh_per_mg=("kwh_per_mg_last12", "max"),
        median_yoy_change_pct=("yoy_change_pct", "median"),
    )
    t["sites_with_energy_and_flow"] = summary.groupby(keys).size().reindex(t.index)
    return t.reset_index()


SUMMARY_COLUMNS = [
    "region", "state", "database", "site_code", "process_type_hint", "comparison_ready", "comparison_note",
    "kwh_per_mg_last12", "kwh_per_mg_prev12", "yoy_change_pct", "yoy_kwh_per_day_pct", "yoy_flow_pct", "yoy_driver",
    "trend_pct_per_year_36m", "vs_baseline_last3m_pct", "kwh_per_day_vs_baseline_last3m_pct",
    "flow_vs_baseline_last3m_pct", "baseline_driver",
    "coverage_last12_pct", "kwh_per_day_median_last12", "mgd_median_last12",
    "wet_days_last12", "dry_median_kwh_per_mg", "wet_median_kwh_per_mg", "dry_median_kwh_per_day",
    "wet_median_kwh_per_day", "wet_basis", "anomaly_days_last90", "wims_kwh_per_mg_median_365",
    "inventory_status", "selection_source", "confirmed", "boundary", "energy_varids", "energy_names",
    "flow_varid", "flow_name", "flow_role", "rain_varid", "temp_varid", "quality_counts_last12",
    "history_start", "last_ok_day", "trend_months_used", "ok_days_last12",
]


def notes(as_of: date, inv_dir: Path, summary: pd.DataFrame) -> list[str]:
    ready = int((summary["comparison_ready"] == True).sum())  # noqa: E712
    return [
        f"Site energy metrics as of {as_of} (generated {datetime.now():%Y-%m-%d %H:%M}, tool v{__version__}).",
        f"Variables chosen from inventory {inv_dir.name} unless overridden in config/site_variables.toml.",
        f"{len(summary)} sites have an energy + flow pair; {ready} are comparison-ready (see comparison_note).",
        "Read-only: only SELECT statements were sent to WIMS.",
        "",
        "Definitions",
        "  kWh/MG (12 months)  sum of daily kWh / sum of daily MG over 'ok' days in the last 365 days (flow-weighted).",
        "  YoY change          last 12 months vs the 12 months before (needs at least 180 ok days in the earlier year).",
        "  yoy_driver / baseline_driver  whether the kWh/MG change came mainly from energy (kWh/day) or from flow (MGD).",
        "                      kWh/MG rises when flow falls even if energy use is unchanged; check both before acting.",
        "  Trend               Theil-Sen slope of monthly kWh/MG over the last 36 months, % of the median per year.",
        "  Seasonal baseline   median (and IQR) of the same calendar month in EARLIER years only; needs 2+ years.",
        "                      vs_baseline_last3m_pct = average deviation of the last 3 months from their baselines.",
        f"  Wet weather         rain >= {M.WET_RAIN_IN} in on the day or day before, OR flow > {M.WET_FLOW_FACTOR}x the trailing",
        "                      30-day median flow. Where no rainfall is recorded only the flow test is used (wet_basis).",
        f"  Anomaly             daily kWh/MG with robust z >= {M.ANOMALY_Z} on log scale versus the site's same calendar month.",
        "                      'context' says whether the day was wet. Anomalies are prompts to investigate, not causes.",
        "",
        "Daily quality flags (excluded from all metrics, never filled): missing_energy, missing_flow, zero_flow,",
        f"  negative_energy, implausible (more than {M.IMPLAUSIBLE_FACTOR:.0f}x above or below the site's median kWh/MG).",
        "",
        "Comparison-ready means: inventory candidate (or engineer-confirmed) AND at least 80% of the last 12 months usable.",
        "Until an engineer confirms the meter boundary in config/site_variables.toml the site is marked provisional.",
        "Region table shows distributions by region and process type, not a league table: process, scale, permit",
        "limits and meter coverage differ between plants.",
    ]


def write_outputs(out_dir: Path, summary, daily, monthly, anomaly, as_of: date, inv_dir: Path, errors: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = summary.reindex(columns=[c for c in SUMMARY_COLUMNS if c in summary.columns] +
                              [c for c in summary.columns if c not in SUMMARY_COLUMNS])
    regions = region_table(summary)
    summary.to_csv(out_dir / "site_summary.csv", index=False)
    monthly.to_csv(out_dir / "monthly_metrics.csv", index=False)
    anomaly.to_csv(out_dir / "anomalies.csv", index=False)
    regions.to_csv(out_dir / "region_summary.csv", index=False)
    daily.to_csv(out_dir / "daily_metrics.csv.gz", index=False, compression="gzip")

    recent_anom = anomaly
    if len(anomaly):
        recent_anom = anomaly[pd.to_datetime(anomaly["date"]) >= pd.Timestamp(as_of) - pd.Timedelta(days=89)]
    book = out_dir / f"Site_Energy_Metrics_{as_of.isoformat()}.xlsx"
    with pd.ExcelWriter(book, engine="xlsxwriter", datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as xw:
        pd.DataFrame({"Notes": notes(as_of, inv_dir, summary)}).to_excel(xw, sheet_name="Notes", index=False)
        xw.sheets["Notes"].set_column(0, 0, 125)
        for name, df in (("Site Summary", summary), ("Region Summary", regions), ("Monthly", monthly),
                         ("Anomalies last 90d", recent_anom)):
            df = df.copy()
            for c in df.select_dtypes(include="float").columns:
                df[c] = df[c].round(2)
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes(1, 3 if name != "Region Summary" else 0)
            if len(df.columns):
                ws.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
            for i, col in enumerate(df.columns):
                wide = {"comparison_note": 45, "energy_names": 35, "flow_name": 30, "quality_counts_last12": 45,
                        "boundary": 30, "wet_basis": 28}
                ws.set_column(i, i, wide.get(col, max(10, min(20, len(str(col)) + 2))))
    (out_dir / "manifest.json").write_text(json.dumps({
        "as_of": as_of.isoformat(), "generated": datetime.now().isoformat(timespec="seconds"),
        "tool_version": __version__, "inventory": inv_dir.name, "sites": int(len(summary)),
        "comparison_ready": int((summary["comparison_ready"] == True).sum()), "errors": errors,  # noqa: E712
    }, indent=2), encoding="utf-8")
    print(f"Wrote {out_dir}")
