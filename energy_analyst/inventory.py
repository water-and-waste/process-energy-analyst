"""Inventory every accessible WIMS database: energy, flow and context variables, coverage, and kWh/MG eligibility.

Read-only. Writes a dated folder (CSV files + one Excel workbook) under the output directory; rerunning on the
same day replaces that day's files.
"""

from __future__ import annotations

import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import sqlalchemy as sa

from . import __version__, wims
from . import classify as C
from . import eligibility as E
from . import sites as S
from . import units as U
from .settings import Settings, load_toml

MAX_ENERGY_SERIES = 60
MAX_FLOW_SERIES = 30


def inventory_database(engine: sa.Engine, db: str, as_of: date, site_cfg: dict, region_map: dict) -> dict:
    """Everything the inventory needs from one database. Returns {'site': dict, 'variables': DataFrame}."""
    t0 = time.time()
    vardesc = wims.read_vardesc(engine, db)
    try:
        locations = wims.read_locations(engine, db)
    except Exception:  # noqa: BLE001  some databases have no LOCATION table
        locations = pd.DataFrame()
    variables = C.classify_all(C.standardize_vardesc(vardesc, locations))
    site = {"database": db, "site_code": S.site_code(db), **S.resolve_site(db, locations, site_cfg, region_map)}
    site["process_type_hint"] = C.process_type_hint(variables, db)
    site["n_variables"] = len(variables)
    cols = {c.upper(): c for c in locations.columns}
    for col in ("LATITUDE", "LONGITUDE"):
        vals = pd.to_numeric(locations[cols[col]], errors="coerce") if col in cols else pd.Series(dtype=float)
        vals = vals[(vals != 0) & vals.notna()]
        site[col.lower()] = float(vals.median()) if len(vals) else None

    rel = variables[variables["category"] != ""].copy()
    cov = wims.coverage(engine, db, rel["VARID"].astype(int), as_of)
    rel = rel.merge(cov, on="VARID", how="left")
    rel["n_365"] = rel["n_365"].fillna(0).astype(int)
    rel["n_total"] = rel["n_total"].fillna(0).astype(int)
    rel["kwh_factor"] = rel["units"].map(U.energy_factor).where(rel["category"] == "energy")
    rel["mg_factor"] = rel["units"].map(U.flow_factor).where(rel["category"] == "flow")

    # Shape checks need the daily values; read them only for plausible energy and treated-flow candidates.
    start = as_of - timedelta(days=364)
    is_e = (rel["category"] == "energy") & rel["role"].isin(E.ENERGY_DAILY_ROLES) & (rel["n_365"] > 0)
    is_f = (rel["category"] == "flow") & rel["role"].isin(
        ["influent", "effluent", "finished_water", "raw_water"]) & (rel["n_365"] > 0)
    # The plant's own calculated kWh/MG, if WIMS has one, is used as an independent cross-check.
    is_ref = ((rel["category"] == "energy") & (rel["role"] == "intensity") & (rel["n_365"] > 0)
              & rel["name"].str.contains(r"(?i)mg\b|million", regex=True, na=False).astype(bool)
              & ~rel["name"].str.contains(r"(?i)pump|wps|ips|blower|week|month", regex=True, na=False).astype(bool))
    ref = rel[is_ref].sort_values("n_365", ascending=False).head(1)
    ids = list(rel[is_e].nlargest(MAX_ENERGY_SERIES, "n_365")["VARID"]) + list(
        rel[is_f].nlargest(MAX_FLOW_SERIES, "n_365")["VARID"]) + list(ref["VARID"])
    values = wims.daily_values(engine, db, ids, start, as_of)
    # DATATBL holds one value per variable per day; mean() only guards against an occasional duplicate row.
    daily = {int(k): g.groupby("date")["value"].mean() for k, g in values.groupby("VARID")}
    prof = {k: E.profile_series(s) for k, s in daily.items()}
    for field in ("looks_cumulative", "stuck", "negative_share", "median"):
        rel[field] = rel["VARID"].map(lambda v, f=field: getattr(prof[int(v)], f) if int(v) in prof else None)
    rel["median_365"] = rel.pop("median")

    energy = rel[rel["category"] == "energy"]
    flow = rel[rel["category"] == "flow"]
    reference = None
    if len(ref):
        ref_id = int(ref["VARID"].iloc[0])
        ref_series = daily.get(ref_id, pd.Series(dtype=float))
        ref_series = ref_series[ref_series > 0]
        reference = float(ref_series.median()) if len(ref_series) else None
        site["wims_kwh_per_mg_varid"] = ref_id
        site["wims_kwh_per_mg_name"] = ref["name"].iloc[0]
        site["wims_kwh_per_mg_median_365"] = reference
    result = E.evaluate_site(energy, flow, daily, site["process_type_hint"], pd.Timestamp(as_of), reference)
    site.update(result)
    ctx = rel[rel["category"] == "context"]
    good = ctx["n_365"] >= E.MIN_DAYS
    for role in ("rainfall", "influent_temperature", "temperature", "influent_quality"):
        site[f"n_{role}_vars_current"] = int((good & (ctx["role"] == role)).sum())
    site.update(tariff_and_stats(rel, as_of))
    site["n_energy_vars"] = len(energy)
    site["n_flow_vars"] = len(flow)
    site["seconds"] = round(time.time() - t0, 1)
    rel.insert(0, "database", db)
    return {"site": site, "variables": rel}


