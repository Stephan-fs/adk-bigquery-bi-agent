"""Role allow-lists: tables and columns, including attempts to reach them indirectly."""

from __future__ import annotations

import pytest

from bi_assistant.catalog import table_columns
from bi_assistant.guardrails.roles import ROLES, UnknownRoleError, visible_schema
from bi_assistant.guardrails.sql_validator import SQLRejected, validate


def allowed(sql: str, role: str) -> bool:
    try:
        validate(sql, role=role, dialect="bigquery", max_rows=100)
    except SQLRejected:
        return False
    return True


def test_every_allowed_column_exists_in_schema_sql() -> None:
    # Guards against a typo in the allow-list silently hiding a column.
    catalog = table_columns()
    for role in ROLES:
        for table, cols in visible_schema(role).items():
            assert set(cols) <= set(catalog[table]), (role, table)


@pytest.mark.parametrize("role", ROLES)
def test_no_role_sees_pii_or_the_raw_table(role: str) -> None:
    schema = visible_schema(role)
    assert "sessions_raw" not in schema
    assert not {"full_name", "email"} & set(schema.get("users", {}))


def test_only_finance_sees_money() -> None:
    for role in ROLES:
        schema = visible_schema(role)
        sees_money = "tariffs" in schema or "amount_eur" in schema["sessions"]
        assert sees_money == (role == "finance"), role


def test_unknown_role_is_an_error_not_an_empty_grant() -> None:
    with pytest.raises(UnknownRoleError):
        visible_schema("admin")
    with pytest.raises(UnknownRoleError):
        allowed("SELECT city FROM voltgrid.stations", "admin")


@pytest.mark.parametrize(
    ("role", "sql", "expected"),
    [
        ("operations", "SELECT station_id FROM voltgrid.errors", True),
        ("operations", "SELECT tariff_id FROM voltgrid.tariffs", False),
        ("operations", "SELECT SUM(amount_eur) AS r FROM voltgrid.sessions", False),
        ("finance", "SELECT SUM(amount_eur) AS r FROM voltgrid.sessions", True),
        ("finance", "SELECT error_code FROM voltgrid.errors", False),
        ("marketing", "SELECT plan, COUNT(*) AS n FROM voltgrid.users GROUP BY plan", True),
        ("marketing", "SELECT email FROM voltgrid.users", False),
    ],
)
def test_table_and_column_access(role: str, sql: str, expected: bool) -> None:
    assert allowed(sql, role) is expected


@pytest.mark.parametrize(
    "sql",
    [
        # Alias does not hide the source column.
        "SELECT u.email FROM voltgrid.users AS u",
        # Renamed inside a CTE, then read under the new name.
        "WITH x AS (SELECT email AS contact FROM voltgrid.users) SELECT contact FROM x",
        # In a subquery in WHERE.
        "SELECT plan FROM voltgrid.users WHERE user_id IN "
        "(SELECT user_id FROM voltgrid.users WHERE email LIKE '%@x.fr')",
        # In a function argument.
        "SELECT LOWER(full_name) AS n FROM voltgrid.users",
    ],
)
def test_hidden_columns_cannot_be_reached_indirectly(sql: str) -> None:
    assert not allowed(sql, "marketing")
