"""Where the shared data files live, and the table catalog parsed from schema.sql.

schema.sql is the single source of truth for table and column names. The role
allow-lists, the schema tool and the SQL validator all read it from here, so a column
added to the schema cannot be silently missing from one of them.
"""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path

import sqlglot
from sqlglot import exp

# Every analytics query is written against this dataset name (`voltgrid.sessions`). It is
# also the Postgres schema name, so the same SQL text works on both backends.
DATASET = "voltgrid"

# Business time. Timestamps are stored in UTC, but every query runs with this as the
# session time zone, so a literal without a zone (TIMESTAMP '2026-11-01'), DATE(ts) and
# EXTRACT(HOUR ...) mean Paris time on both engines, as the business means them.
BUSINESS_TIMEZONE = "Europe/Paris"

# src/bi_assistant/catalog.py -> repo root is three levels up. VOLTGRID_DATA_DIR overrides
# it for installs where data/ is copied elsewhere (e.g. the Docker image).
DATA_DIR = Path(os.getenv("VOLTGRID_DATA_DIR", Path(__file__).resolve().parents[2] / "data"))


@cache
def table_columns() -> dict[str, dict[str, str]]:
    """{table: {column: BigQuery type}} for every table in data/schema.sql, in order."""
    ddl = (DATA_DIR / "schema.sql").read_text(encoding="utf-8").replace("{dataset}", DATASET)
    tables: dict[str, dict[str, str]] = {}
    for statement in sqlglot.parse(ddl, read="bigquery"):
        if not isinstance(statement, exp.Create):
            continue
        schema = statement.this  # exp.Schema: the table plus its column definitions
        name = schema.this.name
        tables[name] = {
            col.name: col.args["kind"].sql("bigquery")
            for col in schema.expressions
            if isinstance(col, exp.ColumnDef)
        }
    return tables
