import numpy as np
import pandas as pd
import pytest

from energy_analyst import eligibility as E

AS_OF = pd.Timestamp("2026-12-01")
DATES = pd.date_range(end=AS_OF, periods=365, freq="D")


def series(values, dates=DATES):
    return pd.Series(values, index=dates[: len(values)])


def energy_row(varid, name="Electric Usage 1", role="usage", scope="unspecified", factor=1.0, s=None):
    p = E.profile_series(s) if s is not None else E.Profile(365, False, False, 0.0, 1.0)
    return {"VARID": varid, "name": name, "role": role, "scope": scope, "kwh_factor": factor,
            "n_365": p.n_days, "last_date": AS_OF, "mean_365": p.median or 0, "looks_cumulative": p.looks_cumulative,
            "stuck": p.stuck, "negative_share": p.negative_share}


def flow_row(varid, role="influent", factor=1.0, s=None):
    p = E.profile_series(s) if s is not None else E.Profile(365, False, False, 0.0, 1.0)
    return {"VARID": varid, "name": "Influent Flow", "role": role, "mg_factor": factor, "n_365": p.n_days,
            "last_date": AS_OF, "stuck": p.stuck}


rng = np.random.default_rng(0)
KWH = series(8000 + rng.normal(0, 400, 365))
MGD = series(4 + rng.normal(0, 0.2, 365))


def test_profile_detects_totalizer_and_stuck():
    totalizer = series(np.cumsum(np.full(365, 8000.0)) + 1e6)
    assert E.profile_series(totalizer).looks_cumulative
    assert not E.profile_series(KWH).looks_cumulative
    assert E.profile_series(series(np.full(365, 2.0 ** 26))).stuck
    assert not E.profile_series(KWH).stuck