TARIFF_ROLES = ("billing", "cost", "rate", "demand_kw", "tou_kwh")
CURRENT_DAYS = 400  # bills are monthly, so "current" allows for a late or quarterly entry


def is_current(rel: pd.DataFrame, as_of: date) -> pd.Series:
    last = pd.to_datetime(rel["last_date"], errors="coerce") if "last_date" in rel else pd.Series(pd.NaT, index=rel.index)
    return (last >= pd.Timestamp(as_of) - pd.Timedelta(days=CURRENT_DAYS)).astype(bool)


def tariff_mask(rel: pd.DataFrame) -> pd.Series:
    return ((rel["category"] == "energy")
            & (rel["role"].isin(TARIFF_ROLES) | rel["tou_period"].fillna("").ne(""))).astype(bool)


def tariff_and_stats(rel: pd.DataFrame, as_of: date) -> dict:
    """Per-site delineation of time-of-use, cost and rate variables, and of daily flow/temperature statistics."""
    cur = is_current(rel, as_of)
    t = rel[tariff_mask(rel)]
    tc = t[cur[t.index]]
    periods = lambda df: ", ".join(sorted(p for p in df["tou_period"].dropna().unique() if p))  # noqa: E731
    out = {
        "tou_periods_any": periods(t), "tou_periods_current": periods(tc),
        "n_tou_vars": int(t["tou_period"].fillna("").ne("").sum()),
        "n_tou_vars_current": int(tc["tou_period"].fillna("").ne("").sum()),
        "n_cost_vars_current": int((tc["role"] == "cost").sum()),
        "n_rate_vars_current": int((tc["role"] == "rate").sum()),
    }
    rate = tc[tc["role"] == "rate"].sort_values("n_365", ascending=False)
    if len(rate):
        r = rate.iloc[0]
        out.update({"rate_varid": int(r["VARID"]), "rate_name": r["name"], "rate_units": r["units"],
                    "rate_mean_365": r.get("mean_365")})
    stats = rel[(rel["stat_kind"].fillna("") != "") & cur & (rel["n_365"] >= 200)]
    fs, ts = stats[stats["category"] == "flow"], stats[stats["category"] == "context"]
    out["flow_stats_current"] = ", ".join(sorted(fs["stat_kind"].unique()))
    out["temp_stats_current"] = ", ".join(sorted(ts["stat_kind"].unique()))
    return out


