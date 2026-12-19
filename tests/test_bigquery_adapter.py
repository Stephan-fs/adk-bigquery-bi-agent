"""BigQuery adapter with a mocked client: checks the job configs it sends. Offline."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from google.cloud import bigquery

from bi_assistant.db.bigquery import BigQueryBackend, region_qualifier


def backend_with(client: MagicMock) -> BigQueryBackend:
    return BigQueryBackend("demo-project", "EU", client=client)


def sent_config(client: MagicMock) -> bigquery.QueryJobConfig:
    return client.query.call_args.kwargs["job_config"]


def test_dry_run_config() -> None:
    client = MagicMock()
    client.query.return_value.total_bytes_processed = 1234
    assert backend_with(client).estimate_bytes("SELECT 1") == 1234
    config = sent_config(client)
    assert config.dry_run is True and config.use_query_cache is False


def test_execute_sets_byte_cap_timeout_and_labels() -> None:
    client = MagicMock()
    result = client.query.return_value.result.return_value
    result.__iter__.return_value = iter([])
    result.total_rows = 0
    result.schema = []
    backend_with(client).execute(
        "SELECT 1", max_rows=10, timeout_s=5, max_bytes_billed=999, labels={"role": "finance"}
    )
    config = sent_config(client)
    assert config.maximum_bytes_billed == 999
    assert int(config.job_timeout_ms) == 5000  # the client stores int64 fields as strings
    assert config.labels == {"role": "finance"}
    client.query.return_value.result.assert_called_once_with(max_results=10, timeout=5)


def test_jobs_query_uses_region_qualifier_and_parameters() -> None:
    client = MagicMock()
    result = client.query.return_value.result.return_value
    result.__iter__.return_value = iter([])
    result.total_rows = 0
    result.schema = []
    backend_with(client).recent_jobs(days=7, limit=5)
    sql = client.query.call_args.args[0]
    assert "`region-eu`.INFORMATION_SCHEMA.JOBS_BY_PROJECT" in sql
    assert "creation_time >=" in sql  # the view's partition column: keeps the query cheap
    params = {p.name: p.value for p in sent_config(client).query_parameters}
    assert params == {"days": 7, "limit": 5}
    assert sent_config(client).maximum_bytes_billed is not None


@pytest.mark.parametrize(("location", "expected"), [("EU", "region-eu"), ("us", "region-us")])
def test_region_qualifier(location: str, expected: str) -> None:
    assert region_qualifier(location) == expected


def test_region_qualifier_rejects_injection() -> None:
    with pytest.raises(ValueError):
        region_qualifier("eu`.x; --")


def test_every_job_runs_in_paris_time() -> None:
    client = MagicMock()
    result = client.query.return_value.result.return_value
    result.__iter__.return_value = iter([])
    result.total_rows = 0
    result.schema = []
    backend = backend_with(client)
    for call in (
        lambda: backend.estimate_bytes("SELECT 1"),
        lambda: backend.execute("SELECT 1", max_rows=1, timeout_s=1, max_bytes_billed=1, labels={}),
    ):
        call()
        props = {p.key: p.value for p in sent_config(client).connection_properties}
        assert props == {"time_zone": "Europe/Paris"}
