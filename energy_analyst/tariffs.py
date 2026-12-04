"""Electricity price context from outside WIMS: EIA state averages and OpenEI utility tariffs (incl. time of use).

WIMS holds no current cost or $/kWh data, so this module adds:

* **EIA** (api.eia.gov, retail-sales): monthly average commercial and industrial price by state, in cents/kWh.
  Only state codes are sent.
* **OpenEI Utility Rate Database** (api.openei.org, NREL): the published commercial and industrial tariffs of the
  utility serving each plant, with time-of-use periods and demand charges. The plant's ZIP code (or city and state)
  from the WIMS LOCATION table, or from config/site_locations.toml, is sent to find the utility. Street addresses
  are never sent.

A published tariff is not what a plant pays: contracts, riders and, in deregulated states (TX, PA, NY, ...),
the energy supplier's price are not in it. Results are context for engineers, not bills.

Responses are cached under <output>/tariffs/cache (EIA 7 days, OpenEI 30 days) to stay within API limits.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from . import __version__, wims
from .pipeline import facility, latest_inventory
from .settings import Settings, load_toml

EIA_URL = "https://api.eia.gov/v2/electricity/retail-sales/data/"
URDB_URL = "https://api.openei.org/utility_rates"
EIA_CACHE_DAYS, URDB_CACHE_DAYS = 7, 30
PEAK_TO_AVERAGE = 1.3  # typical plant peak demand / average demand, used only to test tariff kW eligibility
NOT_PLANT_TARIFF = re.compile(
    r"(?i)residential|lighting|street|worship|church|traffic|outdoor|area light|electric vehicle|\bev\b|"
    r"standby|back-?up|net meter|solar|\bdg\b|school|farm|agricultur|irrigat|cotton gin|non[\s-]?demand|"
    r"dwelling|space heat|water heat|interruptib|curtailab")  # optional programs, not the plant's base tariff
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


# ---------------------------------------------------------------- HTTP with cache

class RateLimited(RuntimeError):
    """The API refused more requests (HTTP 429); later sites use the cache only."""


def _get_json(url: str, params: dict, cache_dir: Path, max_age_days: int, secret_keys=("api_key",),
              cache_only: bool = False) -> dict:
    public = {k: v for k, v in params.items() if k not in secret_keys}
    key = hashlib.sha1((url + json.dumps(public, sort_keys=True, default=str)).encode()).hexdigest()[:16]
    path = cache_dir / f"{key}.json"
    if path.exists() and time.time() - path.stat().st_mtime < max_age_days * 86400:
        return json.loads(path.read_text(encoding="utf-8"))
    if cache_only:
        if path.exists():  # stale, but better than nothing while rate-limited
            return json.loads(path.read_text(encoding="utf-8"))
        raise RateLimited("API rate limit reached earlier in this run and no cached response")
    query = urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(f"{url}?{query}", headers={"User-Agent": "process-energy-analyst"})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RateLimited("HTTP 429: API rate limit reached") from exc
        raise
    cache_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


# ---------------------------------------------------------------- EIA

def eia_state_prices(api_key: str, states: list[str], cache_dir: Path, months: int = 36) -> pd.DataFrame:
    """Monthly average retail price (cents/kWh) by state for the commercial and industrial sectors."""
    start = (pd.Timestamp.today() - pd.DateOffset(months=months)).strftime("%Y-%m")
    params = {"api_key": api_key, "frequency": "monthly", "data[0]": "price", "start": start,
              "facets[stateid][]": sorted(states), "facets[sectorid][]": ["COM", "IND"],
              "sort[0][column]": "period", "sort[0][direction]": "desc", "length": 5000}
    rows = _get_json(EIA_URL, params, cache_dir, EIA_CACHE_DAYS).get("response", {}).get("data", [])
    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame(columns=["state", "sector", "month", "cents_per_kwh"])
    df = df.rename(columns={"stateid": "state", "sectorid": "sector", "period": "month", "price": "cents_per_kwh"})
    df["cents_per_kwh"] = pd.to_numeric(df["cents_per_kwh"], errors="coerce")
    return df[["state", "sector", "month", "cents_per_kwh"]].dropna().sort_values(["state", "sector", "month"])


def eia_site_columns(prices: pd.DataFrame, state: str) -> dict:
    out = {}
    for sector, label in (("IND", "industrial"), ("COM", "commercial")):
        p = prices[(prices["state"] == state) & (prices["sector"] == sector)].sort_values("month")
        last12 = p.tail(12)
        out[f"eia_{label}_cents_12m"] = float(last12["cents_per_kwh"].mean()) if len(last12) else None
        out["eia_latest_month"] = p["month"].iloc[-1] if len(p) else out.get("eia_latest_month")
    return out


# ---------------------------------------------------------------- OpenEI URDB

def urdb_tariffs(api_key: str, location: str, cache_dir: Path, cache_only: bool = False) -> list[dict]:
    """Current, approved commercial and industrial tariffs for the utility(ies) serving a ZIP or 'City, ST'."""
    items = []
    for sector in ("Commercial", "Industrial"):
        params = {"version": "latest", "format": "json", "api_key": api_key, "address": location, "sector": sector,
                  "detail": "full", "approved": "true", "limit": 500}
        items += _get_json(URDB_URL, params, cache_dir, URDB_CACHE_DAYS, cache_only=cache_only).get("items", [])
    now = time.time()
    seen, out = set(), []
    for i in items:
        if i.get("enddate") and i["enddate"] < now:
            continue
        if i.get("label") in seen:
            continue
        seen.add(i.get("label"))
        out.append(i)
    return out


def _period_rates(structure) -> list[float | None]:
    """$ per unit for each period: first tier's rate plus adjustment (riders/fuel) where given."""
    rates = []
    for tiers in structure or []:
        t = tiers[0] if tiers else {}
        r = t.get("rate")
        rates.append(None if r is None else float(r) + float(t.get("adj") or 0))
    return rates


