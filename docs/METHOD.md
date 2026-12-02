# Method

## 1. Which databases are sites

Every database on the WIMS server that the read-only account can open is considered. These are excluded:
system databases, WIMS templates, tutor/training, root, region, compliance and roll-up databases (listed with a
reason in `config/sites.toml`).

The state comes from the database name (`OPS<ST><SITE>`, for example `OPSTXAUSTI` is TX). It falls back to the
most common `LOCATION.SITESTATE` value when the name has no state code, or when the name is listed as
ambiguous (`OPSDCP`, `OPSSCP`). It is flagged when the name and `SITESTATE` disagree, and left unknown when
neither gives a state. The region comes from `config/regions.toml`. Unlisted states are "Unassigned".

A single database can hold more than one facility (Austin, for example). The inventory works at database
level and lists each variable's WIMS location so engineers can split facilities where needed.

## 2. Variable classification

Keyword rules on name, location and units (`energy_analyst/classify.py`). The `rule` column shows which rule
matched. These rules were calibrated on real VARDESC names:

| Category | Roles |
|---|---|
| energy | `usage` (daily kWh), `meter_reading` (totalizer), `usage_or_reading`, `unknown_units`, `intensity` (kWh/MG, kWh/lb, %), `billing`, `demand_kw`, `reactive` (kVAR/PF), `summary` (weekly/monthly) |
| energy scope | `plant_total` (main/plant/total/feeder), `sub_meter` (lift station, blower, headworks, pump station, ...), `unspecified` |
| flow | `influent`, `effluent`, `finished_water`, `raw_water`, `internal` (RAS/WAS/backwash/recycle...), `part_of_plant` (one pump/train/basin), `summary`, `other` |
| context | `rainfall`, `influent_temperature`, `temperature`, `influent_quality` (influent BOD/COD/TSS/NH3) |

Conductivity ("Electrical Cond", µmhos) is excluded from energy.

Units are converted to kWh (kWh, KWHR, MWh, ...) and to MG per day (MGD, MG, gal, kgal, GPM as a daily average,
cfs, acre-feet). An unrecognized unit is never converted. It is reported instead.

## 3. Data checks (last 365 days before the as-of date)

- **Coverage**: readings in the last 365 days, first and last date.
- **Stale**: last reading more than 45 days before the as-of date.
- **Stuck**: 3 or fewer distinct values, or one value on at least half the days. This catches readings like the 2^26 electrical tags.
- **Cumulative**: values rise on at least 90% of days and the level is more than 20x the typical daily increase. These are totalizer readings and are not used as daily kWh or daily flow.

## 4. kWh/MG eligibility

For each site, usable daily-kWh series are ranked: plant-total meters first, then unspecified, then
sub-meters, with `usage` ahead of readings. Usable treated-flow series are ranked by process type.
Wastewater uses influent flow first, then effluent. Water uses finished flow first, then raw.

The leading pairs are scored in this order:
1. the median kWh/MG falls within the broad plausible band of 100–20,000;
2. it agrees within ±25% with the plant's own WIMS kWh/MG variable, where one exists;
3. whole-plant meter scope;
4. at least 292 overlapping days;
5. more overlapping days.

The daily ratio uses only days with both values, flow > 0 and kWh ≥ 0.

| Status | Meaning |
|---|---|
| candidate | ≥ 292 of 365 days overlap, median is plausible, the meter isn't a sub-meter. The **meter boundary and flow basis still need an engineer to confirm** before cross-site comparison. |
| partial | Some data exists, but overlap, plausibility, scope (sub-meters only) or flow availability falls short. The reason says which. |
| not_available | No usable daily kWh. The reason says why (no energy variables, only billing/intensity, stale, totalizer only, ...). |
| excluded / no_access / error | Not a plant, cannot be opened, or failed to read (message kept). |

The inventory does **not** rank sites. Meter boundaries, process, scale and permit requirements differ, so
comparisons will use documented peer cohorts.

## 5. Site metrics (phase 2)

For each site with an energy + flow pair (inventory pick, or `config/site_variables.toml`), six years of daily
values are read. Several engineer-listed meters are summed, and a day counts only when every meter has a value.
Rainfall recorded as "yesterday" is moved back one day. Influent temperature is converted to °C and values
outside -5 to 45 °C are dropped.

