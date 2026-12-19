"""Run good and deliberately bad queries to create a real job history.

On BigQuery the jobs land in INFORMATION_SCHEMA.JOBS_BY_PROJECT, which is what the cost
optimizer agent analyses. Every job is labelled (component=workload, quality=good|bad,
pattern=...) so the history can be filtered and so tests can check what the agent finds
against what was planted.

On Postgres the same queries run after transpiling with sqlglot. They are written to
transpile cleanly (no BigQuery-only time functions).

Usage:
    uv run python data/workload.py                     # BACKEND env var, default postgres
    uv run python data/workload.py --backend bigquery
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

import seed  # data/seed.py: same "last month" window as the seeded data

# Hard ceiling per BigQuery job. The whole dataset is a few tens of MB, so 1 GB can only
# be hit by a bug, and then the job fails instead of billing.
MAX_BYTES_BILLED = 1_000_000_000


@dataclass(frozen=True)
class WorkloadQuery:
    name: str
    quality: str  # "good" | "bad"
    pattern: str  # what the cost optimizer should detect, or what makes it good
    sql: str  # BigQuery dialect
    repeat: int = 1  # bad queries run several times so they dominate the history


# SQL templates: {start}, {end}, {week_start}, {month} are filled by build_queries().
_TEMPLATES: list[WorkloadQuery] = [
    # ---- deliberately bad -------------------------------------------------------------
    WorkloadQuery(
        "raw_select_star",
        "bad",
        "select_star",
        # LIMIT does not reduce bytes scanned in BigQuery: every column is still read.
        "SELECT * FROM voltgrid.sessions_raw LIMIT 100",
        repeat=3,
    ),
    WorkloadQuery(
        "raw_month_energy",
        "bad",
        "unpartitioned_table",
        # The date filter cannot prune anything: sessions_raw has no partitions.
        """SELECT station_id, SUM(energy_kwh) AS kwh
           FROM voltgrid.sessions_raw
           WHERE started_at >= TIMESTAMP '{start}'
             AND started_at < TIMESTAMP '{end}'
           GROUP BY station_id""",
        repeat=4,
    ),
    WorkloadQuery(
        "failed_by_station_all_time",
        "bad",
        "missing_partition_filter",
        # Partitioned table, but no filter on started_at: full scan of all partitions.
        """SELECT station_id, COUNT(*) AS failed
           FROM voltgrid.sessions
           WHERE status = 'failed'
           GROUP BY station_id""",
        repeat=3,
    ),
    WorkloadQuery(
        "month_by_formatted_date",
        "bad",
        "function_on_partition_column",
        # Wrapping the partition column in a function defeats partition pruning.
        """SELECT station_id, SUM(amount_eur) AS revenue
           FROM voltgrid.sessions
           WHERE FORMAT_TIMESTAMP('%Y-%m', started_at) = '{month}'
           GROUP BY station_id""",
        repeat=2,
    ),
    WorkloadQuery(
        "raw_errors_join_star",
        "bad",
        "select_star",
        """SELECT *
           FROM voltgrid.sessions_raw AS s
           JOIN voltgrid.errors AS e ON e.session_id = s.session_id""",
        repeat=2,
    ),
    # ---- good -------------------------------------------------------------------------
    WorkloadQuery(
        "month_energy_pruned",
        "good",
        "partition_filter_and_columns",
        """SELECT station_id, SUM(energy_kwh) AS kwh
           FROM voltgrid.sessions
           WHERE started_at >= TIMESTAMP '{start}'
             AND started_at < TIMESTAMP '{end}'
           GROUP BY station_id""",
    ),
    WorkloadQuery(
        "one_station_week",
        "good",
        "partition_and_cluster_filter",
        """SELECT session_id, started_at, energy_kwh, status
           FROM voltgrid.sessions
           WHERE station_id = 'ST-LYO-001'
             AND started_at >= TIMESTAMP '{week_start}'
             AND started_at < TIMESTAMP '{end}'""",
    ),
    WorkloadQuery(
        "stations_lookup",
        "good",
        "small_dimension_table",
        "SELECT station_id, name, city FROM voltgrid.stations WHERE NOT is_test",
    ),
]


def build_queries(month_start: date, month_end: date) -> list[WorkloadQuery]:
    """Fill the templates for one calendar month, the same "last month" the seed covers."""

    def ts(d: date) -> str:
        # Explicit Paris offset (+01:00 or +02:00 with DST), readable by both engines.
        return datetime.combine(d, datetime.min.time(), tzinfo=seed.PARIS).isoformat(sep=" ")

    values = {
        "start": ts(month_start),
        "end": ts(month_end),
        "week_start": ts(month_end - timedelta(days=7)),
        "month": f"{month_start:%Y-%m}",
    }
    return [replace(q, sql=q.sql.format(**values)) for q in _TEMPLATES]


QUERIES = build_queries(*seed.last_month())


def run_bigquery(project: str, dataset: str, location: str) -> None:
    from google.cloud import bigquery

    client = bigquery.Client(project=project, location=location)
    for q in QUERIES:
        sql = q.sql.replace("voltgrid.", f"{dataset}.")
        for i in range(q.repeat):
            config = bigquery.QueryJobConfig(
                labels={
                    "app": "voltgrid",
                    "component": "workload",
                    "quality": q.quality,
                    "pattern": q.pattern,
                },
                maximum_bytes_billed=MAX_BYTES_BILLED,
                # Without this, repeats are served from cache and bill 0 bytes,
                # which would hide exactly the cost we want the optimizer to see.
                use_query_cache=False,
            )
            job = client.query(sql, job_config=config)
            rows = job.result()
            print(
                f"  {q.quality:4} {q.name:28} run {i + 1}/{q.repeat}  "
                f"billed={job.total_bytes_billed or 0:>12,} B  rows={rows.total_rows}"
            )


def run_postgres(dsn: str) -> None:
    import psycopg
    import sqlglot

    with psycopg.connect(dsn) as conn:
        for q in QUERIES:
            sql = sqlglot.transpile(q.sql, read="bigquery", write="postgres")[0]
            for i in range(q.repeat):
                start = time.perf_counter()
                rows = conn.execute(sql).fetchall()
                ms = (time.perf_counter() - start) * 1000
                print(
                    f"  {q.quality:4} {q.name:28} run {i + 1}/{q.repeat}  "
                    f"{ms:8.1f} ms  rows={len(rows)}"
                )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--backend", default=os.getenv("BACKEND", "postgres"), choices=["postgres", "bigquery"]
    )
    args = parser.parse_args()

    print(f"Running workload on {args.backend}...")
    if args.backend == "postgres":
        run_postgres(
            os.getenv("DATABASE_URL", "postgresql://voltgrid:voltgrid@localhost:5432/voltgrid")
        )
    else:
        project = os.getenv("GOOGLE_CLOUD_PROJECT")
        if not project:
            sys.exit("GOOGLE_CLOUD_PROJECT is not set")
        run_bigquery(project, os.getenv("BQ_DATASET", "voltgrid"), os.getenv("BQ_LOCATION", "EU"))
    print("Done.")


if __name__ == "__main__":
    main()