def run_inventory(settings: Settings, databases: list[str] | None = None, as_of: date | None = None,
                  workers: int = 3) -> Path:
    as_of = as_of or date.today() - timedelta(days=1)
    site_cfg = load_toml("sites.toml")
    region_map = S.load_region_map()
    engine = wims.connect(settings)
    dbs = wims.list_databases(engine)
    excluded = site_cfg.get("excluded", {})

    site_rows, var_frames, todo = [], [], []
    for _, r in dbs.iterrows():
        name = r["database_name"]
        if databases and name not in databases:
            continue
        if name in excluded:
            site_rows.append({"database": name, "site_code": S.site_code(name), "kwh_mg_status": "excluded",
                              "kwh_mg_reason": excluded[name]})
        elif not name.upper().startswith("OPS"):
            site_rows.append({"database": name, "kwh_mg_status": "excluded", "kwh_mg_reason": "not a WIMS OPS database"})
        elif not r["has_access"] or r["state_desc"] != "ONLINE":
            site_rows.append({"database": name, "site_code": S.site_code(name), "kwh_mg_status": "no_access",
                              "kwh_mg_reason": f"has_access={r['has_access']}, state={r['state_desc']}"})
        else:
            todo.append(name)

    print(f"Inventorying {len(todo)} databases as of {as_of} with {workers} workers...")
    errors = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(inventory_database, engine, db, as_of, site_cfg, region_map): db for db in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            db = futures[fut]
            try:
                res = fut.result()
                site_rows.append(res["site"])
                var_frames.append(res["variables"])
                s = res["site"]
                print(f"  [{i}/{len(todo)}] {db}: {s['kwh_mg_status']} ({s['seconds']}s)")
            except Exception as exc:  # noqa: BLE001  one bad database must not stop the inventory
                errors[db] = "".join(traceback.format_exception_only(type(exc), exc)).strip()
                denied = "permission was denied" in errors[db]
                site_rows.append({"database": db, "site_code": S.site_code(db),
                                  "kwh_mg_status": "no_access" if denied else "error",
                                  "kwh_mg_reason": "read-only account lacks SELECT permission on VARDESC/DATATBL"
                                  if denied else errors[db][:300]})
                print(f"  [{i}/{len(todo)}] {db}: ERROR {errors[db][:120]}")

    sites = pd.DataFrame(site_rows).sort_values(["region", "state", "database"], na_position="last", ignore_index=True)
    variables = pd.concat(var_frames, ignore_index=True) if var_frames else pd.DataFrame()
    # A run limited with --db must not overwrite the full inventory for that date.
    out_dir = settings.output_dir / "inventory" / (as_of.isoformat() + ("-subset" if databases else ""))
    write_outputs(out_dir, sites, variables, as_of, errors)
    return out_dir


SITE_COLUMNS = [
    "region", "state", "database", "site_code", "process_type_hint", "kwh_mg_status", "kwh_mg_reason",
    "median_kwh_per_mg", "p10_kwh_per_mg", "p90_kwh_per_mg", "overlap_days_365",
    "energy_varid", "energy_name", "energy_scope", "flow_varid", "flow_name", "flow_role",
    "wims_kwh_per_mg_varid", "wims_kwh_per_mg_name", "wims_kwh_per_mg_median_365", "vs_wims_kwh_per_mg_pct",
    "n_energy_vars", "n_usable_energy_vars", "n_flow_vars", "n_usable_flow_vars",
    "n_rainfall_vars_current", "n_influent_temperature_vars_current", "n_temperature_vars_current",
    "n_influent_quality_vars_current", "tou_periods_current", "tou_periods_any", "n_tou_vars_current", "n_tou_vars",
    "n_cost_vars_current", "n_rate_vars_current", "rate_varid", "rate_name", "rate_units", "rate_mean_365",
    "flow_stats_current", "temp_stats_current", "state_source", "site_flags", "latitude", "longitude", "n_variables", "seconds",
]
VAR_COLUMNS = [
    "database", "VARID", "location", "name", "units", "statistic", "vartype", "is_active", "category", "role",
    "scope", "tou_period", "stat_kind", "rule", "n_365", "n_total", "first_date", "last_date", "distinct_365", "min_365", "max_365",
    "mean_365", "median_365", "looks_cumulative", "stuck", "negative_share", "kwh_factor", "mg_factor",
]


def region_summary(sites: pd.DataFrame) -> pd.DataFrame:
    plants = sites[~sites["kwh_mg_status"].isin(["excluded"])].copy()
    plants["region"] = plants["region"].fillna(S.UNASSIGNED)
    t = pd.crosstab(plants["region"], plants["kwh_mg_status"])
    for col in ("candidate", "partial", "not_available", "error", "no_access"):
        if col not in t:
            t[col] = 0
    t = t[["candidate", "partial", "not_available", "error", "no_access"]]
    t.insert(0, "sites", t.sum(axis=1))
    t["states"] = plants.groupby("region")["state"].apply(lambda s: ", ".join(sorted(s.dropna().unique())))
    return t.reset_index()


