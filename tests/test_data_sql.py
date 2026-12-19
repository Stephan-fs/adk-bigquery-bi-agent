"""Static checks on metrics.yaml and the workload queries. Offline, no database."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import seed
import sqlglot
import workload
import yaml
from sqlglot import exp

METRICS_PATH = Path(__file__).resolve().parents[1] / "data" / "metrics.yaml"
REQUIRED_METRICS = {
    "utilization_rate",
    "revenue_per_kwh",
    "failed_session",
    "lost_revenue",
    "peak_vs_offpeak",
}

# Literal values used to replace @parameters before parsing, per dialect: "last month",
# the same rolling period the seed always covers.
PERIOD_START, PERIOD_END = seed.last_month()
PARAM_LITERALS = {
    "bigquery": {
        "@period_start": f"TIMESTAMP('{PERIOD_START}', 'Europe/Paris')",
        "@period_end": f"TIMESTAMP('{PERIOD_END}', 'Europe/Paris')",
    },
    "postgres": {
        "@period_start": f"TIMESTAMPTZ '{PERIOD_START} 00:00 Europe/Paris'",
        "@period_end": f"TIMESTAMPTZ '{PERIOD_END} 00:00 Europe/Paris'",
    },
}


def bind(sql: str, dialect: str) -> str:
    for name, literal in PARAM_LITERALS[dialect].items():
        sql = sql.replace(name, literal)
    return sql


METRICS = yaml.safe_load(METRICS_PATH.read_text(encoding="utf-8"))["metrics"]


def test_all_required_metrics_defined() -> None:
    assert {m["name"] for m in METRICS} == REQUIRED_METRICS


@pytest.mark.parametrize("metric", METRICS, ids=lambda m: m["name"])
def test_metric_has_definition_fields(metric: dict) -> None:
    for field in ("label", "description", "formula", "unit", "reference_sql"):
        assert metric.get(field), f"{metric['name']} missing {field}"
    assert set(metric["reference_sql"]) == {"bigquery", "postgres"}


@pytest.mark.parametrize("dialect", ["bigquery", "postgres"])
@pytest.mark.parametrize("metric", METRICS, ids=lambda m: m["name"])
def test_metric_sql_is_one_select_in_its_dialect(metric: dict, dialect: str) -> None:
    sql = bind(metric["reference_sql"][dialect], dialect)
    assert "@" not in sql, "unbound parameter"
    statements = sqlglot.parse(sql, read=dialect)
    assert len(statements) == 1
    assert isinstance(statements[0], exp.Select)


@pytest.mark.parametrize("dialect", ["bigquery", "postgres"])
@pytest.mark.parametrize("metric", METRICS, ids=lambda m: m["name"])
def test_metric_sql_follows_global_rules(metric: dict, dialect: str) -> None:
    sql = metric["reference_sql"][dialect]
    tables = {
        t.name for t in sqlglot.parse_one(bind(sql, dialect), read=dialect).find_all(exp.Table)
    }
    if "sessions" in tables:
        assert "started_at" in sql, "sessions must be filtered on started_at"
    # Per-session metrics are exempt from the test-station rule; aggregates are not.
    if metric["grain"] != "session":
        assert "is_test" in sql


@pytest.mark.parametrize("q", workload.QUERIES, ids=lambda q: q.name)
def test_workload_query_parses_and_transpiles(q: workload.WorkloadQuery) -> None:
    assert isinstance(sqlglot.parse_one(q.sql, read="bigquery"), exp.Select)
    pg = sqlglot.transpile(q.sql, read="bigquery", write="postgres")[0]
    assert isinstance(sqlglot.parse_one(pg, read="postgres"), exp.Select)


@pytest.mark.parametrize("q", workload.QUERIES, ids=lambda q: q.name)
def test_workload_labels_are_valid_bigquery_labels(q: workload.WorkloadQuery) -> None:
    # BigQuery label values: lowercase letters, digits, '_' or '-', at most 63 chars.
    for value in (q.quality, q.pattern):
        assert re.fullmatch(r"[a-z0-9_-]{1,63}", value)


def test_workload_has_both_good_and_bad_queries() -> None:
    assert {q.quality for q in workload.QUERIES} == {"good", "bad"}
