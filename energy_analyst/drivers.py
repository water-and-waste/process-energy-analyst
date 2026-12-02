"""Driver analysis (phase 3): which measured conditions move with energy use at each site.

Method (chosen after testing on the real data):

* **Weekly, not daily.** Daily kWh in WIMS is dominated by meter-reading noise (75-95% of the day-to-day
  variance at most sites), so each week's average kWh/day is modelled from that week's conditions.
* **Two-year baseline.** Plants change energy level between years for reasons not in the data (equipment,
  set-points, meters). A model trained on six years mixes those regimes, so it is trained on the two years
  before the last 12 months, as an IPMVP-style baseline would be.
* **Model choice by time-ordered cross-validation.** A ridge regression and a small gradient-boosted tree
  model are both checked with rolling-origin cross-validation inside the baseline; the one with the lower
  error is used. Contributions come from SHAP for the trees and coefficient x deviation for the ridge model.
* **Test year never seen.** The last 12 months are predicted from their own conditions. How well the
  prediction tracks the weekly ups and downs (tracking r) is reported separately from the level gap, because a
  level change is a finding, not a model failure.

Drivers: average flow, peaking factor (daily peak / average flow), minimum-flow ratio, rainfall, influent
temperature and its daily swing, influent BOD/COD and NH3 load, and time of year. These are associations in
each plant's own history, not proven causes; drivers that move together share credit.

Reads only the metrics output (no WIMS access). Rerunning for the same date replaces that date's folder.
"""

from __future__ import annotations

import json
import warnings
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from . import __version__
from .settings import Settings

LB_PER_MG_PER_MGL = 8.34  # lb/day = mg/L x MGD x 8.34
BASELINE_DAYS = 1095
MIN_WEEK_DAYS = 5  # ok days needed for a week to count
MIN_TRAIN_WEEKS = 45  # below 3 years the CV folds start at 26 weeks instead of 52
MIN_TEST_WEEKS = 20
MIN_FEATURE_COVERAGE = 0.6  # share of baseline and of test weeks with a value
LAB_CARRY_DAYS = 7
CV_MIN_TRAIN_WEEKS = 52  # every CV fold trains on at least a full year
CV_BLOCK_WEEKS = 13
DIRECTION_RHO = 0.3

DRIVERS = {  # reported driver -> weekly model features
    "Flow": ["mgd"],
    "Flow peaking (peak / average)": ["peak_ratio"],
    "Low flow (minimum / average)": ["min_ratio"],
    "Rainfall": ["rain_in", "wet_days"],
    "Influent temperature": ["temp_c"],
    "Temperature swing (daily max - min)": ["temp_swing"],
    "BOD/COD load": ["od_lbs"],
    "NH3 load": ["nh3_lbs"],
    "Time of year": ["woy_sin", "woy_cos"],
}
FEATURE_UNITS = {"mgd": "MGD", "peak_ratio": "x", "min_ratio": "x", "rain_in": "in/week", "wet_days": "days",
                 "temp_c": "°C", "temp_swing": "°C", "od_lbs": "lb/day", "nh3_lbs": "lb/day"}


