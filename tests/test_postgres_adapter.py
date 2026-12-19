"""Postgres adapter against the real local database (`make db && make seed`).

Skipped when Postgres is not reachable. Also proves the database-side layer of defense:
a write that somehow got past the validator still fails in the read-only transaction.
"""

from __future__ import annotations

import os

import pytest

from bi_assistant.db import DEFAULT_DSN
from bi_assistant.db.postgres import PostgresBackend
from bi_assistant.guardrails.cost_guard import CostLimits
from bi_assistant.tools.query_tool import run_query

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def pg() -> PostgresBackend:
    psycopg = pytest.importorskip("psycopg")
    dsn = os.getenv("DATABASE_URL", DEFAULT_DSN)
    try:
        psycopg.connect(dsn, connect_timeout=3).close()
    except psycopg.OperationalError as e:
        pytest.skip(f"Postgres not reachable at DATABASE_URL: {e}")
    backend = PostgresBackend(dsn)
    if not any(t.name == "sessions" for t in backend.table_info()):
        pytest.skip("database not seeded; run `make seed`")
    return backend


def run(pg: PostgresBackend, sql: str):
    return pg.execute(sql, max_rows=5, timeout_s=5, max_bytes_billed=0, labels={})


def test_execute_respects_max_rows(pg: PostgresBackend) -> None:
    r = run(pg, "SELECT session_id FROM voltgrid.sessions")
    assert len(r.rows) == 5 and r.truncated and r.columns == ["session_id"]


def test_transaction_is_read_only(pg: PostgresBackend) -> None:
    with pytest.raises(Exception, match="read-only"):
        run(pg, "DELETE FROM voltgrid.stations")


def test_statement_timeout(pg: PostgresBackend) -> None:
    with pytest.raises(Exception, match="statement timeout"):
        pg.execute("SELECT pg_sleep(2)", max_rows=1, timeout_s=0.2, max_bytes_billed=0, labels={})


def test_estimate_is_size_of_scanned_tables(pg: PostgresBackend) -> None:
    raw = pg.estimate_bytes("SELECT station_id FROM voltgrid.sessions_raw")
    small = pg.estimate_bytes("SELECT city FROM voltgrid.stations")
    assert raw is not None and small is not None and raw > 1_000_000 > small


def test_table_info_reports_index_on_sessions_only(pg: PostgresBackend) -> None:
    info = {t.name: t for t in pg.table_info()}
    assert info["sessions"].cluster_columns == ["station_id", "started_at"]
    assert info["sessions_raw"].cluster_columns == []
    assert info["sessions"].num_rows > 0


def test_full_pipeline_on_postgres(pg: PostgresBackend) -> None:
    out = run_query(
        "SELECT city, COUNT(*) AS n FROM voltgrid.stations WHERE NOT is_test GROUP BY city",
        role="operations",
        backend=pg,
        limits=CostLimits(),
        request_id="pg-test",
    )
    assert out.status == "ok" and out.row_count > 0 and out.estimated_bytes


def test_recent_jobs_reads_pg_stat_statements(pg: PostgresBackend) -> None:
    pg.execute("SELECT station_id FROM voltgrid.stations", max_rows=1, timeout_s=5,
               max_bytes_billed=0, labels={})  # fmt: skip
    jobs = pg.recent_jobs(days=7, limit=50)
    assert jobs and all("voltgrid." in j.query for j in jobs)


def test_session_time_zone_is_paris(pg: PostgresBackend) -> None:
    # A zone-less literal means Paris time, and EXTRACT(HOUR) is the local hour:
    # noon UTC on 1 Nov is 13:00 in Paris (CET, UTC+1).
    r = run(
        pg,
        "SELECT EXTRACT(HOUR FROM TIMESTAMPTZ '2026-11-01 12:00:00+00') AS h, "
        "CAST(TIMESTAMP '2026-11-01 00:00:00' AS TIMESTAMPTZ) = "
        "TIMESTAMPTZ '2026-10-31 23:00:00+00' AS literal_is_paris",
    )
    assert r.rows == [{"h": 13, "literal_is_paris": True}]
