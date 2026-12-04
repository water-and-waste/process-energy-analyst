import pandas as pd
import pytest

from energy_analyst import tariffs as T


def schedule(on_months=range(5, 9), on_hours=range(14, 19), on=1, off=0):
    """12 x 24 weekday schedule: period `on` in the given months/hours, `off` elsewhere."""
    return [[on if (m in on_months and h in on_hours) else off for h in range(24)] for m in range(12)]


def tou_tariff(**kw):
    t = {"utility": "Test Utility", "name": "Large Power TOU", "sector": "Industrial",
         "peakkwcapacitymin": 500, "peakkwcapacitymax": None,
         "energyratestructure": [[{"rate": 0.05, "adj": 0.01}], [{"rate": 0.25, "adj": 0.01}]],
         "energyweekdayschedule": schedule(), "energyweekendschedule": [[0] * 24 for _ in range(12)],
         "flatdemandstructure": [[{"rate": 12.0}]]}
    t.update(kw)
    return t


def test_tou_tariff_rates_window_and_shares():
    s = T.summarize_tariff(tou_tariff())
    assert s["is_tou"]
    assert s["on_peak_per_kwh"] == pytest.approx(0.26) and s["off_peak_per_kwh"] == pytest.approx(0.06)
    assert s["on_off_spread_per_kwh"] == pytest.approx(0.20)
    assert s["on_peak_window"] == "Jun-Sep, 14:00-19:00 weekdays"
    share = 4 / 12 * 5 / 24 * 5 / 7  # 4 months, 5 hours, weekdays only
    assert s["on_peak_hours_share_pct"] == pytest.approx(100 * share)
    assert s["flat_load_avg_per_kwh"] == pytest.approx(0.06 + 0.20 * share)
    assert s["max_demand_charge_per_kw"] == 12.0


def test_three_period_tariff_reports_mid_peak():
    t = tou_tariff(energyratestructure=[[{"rate": 0.05}], [{"rate": 0.25}], [{"rate": 0.12}]])
    wd = schedule()
    for m in range(12):
        for h in (10, 11, 12, 13):
            wd[m][h] = 2
    s = T.summarize_tariff({**t, "energyweekdayschedule": wd})
    assert s["mid_peak_per_kwh_min"] == pytest.approx(0.12)


def test_seasonal_only_tariff_is_not_tou():
    seasonal = [[1 if m in range(5, 9) else 0] * 24 for m in range(12)]
    s = T.summarize_tariff(tou_tariff(energyweekdayschedule=seasonal, energyweekendschedule=seasonal))
    assert not s["is_tou"]


def test_flat_tariff():
    s = T.summarize_tariff(tou_tariff(energyratestructure=[[{"rate": 0.09}]],
                                      energyweekdayschedule=[[0] * 24 for _ in range(12)]))
    assert not s["is_tou"] and s["flat_load_avg_per_kwh"] == pytest.approx(0.09)


@pytest.mark.parametrize("tariff,lo,hi,kw,fits", [
    ("Large Power TOU", 500, None, 900, True),
    ("Large Power TOU", 500, None, 300, False),
    ("Medium General Service", 25, 500, 600, False),
    ("Outdoor Lighting", None, None, 900, False),
    ("Small General Service - Non Demand", None, 25, None, False),
    ("PM-TOU Municipal Water Pumping", None, None, 900, True),
    ("SC-12 - Multiple Dwellings Space Heating Voluntary TOD Service", None, None, 900, False),
    ("Interruptible Service", None, None, 900, False),
])
def test_fits_site(tariff, lo, hi, kw, fits):
    assert T.fits_site({"tariff": tariff, "min_kw": lo, "max_kw": hi}, kw) is fits


def test_eia_site_columns_average_last_12_months():
    months = pd.period_range("2025-01", "2026-06", freq="M").astype(str)
    prices = pd.DataFrame({"state": "OK", "sector": "IND", "month": months, "cents_per_kwh": range(len(months))})
    out = T.eia_site_columns(prices, "OK")
    assert out["eia_industrial_cents_12m"] == pytest.approx(sum(range(6, 18)) / 12)
    assert out["eia_commercial_cents_12m"] is None and out["eia_latest_month"] == "2026-06"