- **Daily quality flags**: missing_energy, missing_flow, zero_flow, negative_energy, implausible (more than 10x
  above or below the site median). Flagged days are excluded from metrics and never filled in.
- **12-month kWh/MG** is flow-weighted: sum of kWh / sum of MG over ok days. **YoY** compares it with the
  previous 12 months, which need at least 180 ok days. `yoy_kwh_per_day_pct` and `yoy_flow_pct` split the change
  into energy and flow, and `yoy_driver` names the larger side. kWh/MG rises when flow falls even with energy
  unchanged.
- **Monthly** values need at least 50% ok days. The **seasonal baseline** for a month is the median (and IQR) of the same
  calendar month in *earlier* years only (at least 2 years). The same baseline is built for kWh/day and MGD,
  and `baseline_driver` names the larger side.
- **Trend**: Theil–Sen slope of monthly kWh/MG over the last 36 months, as % of the median per year.
- **Wet weather**: rain ≥ 0.25 in on the day or the day before, or flow > 1.5x the median of the previous
  30 days. Without a rainfall record only the flow test is used (`wet_basis`). Wet and dry medians are reported
  for kWh/MG and kWh/day. For water plants the flow test rarely triggers, so treat their wet/dry split as not informative.
- **Anomalies**: days whose log kWh/MG has robust z ≥ 3.5 against the site's same calendar month, labelled with
  whether the day was wet. They are prompts to investigate, not explanations.
- **Comparison-ready**: inventory candidate (or engineer-confirmed) and at least 80% of the last 12 months
  usable. The site stays "provisional" until the boundary is confirmed. The region table shows min/median/max by
  region and process type. It is not a ranking.

## 6. Tariff, time-of-use and daily statistics (inventory)

Electricity cost and tariff variables are delineated per site in the inventory (`Tariff & TOU` sheet,
`tariff_tou_variables.csv`, and site columns `tou_periods_*`, `n_cost_vars_current`, `n_rate_vars_current`, `rate_*`).

| Field | Values |
|---|---|
| role | `cost` ($ amounts: bills, invoices, budgets), `rate` ($/kWh), `billing` (billed kWh/kW), `demand_kw`, `tou_kwh` (kWh in one TOU window) |
| tou_period | `on_peak`, `off_peak`, `mid_peak` (also shoulder / partial-peak), `super_off_peak`, `peak_demand` (highest demand, window not stated) |
| current | last value within 400 days of the as-of date (bills are monthly) |

A `tou_kwh` variable covers only part of the day, so it is never used as daily plant kWh.

Flow and temperature summaries get a `stat_kind` (`max`, `min`, `peak`, `peak_2hr`). The metrics run uses the
daily peak (or max) and minimum flow from the same facility and stream as the site's flow meter, and daily
max/min influent temperature, as driver context. Values are dropped when a peak is below 0.8x or above 10x the
day's average flow, or a minimum is above 1.2x it.

As of 2026-12-01 no cost or $/kWh variable in WIMS is current (the latest stopped in July 2024), and the only
time-of-use split is Gilbert's APS bill (on/off-peak kWh and demand, ending June 2019). Danville logs daily peak
demand (kW). Current tariff comparisons therefore need an outside source (utility tariffs or bills).

## 7. Driver analysis (phase 3)

`python -m energy_analyst drivers` reads the metrics output (no WIMS access) and writes
`<output>/drivers/<date>/` (`Energy_Drivers_<date>.xlsx`, `driver_models.csv`, `driver_importance.csv`,
`expected_vs_actual_monthly.csv`, `expected_vs_actual_weekly.csv`).

- **Weekly.** Daily kWh is dominated by meter-reading noise (75–95% of day-to-day variance), so each Mon–Sun
  week with at least 5 ok days is one row: average kWh/day against that week's conditions.
- **Drivers:** average flow; peaking factor (daily peak / average flow); minimum-flow ratio; rainfall (weekly
  total, days ≥ 0.25 in); influent temperature and its daily swing; influent BOD/COD and NH3 load (lab mg/L,
  7-day average, × flow × 8.34); time of year. A driver is used where at least 60% of weeks have it.
