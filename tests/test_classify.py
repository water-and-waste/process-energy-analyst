import pandas as pd
import pytest

from energy_analyst import classify as C


def cls(name, units, location="", statistic=""):
    return C.classify_variable(pd.Series({"name": name, "units": units, "location": location, "statistic": statistic}))


# Names taken from real VARDESC tables.
@pytest.mark.parametrize("name,units,role,scope", [
    ("Electric Usage 1", "kWh", "usage", "unspecified"),
    ("Electric Meter 1", "kWh", "meter_reading", "unspecified"),
    ("Electricity Used", "KWh", "usage", "unspecified"),
    ("Main Electric Usage 1", "KWh", "usage", "plant_total"),
    ("Electric Total Usage", "kWh", "usage", "plant_total"),
    ("Lift Station Electric Usage 1", "kWh", "usage", "sub_meter"),
    ("Headworks Electric Usage", "kWh", "usage", "sub_meter"),
    ("Blw Power Use", "KWHr", "usage", "sub_meter"),
    ("Feeder1_KWH1", "MWHr", "meter_reading", "plant_total"),
    ("Electric Meter", "Number", "meter_reading", "unspecified"),
])
def test_energy_roles(name, units, role, scope):
    r = cls(name, units)
    assert (r["category"], r["role"], r["scope"]) == ("energy", role, scope)


@pytest.mark.parametrize("name,units,role", [
    ("kWh per MG", "kWh/MG", "intensity"),
    ("kWh/MG", "kWh", "intensity"),
    ("kWh per Lbs BOD", "kWh/#BOD", "intensity"),
    ("Blw Power/Plnt", "%", "intensity"),
    ("Electric Meter 1VAR", "KVaR", "reactive"),
    ("APS Bill - Total kWh", "kWh", "billing"),
    ("Power Billing Bill - Total Cost", "$", "cost"),
    ("Electric", "KW", "demand_kw"),
    ("Monthly kWh", "KWh", "summary"),
    ("WPS Sys Use Week", "KWHr", "summary"),
])
def test_energy_non_daily_roles(name, units, role):
    assert cls(name, units)["role"] == role


@pytest.mark.parametrize("name,units", [("Electrical Cond", "umhos/m"), ("Electrical Conductivity", "umhos/cm")])
def test_conductivity_is_not_energy(name, units):
    assert cls(name, units)["category"] != "energy"


@pytest.mark.parametrize("name,units,role", [
    ("INFLUENT DAILY AVG FLOW", "MGD", "influent"),
    ("002 DAILY AVG FLOW", "MGD", "effluent"),
    ("Effluent Flow", "MG", "effluent"),
    ("Finished Water Flow", "MGD", "finished_water"),
    ("Raw Water Flow", "MGD", "raw_water"),
    ("RAS Flow", "MGD", "internal"),
    ("WAS Flow Total", "GPD", "internal"),
    ("Backwash Flow", "gal", "internal"),
    ("Influent Flow Max", "MGD", "summary"),
])
def test_flow_roles(name, units, role):
    r = cls(name, units)
    assert (r["category"], r["role"]) == ("flow", role)


def test_flow_role_from_location():
    assert cls("Flow", "MGD", location="Plant\\Influent")["role"] == "influent"


def test_context_roles():
    assert cls("Rainfall", "in")["role"] == "rainfall"
    assert cls("Influent Temp", "F")["role"] == "influent_temperature"
    assert cls("Influent BOD", "mg/L")["role"] == "influent_quality"
    assert cls("Effluent BOD", "mg/L")["category"] == ""


def test_standardize_handles_missing_columns():
    vardesc = pd.DataFrame({"VARID": [1, 2], "NAME": ["Electric Usage 1", "Flow"], "UNITS": ["kWh", "MGD"], "LOCID": [10, 11]})
    locations = pd.DataFrame({"LOCID": [10, 11], "LOCATION": ["Plant", "Influent"]})  # no PATH column, no ISACTIVE
    out = C.standardize_vardesc(vardesc, locations)
    assert list(out["location"]) == ["Plant", "Influent"]
    assert out["is_active"].isna().all()