def _ranges(values: list[int]) -> list[tuple[int, int]]:
    out = []
    for v in sorted(set(values)):
        if out and v == out[-1][1] + 1:
            out[-1] = (out[-1][0], v)
        else:
            out.append((v, v))
    return out


def peak_window(weekday: list[list[int]], period: int) -> str:
    months = [m for m in range(12) if period in weekday[m]]
    hours = sorted({h for m in months for h in range(24) if weekday[m][h] == period})
    if not months:
        return ""
    if len(months) == 12:
        mtxt = "all year"
    else:
        mtxt = ", ".join(MONTHS[a] if a == b else f"{MONTHS[a]}-{MONTHS[b]}" for a, b in _ranges(months))
    htxt = ", ".join(f"{a:02d}:00-{b + 1:02d}:00" for a, b in _ranges(hours))
    return f"{mtxt}, {htxt} weekdays"


def summarize_tariff(t: dict) -> dict:
    """Energy rates by TOU period, peak window, hour shares and demand charges for one URDB tariff."""
    rates = _period_rates(t.get("energyratestructure"))
    wd = t.get("energyweekdayschedule") or []
    we = t.get("energyweekendschedule") or wd
    out = {"utility": t.get("utility"), "tariff": t.get("name"), "sector": t.get("sector"),
           "min_kw": t.get("peakkwcapacitymin"), "max_kw": t.get("peakkwcapacitymax"),
           "fixed_charge": t.get("fixedchargefirstmeter"), "fixed_charge_units": t.get("fixedchargeunits"),
           "start": datetime.fromtimestamp(t["startdate"]).date() if t.get("startdate") else None,
           "uri": t.get("uri"), "eiaid": t.get("eiaid"), "n_energy_periods": len(rates)}
    demand = [r for r in _period_rates(t.get("demandratestructure")) + _period_rates(t.get("flatdemandstructure"))
              if r is not None]
    out["max_demand_charge_per_kw"] = max(demand) if demand else None
    valid = {i: r for i, r in enumerate(rates) if r is not None}
    if not valid or len(wd) != 12:
        out.update({"is_tou": False, "flat_load_avg_per_kwh": next(iter(valid.values()), None)})
        return out
    # Share of the year's hours in each period (5 weekdays + 2 weekend days, months weighted equally).
    share = {i: 0.0 for i in valid}
    for m in range(12):
        for h in range(24):
            for sched, w in ((wd, 5 / 7), (we, 2 / 7)):
                p = sched[m][h]
                if p in share:
                    share[p] += w / (12 * 24)
    used = {i: r for i, r in valid.items() if share.get(i, 0) > 0}
    distinct = sorted(set(round(r, 5) for r in used.values()))
    out["flat_load_avg_per_kwh"] = sum(share[i] * r for i, r in used.items()) / max(sum(share[i] for i in used), 1e-9)
    # Time of use = the rate changes within a weekday (a summer/winter-only difference is seasonal, not TOU).
    out["is_tou"] = len(distinct) > 1 and any(len({round(used.get(p, -1), 5) for p in row}) > 1 for row in wd)
    if not out["is_tou"]:
        return out
    on = max(used, key=used.get)
    off = min(used, key=used.get)
    mid = [r for i, r in used.items() if i not in (on, off)]
    out.update({
        "on_peak_per_kwh": used[on], "off_peak_per_kwh": used[off],
        "mid_peak_per_kwh_min": min(mid) if mid else None, "mid_peak_per_kwh_max": max(mid) if mid else None,
        "on_off_spread_per_kwh": used[on] - used[off], "on_peak_hours_share_pct": 100 * share[on],
        "on_peak_window": peak_window(wd, on),
        "on_peak_weekdays_per_year": round(sum(1 for m in range(12) if on in wd[m]) * 365 / 12 * 5 / 7),
    })
    return out