- **Baseline:** the 3 years before the last 12 months. Plants change energy level between years for reasons not
  in the data, and models trained on six years did worse on the test year.
- **Model choice:** ridge (all drivers), gradient-boosted trees (all drivers), or ridge without the time-of-year
  term, whichever has the lowest error in expanding-window cross-validation (each fold trains on at least 52
  earlier weeks and predicts the next 13).
- **Benchmark:** a time-of-year-only model. If the chosen model's CV error is not at least 5% lower, the measured
  drivers add nothing beyond seasonality and the site is rated weak.
- **Test year** (last 12 months, never seen): `tracking_r_test` is the correlation between weekly actual and
  expected, i.e. whether the model follows the ups and downs. Level changes appear as the **gap** (actual −
  expected), flagged when the last 3 months exceed twice the typical monthly CV miss (minimum 5%).
- **Reliability:** good = beats time of year, CV R² ≥ 0.5 and tracking r ≥ 0.6. Fair = beats time of year and
  tracking r ≥ 0.3. Otherwise weak, and the importances should not be read.
- **Explanations:** SHAP values (trees) or coefficient × deviation (ridge), summed per driver. `share_pct` is how
  much each driver moved expected kWh/day week to week, not a share of total energy. `marginal_kwh_per_mg` is
  the slope of the flow contribution. Well below the average kWh/MG means mostly fixed load.

Everything here is association in the plant's own history, not cause. Drivers that move together (temperature
and season; flow, rain and load) share credit arbitrarily.

First run (2026-12-01): 19 sites modelled, 1 good (Edward WTP, 90% flow), 3 fair (Chisholm, Danville,
Chattahoochee), 15 weak. At most wastewater plants weekly energy varies about 13% and the measured drivers
explain little of it. Flow-linked energy is under 20% at most wastewater plants, which is consistent with
year-on-year kWh/MG changes being driven mainly by flow (the denominator) rather than by energy.

## 8. Electricity prices from outside WIMS

`python -m energy_analyst tariffs` writes `<output>/tariffs/<date>/` (`Electricity_Prices_<date>.xlsx`,
`site_prices.csv`, `tariffs.csv`, `eia_state_prices.csv`).

- **EIA state averages** (`EIA_API_KEY`): monthly commercial and industrial ¢/kWh by state. The 12-month
  average is reported per site. Only state codes are sent.
- **OpenEI Utility Rate Database** (`OPENEI_API_KEY`, or NREL's rate-limited `DEMO_KEY`): current approved
  commercial and industrial tariffs for the utility serving the site's ZIP code. The ZIP comes from the WIMS
  LOCATION table (preferring the flow meter's facility), falling back to city and state, or
  `config/site_locations.toml`. Street addresses are never sent.
- **Tariff fit:** a tariff fits when its kW range includes the estimated peak (median kWh/day ÷ 24 × 1.3) and it
  isn't a residential, lighting, standby, solar/net-metering, agricultural or non-demand schedule. Several can
  fit; all are listed.
- **TOU summary:** a tariff is TOU when its rate changes within a weekday (summer/winter-only differences are
  seasonal). On-peak is the highest period rate, off-peak the lowest, mid-peak (shoulder) anything between. Each
  rate is the first tier plus adjustment. `flat_load_avg_per_kwh` is what a flat 24/7 load would average.
  `value_of_shifting_1000_kwh_per_peak_day` = spread × 1,000 kWh × on-peak weekdays per year (energy charge only).
- Responses are cached (EIA 7 days, OpenEI 30 days). When the API returns HTTP 429 the run stops calling it,
  uses the cache for the rest, and says so in the notes.

Published tariffs and state averages are not what plants pay: contracts, riders, taxes and, in deregulated
states, the retail supplier's energy price are missing. Check against actual bills before acting.

## Known limits

- Daily kWh read from a morning meter often covers the previous day. Over a year the median is barely affected, but day-level analysis must check the offset.
- Some WIMS "usage" values are meter-dial differences without the meter multiplier (they look like tens of kWh/day). These show up as implausible and are marked partial.
- The plant's own kWh/MG variable can use a different basis (billing period, different flow), so a disagreement is a prompt to check, not an error.
