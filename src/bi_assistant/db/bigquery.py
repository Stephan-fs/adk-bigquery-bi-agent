"""BigQuery adapter (primary backend).

Uses Application Default Credentials: no key file is read or stored by this code.
Every job carries `maximum_bytes_billed`, a timeout and labels; dry runs are free.
"""

from __future__ import annotations

import re
import time
from typing import Any

from google.cloud import bigquery
from google.cloud.bigquery.query import ConnectionProperty

from bi_assistant.catalog import BUSINESS_TIMEZONE, DATASET
from bi_assistant.db.base import Backend, JobStat, QueryResult, TableInfo

# Byte cap for the adapter's own metadata queries (job history, table list).
# INFORMATION_SCHEMA queries bill a 10 MB minimum, so the cap must sit above that.
METADATA_MAX_BYTES = 200_000_000

# Session time zone for every job (checked against BigQuery: with it, TIMESTAMP
# '2026-11-01 00:00:00' is Paris midnight and EXTRACT(HOUR ...) is the local hour).
_TIME_ZONE = [ConnectionProperty("time_zone", BUSINESS_TIMEZONE)]


def region_qualifier(location: str) -> str:
    """`EU` -> `region-eu`. JOBS_BY_PROJECT is regional and needs this qualifier.

    It ends up as a quoted identifier in SQL text (identifiers cannot be query
    parameters), so it is checked against a strict pattern first.
    """
    region = f"region-{location.lower()}"
    if not re.fullmatch(r"region-[a-z0-9-]+", region):
        raise ValueError(f"invalid BigQuery location {location!r}")
    return region


def _credentials(impersonate: str | None) -> Any:
    """ADC as is, or short-lived tokens for a service account minted from ADC.

    Locally, ADC is the developer's own login, which can write to the dataset. With
    `impersonate` set, every agent query runs as the read-only service account instead,
    so the least-privilege roles in docs/IAM.md are what is actually tested. No key file:
    the developer only needs roles/iam.serviceAccountTokenCreator on that account.
    On Cloud Run, ADC already is the service account and this stays None.
    """
    if not impersonate:
        return None  # the client then loads ADC itself
    import google.auth
    from google.auth import impersonated_credentials

    source, _ = google.auth.default()
    return impersonated_credentials.Credentials(
        source_credentials=source,
        target_principal=impersonate,
        target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
        lifetime=3600,
    )


class BigQueryBackend(Backend):
    name = "bigquery"
    dialect = "bigquery"

    def __init__(
        self,
        project: str,
        location: str = "EU",
        client: bigquery.Client | None = None,
        impersonate: str | None = None,
    ) -> None:
        self.project = project
        self.location = location
        # `client` is injectable so unit tests can check job configs without GCP.
        self.client = client or bigquery.Client(
            project=project, location=location, credentials=_credentials(impersonate)
        )

    def estimate_bytes(self, sql: str) -> int | None:
        config = bigquery.QueryJobConfig(
            dry_run=True, use_query_cache=False, connection_properties=_TIME_ZONE
        )
        job = self.client.query(sql, job_config=config)
        return job.total_bytes_processed

    def execute(
        self,
        sql: str,
        *,
        max_rows: int,
        timeout_s: float,
        max_bytes_billed: int,
        labels: dict[str, str],
        params: list[bigquery.ScalarQueryParameter] | None = None,
    ) -> QueryResult:
        config = bigquery.QueryJobConfig(
            maximum_bytes_billed=max_bytes_billed,
            labels=labels,
            job_timeout_ms=int(timeout_s * 1000),  # server side: BigQuery cancels the job
            query_parameters=params or [],
            connection_properties=_TIME_ZONE,
        )
        start = time.perf_counter()
        job = self.client.query(sql, job_config=config)
        result = job.result(max_results=max_rows, timeout=timeout_s)  # client-side wait
        rows = [dict(row.items()) for row in result]
        duration_ms = (time.perf_counter() - start) * 1000
        return QueryResult(
            columns=[f.name for f in result.schema],
            rows=rows,
            truncated=(result.total_rows or 0) > len(rows),
            duration_ms=duration_ms,
            billed_bytes=job.total_bytes_billed,
            job_id=job.job_id,
        )

    def _metadata_query(
        self, sql: str, params: list[bigquery.ScalarQueryParameter] | None = None
    ) -> list[dict[str, Any]]:
        return self.execute(
            sql,
            max_rows=1000,
            timeout_s=60,
            max_bytes_billed=METADATA_MAX_BYTES,
            labels={"app": "voltgrid", "component": "cost_optimizer"},
            params=params,
        ).rows

    def recent_jobs(self, *, days: int, limit: int) -> list[JobStat]:
        # JOBS_BY_PROJECT lists every user's jobs in the project; it needs the
        # bigquery.jobs.listAll permission (see docs/IAM.md). creation_time is the
        # view's partitioning column, so filtering on it keeps this query cheap.
        sql = f"""
            SELECT
              query,
              COUNT(*) AS runs,
              SUM(IFNULL(total_bytes_processed, 0)) AS bytes_processed,
              SUM(IFNULL(total_bytes_billed, 0)) AS bytes_billed,
              AVG(TIMESTAMP_DIFF(end_time, start_time, MILLISECOND)) AS avg_ms,
              ANY_VALUE((SELECT value FROM UNNEST(labels) WHERE key = 'component')) AS component,
              ANY_VALUE((SELECT value FROM UNNEST(labels) WHERE key = 'pattern')) AS pattern
            FROM `{region_qualifier(self.location)}`.INFORMATION_SCHEMA.JOBS_BY_PROJECT
            WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
              AND job_type = 'QUERY'
              AND statement_type = 'SELECT'
              AND state = 'DONE'
              AND error_result IS NULL
              AND REGEXP_CONTAINS(query, r'\\b{DATASET}\\.')
              AND NOT REGEXP_CONTAINS(query, r'INFORMATION_SCHEMA')
            GROUP BY query
            ORDER BY bytes_processed DESC
            LIMIT @limit
        """
        rows = self._metadata_query(
            sql,
            [
                bigquery.ScalarQueryParameter("days", "INT64", days),
                bigquery.ScalarQueryParameter("limit", "INT64", limit),
            ],
        )
        return [
            JobStat(
                query=r["query"],
                runs=int(r["runs"]),
                bytes_processed=int(r["bytes_processed"]),
                bytes_billed=int(r["bytes_billed"]),
                avg_ms=float(r["avg_ms"] or 0),
                labels={k: r[k] for k in ("component", "pattern") if r[k]},
            )
            for r in rows
        ]

    def table_info(self) -> list[TableInfo]:
        names = self._metadata_query(
            f"SELECT table_name FROM `{self.project}.{DATASET}`.INFORMATION_SCHEMA.TABLES "
            "WHERE table_type = 'BASE TABLE' ORDER BY table_name"
        )
        infos = []
        for r in names:
            # Size, row count and layout come from table metadata (free, no query job).
            t = self.client.get_table(f"{self.project}.{DATASET}.{r['table_name']}")
            infos.append(
                TableInfo(
                    name=t.table_id,
                    num_rows=t.num_rows or 0,
                    size_bytes=t.num_bytes or 0,
                    partition_column=t.time_partitioning.field if t.time_partitioning else None,
                    cluster_columns=list(t.clustering_fields or []),
                )
            )
        return infos
