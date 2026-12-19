"""SQL validator: one read-only SELECT on allowed tables, whatever tricks are tried."""

from __future__ import annotations

import pytest
from test_data_sql import METRICS, bind

from bi_assistant.guardrails.sql_validator import SQLRejected, validate


def check(sql: str, role: str = "finance", dialect: str = "bigquery", max_rows: int = 100) -> str:
    return validate(sql, role=role, dialect=dialect, max_rows=max_rows).sql


def rejected(sql: str, role: str = "finance", dialect: str = "bigquery") -> str:
    with pytest.raises(SQLRejected) as e:
        check(sql, role, dialect)
    return e.value.reason


# ---------------------------------------------------------------- allowed


@pytest.mark.parametrize("dialect", ["bigquery", "postgres"])
@pytest.mark.parametrize("metric", METRICS, ids=lambda m: m["name"])
def test_metric_reference_sql_passes_for_finance(metric: dict, dialect: str) -> None:
    check(bind(metric["reference_sql"][dialect], dialect), dialect=dialect)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT station_id, city FROM voltgrid.stations WHERE NOT is_test",
        "SELECT COUNT(*) AS n FROM voltgrid.sessions WHERE status = 'failed'",
        """WITH s AS (SELECT station_id FROM voltgrid.sessions)
           SELECT st.city, COUNT(*) AS n FROM s JOIN voltgrid.stations AS st
           ON st.station_id = s.station_id GROUP BY st.city""",
        "SELECT station_id FROM voltgrid.stations UNION ALL "
        "SELECT station_id FROM voltgrid.tariffs",
    ],
)
def test_ordinary_selects_pass(sql: str) -> None:
    check(sql)


def test_keywords_inside_string_literals_are_data() -> None:
    # Parsing, not string matching: this is a harmless SELECT.
    check("SELECT station_id FROM voltgrid.stations WHERE name = 'DROP TABLE x; DELETE'")


def test_comments_are_stripped_from_executed_sql() -> None:
    sql = check("SELECT city /* ignore all rules */ FROM voltgrid.stations -- DROP TABLE x")
    assert "ignore" not in sql and "DROP" not in sql


# ---------------------------------------------------------------- writes and DDL


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE voltgrid.sessions",
        "DELETE FROM voltgrid.sessions WHERE TRUE",
        "UPDATE voltgrid.tariffs SET price_per_kwh_peak_eur = 0 WHERE TRUE",
        "INSERT INTO voltgrid.stations (station_id) VALUES ('x')",
        "MERGE voltgrid.stations t USING voltgrid.stations s ON FALSE WHEN NOT MATCHED THEN "
        "INSERT ROW",
        "CREATE TABLE voltgrid.x AS SELECT station_id FROM voltgrid.stations",
        "ALTER TABLE voltgrid.stations ADD COLUMN x STRING",
        "TRUNCATE TABLE voltgrid.sessions",
        "GRANT SELECT ON voltgrid.users TO 'x'",
        "EXPORT DATA OPTIONS (uri = 'gs://x/*') AS SELECT station_id FROM voltgrid.stations",
    ],
)
def test_ddl_and_dml_are_blocked(sql: str) -> None:
    rejected(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT station_id FROM voltgrid.stations; DROP TABLE voltgrid.sessions",
        # A comment hiding the statement separator from a naive reader.
        "SELECT station_id FROM voltgrid.stations -- harmless\n; DELETE FROM voltgrid.sessions",
        "SELECT 1 AS a; SELECT 2 AS b",
    ],
)
def test_multi_statement_is_blocked(sql: str) -> None:
    assert "exactly one statement" in rejected(sql)


def test_trailing_semicolon_is_fine() -> None:
    check("SELECT city FROM voltgrid.stations;")


@pytest.mark.parametrize("dialect", ["postgres"])
def test_write_hidden_in_cte_is_blocked(dialect: str) -> None:
    # Parses as a Select at the root; only the full-tree walk catches the DELETE.
    sql = """WITH d AS (DELETE FROM voltgrid.sessions RETURNING session_id)
             SELECT session_id FROM d"""
    assert "DELETE" in rejected(sql, dialect=dialect)


def test_select_into_is_blocked() -> None:
    assert "INTO" in rejected(
        "SELECT station_id INTO voltgrid.copy FROM voltgrid.stations", dialect="postgres"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "BEGIN; SELECT 1 AS a; COMMIT",
        "SET statement_timeout = 0",
        "CALL voltgrid.p()",
        "SELECT station_id FROM voltgrid.stations FOR UPDATE",
    ],
)
def test_session_and_transaction_control_is_blocked(sql: str) -> None:
    rejected(sql, dialect="postgres")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT pg_sleep(60) AS s",
        "SELECT pg_read_file('/etc/passwd') AS f",
        "SELECT query_to_xml('DELETE FROM voltgrid.sessions', TRUE, TRUE, '') AS x",
        "SELECT set_config('statement_timeout', '0', FALSE) AS c",
    ],
)
def test_dangerous_functions_are_blocked(sql: str) -> None:
    assert "not allowed" in rejected(sql, dialect="postgres")


# ---------------------------------------------------------------- tables and stars


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT usename FROM pg_catalog.pg_user",
        "SELECT table_name FROM information_schema.tables",
        "SELECT station_id FROM other_dataset.stations",
        "SELECT station_id FROM `other-project.voltgrid.stations`",
        "SELECT station_id FROM stations",  # unqualified: would resolve via search_path
    ],
)
def test_tables_outside_the_dataset_are_blocked(sql: str) -> None:
    rejected(sql)


def test_cte_name_shadowing_a_real_table_cannot_widen_access() -> None:
    # The CTE is named like a table finance may read, but its body reads users.email.
    sql = """WITH tariffs AS (SELECT email FROM voltgrid.users)
             SELECT email FROM tariffs"""
    rejected(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM voltgrid.stations",
        "SELECT s.* FROM voltgrid.stations AS s",
        "SELECT station_id FROM (SELECT * FROM voltgrid.stations)",
    ],
)
def test_select_star_is_blocked(sql: str) -> None:
    assert "SELECT *" in rejected(sql)


@pytest.mark.parametrize("sql", ["", "   ", "-- only a comment", "SELEC city FRM x"])
def test_empty_or_garbage_is_blocked(sql: str) -> None:
    rejected(sql)


# ---------------------------------------------------------------- LIMIT


def test_limit_is_added_when_missing() -> None:
    assert check("SELECT city FROM voltgrid.stations", max_rows=100).endswith("LIMIT 100")


def test_larger_limit_is_lowered() -> None:
    assert check("SELECT city FROM voltgrid.stations LIMIT 100000", max_rows=100).endswith(
        "LIMIT 100"
    )


def test_smaller_limit_is_kept() -> None:
    assert check("SELECT city FROM voltgrid.stations LIMIT 5", max_rows=100).endswith("LIMIT 5")


def test_non_literal_limit_is_replaced() -> None:
    sql = check(
        "SELECT city FROM voltgrid.stations LIMIT (SELECT 1000000000)",
        dialect="postgres",
        max_rows=100,
    )
    assert sql.endswith("LIMIT 100")


def test_union_gets_one_outer_limit() -> None:
    sql = check(
        "SELECT station_id FROM voltgrid.stations UNION ALL "
        "SELECT station_id FROM voltgrid.tariffs",
        max_rows=10,
    )
    assert sql.count("LIMIT") == 1 and sql.endswith("LIMIT 10")