def fits_site(row: dict, est_peak_kw: float | None) -> bool:
    if NOT_PLANT_TARIFF.search(str(row.get("tariff") or "")):
        return False
    if est_peak_kw is None:
        return True
    lo, hi = row.get("min_kw"), row.get("max_kw")
    return (lo is None or pd.isna(lo) or est_peak_kw >= lo) and (hi is None or pd.isna(hi) or est_peak_kw <= hi)


# ---------------------------------------------------------------- site locations

def site_location(engine, db: str, flow_location, overrides: dict) -> tuple[str | None, str]:
    """ZIP (preferred) or 'City, ST' for a site, from config/site_locations.toml or the WIMS LOCATION table."""
    ov = overrides.get(db, {})
    if ov.get("zip") or ov.get("city"):
        return (str(ov["zip"])[:5] if ov.get("zip") else f"{ov['city']}, {ov.get('state', '')}".strip(", ")), "config"
    loc = wims.read_locations(engine, db)
    loc.columns = [c.upper() for c in loc.columns]
    if loc.empty:
        return None, "no LOCATION rows"
    fac = facility(flow_location)
    label = loc.get("PATH", loc.get("LOCATION", pd.Series("", index=loc.index))).fillna("").astype(str)
    pref = loc[label.map(facility) == fac] if fac else loc.iloc[0:0]
    for frame, src in ((pref, "WIMS LOCATION (flow meter facility)"), (loc, "WIMS LOCATION")):
        z = frame.get("SITEZIP", pd.Series(dtype=str)).dropna().astype(str).str.extract(r"(\d{5})")[0].dropna()
        if len(z):
            return z.mode().iloc[0], src
        c = frame[["SITECITY", "SITESTATE"]].dropna() if {"SITECITY", "SITESTATE"} <= set(frame.columns) else pd.DataFrame()
        c = c[(c["SITECITY"].astype(str).str.strip() != "") & (c["SITESTATE"].astype(str).str.strip() != "")] if len(c) else c
        if len(c):
            city, st = c.astype(str).apply(lambda r: (r["SITECITY"].strip(), r["SITESTATE"].strip()), axis=1).mode().iloc[0]
            return f"{city}, {st}", src
    return None, "no ZIP or city in WIMS; add the site to config/site_locations.toml"