def test_candidate_when_aligned_and_plausible():
    energy = pd.DataFrame([energy_row(1, s=KWH)])
    flow = pd.DataFrame([flow_row(2, s=MGD)])
    r = E.evaluate_site(energy, flow, {1: KWH, 2: MGD}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "candidate"
    assert r["median_kwh_per_mg"] == pytest.approx(2000, rel=0.05)
    assert r["overlap_days_365"] == 365


def test_mwh_units_are_converted():
    mwh = KWH / 1000
    energy = pd.DataFrame([energy_row(1, factor=1000.0, s=mwh)])
    flow = pd.DataFrame([flow_row(2, s=MGD)])
    r = E.evaluate_site(energy, flow, {1: mwh, 2: MGD}, "wastewater", AS_OF)
    assert r["median_kwh_per_mg"] == pytest.approx(2000, rel=0.05)


def test_partial_when_overlap_is_short():
    short_flow = MGD.iloc[:200]
    energy = pd.DataFrame([energy_row(1, s=KWH)])
    flow = pd.DataFrame([flow_row(2, s=short_flow)])
    r = E.evaluate_site(energy, flow, {1: KWH, 2: short_flow}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "partial" and "200 of 365" in r["kwh_mg_reason"]


def test_zero_flow_days_are_dropped_not_divided():
    flow_s = MGD.copy()
    flow_s.iloc[:10] = 0.0
    ratio = E.daily_kwh_per_mg(KWH, 1.0, flow_s, 1.0)
    assert len(ratio) == 355 and np.isfinite(ratio).all()


def test_totalizer_only_is_not_available_with_reason():
    totalizer = series(np.cumsum(np.full(365, 8000.0)) + 1e6)
    energy = pd.DataFrame([energy_row(1, name="Electric Meter 1", role="meter_reading", s=totalizer)])
    flow = pd.DataFrame([flow_row(2, s=MGD)])
    r = E.evaluate_site(energy, flow, {1: totalizer, 2: MGD}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "not_available" and "cumulative" in r["kwh_mg_reason"]


def test_no_energy_variables():
    r = E.evaluate_site(pd.DataFrame(), pd.DataFrame([flow_row(2)]), {}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "not_available" and "No energy" in r["kwh_mg_reason"]


def test_only_billing_or_intensity():
    energy = pd.DataFrame([energy_row(1, role="billing"), energy_row(2, role="intensity")])
    r = E.evaluate_site(energy, pd.DataFrame([flow_row(3)]), {}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "not_available" and "no daily kWh" in r["kwh_mg_reason"]


def test_energy_without_flow_is_partial():
    energy = pd.DataFrame([energy_row(1, s=KWH)])
    flow = pd.DataFrame([flow_row(2, role="internal", s=MGD)])
    r = E.evaluate_site(energy, flow, {1: KWH, 2: MGD}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "partial" and "no current treated-flow" in r["kwh_mg_reason"]


def test_stale_energy_is_rejected():
    row = energy_row(1, s=KWH)
    row["last_date"] = AS_OF - pd.Timedelta(days=120)
    r = E.evaluate_site(pd.DataFrame([row]), pd.DataFrame([flow_row(2, s=MGD)]), {1: KWH, 2: MGD}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "not_available" and "older than" in r["kwh_mg_reason"]


def test_plant_total_preferred_over_sub_meter():
    sub = KWH * 0.1
    energy = pd.DataFrame([
        energy_row(1, name="Lift Station Electric Usage 1", scope="sub_meter", s=sub),
        energy_row(2, name="Main Electric Usage 1", scope="plant_total", s=KWH),
    ])
    r = E.evaluate_site(energy, pd.DataFrame([flow_row(3, s=MGD)]), {1: sub, 2: KWH, 3: MGD}, "wastewater", AS_OF)
    assert r["energy_varid"] == 2 and r["kwh_mg_status"] == "candidate"


def test_sub_meter_only_is_partial():
    energy = pd.DataFrame([energy_row(1, name="Blower Power Use", scope="sub_meter", s=KWH)])
    r = E.evaluate_site(energy, pd.DataFrame([flow_row(2, s=MGD)]), {1: KWH, 2: MGD}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "partial" and "sub-meters" in r["kwh_mg_reason"]


def test_implausible_ratio_is_partial():
    tiny_flow = MGD / 1000  # e.g. a flow recorded in a unit mislabeled as MGD
    energy = pd.DataFrame([energy_row(1, s=KWH)])
    r = E.evaluate_site(energy, pd.DataFrame([flow_row(2, s=tiny_flow)]), {1: KWH, 2: tiny_flow}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "partial" and "outside" in r["kwh_mg_reason"]


def test_water_plant_prefers_finished_flow():
    raw, fin = MGD * 1.05, MGD
    energy = pd.DataFrame([energy_row(1, s=KWH)])
    flow = pd.DataFrame([flow_row(2, role="raw_water", s=raw), flow_row(3, role="finished_water", s=fin)])
    r = E.evaluate_site(energy, flow, {1: KWH, 2: raw, 3: fin}, "water", AS_OF)
    assert r["flow_varid"] == 3


def test_reference_kwh_per_mg_picks_matching_pair():
    sub = KWH * 0.05  # a sub-facility meter mislabeled as total; gives ~100 kWh/MG
    energy = pd.DataFrame([
        energy_row(1, name="Redbud Power Total use", scope="plant_total", s=sub),
        energy_row(2, name="Electric Usage 1", scope="unspecified", s=KWH),
    ])
    r = E.evaluate_site(energy, pd.DataFrame([flow_row(3, s=MGD)]), {1: sub, 2: KWH, 3: MGD}, "wastewater", AS_OF,
                        reference_kwh_per_mg=2050)
    assert r["energy_varid"] == 2 and abs(r["vs_wims_kwh_per_mg_pct"]) < 10


def test_reference_disagreement_is_noted():
    energy = pd.DataFrame([energy_row(1, s=KWH)])
    r = E.evaluate_site(energy, pd.DataFrame([flow_row(2, s=MGD)]), {1: KWH, 2: MGD}, "wastewater", AS_OF,
                        reference_kwh_per_mg=4000)
    assert "differs" in r["kwh_mg_reason"]


def test_cumulative_flow_is_not_used():
    tot = series(np.cumsum(np.full(365, 4.0)) + 1e4)
    row = flow_row(2, s=tot)
    row["looks_cumulative"] = E.profile_series(tot).looks_cumulative
    r = E.evaluate_site(pd.DataFrame([energy_row(1, s=KWH)]), pd.DataFrame([row]), {1: KWH, 2: tot}, "wastewater", AS_OF)
    assert r["kwh_mg_status"] == "partial" and r["flow_varid"] is None
