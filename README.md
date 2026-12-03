# Process Energy Analyst

Decision-support tool for process and energy engineers. It reads Hach WIMS data (read-only), works out which
plants have usable energy data, calculates normalized metrics such as kWh/MG, and will provide seasonal,
wet-weather, driver and regional views.

It does not control anything. Findings need review by qualified staff before anyone acts on them.

## Status

| Phase | State |
|---|---|
| 1. Inventory of all accessible WIMS databases and kWh/MG eligibility | **Done** (`python -m energy_analyst inventory`) |
| 2. Daily kWh/MG for every site with energy + flow, seasonal baseline, trend, wet weather, anomalies | **Done** (`python -m energy_analyst metrics`) |
| 3. Driver analysis (weekly, time-based holdout, SHAP), framed as association, not cause; tariff/TOU delineation per site | **Done** (`python -m energy_analyst drivers`) |
| 4. Regional dashboard and daily scheduled run | Planned |

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env   # then fill in server, read-only user, password file, output folder
```

Requires Microsoft ODBC Driver 17 or 18 for SQL Server.

## Run the inventory

```powershell
.venv\Scripts\python -m energy_analyst inventory                 # every accessible database, as of yesterday
.venv\Scripts\python -m energy_analyst inventory --db OPSCABURBANK OPSTXAUSTI
.venv\Scripts\python -m energy_analyst inventory --as-of 2026-11-30 --workers 4
```

Output goes to `<ENERGY_OUTPUT_DIR>\inventory\<as-of date>\`:

- `WIMS_Energy_Inventory_<date>.xlsx`: Notes, Region Summary, Sites, Energy Variables, Tariff & TOU (cost, $/kWh,
  billed kWh/kW and time-of-use period per site), Flow / Context Variables
- the same tables as CSV, plus `manifest.json` (run time, counts, errors)

Rerunning for the same date replaces that folder.

## Run the metrics

```powershell
.venv\Scripts\python -m energy_analyst metrics          # every site with an energy + flow pair, 6 years of history
.venv\Scripts\python -m energy_analyst daily            # inventory then metrics (for the scheduled daily run)
```

Output goes to `<ENERGY_OUTPUT_DIR>\metrics\<as-of date>\`: `Site_Energy_Metrics_<date>.xlsx` (Notes, Site
Summary, Region Summary, Monthly, Anomalies last 90d), plus `site_summary.csv`, `monthly_metrics.csv`,
`anomalies.csv`, `region_summary.csv` and `daily_metrics.csv.gz` (every day, with quality flags).

## Run the driver analysis

```powershell
.venv\Scripts\python -m energy_analyst drivers          # uses the latest metrics run; no WIMS access
```

Output goes to `<ENERGY_OUTPUT_DIR>\drivers\<date>\`: `Energy_Drivers_<date>.xlsx` (Notes, Models, Driver
Importance, Expected vs Actual, Weekly) plus the same tables as CSV. Read the `reliability` column first: driver
importances are only meaningful where it says good or fair. `daily` runs inventory, metrics and drivers in turn.

## Electricity prices and time-of-use tariffs

```powershell
.venv\Scripts\python -m energy_analyst tariffs          # EIA state prices + OpenEI utility tariffs per site
```

Needs free keys in `.env`: `EIA_API_KEY` ([register](https://www.eia.gov/opendata/register.php)) and
`OPENEI_API_KEY` ([register](https://openei.org/services/api/signup/)). Without the OpenEI key, NREL's `DEMO_KEY` is
used, which allows only about 15 sites an hour. Only state codes and site ZIP codes (or city and state) are sent.
Output: `<ENERGY_OUTPUT_DIR>\tariffs\<date>\Electricity_Prices_<date>.xlsx` (Sites, Tariffs, EIA State Prices).

Engineers confirm or correct a site's meters and flow in `config/site_variables.toml`; the next run uses them.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

## Configuration

- `config/regions.toml`: state to region. A state not listed is reported as Unassigned, never guessed.
- `config/site_variables.toml`: engineer-confirmed energy meters (summed) and flow per site.
- `config/site_locations.toml`: ZIP or city for sites whose WIMS LOCATION has none (for the tariff lookup).
- `config/sites.toml`: non-plant databases to exclude, database names whose state code is ambiguous, and confirmed state overrides.

## Data handling

- Only `SELECT` statements are sent to WIMS, with a read-only account and `ApplicationIntent=ReadOnly`.
- Credentials live in `.env` and a password file outside the repository. Neither is committed.
- WIMS data and outputs are written outside the repository, and `.gitignore` blocks CSV/Excel files in it.

See [docs/METHOD.md](docs/METHOD.md) for the classification and eligibility rules.