def weekly(daily: pd.DataFrame) -> pd.DataFrame:
    """Weekly (Mon-Sun) table: kWh/day over ok days and that week's average conditions. Index = week end."""
    d = daily.sort_index()
    ok = (d["quality"] == "ok") & d["kwh"].gt(0)
    mg = d["mg"].where(d["mg"] > 0)
    day = pd.DataFrame(index=d.index)
    day["kwh"] = d["kwh"].where(ok)
    day["ok"] = ok.astype(int)
    day["mgd"] = mg
    if "mgd_peak" in d:
        day["peak_ratio"] = d["mgd_peak"] / mg
    if "mgd_min" in d:
        day["min_ratio"] = d["mgd_min"] / mg
    if "rain_in" in d and d["rain_in"].notna().any():
        day["rain_in"] = d["rain_in"]
        day["wet_days"] = (d["rain_in"] >= 0.25).astype(float).where(d["rain_in"].notna())
    if "temp_c" in d and d["temp_c"].notna().any():
        day["temp_c"] = d["temp_c"]
    elif {"temp_max_c", "temp_min_c"} <= set(d.columns):
        day["temp_c"] = (d["temp_max_c"] + d["temp_min_c"]) / 2
    if {"temp_max_c", "temp_min_c"} <= set(d.columns):
        day["temp_swing"] = (d["temp_max_c"] - d["temp_min_c"]).where(lambda s: s >= 0)
    for col, feat in (("inf_oxygen_demand_mgl", "od_lbs"), ("inf_nh3_mgl", "nh3_lbs")):
        if col in d and d[col].notna().any():
            conc = d[col].rolling(LAB_CARRY_DAYS, min_periods=1).mean()
            day[feat] = conc * mg * LB_PER_MG_PER_MGL
    agg = {c: "mean" for c in day.columns if c not in ("ok", "rain_in", "wet_days")}
    agg["ok"] = "sum"
    if "rain_in" in day:
        agg["rain_in"] = lambda s: s.sum(min_count=4)
        agg["wet_days"] = lambda s: s.sum(min_count=4)
    w = day.resample("W-SUN").agg(agg)
    w = w[w["ok"] >= MIN_WEEK_DAYS].rename(columns={"kwh": "kwh_per_day", "ok": "ok_days"})
    woy = 2 * np.pi * w.index.isocalendar().week.astype(float).to_numpy() / 52.18
    w["woy_sin"], w["woy_cos"] = np.sin(woy), np.cos(woy)
    return w


def usable_features(w_train: pd.DataFrame, w_test: pd.DataFrame) -> list[str]:
    feats = [f for fs in DRIVERS.values() for f in fs]
    keep = []
    for c in feats:
        if c not in w_train or w_train[c].notna().mean() < MIN_FEATURE_COVERAGE or \
                w_test[c].notna().mean() < MIN_FEATURE_COVERAGE or w_train[c].nunique(dropna=True) < 3:
            continue
        keep.append(c)
    return keep


class Ridge:
    """Standardized ridge regression with median imputation; contributions = coef x (x - baseline mean)."""
    kind = "ridge"

    def fit(self, x: pd.DataFrame, y: pd.Series):
        from sklearn.linear_model import RidgeCV
        self.med = x.median()
        xf = x.fillna(self.med)
        self.mu, self.sd = xf.mean(), xf.std(ddof=0).replace(0, 1)
        self.m = RidgeCV(alphas=np.logspace(-2, 3, 30)).fit((xf - self.mu) / self.sd, y)
        return self

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return self.m.predict((x.fillna(self.med) - self.mu) / self.sd)

    def contributions(self, x: pd.DataFrame) -> pd.DataFrame:
        z = (x.fillna(self.med) - self.mu) / self.sd
        return z * self.m.coef_


class Trees:
    """Small gradient-boosted tree model (handles missing values natively); contributions from SHAP."""
    kind = "gradient-boosted trees"

    def fit(self, x: pd.DataFrame, y: pd.Series):
        from sklearn.ensemble import HistGradientBoostingRegressor
        self.m = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=7,
                                               min_samples_leaf=8, l2_regularization=1.0, early_stopping=False,
                                               random_state=0).fit(x, y)
        return self

    def predict(self, x: pd.DataFrame) -> np.ndarray:
        return self.m.predict(x)

    def contributions(self, x: pd.DataFrame) -> pd.DataFrame:
        import shap
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return pd.DataFrame(shap.TreeExplainer(self.m).shap_values(x), index=x.index, columns=x.columns)


def r2(y, p) -> float:
    y, p = np.asarray(y, float), np.asarray(p, float)
    ss = ((y - y.mean()) ** 2).sum()
    return float(1 - ((y - p) ** 2).sum() / ss) if ss > 0 else float("nan")


