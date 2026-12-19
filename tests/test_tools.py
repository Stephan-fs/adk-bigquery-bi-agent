"""metrics_tool, schema_tool and the cost optimizer's pattern detection."""

from __future__ import annotations

import pytest
import workload

from bi_assistant.db.base import TableInfo
from bi_assistant.tools.jobs_tool import detect_patterns
from bi_assistant.tools.metrics_tool import get_metric_definition, list_metrics
from bi_assistant.tools.schema_tool import describe_schema

# ---------------------------------------------------------------- metrics_tool


def test_list_metrics() -> None:
    names = {m["name"] for m in list_metrics()}
    assert {"utilization_rate", "lost_revenue", "peak_vs_offpeak"} <= names


@pytest.mark.parametrize("dialect", ["bigquery", "postgres"])
def test_metric_definition_is_dialect_specific(dialect: str) -> None:
    d = get_metric_definition("utilization_rate", dialect)
    assert d["defined"] and d["formula"] and d["global_rules"]
    marker = "TIMESTAMP_DIFF" if dialect == "bigquery" else "EXTRACT(EPOCH"
    assert marker in d["reference_sql"]


def test_metric_name_is_normalised() -> None:
    assert get_metric_definition("  Lost_Revenue ", "bigquery")["defined"]


def test_unknown_metric_asks_instead_of_inventing() -> None:
    d = get_metric_definition("customer_lifetime_value", "bigquery")
    assert d["defined"] is False
    assert "clarifying question" in d["message"]
    assert "utilization_rate" in d["available"]


# ---------------------------------------------------------------- schema_tool


def test_schema_tool_shows_only_allowed_columns_with_notes() -> None:
    ops = describe_schema("operations")["tables"]
    assert "tariffs" not in ops and "amount_eur" not in ops["sessions"]["columns"]
    assert any("untrusted" in n for n in ops["errors"]["notes"])
    assert any("is_test" in n for n in ops["stations"]["notes"])


# ---------------------------------------------------------------- jobs_tool

# Table layout as BigQuery reports it after `make seed` (see data/schema.sql).
BQ_TABLES = {
    "sessions": TableInfo("sessions", 105_909, 12_000_000, "started_at", ["station_id"]),
    "sessions_raw": TableInfo("sessions_raw", 105_909, 12_000_000),
    "errors": TableInfo("errors", 5_562, 1_100_000),
    "stations": TableInfo("stations", 57, 6_000),
}


@pytest.mark.parametrize("q", workload.QUERIES, ids=lambda q: q.name)
def test_planted_workload_patterns_are_found(q: workload.WorkloadQuery) -> None:
    found = {f.pattern for f in detect_patterns(q.sql, BQ_TABLES, "bigquery")}
    if q.quality == "good":
        assert found == set()
    else:
        assert q.pattern in found


def test_unpartitioned_recommendation_has_partition_and_cluster_ddl() -> None:
    sql = next(q.sql for q in workload.QUERIES if q.name == "raw_month_energy")
    (rec,) = detect_patterns(sql, BQ_TABLES, "bigquery")
    assert rec.severity == "high" and rec.ddl
    assert "PARTITION BY DATE(started_at)" in rec.ddl
    assert "CLUSTER BY station_id" in rec.ddl


def test_small_tables_get_no_layout_advice() -> None:
    assert detect_patterns("SELECT city FROM voltgrid.stations", BQ_TABLES, "bigquery") == []


def test_unparseable_history_entry_is_skipped() -> None:
    assert detect_patterns("SELEC garbage FRM", BQ_TABLES, "bigquery") == []