# ---------------------------------------------------------------- run

def run_tariffs(settings: Settings, as_of: date | None = None, databases: list[str] | None = None) -> Path:
    from .drivers import latest_metrics
    met_dir = latest_metrics(settings, as_of)
    inv_dir = latest_inventory(settings, date.fromisoformat(met_dir.name))
    summary = pd.read_csv(met_dir / "site_summary.csv")
    if databases:
        summary = summary[summary["database"].isin(databases)]
    flows = pd.read_csv(inv_dir / "flow_variables.csv").set_index(["database", "VARID"])
    eia_key, urdb_key = os.environ.get("EIA_API_KEY", ""), os.environ.get("OPENEI_API_KEY", "")
    cache = settings.output_dir / "tariffs" / "cache"
    overrides = load_toml("site_locations.toml").get("sites", {})
    notes_extra = []
    if not eia_key:
        notes_extra.append("EIA_API_KEY not set in .env: state average prices skipped.")
    if not urdb_key:
        notes_extra.append("OPENEI_API_KEY not set in .env: used NREL's DEMO_KEY (30 requests/hour, 50/day).")
        urdb_key = "DEMO_KEY"

    states = sorted(summary["state"].dropna().unique())
    prices = pd.DataFrame(columns=["state", "sector", "month", "cents_per_kwh"])
    if eia_key and states:
        try:
            prices = eia_state_prices(eia_key, states, cache)
            print(f"EIA prices: {len(prices)} state-months for {len(states)} states")
        except Exception as exc:  # noqa: BLE001
            notes_extra.append(f"EIA request failed: {type(exc).__name__}: {exc}")
            print(f"  EIA ERROR {exc}")

    # Locations resolved from WIMS are remembered so a run without WIMS access (e.g. off VPN) still works.
    loc_cache_path = cache / "site_locations.json"
    loc_cache = json.loads(loc_cache_path.read_text()) if loc_cache_path.exists() else {}
    engine = wims.connect(settings)
    try:
        with engine.connect():
            pass
    except Exception as exc:  # noqa: BLE001
        engine = None
        notes_extra.append(f"WIMS not reachable ({type(exc).__name__}): site locations taken from config or the "
                           "location cache of earlier runs.")
        print("  WIMS not reachable: using config and cached site locations")
    site_rows, tariff_rows = [], []
    limited = False
    for _, s in summary.iterrows():
        db, state = s["database"], s.get("state")
        try:
            flow_loc = flows.loc[(db, int(s["flow_varid"])), "location"]
        except (KeyError, ValueError, TypeError):
            flow_loc = None
        kwh_day = s.get("kwh_per_day_median_last12")
        est_peak = float(kwh_day) / 24 * PEAK_TO_AVERAGE if pd.notna(kwh_day) and kwh_day > 0 else None
        row = {k: s.get(k) for k in ("region", "state", "database", "site_code", "process_type_hint",
                                     "kwh_per_mg_last12", "kwh_per_day_median_last12")}
        row["est_peak_kw"] = est_peak
        row.update(eia_site_columns(prices, state) if len(prices) else {})
        kwh_year = float(kwh_day) * 365 if est_peak else None
        if kwh_year and row.get("eia_industrial_cents_12m"):
            row["est_annual_energy_cost_at_state_industrial_avg"] = kwh_year * row["eia_industrial_cents_12m"] / 100
        cached = loc_cache.get(db)
        if engine is None and not (overrides.get(db, {}).get("zip") or overrides.get(db, {}).get("city")):
            loc, src = (cached["location"], f"cached from {cached['source']} on {cached['date']}") if cached \
                else (None, "WIMS not reachable and no cached location")
        else:
            try:
                loc, src = site_location(engine, db, flow_loc, overrides)
                if loc and src.startswith("WIMS"):
                    loc_cache[db] = {"location": loc, "source": src, "date": date.today().isoformat()}
            except Exception as exc:  # noqa: BLE001
                loc, src = ((cached["location"], f"cached (WIMS read failed: {type(exc).__name__})") if cached
                            else (None, f"LOCATION read failed: {type(exc).__name__}: {str(exc)[:150]}"))
        row["location_query"], row["location_source"] = loc, src
        if loc:
            try:
                tariffs = [summarize_tariff(t) for t in urdb_tariffs(urdb_key, loc, cache, cache_only=limited)]
            except RateLimited as exc:
                if not limited:
                    notes_extra.append("OpenEI rate limit reached: later sites are missing tariffs. Rerun later (finished "
                                       "sites are cached) or set OPENEI_API_KEY in .env.")
                limited = True
                tariffs = []
                row["tariff_note"] = f"OpenEI: {exc}"
            except Exception as exc:  # noqa: BLE001
                tariffs = []
                row["tariff_note"] = f"OpenEI request failed: {type(exc).__name__}: {exc}"[:200]
            for t in tariffs:
                t["fits_site"] = fits_site(t, est_peak)
                tariff_rows.append({"database": db, "region": row["region"], "state": state, **t})
            fit = [t for t in tariffs if t["fits_site"]]
            tou = sorted([t for t in fit if t.get("is_tou")], key=lambda t: -(t.get("on_off_spread_per_kwh") or 0))
            row.update({
                "utilities": "; ".join(sorted({str(t["utility"]) for t in tariffs})),
                "n_tariffs": len(tariffs), "n_tariffs_fit": len(fit), "n_tou_tariffs_fit": len(tou),
                "fit_flat_load_per_kwh_min": min((t["flat_load_avg_per_kwh"] for t in fit
                                                  if t.get("flat_load_avg_per_kwh") is not None), default=None),
                "fit_flat_load_per_kwh_max": max((t["flat_load_avg_per_kwh"] for t in fit
                                                  if t.get("flat_load_avg_per_kwh") is not None), default=None),
                "fit_max_demand_charge_per_kw": max((t["max_demand_charge_per_kw"] for t in fit
                                                     if t.get("max_demand_charge_per_kw") is not None), default=None),
            })
            if tou:
                t = tou[0]
                row.update({"tou_tariff": t["tariff"], "tou_on_peak_per_kwh": t["on_peak_per_kwh"],
                            "tou_off_peak_per_kwh": t["off_peak_per_kwh"],
                            "tou_mid_peak_per_kwh": t.get("mid_peak_per_kwh_min"),
                            "tou_spread_per_kwh": t["on_off_spread_per_kwh"], "tou_on_peak_window": t["on_peak_window"],
                            "value_of_shifting_1000_kwh_per_peak_day": t["on_off_spread_per_kwh"] * 1000
                            * t["on_peak_weekdays_per_year"]})
            if row.get("eia_industrial_cents_12m") and row.get("tou_on_peak_per_kwh"):
                row["tou_on_peak_vs_state_industrial_pct"] = 100 * (
                    row["tou_on_peak_per_kwh"] / (row["eia_industrial_cents_12m"] / 100) - 1)
        site_rows.append(row)
        print(f"  {db}: {loc or '-'} ({src}); {row.get('n_tariffs_fit', 0)} fitting tariffs, "
              f"{row.get('n_tou_tariffs_fit', 0)} TOU")

    cache.mkdir(parents=True, exist_ok=True)
    loc_cache_path.write_text(json.dumps(loc_cache, indent=1, sort_keys=True))
    sites = pd.DataFrame(site_rows).sort_values(["region", "state", "database"], ignore_index=True)
    tariffs = pd.DataFrame(tariff_rows)
    out_dir = settings.output_dir / "tariffs" / (met_dir.name + ("-subset" if databases else ""))
    write_outputs(out_dir, sites, tariffs, prices, met_dir, notes_extra)
    return out_dir