def cross_validate(model_cls, x: pd.DataFrame, y: pd.Series) -> dict:
    """Expanding-window CV inside the baseline: train on all weeks before a 13-week block (at least 52), predict it.

    Returns out-of-fold R2, MAE, median APE % and the std of the monthly gap % (the typical month-to-month miss).
    """
    pred = pd.Series(np.nan, index=y.index)
    first = max(26, min(CV_MIN_TRAIN_WEEKS, len(y) - 2 * CV_BLOCK_WEEKS))
    for start in range(first, len(y), CV_BLOCK_WEEKS):
        te = slice(start, min(start + CV_BLOCK_WEEKS, len(y)))
        pred.iloc[te] = model_cls().fit(x.iloc[:start], y.iloc[:start]).predict(x.iloc[te])
    ok = pred.notna()
    if ok.sum() < 10:
        return {"r2": float("nan"), "mae": float("inf"), "mape": float("nan"), "gap_sd": None}
    gaps = monthly_gap(y[ok], pred[ok])
    return {"r2": r2(y[ok], pred[ok]), "mae": float(abs(y[ok] - pred[ok]).mean()),
            "mape": float(100 * (abs(y[ok] - pred[ok]) / y[ok]).median()),
            "gap_sd": float(gaps.std()) if len(gaps) >= 3 else None}


def monthly_gap(actual: pd.Series, expected: pd.Series) -> pd.Series:
    m = pd.DataFrame({"a": actual, "e": expected}).groupby(actual.index.to_period("M")).sum()
    return 100 * (m["a"] - m["e"]) / m["e"]


def slope(x: pd.Series, y: pd.Series) -> float | None:
    m = x.notna() & y.notna()
    if m.sum() < 10 or x[m].std() == 0:
        return None
    return float(np.polyfit(x[m].to_numpy(float), y[m].to_numpy(float), 1)[0])


def pattern(group: str, feats: list[str], x: pd.DataFrame, c: pd.Series) -> str:
    if group == "Time of year":
        by_month = c.groupby(c.index.month).mean()
        return (f"highest in {pd.Timestamp(2000, int(by_month.idxmax()), 1):%b}, "
                f"lowest in {pd.Timestamp(2000, int(by_month.idxmin()), 1):%b}")
    f = x[feats[0]]
    m = f.notna()
    if m.sum() < 10 or f[m].nunique() < 3:
        return "mixed"
    rho = f[m].corr(c[m], method="spearman")
    b = slope(f, c)
    per = f" ({b:+,.0f} kWh/day per {FEATURE_UNITS.get(feats[0], 'unit')})" if b is not None else ""
    if rho >= DIRECTION_RHO:
        return "higher -> more kWh" + per
    if rho <= -DIRECTION_RHO:
        return "higher -> less kWh" + per
    return "mixed / non-linear"


SEASON = ["woy_sin", "woy_cos"]


def reliability(cv_r2: float, tracking_r: float | None, beats_season: bool) -> str:
    t = tracking_r if tracking_r is not None else float("nan")
    if not beats_season:
        return "weak: no better than time of year alone; do not read the importances"
    if cv_r2 >= 0.5 and t >= 0.6:
        return "good"
    if t >= 0.3:  # CV R2 is not required: where weekly energy barely varies, small level shifts sink R2
        return "fair"
    return "weak: drivers explain little of the weekly change; do not read the importances"


