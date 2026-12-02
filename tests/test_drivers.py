from datetime import date

import numpy as np
import pandas as pd
import pytest

from energy_analyst import drivers as D
from energy_analyst.inventory import tariff_and_stats

DAYS = pd.date_range("2022-01-01", "2026-11-30", freq="D")
AS_OF = pd.Timestamp("2026-11-30")


def plant(seed=0, base=5000.0, per_mgd=2000.0, noise=0.03, step_from=None, step=1.0):
    """Synthetic daily frame: flow wanders week to week, energy = fixed load + per-MGD load (+ optional step)."""
    rng = np.random.default_rng(seed)
    weekly_level = np.repeat(rng.normal(0, 0.6, len(DAYS) // 7 + 1), 7)[: len(DAYS)]
    mg = pd.Series(4 + weekly_level + rng.normal(0, 0.1, len(DAYS)), index=DAYS).clip(lower=1)
    kwh = (base + per_mgd * mg) * (1 + rng.normal(0, noise, len(DAYS)))
    if step_from:
        kwh = kwh.where(DAYS < pd.Timestamp(step_from), kwh * step)
    temp = pd.Series(18 + 6 * np.sin(2 * np.pi * (DAYS.day_of_year - 120) / 365), index=DAYS)
    d = pd.DataFrame({"kwh": kwh, "mg": mg, "temp_c": temp, "quality": "ok", "wet": False}, index=DAYS)
    d.index.name = "date"
    return d


def test_weekly_drops_short_weeks_and_builds_ratios():
    d = plant()
    d["mgd_peak"] = d["mg"] * 1.5
    d.loc["2026-11-02":"2026-11-04", "quality"] = "missing_energy"  # Mon-Wed: 4 ok days left
    w = D.weekly(d)
    assert pd.Timestamp("2026-11-08") not in w.index
    assert w["peak_ratio"].round(6).eq(1.5).all()
    assert (w["ok_days"] >= D.MIN_WEEK_DAYS).all()


def test_flow_driven_plant_is_explained_and_marginal_rate_recovered():
    r = D.analyse_site(plant(), AS_OF)
    assert r["status"] == "modelled"
    assert r["reliability"] == "good"
    assert r["top_driver"] == "Flow"
    assert r["marginal_kwh_per_mg"] == pytest.approx(2000, rel=0.15)
    assert abs(r["gap_last12_pct"]) < 3 and r["gap_flag"] == ""


def test_energy_step_without_driver_change_shows_as_gap():
    r = D.analyse_site(plant(step_from="2026-09-01", step=1.25), AS_OF)
    assert r["gap_last3m_pct"] > 15
    assert r["gap_flag"].startswith("above expected")


def test_energy_unrelated_to_drivers_is_weak():
    r = D.analyse_site(plant(per_mgd=0.0, noise=0.08), AS_OF)
    assert r["reliability"].startswith("weak")


def test_too_little_history_is_not_modelled():
    r = D.analyse_site(plant().loc["2025-09-01":], AS_OF)
    assert r["status"] == "not modelled"


def test_tariff_and_stats_delineates_tou_cost_rate_and_daily_stats():
    rel = pd.DataFrame([
        {"VARID": 1, "name": "On Peak kWh", "units": "kWh", "category": "energy", "role": "tou_kwh",
         "tou_period": "on_peak", "stat_kind": "", "n_365": 12, "last_date": "2026-11-01", "mean_365": 5e4},
        {"VARID": 2, "name": "Off Peak kWh", "units": "kWh", "category": "energy", "role": "billing",
         "tou_period": "off_peak", "stat_kind": "", "n_365": 0, "last_date": "2019-06-01", "mean_365": None},
        {"VARID": 3, "name": "Cost per kWh", "units": "$/kWh", "category": "energy", "role": "rate",
         "tou_period": "", "stat_kind": "", "n_365": 12, "last_date": "2026-10-01", "mean_365": 0.11},
        {"VARID": 4, "name": "Flow maximum", "units": "MGD", "category": "flow", "role": "summary",
         "tou_period": "", "stat_kind": "max", "n_365": 360, "last_date": "2026-11-30", "mean_365": 9.0},
        {"VARID": 5, "name": "Influent Temp Min", "units": "F", "category": "context", "role": "influent_temperature_stat",
         "tou_period": "", "stat_kind": "min", "n_365": 300, "last_date": "2026-11-30", "mean_365": 60.0},
    ])
    out = tariff_and_stats(rel, date(2026, 11, 30))
    assert out["tou_periods_current"] == "on_peak"
    assert out["tou_periods_any"] == "off_peak, on_peak"
    assert out["n_rate_vars_current"] == 1 and out["rate_mean_365"] == 0.11
    assert out["flow_stats_current"] == "max" and out["temp_stats_current"] == "min"