def notes(met_dir: Path, sites: pd.DataFrame, extra: list[str]) -> list[str]:
    return [
        f"Electricity price context as of {met_dir.name} (generated {datetime.now():%Y-%m-%d %H:%M}, tool v{__version__}).",
        *extra,
        "",
        "READ THIS FIRST: published tariffs and state averages are not what a plant pays. Contracts, riders, taxes and,",
        "in deregulated states (TX, PA, NY, NJ, MD, IL, OH, ...), the retail supplier's energy price are not included.",
        "Use these figures to see where time-of-use pricing and demand charges matter, then check against actual bills.",
        "",
        "Sources",
        "  EIA            api.eia.gov retail-sales: monthly average price by state, commercial (COM) and industrial (IND).",
        "  OpenEI URDB    api.openei.org utility_rates (NREL): current approved commercial and industrial tariffs for",
        "                 the utility serving the site's ZIP (or city). Only ZIP / city and state are sent, never addresses.",
        "",
        "Columns",
        f"  est_peak_kw              median kWh/day / 24 x {PEAK_TO_AVERAGE}; used only to test each tariff's kW eligibility.",
        "  fits_site / n_tariffs_fit  tariffs whose kW range includes est_peak_kw and that are not residential, lighting,",
        "                           standby, solar/net-metering, agricultural or non-demand schedules.",
        "  flat_load_avg_per_kwh    energy rate a perfectly flat 24/7 load would average over the year (first tier plus",
        "                           adjustment, $/kWh). Excludes demand and fixed charges.",
        "  on/off/mid_peak_per_kwh  highest, lowest and intermediate period rates (mid = shoulder / partial peak).",
        "  on_peak_window           months and weekday hours of the on-peak period.",
        "  value_of_shifting_1000_kwh_per_peak_day   spread x 1,000 kWh x on-peak weekdays per year: what moving 1 MWh",
        "                           a day from on-peak to off-peak would be worth under that tariff (energy charge only).",
        "  tou_on_peak_vs_state_industrial_pct   on-peak rate compared with the state's 12-month industrial average.",
        "  est_annual_energy_cost_at_state_industrial_avg   last 12 months' kWh x state industrial average. Indicative only.",
    ]