def analyse_site(daily: pd.DataFrame, as_of: pd.Timestamp) -> dict:
    """Fit, validate and explain one site. daily: that site's rows from daily_metrics, indexed by date."""
    w = weekly(daily)
    test_start = as_of - pd.Timedelta(days=364)
    train = w[(w.index < test_start) & (w.index >= test_start - pd.Timedelta(days=BASELINE_DAYS))]
    test = w[(w.index >= test_start) & (w.index <= as_of + pd.Timedelta(days=6))]
    out: dict = {"train_weeks": len(train), "test_weeks": len(test)}
    if len(train) < MIN_TRAIN_WEEKS or len(test) < MIN_TEST_WEEKS:
        return {**out, "status": "not modelled",
                "reason": f"needs {MIN_TRAIN_WEEKS}+ usable weeks in the 3-year baseline and {MIN_TEST_WEEKS}+ in the "
                          f"last 12 months (has {len(train)} and {len(test)})"}
    cols = usable_features(train, test)
    if "mgd" not in cols:
        return {**out, "status": "not modelled", "reason": "flow missing in too many weeks"}
    xtr, ytr, xte, yte = train[cols], train["kwh_per_day"], test[cols], test["kwh_per_day"]

    measured = [c for c in cols if c not in SEASON]
    candidates = {("ridge", "all drivers"): (Ridge, cols), ("gradient-boosted trees", "all drivers"): (Trees, cols),
                  ("ridge", "measured drivers only"): (Ridge, measured)}
    cv = {k: cross_validate(cls, xtr[fs], ytr) for k, (cls, fs) in candidates.items()}
    season_cv = cross_validate(Ridge, xtr[SEASON], ytr)
    key = min(cv, key=lambda k: cv[k]["mae"])
    best, cols = candidates[key]
    xtr, xte = xtr[cols], xte[cols]
    beats_season = cv[key]["mae"] < 0.95 * season_cv["mae"]
    cv_r2, cv_mape, typical_gap = cv[key]["r2"], cv[key]["mape"], cv[key]["gap_sd"]
    model = best().fit(xtr, ytr)
    pred = pd.Series(model.predict(xte), index=xte.index)

    naive = yte.index.month.map(ytr.groupby(ytr.index.month).median()).to_numpy(float)
    naive = np.where(np.isnan(naive), ytr.median(), naive)
    mae, mae_naive = float(abs(yte - pred).mean()), float(abs(yte - naive).mean())
    tracking = float(np.corrcoef(yte, pred)[0, 1]) if pred.std() > 0 else None

    contrib = model.contributions(xte)
    groups = {g: [f for f in fs if f in cols] for g, fs in DRIVERS.items()}
    groups = {g: fs for g, fs in groups.items() if fs}
    gc = pd.DataFrame({g: contrib[fs].sum(axis=1) for g, fs in groups.items()})
    total = gc.abs().mean().sum()
    importance = pd.DataFrame([{
        "driver": g, "share_pct": float(100 * gc[g].abs().mean() / total) if total else 0.0,
        "mean_abs_kwh_per_day": float(gc[g].abs().mean()), "pattern": pattern(g, fs, xte, gc[g]),
        "features": ", ".join(fs),
    } for g, fs in groups.items()]).sort_values("share_pct", ascending=False, ignore_index=True)

    avg_kwh_per_mg = float((yte * test["ok_days"]).sum() / (xte["mgd"] * test["ok_days"]).sum())
    marginal = slope(xte["mgd"], gc["Flow"])
    flow_share = float(np.clip(100 * marginal * xte["mgd"].mean() / yte.mean(), 0, 100)) if marginal else None

    gap = monthly_gap(yte * test["ok_days"], pred * test["ok_days"])
    last3 = test.index > as_of - pd.Timedelta(days=91)
    gap3 = float(100 * ((yte - pred)[last3] * test["ok_days"][last3]).sum() / (pred[last3] * test["ok_days"][last3]).sum()) \
        if last3.sum() >= 6 else None
    threshold = max(2 * typical_gap, 5.0) if typical_gap is not None else None
    flag = ""
    if gap3 is not None and threshold is not None and abs(gap3) > threshold:
        flag = f"{'above' if gap3 > 0 else 'below'} expected (beyond +/-{threshold:.0f}%)"

    rel = reliability(cv_r2, tracking, beats_season)
    top = importance.iloc[0]
    out.update({
        "status": "modelled", "reason": "", "model": f"{key[0]}, {key[1]}",
        "baseline_start": xtr.index.min().date(), "baseline_end": xtr.index.max().date(),
        "features_used": ", ".join(cols), "reliability": rel,
        "cv_r2": cv_r2, "cv_mape_pct": cv_mape, "cv_mape_season_only_pct": season_cv["mape"],
        "beats_time_of_year": beats_season,
        "tracking_r_test": tracking, "r2_test": r2(yte, pred),
        "mape_test_pct": float(100 * (abs(yte - pred) / yte).median()),
        "skill_vs_naive_pct": 100 * (1 - mae / mae_naive) if mae_naive > 0 else None,
        "top_driver": top["driver"], "top_driver_share_pct": top["share_pct"],
        "avg_kwh_per_mg_test": avg_kwh_per_mg, "marginal_kwh_per_mg": marginal, "flow_linked_share_pct": flow_share,
        "gap_last12_pct": float(100 * ((yte - pred) * test["ok_days"]).sum() / (pred * test["ok_days"]).sum()),
        "gap_last3m_pct": gap3, "typical_monthly_gap_pct": typical_gap, "gap_flag": flag,
    })
    for feat, name in (("temp_c", "temp_kwh_per_day_per_c"), ("peak_ratio", "peaking_kwh_per_day_per_unit"),
                       ("od_lbs", "od_kwh_per_day_per_lb"), ("nh3_lbs", "nh3_kwh_per_day_per_lb")):
        g = next((g for g, fs in groups.items() if feat in fs), None)
        out[name] = slope(xte[feat], contrib[feat]) if g else None
    monthly = pd.DataFrame({"actual_kwh": (yte * test["ok_days"]).groupby(yte.index.to_period("M")).sum(),
                            "expected_kwh": (pred * test["ok_days"]).groupby(pred.index.to_period("M")).sum()})
    monthly["gap_pct"] = gap
    monthly.index.name = "month"
    week = pd.DataFrame({"kwh_per_day": yte, "expected_kwh_per_day": pred, "ok_days": test["ok_days"], **{
        c: xte[c] for c in cols if not c.startswith("woy")}})
    week.index.name = "week_ending"
    return {**out, "importance": importance, "monthly": monthly, "weekly": week}