def test_process_type_hint():
    ww = pd.DataFrame({"name": ["Influent BOD", "MLSS", "RAS Flow", "SVI", "Effluent CBOD"]})
    wt = pd.DataFrame({"name": ["Finished Turbidity", "Raw Water Flow", "Filter 1 NTU", "Free Chlorine"]})
    assert C.process_type_hint(ww, "OPSXXPLANT") == "wastewater"
    assert C.process_type_hint(wt, "OPSXXPLANT") == "water"
    assert C.process_type_hint(wt, "OPSILEDWARDWWTP") == "wastewater"


@pytest.mark.parametrize("name", ["Influent Pump #1 flow totalizer", "Train 2 Flow", "Clarifier 3 Influent Flow"])
def test_part_of_plant_flows(name):
    assert cls(name, "MGD")["role"] == "part_of_plant"


@pytest.mark.parametrize("name,units", [("Actiflo Sand Added Train #1", "Bags"), ("Settling Train 1", "NTU"),
                                        ("MBR Train 1 Flux", "g/sq.ft./d"), ("Weather Condition (Rain, Sunny)", "")])
def test_not_rainfall(name, units):
    assert cls(name, units)["role"] != "rainfall"


def test_rainfall_variants():
    assert cls("1Rainfall", "Inches")["role"] == "rainfall"
    assert cls("Precip. Yesterday", "inches")["role"] == "rainfall"
    assert cls("Influent Refrigerator Temp", "Deg C")["role"] == ""


# Cost, rate and time-of-use variables (names from real VARDESC tables).
@pytest.mark.parametrize("name,units,location,role,period", [
    ("APS Bill - On Peak kWh Use", "kWh", r"Neely WRF\Plant Utilities\Electric", "billing", "on_peak"),
    ("APS Bill - Off Peak kWh Use", "kWh", r"Neely WRF\Plant Utilities\Electric", "billing", "off_peak"),
    ("APS Bill - Off Peak Demand kWh", "kWh", "", "billing", "off_peak"),
    ("APS Bill - Amount Billed", "$", r"Neely WRF\Plant Utilities\Electric", "cost", ""),
    ("Peak Electricity Demand", "KW", "", "billing", "peak_demand"),
    ("Shoulder kWh", "kWh", "", "tou_kwh", "mid_peak"),
    ("Super Off-Peak kWh", "kWh", "", "tou_kwh", "super_off_peak"),
    ("On-Peak kWh Main", "kWh", "", "tou_kwh", "on_peak"),
    ("Cost of Power Act North Canadian", "$/KWHr", "", "rate", ""),
    ("Electrical Cost per kwh", "$/kwh", "", "rate", ""),
    ("Cost per kWh", "Dollars", "", "rate", ""),
    ("Total electric bill", "$", "", "cost", ""),
    ("Elec - Energy Charge", "$", "", "cost", ""),
])
def test_cost_rate_and_tou(name, units, location, role, period):
    r = cls(name, units, location)
    assert (r["category"], r["role"], r["tou_period"]) == ("energy", role, period)


@pytest.mark.parametrize("name,units", [("Bill Kyte 1", "Cu Yards"), ("Septage Volume Billable", "Gallons"),
                                        ("Polymer Cost", "$"), ("Percent Solids", "%")])
def test_non_electric_costs_are_not_energy(name, units):
    assert cls(name, units)["role"] not in ("cost", "rate")


@pytest.mark.parametrize("name,units,role,kind", [
    ("Peak Flow", "MGD", "summary", "peak"),
    ("Flow Peak 2 Hour", "MGD", "summary", "peak_2hr"),
    ("Influent Flow Max", "MGD", "summary", "max"),
    ("Influent Flow Min", "MGD", "summary", "min"),
    ("Influent Temp Max", "F", "influent_temperature_stat", "max"),
    ("Influent Temp Min", "°C", "influent_temperature_stat", "min"),
])
def test_daily_stat_kinds(name, units, role, kind):
    r = cls(name, units)
    assert (r["role"], r["stat_kind"]) == (role, kind)