def write_outputs(out_dir: Path, sites, tariffs, prices, met_dir: Path, extra: list[str]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    sites.to_csv(out_dir / "site_prices.csv", index=False)
    tariffs.to_csv(out_dir / "tariffs.csv", index=False)
    prices.to_csv(out_dir / "eia_state_prices.csv", index=False)
    book = out_dir / f"Electricity_Prices_{met_dir.name}.xlsx"
    with pd.ExcelWriter(book, engine="xlsxwriter", datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as xw:
        pd.DataFrame({"Notes": notes(met_dir, sites, extra)}).to_excel(xw, sheet_name="Notes", index=False)
        xw.sheets["Notes"].set_column(0, 0, 125)
        for name, df in (("Sites", sites), ("Tariffs", tariffs), ("EIA State Prices", prices)):
            df = df.copy()
            for c in df.select_dtypes(include="float").columns:
                df[c] = df[c].round(4 if c.endswith("per_kwh") or c.endswith("per_kw") else 2)
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes(1, 3)
            if len(df.columns):
                ws.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
            wide = {"tariff": 45, "tou_tariff": 40, "utility": 32, "utilities": 40, "uri": 50, "tou_on_peak_window": 34,
                    "on_peak_window": 34, "location_source": 34, "tariff_note": 40}
            for i, col in enumerate(df.columns):
                ws.set_column(i, i, wide.get(col, max(10, min(20, len(str(col)) + 2))))
    (out_dir / "manifest.json").write_text(json.dumps({
        "metrics_run": met_dir.name, "generated": datetime.now().isoformat(timespec="seconds"),
        "tool_version": __version__, "sites": int(len(sites)), "tariffs": int(len(tariffs)), "notes": extra,
    }, indent=2), encoding="utf-8")
    print(f"Wrote {out_dir}")