def latest_metrics(settings: Settings, as_of: date | None) -> Path:
    root = settings.output_dir / "metrics"
    dated = sorted(p for p in root.glob("????-??-??") if p.is_dir() and (as_of is None or p.name <= as_of.isoformat()))
    if not dated:
        raise RuntimeError(f"No full metrics run under {root}. Run: python -m energy_analyst metrics")
    return dated[-1]


SITE_KEYS = ["region", "state", "database", "site_code", "process_type_hint", "comparison_ready", "comparison_note"]


def run_drivers(settings: Settings, as_of: date | None = None, databases: list[str] | None = None) -> Path:
    met_dir = latest_metrics(settings, as_of)
    as_of_ts = pd.Timestamp(met_dir.name)
    summary = pd.read_csv(met_dir / "site_summary.csv")
    daily = pd.read_csv(met_dir / "daily_metrics.csv.gz", parse_dates=["date"])
    if databases:
        summary = summary[summary["database"].isin(databases)]
    print(f"Driver analysis for {len(summary)} sites using metrics {met_dir.name}")

    rows, imps, months, weeks, errors = [], [], [], [], {}
    for _, s in summary.iterrows():
        db = s["database"]
        base = {k: s.get(k) for k in SITE_KEYS}
        d = daily[daily["database"] == db].set_index("date").sort_index()
        try:
            res = analyse_site(d, as_of_ts)
        except Exception as exc:  # noqa: BLE001  one site must not stop the run
            errors[db] = f"{type(exc).__name__}: {exc}"
            rows.append({**base, "status": "error", "reason": errors[db][:200]})
            print(f"  {db}: ERROR {errors[db][:150]}")
            continue
        for key, bucket in (("importance", imps), ("monthly", months), ("weekly", weeks)):
            if key in res:
                f = res.pop(key)
                f = f.reset_index(drop=key == "importance")
                f.insert(0, "database", db)
                f.insert(1, "region", base["region"])
                bucket.append(f)
        rows.append({**base, **res})
        if res["status"] == "modelled":
            print(f"  {db}: {res['model']}, CV R2 {res['cv_r2']:.2f}, tracking r {res['tracking_r_test'] or 0:.2f}, "
                  f"top {res['top_driver']} ({res['top_driver_share_pct']:.0f}%), gap last 3m "
                  f"{res['gap_last3m_pct'] or 0:+.1f}% {res['gap_flag']}")
        else:
            print(f"  {db}: {res['reason']}")

    quality = pd.DataFrame(rows).sort_values(["region", "state", "database"], ignore_index=True)
    importance = pd.concat(imps, ignore_index=True) if imps else pd.DataFrame()
    monthly = pd.concat(months, ignore_index=True) if months else pd.DataFrame()
    if len(monthly):
        monthly["month"] = monthly["month"].astype(str)
    weekly_out = pd.concat(weeks, ignore_index=True) if weeks else pd.DataFrame()
    out_dir = settings.output_dir / "drivers" / (met_dir.name + ("-subset" if databases else ""))
    write_outputs(out_dir, quality, importance, monthly, weekly_out, met_dir, errors)
    return out_dir