def notes_lines(as_of: date, sites: pd.DataFrame) -> list[str]:
    counts = sites["kwh_mg_status"].value_counts().to_dict()
    return [
        f"WIMS energy inventory as of {as_of} (generated {datetime.now():%Y-%m-%d %H:%M}, tool v{__version__}).",
        "Read-only: only SELECT statements were sent to WIMS.",
        "",
        "Status counts: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())),
        "",
        "kWh/MG status",
        f"  candidate     daily kWh and treated flow overlap on at least {E.MIN_DAYS} of the last 365 days and the median is",
        f"                within {E.KWH_PER_MG_PLAUSIBLE[0]:,.0f}-{E.KWH_PER_MG_PLAUSIBLE[1]:,.0f} kWh/MG. The meter boundary and flow basis still need confirming.",
        "  partial       some data exists but coverage, scope (sub-meters only), units or plausibility fall short; see reason.",
        "  not_available no usable daily kWh data; see reason.",
        "  excluded      not a plant database (system, template, training, roll-up). Listed in config/sites.toml.",
        "",
        "Method",
        "  Variables are classified by keyword rules on name, location and units (column 'rule' shows which rule matched).",
        "  Energy: daily kWh 'usage' is preferred over 'meter' readings; series that rise steadily are flagged as cumulative",
        "  totalizers and not used directly. Plant-total/main meters rank ahead of unspecified meters, then sub-meters.",
        "  Flow: wastewater uses influent flow (effluent as fallback); water uses finished then raw flow.",
        f"  A series is stale when its latest value is more than {E.STALE_DAYS} days before the as-of date, and stuck when it",
        "  has 3 or fewer distinct values or one value covers half the days.",
        "  kWh/MG = daily kWh / daily MG on dates where both exist (flow > 0). Median and 10th/90th percentiles shown.",
        "  'wims_kwh_per_mg' is the plant's own calculated kWh/MG variable in WIMS, where one exists, for cross-checking.",
        "",
        "Regions come from config/regions.toml. States not listed are 'Unassigned', never guessed.",
        "Do not rank sites from this sheet: boundaries, process and scale differ. It shows which sites can enter a comparison.",
    ]


def write_outputs(out_dir: Path, sites: pd.DataFrame, variables: pd.DataFrame, as_of: date, errors: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    sites = sites.reindex(columns=[c for c in SITE_COLUMNS if c in sites.columns] +
                          [c for c in sites.columns if c not in SITE_COLUMNS])
    variables = variables.reindex(columns=[c for c in VAR_COLUMNS if c in variables.columns])
    summary = region_summary(sites)
    energy = variables[variables["category"] == "energy"]
    flow = variables[(variables["category"] == "flow") & ~variables["role"].isin(["internal"])]
    context = variables[variables["category"] == "context"]
    tariff = variables[tariff_mask(variables)].copy() if len(variables) else variables
    if len(tariff):
        tariff.insert(tariff.columns.get_loc("rule"), "current", is_current(tariff, as_of))
        tariff = tariff.sort_values(["database", "current", "role", "tou_period"], ascending=[True, False, True, True])

    sites.to_csv(out_dir / "sites.csv", index=False)
    tariff.to_csv(out_dir / "tariff_tou_variables.csv", index=False)
    summary.to_csv(out_dir / "region_summary.csv", index=False)
    energy.to_csv(out_dir / "energy_variables.csv", index=False)
    flow.to_csv(out_dir / "flow_variables.csv", index=False)
    context.to_csv(out_dir / "context_variables.csv", index=False)

    book = out_dir / f"WIMS_Energy_Inventory_{as_of.isoformat()}.xlsx"
    with pd.ExcelWriter(book, engine="xlsxwriter", datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as xw:
        wb = xw.book
        wrap = wb.add_format({"text_wrap": False, "valign": "top"})
        pd.DataFrame({"Notes": notes_lines(as_of, sites)}).to_excel(xw, sheet_name="Notes", index=False)
        xw.sheets["Notes"].set_column(0, 0, 130, wrap)
        for name, df, widths in (
            ("Region Summary", summary, {"states": 60}),
            ("Sites", sites, {"kwh_mg_reason": 60, "energy_name": 32, "flow_name": 32, "site_flags": 50}),
            ("Energy Variables", energy, {"location": 40, "name": 34, "rule": 30}),
            ("Tariff & TOU", tariff, {"location": 40, "name": 34, "rule": 30}),
            ("Flow Variables", flow, {"location": 40, "name": 34, "rule": 30}),
            ("Context Variables", context, {"location": 40, "name": 34, "rule": 30}),
        ):
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes(1, 0)
            if len(df.columns):
                ws.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
            for i, col in enumerate(df.columns):
                ws.set_column(i, i, widths.get(col, max(10, min(22, len(str(col)) + 2))))

    manifest = {
        "as_of": as_of.isoformat(), "generated": datetime.now().isoformat(timespec="seconds"),
        "tool_version": __version__, "databases": int(len(sites)),
        "status_counts": sites["kwh_mg_status"].value_counts().to_dict(), "errors": errors,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    print(f"Wrote {out_dir}")
