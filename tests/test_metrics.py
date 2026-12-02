import numpy as np
import pandas as pd
import pytest

from energy_analyst import metrics as M

DAYS = pd.date_range("2021-01-01", "2026-11-30", freq="D")


def seasonal_site(rng_seed=1, step_up_from=None, step=1.0):
    """Synthetic plant: ~4 MGD, kWh/MG 2000 with a summer bump; optional step change."""
    rng = np.random.default_rng(rng_seed)
    mg = pd.Series(4 + rng.normal(0, 0.15, len(DAYS)), index=DAYS)
    season = 1 + 0.15 * np.sin(2 * np.pi * (DAYS.day_of_year - 100) / 365)
    ratio = 2000 * season * (1 + rng.normal(0, 0.03, len(DAYS)))
    if step_up_from is not None:
        ratio = np.where(DAYS >= pd.Timestamp(step_up_from), ratio * step, ratio)
    return pd.Series(ratio, index=DAYS) * mg, mg


def test_quality_flags_are_set_not_filled():
    kwh, mg = seasonal_site()
    kwh.iloc[10] = np.nan
    mg.iloc[11] = np.nan
    mg.iloc[12] = 0
    kwh.iloc[13] = -5
    kwh.iloc[14] = kwh.iloc[14] * 50
    d = M.build_daily(kwh, mg)
    assert list(d["quality"].iloc[10:15]) == ["missing_energy", "missing_flow", "zero_flow", "negative_energy", "implausible"]
    assert d["kwh_per_mg"].iloc[10:15].isna().all()


def test_build_daily_fills_calendar_gaps_as_missing():
    kwh, mg = seasonal_site()
    d = M.build_daily(kwh.drop(DAYS[5:8]), mg.drop(DAYS[5:8]))
    assert len(d) == len(DAYS) and (d["quality"].iloc[5:8] == "missing_energy").all()


def test_monthly_is_flow_weighted():
    idx = pd.date_range("2026-01-01", periods=31, freq="D")
    kwh = pd.Series([1000.0] * 31, index=idx)
    mg = pd.Series([1.0] * 30 + [10.0], index=idx)  # one high-flow day
    m = M.monthly(M.flag_wet_weather(M.build_daily(kwh, mg)))
    assert m["kwh_per_mg"].iloc[0] == pytest.approx(31000 / 40)
    assert m["median_daily_kwh_per_mg"].iloc[0] == pytest.approx(1000)


def test_low_coverage_month_has_no_value():
    idx = pd.date_range("2026-01-01", periods=31, freq="D")
    kwh = pd.Series(1000.0, index=idx)
    kwh.iloc[10:] = np.nan
    m = M.monthly(M.build_daily(kwh, pd.Series(1.0, index=idx)).assign(wet=False))
    assert np.isnan(m["kwh_per_mg"].iloc[0])


def test_baseline_uses_only_earlier_years():
    kwh, mg = seasonal_site(step_up_from="2026-01-01", step=1.2)
    m = M.seasonal_baseline(M.monthly(M.flag_wet_weather(M.build_daily(kwh, mg))))
    jun26 = m.loc[pd.Period("2026-06", "M")]
    assert jun26["baseline_years"] == 5
    assert jun26["vs_baseline_pct"] == pytest.approx(20, abs=4)
    assert np.isnan(m.loc[pd.Period("2022-06", "M"), "baseline_kwh_per_mg"])  # only 1 earlier year


def test_trend_detects_rise_and_flat():
    flat_kwh, mg = seasonal_site()
    m_flat = M.monthly(M.build_daily(flat_kwh, mg).assign(wet=False))
    slope, n = M.theil_sen_pct_per_year(m_flat)
    assert n == 36 and abs(slope) < 3
    ramp = pd.Series(np.linspace(1, 1.3, len(DAYS)), index=DAYS)
    m_up = M.monthly(M.build_daily(flat_kwh * ramp, mg).assign(wet=False))
    assert M.theil_sen_pct_per_year(m_up)[0] > 3


def test_wet_weather_from_rain_and_flow():
    idx = pd.date_range("2026-01-01", periods=60, freq="D")
    mg = pd.Series(4.0, index=idx)
    mg.iloc[50] = 9.0
    rain = pd.Series(0.0, index=idx)
    rain.iloc[40] = 1.0
    d = M.flag_wet_weather(M.build_daily(mg * 2000, mg, rain_in=rain))
    assert d["wet_rain"].iloc[40] and d["wet_rain"].iloc[41] and not d["wet_rain"].iloc[42]
    assert d["wet_flow"].iloc[50] and not d["wet_flow"].iloc[49]
    assert d.attrs["wet_basis"].startswith("rainfall")


def test_wet_weather_without_rain_uses_flow_only():
    kwh, mg = seasonal_site()
    d = M.flag_wet_weather(M.build_daily(kwh, mg))
    assert d.attrs["wet_basis"].startswith("flow peaking only")


def test_anomalies_found_and_given_context():
    kwh, mg = seasonal_site()
    kwh.loc["2026-03-10"] *= 1.8
    d = M.flag_wet_weather(M.build_daily(kwh, mg))
    a = M.anomalies(d)
    assert pd.Timestamp("2026-03-10") in a.index
    assert a.loc["2026-03-10", "direction"] == "high"
    assert a.loc["2026-03-10", "context"] == "no wet-weather signal"
    assert len(a) < 0.01 * len(d)


def test_site_summary_yoy_and_wet_dry():
    kwh, mg = seasonal_site(step_up_from="2025-12-01", step=1.1)
    d = M.flag_wet_weather(M.build_daily(kwh, mg))
    m = M.seasonal_baseline(M.monthly(d))
    s = M.site_summary(d, m, M.anomalies(d), pd.Timestamp("2026-11-30"))
    assert s["kwh_per_mg_last12"] == pytest.approx(2000 * 1.1, rel=0.03)
    assert s["yoy_change_pct"] == pytest.approx(10, abs=2)
    assert s["coverage_last12_pct"] == 100.0


def test_flow_weighted_handles_no_data():
    idx = pd.date_range("2026-01-01", periods=5, freq="D")
    d = M.build_daily(pd.Series(np.nan, index=idx), pd.Series(1.0, index=idx))
    assert M.flow_weighted(d, idx[0], idx[-1]) == (None, 0)


def test_change_driver():
    assert M.change_driver(1.0, -30.0) == "mainly flow"  # North Canadian pattern: energy flat, flow down
    assert M.change_driver(25.0, 2.0) == "mainly energy"
    assert M.change_driver(20.0, 18.0) == "little net change"
    assert M.change_driver(30.0, -20.0) == "energy and flow"
    assert M.change_driver(None, 5.0) == ""


def test_summary_attributes_flow_drop():
    kwh, mg = seasonal_site()
    mg2 = mg.where(mg.index < "2025-12-01", mg * 0.7)
    kwh2 = kwh  # energy unchanged
    d = M.flag_wet_weather(M.build_daily(kwh2, mg2))
    s = M.site_summary(d, M.seasonal_baseline(M.monthly(d)), M.anomalies(d), pd.Timestamp("2026-11-30"))
    assert s["yoy_driver"] == "mainly flow" and s["yoy_flow_pct"] == pytest.approx(-30, abs=2)