def notes(met_dir: Path, quality: pd.DataFrame) -> list[str]:
    n_mod = int((quality["status"] == "modelled").sum())
    rel = quality.get("reliability", pd.Series(dtype=str)).fillna("")
    return [
        f"Energy driver analysis as of {met_dir.name} (generated {datetime.now():%Y-%m-%d %H:%M}, tool v{__version__}).",
        f"Input: metrics run {met_dir.name}. {n_mod} of {len(quality)} sites modelled: {int((rel == 'good').sum())} good, "
        f"{int((rel == 'fair').sum())} fair, {int(rel.str.startswith('weak').sum())} weak.",
        "",
        "READ THIS FIRST: these are associations in each plant's own history, not causes. Drivers that move",
        "together (temperature and time of year; flow, rainfall and load) share credit in ways a model cannot separate.",
        "Qualified staff should check findings against operations before acting on them.",
        "",
        "How it works",
        f"  Unit             weeks (Mon-Sun) with at least {MIN_WEEK_DAYS} ok days; target = average kWh/day. Daily kWh is too",
        "                   noisy (meter reading times) to model day by day.",
        f"  Baseline         the {BASELINE_DAYS // 365} years before the last 12 months. Older years are left out because plants change",
        "                   energy level between years for reasons not in the data.",
        "  Drivers          average flow; peaking factor = daily peak (or max) flow / average flow; low-flow ratio = daily",
        "                   minimum / average; rainfall (weekly total and days >= 0.25 in); influent temperature and its daily",
        f"                   swing (max - min); influent BOD/COD and NH3 load (lab mg/L averaged over {LAB_CARRY_DAYS} days x flow x 8.34);",
        f"                   time of year. A driver is used only where {MIN_FEATURE_COVERAGE:.0%} of weeks have it. Peak/min flow and",
        "                   temperature max/min come from the same facility and stream as the site's flow meter.",
        "  Model            ridge (all drivers), gradient-boosted trees (all drivers) or ridge (measured drivers only, no",
        "                   time-of-year term), whichever has the lowest error in expanding-window cross-validation inside",
        f"                   the baseline (each fold trains on {CV_MIN_TRAIN_WEEKS}+ earlier weeks, predicts the next {CV_BLOCK_WEEKS}).",
        "  Benchmark        a time-of-year-only model. beats_time_of_year = the chosen model's CV error is at least 5% lower;",
        "                   if not, the measured drivers add nothing beyond the seasonal pattern and the site is 'weak'.",
        "  Test year        the last 12 months, never seen by the model. tracking_r_test = correlation of weekly actual and",
        "                   expected (does the model follow the ups and downs?). r2_test and skill also penalise a level",
        "                   change, which is reported separately as the gap.",
        "  Reliability      good = beats time of year, CV R2 >= 0.5 and tracking r >= 0.6; fair = beats time of year and",
        "                   tracking r >= 0.3; otherwise weak (importances not meaningful). CV R2 is reported but not required",
        "                   for 'fair': where weekly energy barely varies, small level shifts between folds sink R2.",
        "  share_pct        share of the average absolute contribution (SHAP or coefficient x deviation) over the test",
        "                   year: how much each driver moved the expected kWh/day week to week. Not a share of total energy.",
        "  marginal_kwh_per_mg     extra kWh per extra MG (slope of the flow contribution). Well below the average kWh/MG",
        "                   means much of the energy is fixed load that does not scale with flow.",
        "  flow_linked_share_pct   rough share of energy that scales with flow at the average flow.",
        "  gap_*_pct        actual minus expected kWh, % of expected. gap_flag marks the last 3 months when the gap exceeds",
        "                   twice the typical monthly gap seen in cross-validation (minimum 5%). A gap is a prompt to check",
        "                   operations, equipment changes or metering, not an explanation.",
    ]


