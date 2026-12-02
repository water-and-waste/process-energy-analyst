"""Site energy metrics from daily series: kWh/MG, data quality, wet weather, monthly values, seasonal baseline,
trend and anomalies. Pure functions on pandas objects so every rule can be unit tested.

Conventions
- Daily kWh/MG = kWh / MG for the same WIMS day. Monthly and 12-month values are flow-weighted
  (sum kWh / sum MG over 'ok' days), which is what an energy bill divided by treated volume would give.
- Data-quality problems are flagged per day and excluded from metrics, never filled in.
- Seasonal baselines for a month use only *earlier* years, so a month is never compared with itself.
- Anomalies are associations to investigate, not diagnoses.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

WET_RAIN_IN = 0.25  # rain on the day or the day before, inches
WET_FLOW_FACTOR = 1.5  # flow above this multiple of the trailing 30-day median flow
IMPLAUSIBLE_FACTOR = 10.0  # daily kWh/MG more than 10x above/below the site median is treated as a data error
ANOMALY_Z = 3.5  # robust z-score on log(kWh/MG) versus the same calendar month
MIN_BASELINE_YEARS = 2


def build_daily(
    kwh: pd.Series,
    mg: pd.Series,
    rain_in: pd.Series | None = None,
    temp_c: pd.Series | None = None,
) -> pd.DataFrame:
    """One row per calendar day from first to last date seen, with quality flags. Inputs are already in kWh/MG/in/°C."""
    parts = {"kwh": kwh, "mg": mg}
    if rain_in is not None:
        parts["rain_in"] = rain_in
    if temp_c is not None:
        parts["temp_c"] = temp_c
    df = pd.concat(parts, axis=1)
    if df.empty:
        return df.assign(kwh_per_mg=pd.Series(dtype=float), quality=pd.Series(dtype=object))
    df = df.reindex(pd.date_range(df.index.min(), df.index.max(), freq="D"))
    df.index.name = "date"
    for col in ("rain_in", "temp_c"):
        if col not in df:
            df[col] = np.nan

    q = pd.Series("ok", index=df.index, dtype=object)
    q[df["kwh"].isna()] = "missing_energy"
    q[df["mg"].isna() & (q == "ok")] = "missing_flow"
    q[(df["mg"] <= 0) & (q == "ok")] = "zero_flow"
    q[(df["kwh"] < 0) & (q == "ok")] = "negative_energy"
    ok = q == "ok"
    ratio = (df["kwh"] / df["mg"]).where(ok)
    med = ratio.median()
    if pd.notna(med) and med > 0:
        bad = ok & ((ratio > med * IMPLAUSIBLE_FACTOR) | (ratio < med / IMPLAUSIBLE_FACTOR))
        q[bad] = "implausible"
    df["quality"] = q
    df["kwh_per_mg"] = (df["kwh"] / df["mg"]).where(q == "ok")
    return df


def flag_wet_weather(daily: pd.DataFrame, rain_threshold: float = WET_RAIN_IN,
                     flow_factor: float = WET_FLOW_FACTOR) -> pd.DataFrame:
    """Add wet_rain, wet_flow and wet columns.

    wet_rain: rain >= threshold on the day or the previous day (only where rainfall is recorded).
    wet_flow: flow > flow_factor x median flow of the previous 30 days (excludes the day itself).
    wet: either. wet_basis says which evidence was available.
    """
    d = daily.copy()
    rain = d["rain_in"]
    d["wet_rain"] = (rain >= rain_threshold) | (rain.shift(1) >= rain_threshold)
    trailing = d["mg"].where(d["mg"] > 0).shift(1).rolling(30, min_periods=15).median()
    d["wet_flow"] = d["mg"] > flow_factor * trailing
    d["wet"] = d["wet_rain"] | d["wet_flow"]
    has_rain = rain.notna().mean() >= 0.5
    d.attrs["wet_basis"] = "rainfall + flow peaking" if has_rain else "flow peaking only (no usable rainfall record)"
    return d


def monthly(daily: pd.DataFrame) -> pd.DataFrame:
    """Per calendar month: ok days, flow-weighted kWh/MG, totals, wet-day share."""
    ok = daily[daily["quality"] == "ok"]
    g = ok.groupby(ok.index.to_period("M"))
    out = pd.DataFrame({
        "ok_days": g.size(),
        "kwh": g["kwh"].sum(),
        "mg": g["mg"].sum(),
        "median_daily_kwh_per_mg": g["kwh_per_mg"].median(),
    })
    if "wet" in ok:
        out["wet_days"] = g["wet"].sum()
    days_in = pd.Series({p: p.days_in_month for p in out.index}, dtype=float)
    out["coverage"] = out["ok_days"] / days_in
    out["kwh_per_mg"] = out["kwh"] / out["mg"]
    out["kwh_per_day"] = out["kwh"] / out["ok_days"]
    out["mgd"] = out["mg"] / out["ok_days"]
    out.loc[out["coverage"] < 0.5, ["kwh_per_mg", "kwh_per_day", "mgd"]] = np.nan  # too few days for the month
    out.index.name = "month"
    return out


def seasonal_baseline(month_table: pd.DataFrame, min_years: int = MIN_BASELINE_YEARS) -> pd.DataFrame:
    """For each month: median and IQR of the same calendar month in earlier years, and the deviation from it."""
    m = month_table.copy()
    vals = m["kwh_per_mg"]
    base, q1, q3, n = [], [], [], []
    for p in m.index:
        prior = vals[[(x.month == p.month and x.year < p.year) for x in m.index]].dropna()
        if len(prior) >= min_years:
            base.append(prior.median()); q1.append(prior.quantile(0.25)); q3.append(prior.quantile(0.75)); n.append(len(prior))
        else:
            base.append(np.nan); q1.append(np.nan); q3.append(np.nan); n.append(len(prior))
    m["baseline_kwh_per_mg"] = base
    m["baseline_q1"] = q1
    m["baseline_q3"] = q3
    m["baseline_years"] = n
    m["vs_baseline_pct"] = 100 * (m["kwh_per_mg"] / m["baseline_kwh_per_mg"] - 1)
    m["outside_baseline_iqr"] = (m["kwh_per_mg"] > m["baseline_q3"]) | (m["kwh_per_mg"] < m["baseline_q1"])
    # The same comparison for the numerator and denominator, so a kWh/MG change can be traced to energy or flow.
    for col in ("kwh_per_day", "mgd"):
        if col in m:
            ref = [m[col][[(x.month == p.month and x.year < p.year) for x in m.index]].dropna() for p in m.index]
            m[f"baseline_{col}"] = [r.median() if len(r) >= min_years else np.nan for r in ref]
            m[f"{col}_vs_baseline_pct"] = 100 * (m[col] / m[f"baseline_{col}"] - 1)
    return m


def change_driver(kwh_pct: float | None, flow_pct: float | None) -> str:
    """Which side of kWh/MG moved more: log(kWh/MG) change = log(kWh) change - log(flow) change."""
    if kwh_pct is None or flow_pct is None or np.isnan(kwh_pct) or np.isnan(flow_pct):
        return ""
    dk, df = np.log1p(kwh_pct / 100), np.log1p(flow_pct / 100)
    if abs(dk - df) < np.log(1.05):
        return "little net change"
    if abs(df) > 2 * abs(dk):
        return "mainly flow"
    if abs(dk) > 2 * abs(df):
        return "mainly energy"
    return "energy and flow"


def theil_sen_pct_per_year(month_table: pd.DataFrame, months: int = 36) -> tuple[float | None, int]:
    """Robust trend of monthly kWh/MG over the last `months` months, as % of the median per year."""
    s = month_table["kwh_per_mg"].dropna()
    s = s[s.index >= (month_table.index.max() - months + 1)] if len(month_table) else s
    if len(s) < 12:
        return None, len(s)
    x = np.array([p.ordinal for p in s.index], dtype=float)
    y = s.to_numpy(dtype=float)
    i, j = np.triu_indices(len(x), k=1)
    slope_per_month = float(np.median((y[j] - y[i]) / (x[j] - x[i])))
    return 100 * 12 * slope_per_month / float(np.median(y)), len(s)


def anomalies(daily: pd.DataFrame, z: float = ANOMALY_Z) -> pd.DataFrame:
    """Days whose kWh/MG is unusual for that calendar month at this site (robust z on log scale)."""
    ok = daily[daily["quality"] == "ok"].copy()
    if ok.empty:
        return ok.assign(robust_z=pd.Series(dtype=float), direction="", context="")
    ok["log_r"] = np.log(ok["kwh_per_mg"].clip(lower=1e-9))
    g = ok.groupby(ok.index.month)["log_r"]
    med = g.transform("median")
    mad = g.transform(lambda s: (s - s.median()).abs().median()) * 1.4826
    ok["robust_z"] = (ok["log_r"] - med) / mad.replace(0, np.nan)
    hit = ok[ok["robust_z"].abs() >= z].copy()
    hit["direction"] = np.where(hit["robust_z"] > 0, "high", "low")
    wet = hit["wet"] if "wet" in hit else pd.Series(False, index=hit.index)
    hit["context"] = np.where(wet.fillna(False).astype(bool), "wet weather", "no wet-weather signal")
    return hit.drop(columns=["log_r"])


def flow_weighted(daily: pd.DataFrame, start, end) -> tuple[float | None, int]:
    """Sum kWh / sum MG over ok days in [start, end], and the number of ok days."""
    d = daily.loc[start:end]
    d = d[d["quality"] == "ok"]
    if d.empty or d["mg"].sum() <= 0:
        return None, int(len(d))
    return float(d["kwh"].sum() / d["mg"].sum()), int(len(d))


def site_summary(daily: pd.DataFrame, month_table: pd.DataFrame, anomaly_table: pd.DataFrame,
                 as_of: pd.Timestamp) -> dict:
    """Headline numbers for one site."""
    last_start = as_of - pd.Timedelta(days=364)
    prev_end = last_start - pd.Timedelta(days=1)
    prev_start = prev_end - pd.Timedelta(days=364)
    last12, n_last = flow_weighted(daily, last_start, as_of)
    prev12, n_prev = flow_weighted(daily, prev_start, prev_end)
    trend, trend_n = theil_sen_pct_per_year(month_table)
    recent = month_table[month_table.index >= (as_of.to_period("M") - 2)]
    win = daily.loc[last_start:as_of]
    ok = win[win["quality"] == "ok"]
    is_wet = ok["wet"].fillna(False).astype(bool) if "wet" in ok else pd.Series(False, index=ok.index)
    wet, dry = ok[is_wet], ok[~is_wet]
    def mean_or_none(col):
        return float(recent[col].mean()) if col in recent and recent[col].notna().any() else None

    prev = daily.loc[prev_start:prev_end]
    prev = prev[prev["quality"] == "ok"]
    yoy_kwh = 100 * (ok["kwh"].mean() / prev["kwh"].mean() - 1) if len(ok) and len(prev) >= 180 else None
    yoy_flow = 100 * (ok["mg"].mean() / prev["mg"].mean() - 1) if len(ok) and len(prev) >= 180 else None
    base_kwh, base_flow = mean_or_none("kwh_per_day_vs_baseline_pct"), mean_or_none("mgd_vs_baseline_pct")
    out = {
        "kwh_per_mg_last12": last12,
        "ok_days_last12": n_last,
        "coverage_last12_pct": round(100 * n_last / 365, 1),
        "kwh_per_mg_prev12": prev12,
        "yoy_change_pct": 100 * (last12 / prev12 - 1) if last12 and prev12 and n_prev >= 180 else None,
        "trend_pct_per_year_36m": trend,
        "trend_months_used": trend_n,
        "yoy_kwh_per_day_pct": yoy_kwh,
        "yoy_flow_pct": yoy_flow,
        "yoy_driver": change_driver(yoy_kwh, yoy_flow),
        "vs_baseline_last3m_pct": mean_or_none("vs_baseline_pct"),
        "kwh_per_day_vs_baseline_last3m_pct": base_kwh,
        "flow_vs_baseline_last3m_pct": base_flow,
        "baseline_driver": change_driver(base_kwh, base_flow),
        "kwh_per_day_median_last12": float(ok["kwh"].median()) if len(ok) else None,
        "mgd_median_last12": float(ok["mg"].median()) if len(ok) else None,
        "wet_days_last12": int(len(wet)),
        "wet_median_kwh_per_mg": float(wet["kwh_per_mg"].median()) if len(wet) >= 5 else None,
        "dry_median_kwh_per_mg": float(dry["kwh_per_mg"].median()) if len(dry) >= 5 else None,
        "wet_median_kwh_per_day": float(wet["kwh"].median()) if len(wet) >= 5 else None,
        "dry_median_kwh_per_day": float(dry["kwh"].median()) if len(dry) >= 5 else None,
        "wet_basis": daily.attrs.get("wet_basis", ""),
        "anomaly_days_last90": int((anomaly_table.index >= as_of - pd.Timedelta(days=89)).sum()) if len(anomaly_table) else 0,
        "history_start": daily.index.min().date() if len(daily) else None,
        "last_ok_day": ok.index.max().date() if len(ok) else None,
    }
    return out
