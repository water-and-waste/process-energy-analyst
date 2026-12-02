"""Read-only access to the Hach WIMS SQL Server.

Only SELECT statements are sent. The password is read from a file and never logged or written out.
Column sets differ between WIMS databases (for example ISACTIVE or LOCATION.PATH may be absent),
so metadata is read with SELECT * and only the columns that exist are used.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import date

import pandas as pd
import pyodbc
import sqlalchemy as sa

from .settings import Settings

_DB_NAME = re.compile(r"^[A-Za-z0-9_\-]+$")


def connect(settings: Settings) -> sa.Engine:
    lines = settings.password_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    password = next(line.strip() for line in lines if line.strip())
    driver = next(
        (d for d in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server") if d in pyodbc.drivers()),
        None,
    )
    if driver is None:
        raise RuntimeError("Install Microsoft ODBC Driver 17 or 18 for SQL Server.")
    conn = (
        f"DRIVER={{{driver}}};SERVER={settings.server};UID={settings.user};PWD={password};"
        "Encrypt=yes;TrustServerCertificate=yes;Connection Timeout=15;ApplicationIntent=ReadOnly;"
    )
    return sa.create_engine("mssql+pyodbc:///?odbc_connect=" + urllib.parse.quote_plus(conn))


def _q(db: str) -> str:
    """Bracket-quote a database name after checking it is a plain identifier."""
    if not _DB_NAME.match(db):
        raise ValueError(f"Unexpected database name: {db!r}")
    return f"[{db}]"


def list_databases(engine: sa.Engine) -> pd.DataFrame:
    return pd.read_sql(
        "SELECT name AS database_name, HAS_DBACCESS(name) AS has_access, state_desc FROM sys.databases ORDER BY name",
        engine,
    )


def read_vardesc(engine: sa.Engine, db: str) -> pd.DataFrame:
    return pd.read_sql(f"SELECT * FROM {_q(db)}.dbo.VARDESC", engine)


def read_locations(engine: sa.Engine, db: str) -> pd.DataFrame:
    return pd.read_sql(f"SELECT * FROM {_q(db)}.dbo.LOCATION", engine)


def _id_list(varids) -> str:
    return ",".join(str(int(v)) for v in sorted(set(varids)))


def coverage(engine: sa.Engine, db: str, varids, as_of: date, chunk: int = 500) -> pd.DataFrame:
    """Daily-table reading counts and date ranges for the given VarIDs (non-null numeric values only)."""
    cols = ["VARID", "n_total", "first_date", "last_date", "n_365", "distinct_365", "min_365", "max_365", "mean_365"]
    ids = sorted(set(int(v) for v in varids))
    if not ids:
        return pd.DataFrame(columns=cols)
    frames = []
    for i in range(0, len(ids), chunk):
        sql = f"""
            SELECT VARID,
                   COUNT(*) AS n_total, MIN(DATESTAMP) AS first_date, MAX(DATESTAMP) AS last_date,
                   SUM(CASE WHEN DATESTAMP >= DATEADD(day, -365, ?) THEN 1 ELSE 0 END) AS n_365,
                   COUNT(DISTINCT CASE WHEN DATESTAMP >= DATEADD(day, -365, ?) THEN CURVALUE END) AS distinct_365,
                   MIN(CASE WHEN DATESTAMP >= DATEADD(day, -365, ?) THEN CURVALUE END) AS min_365,
                   MAX(CASE WHEN DATESTAMP >= DATEADD(day, -365, ?) THEN CURVALUE END) AS max_365,
                   AVG(CASE WHEN DATESTAMP >= DATEADD(day, -365, ?) THEN CAST(CURVALUE AS float) END) AS mean_365
            FROM {_q(db)}.dbo.DATATBL
            WHERE VARID IN ({_id_list(ids[i:i + chunk])}) AND CURVALUE IS NOT NULL AND DATESTAMP < DATEADD(day, 1, ?)
            GROUP BY VARID"""
        frames.append(pd.read_sql(sql, engine, params=tuple([as_of] * 6)))
    out = pd.concat(frames, ignore_index=True)
    out["first_date"] = pd.to_datetime(out["first_date"])
    out["last_date"] = pd.to_datetime(out["last_date"])
    return out


def daily_values(engine: sa.Engine, db: str, varids, start: date, end: date) -> pd.DataFrame:
    """Daily-table values for VarIDs in [start, end]. Columns: VARID, date, value."""
    ids = sorted(set(int(v) for v in varids))
    if not ids:
        return pd.DataFrame(columns=["VARID", "date", "value"])
    sql = f"""
        SELECT VARID, DATESTAMP AS date, CURVALUE AS value
        FROM {_q(db)}.dbo.DATATBL
        WHERE VARID IN ({_id_list(ids)}) AND CURVALUE IS NOT NULL AND DATESTAMP >= ? AND DATESTAMP < DATEADD(day, 1, ?)"""
    df = pd.read_sql(sql, engine, params=(start, end))
    df["date"] = pd.to_datetime(df["date"]).dt.normalize()
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df
