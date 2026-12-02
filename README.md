# Process Energy Analyst

Decision-support tool for process and energy engineers. It reads Hach WIMS data (read-only), works out which
plants have usable energy data, calculates normalized metrics such as kWh/MG, and will provide seasonal,
wet-weather, driver and regional views.

It does not control anything. Findings need review by qualified staff before anyone acts on them.

## Status

| Phase | State |
|---|---|
| 1. Inventory of all accessible WIMS databases and kWh/MG eligibility | **Done** (`python -m energy_analyst inventory`) |
| 2. Pilot ingestion and daily kWh/MG for confirmed sites, seasonal baseline, wet-weather flags | Next |
| 3. Driver analysis (time-based holdout, SHAP), framed as association, not cause | Planned |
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

- `WIMS_Energy_Inventory_<date>.xlsx`: Notes, Region Summary, Sites, Energy / Flow / Context Variables
- the same tables as CSV, plus `manifest.json` (run time, counts, errors)

Rerunning for the same date replaces that folder.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

## Configuration

- `config/regions.toml`: state to region. A state not listed is reported as Unassigned, never guessed.
- `config/sites.toml`: non-plant databases to exclude, database names whose state code is ambiguous, and confirmed state overrides.

## Data handling

- Only `SELECT` statements are sent to WIMS, with a read-only account and `ApplicationIntent=ReadOnly`.
- Credentials live in `.env` and a password file outside the repository. Neither is committed.
- WIMS data and outputs are written outside the repository, and `.gitignore` blocks CSV/Excel files in it.

See [docs/METHOD.md](docs/METHOD.md) for the classification and eligibility rules.
