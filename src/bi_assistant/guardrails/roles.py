"""Table and column allow-lists per business role.

This is the application-level layer. The database credentials (see docs/IAM.md) are the
outer layer: even a bug here cannot read outside the dataset or write anything.

Rules behind the lists:
  * Money is finance data: only finance sees `tariffs` and `sessions.amount_eur`.
  * PII (`users.full_name`, `users.email`) is visible to no role.
  * `sessions_raw` exists only for the cost optimizer demo; analysts use `sessions`.
"""

from __future__ import annotations

from bi_assistant.catalog import table_columns

ALL = "*"  # marker: every column of the table, as defined in schema.sql

_ALLOWED: dict[str, dict[str, str | set[str]]] = {
    "operations": {
        "stations": ALL,
        "sessions": {
            "session_id", "station_id", "connector_id", "started_at", "ended_at",
            "requested_kwh", "energy_kwh", "status",
        },
        "errors": ALL,
    },
    "finance": {
        "stations": ALL,
        "sessions": ALL,
        "tariffs": ALL,
    },
    "marketing": {
        "stations": ALL,
        "sessions": {
            "session_id", "station_id", "connector_id", "user_id", "started_at", "ended_at",
            "requested_kwh", "energy_kwh", "status",
        },
        "users": {"user_id", "signup_date", "plan", "home_city"},
    },
}  # fmt: skip

ROLES = tuple(_ALLOWED)


class UnknownRoleError(ValueError):
    pass


def visible_schema(role: str) -> dict[str, dict[str, str]]:
    """{table: {column: type}} that `role` may read. Unknown roles get an error, not {}."""
    if role not in _ALLOWED:
        raise UnknownRoleError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")
    catalog = table_columns()
    schema: dict[str, dict[str, str]] = {}
    for table, cols in _ALLOWED[role].items():
        all_cols = catalog[table]
        # Iterate the catalog, not the set, so columns keep their schema.sql order.
        schema[table] = {c: t for c, t in all_cols.items() if cols == ALL or c in cols}
    return schema
