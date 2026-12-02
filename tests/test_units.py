import pytest

from energy_analyst import units as U


@pytest.mark.parametrize("units,factor", [
    ("kWh", 1.0), ("KWH", 1.0), ("KWHR", 1.0), ("KWHr", 1.0), (" kwh ", 1.0), ("KW-HR", 1.0),
    ("MWh", 1000.0), ("MWHr", 1000.0),
])
def test_energy_factor_known(units, factor):
    assert U.energy_factor(units) == factor


@pytest.mark.parametrize("units", ["kW", "KVaR", "Number", "", None, "kWh/MG", "umhos/cm", "$"])
def test_energy_factor_rejects_non_energy(units):
    assert U.energy_factor(units) is None


@pytest.mark.parametrize("units,factor", [
    ("MGD", 1.0), ("mgd", 1.0), ("MG", 1.0), ("M Gal", 1.0), ("Mil Gal", 1.0),
    ("GPD", 1e-6), ("gal", 1e-6), ("kgal", 1e-3), ("GPM", 1440e-6),
])
def test_flow_factor_known(units, factor):
    assert U.flow_factor(units) == pytest.approx(factor)


def test_flow_factor_acre_feet_and_cfs():
    assert U.flow_factor("acre-feet") == pytest.approx(0.325851)
    assert U.flow_factor("cfs") == pytest.approx(0.646317)


@pytest.mark.parametrize("units", ["mg/L", "%", "ft", "", None, "lbs"])
def test_flow_factor_rejects_non_flow(units):
    assert U.flow_factor(units) is None


def test_intensity_units():
    assert U.is_intensity_unit("kWh/MG")
    assert U.is_intensity_unit("KWHR/Lbs")
    assert U.is_intensity_unit("kWh/#BOD")
    assert not U.is_intensity_unit("kWh")
    assert not U.is_intensity_unit("kWh/day")


def test_kwh_per_mg_edge_cases():
    assert U.kwh_per_mg(5000, 2.5) == 2000
    assert U.kwh_per_mg(5000, 0) is None
    assert U.kwh_per_mg(5000, -1) is None
    assert U.kwh_per_mg(-5, 1) is None
    assert U.kwh_per_mg(None, 1) is None
