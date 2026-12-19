"""Real BigQuery checks. Manual only: `make test-bq` (needs ADC, GOOGLE_CLOUD_PROJECT and
`make seed BACKEND=bigquery`). Excluded from the default run and from CI by the
`-m "not bigquery"` default in pyproject.toml. Every query here is a dry run or a tiny
query on the small `stations` table, so a full run bills well under 100 MB.
"""

from __future__ import annotations

import os

import pytest
import seed
from google.api_core.exceptions import Forbidden
from google.cloud import bigquery
from test_data_sql import METRICS, bind

from bi_assistant.db.bigquery import BigQueryBackend
from bi_assistant.guardrails.cost_guard import CostLimits
from bi_assistant.tools.query_tool import run_query

pytestmark = pytest.mark.bigquery


@pytest.fixture(scope="module")
def bq() -> BigQueryBackend:
    project = os.getenv("GOOGLE_CLOUD_PROJECT")
    if not project:
        pytest.skip("GOOGLE_CLOUD_PROJECT is not set")
    return BigQueryBackend(
        project,
        os.getenv("BQ_LOCATION", "EU"),
        impersonate=os.getenv("BQ_IMPERSONATE_SERVICE_ACCOUNT") or None,
    )


@pytest.mark.parametrize("metric", METRICS, ids=lambda m: m["name"])
def test_metric_sql_dry_runs(bq: BigQueryBackend, metric: dict) -> None:
    estimate = bq.estimate_bytes(bind(metric["reference_sql"]["bigquery"], "bigquery"))
    assert estimate is not None and estimate > 0


def test_partition_pruning_is_real(bq: BigQueryBackend) -> None:
    start, end = seed.last_month()
    month = (
        f"SELECT station_id FROM voltgrid.{{t}} WHERE started_at >= TIMESTAMP('{start}') "
        f"AND started_at < TIMESTAMP('{end}')"
    )
    pruned = bq.estimate_bytes(month.format(t="sessions"))
    full = bq.estimate_bytes(month.format(t="sessions_raw"))
    assert pruned is not None and full is not None and pruned < full


def test_pipeline_runs_with_labels(bq: BigQueryBackend) -> None:
    out = run_query(
        "SELECT city, COUNT(*) AS n FROM voltgrid.stations WHERE NOT is_test GROUP BY city",
        role="operations",
        backend=bq,
        limits=CostLimits(),
        request_id="bq-integration",
    )
    assert out.status == "ok" and out.row_count > 0


def test_byte_cap_stops_the_job(bq: BigQueryBackend) -> None:
    # 1 byte cap: BigQuery must refuse rather than bill.
    with pytest.raises(Exception, match="(?i)bytes billed"):
        bq.execute(
            "SELECT station_id FROM voltgrid.sessions_raw",
            max_rows=1,
            timeout_s=30,
            max_bytes_billed=1,
            labels={"app": "voltgrid", "component": "test"},
        )


def test_jobs_history_and_tables(bq: BigQueryBackend) -> None:
    tables = {t.name: t for t in bq.table_info()}
    assert tables["sessions"].partition_column == "started_at"
    assert tables["sessions"].cluster_columns == ["station_id"]
    assert tables["sessions_raw"].partition_column is None
    jobs = bq.recent_jobs(days=7, limit=20)
    assert any(j.labels.get("component") == "workload" for j in jobs), "run `make workload`"


def test_service_account_cannot_write(bq: BigQueryBackend) -> None:
    # The outer guardrail: even SQL that bypasses the validator cannot change data,
    # because the service account only has dataViewer on the dataset (docs/IAM.md).
    if not os.getenv("BQ_IMPERSONATE_SERVICE_ACCOUNT"):
        pytest.skip("runs as the developer's own login; set BQ_IMPERSONATE_SERVICE_ACCOUNT")
    # Forbidden (HTTP 403) from BigQuery itself: a failure to get the token would be a
    # different exception and must not count as "write denied".
    with pytest.raises(Forbidden, match="(?i)permission|access denied"):
        bq.client.query(
            "CREATE TABLE voltgrid.should_not_exist AS SELECT 1 AS x",
            job_config=bigquery.QueryJobConfig(maximum_bytes_billed=10_000_000),
        ).result()


def test_session_time_zone_is_paris(bq: BigQueryBackend) -> None:
    r = bq.execute(
        "SELECT EXTRACT(HOUR FROM TIMESTAMP '2026-11-01 12:00:00+00') AS h, "
        "TIMESTAMP '2026-11-01 00:00:00' = TIMESTAMP '2026-10-31 23:00:00+00' AS literal_is_paris",
        max_rows=1,
        timeout_s=30,
        max_bytes_billed=10_000_000,
        labels={"app": "voltgrid", "component": "test"},
    )
    assert r.rows == [{"h": 13, "literal_is_paris": True}]