QUALITY_COLUMNS = SITE_KEYS + [
    "status", "reason", "reliability", "model", "cv_r2", "cv_mape_pct", "cv_mape_season_only_pct", "beats_time_of_year", "tracking_r_test",
    "r2_test", "mape_test_pct", "skill_vs_naive_pct", "top_driver", "top_driver_share_pct",
    "gap_last3m_pct", "gap_flag", "typical_monthly_gap_pct", "gap_last12_pct",
    "avg_kwh_per_mg_test", "marginal_kwh_per_mg", "flow_linked_share_pct", "temp_kwh_per_day_per_c",
    "peaking_kwh_per_day_per_unit", "od_kwh_per_day_per_lb", "nh3_kwh_per_day_per_lb",
    "baseline_start", "baseline_end", "train_weeks", "test_weeks", "features_used",
]


def write_outputs(out_dir: Path, quality, importance, monthly, weekly_out, met_dir: Path, errors: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    quality = quality.reindex(columns=[c for c in QUALITY_COLUMNS if c in quality.columns] +
                              [c for c in quality.columns if c not in QUALITY_COLUMNS])
    quality.to_csv(out_dir / "driver_models.csv", index=False)
    importance.to_csv(out_dir / "driver_importance.csv", index=False)
    monthly.to_csv(out_dir / "expected_vs_actual_monthly.csv", index=False)
    weekly_out.to_csv(out_dir / "expected_vs_actual_weekly.csv", index=False)
    book = out_dir / f"Energy_Drivers_{met_dir.name}.xlsx"
    with pd.ExcelWriter(book, engine="xlsxwriter", datetime_format="yyyy-mm-dd", date_format="yyyy-mm-dd") as xw:
        pd.DataFrame({"Notes": notes(met_dir, quality)}).to_excel(xw, sheet_name="Notes", index=False)
        xw.sheets["Notes"].set_column(0, 0, 125)
        for name, df in (("Models", quality), ("Driver Importance", importance), ("Expected vs Actual", monthly),
                         ("Weekly", weekly_out)):
            df = df.copy()
            for c in df.select_dtypes(include="float").columns:
                df[c] = df[c].round(3 if c.endswith("_ratio") else 2)
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes(1, 3)
            if len(df.columns):
                ws.autofilter(0, 0, max(len(df), 1), len(df.columns) - 1)
            wide = {"comparison_note": 40, "reason": 45, "reliability": 30, "features_used": 45, "gap_flag": 32,
                    "pattern": 44, "features": 20, "driver": 30}
            for i, col in enumerate(df.columns):
                ws.set_column(i, i, wide.get(col, max(10, min(20, len(str(col)) + 2))))
    (out_dir / "manifest.json").write_text(json.dumps({
        "metrics_run": met_dir.name, "generated": datetime.now().isoformat(timespec="seconds"),
        "tool_version": __version__, "sites": int(len(quality)),
        "modelled": int((quality["status"] == "modelled").sum()), "errors": errors,
    }, indent=2), encoding="utf-8")
    print(f"Wrote {out_dir}")
