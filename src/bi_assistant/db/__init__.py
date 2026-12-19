"""Backend selection from the environment: BACKEND=postgres (default) or bigquery."""

from __future__ import annotations

import os

from bi_assistant.db.base import Backend

DEFAULT_DSN = "postgresql://voltgrid:voltgrid@localhost:5432/voltgrid"


def get_backend() -> Backend:
    backend = os.getenv("BACKEND", "postgres")
    # Adapters are imported lazily so Postgres mode never imports the BigQuery client.
    if backend == "postgres":
        from bi_assistant.db.postgres import PostgresBackend

        return PostgresBackend(os.getenv("DATABASE_URL", DEFAULT_DSN))
    if backend == "bigquery":
        from bi_assistant.db.bigquery import BigQueryBackend

        project = os.getenv("GOOGLE_CLOUD_PROJECT")
        if not project:
            raise RuntimeError("BACKEND=bigquery needs GOOGLE_CLOUD_PROJECT")
        return BigQueryBackend(
            project,
            os.getenv("BQ_LOCATION", "EU"),
            impersonate=os.getenv("BQ_IMPERSONATE_SERVICE_ACCOUNT") or None,
        )
    raise RuntimeError(f"unknown BACKEND {backend!r}; expected postgres or bigquery")
