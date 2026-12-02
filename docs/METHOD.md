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

## Known limits

- Daily kWh read from a morning meter often covers the previous day. Over a year the median is barely affected, but day-level analysis must check the offset.
- Some WIMS "usage" values are meter-dial differences without the meter multiplier (they look like tens of kWh/day). These show up as implausible and are marked partial.
- The plant's own kWh/MG variable can use a different basis (billing period, different flow), so a disagreement is a prompt to check, not an error.
