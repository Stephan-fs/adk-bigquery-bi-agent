"""Static validation of model-written SQL before it reaches any database.

The SQL comes from an LLM that has read user text and database content, so it is treated
as untrusted. Checks run on the sqlglot syntax tree, never on the raw string: a keyword
inside a string literal or a comment is harmless, while a DELETE hidden in a CTE is not.

What is executed is the tree printed back by sqlglot (comments dropped, LIMIT enforced),
so the database runs exactly the statement that was checked.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.optimizer.qualify import qualify

from bi_assistant.catalog import DATASET
from bi_assistant.guardrails.roles import visible_schema


class SQLRejected(ValueError):
    """The query was blocked. `reason` is safe to show to the user and the model."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ValidatedSQL:
    sql: str  # the statement to execute: regenerated from the tree, LIMIT enforced
    tables: tuple[str, ...]  # dataset tables read, e.g. ("sessions", "stations")


# A SELECT root can still carry writes inside it: `WITH d AS (DELETE ... RETURNING *)`
# and `SELECT ... INTO new_table` both parse as a Select. Hence the full-tree walk.
_FORBIDDEN_NODES: tuple[type[exp.Expr], ...] = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter,
    exp.TruncateTable, exp.Into, exp.Copy, exp.Command, exp.Grant, exp.Revoke, exp.Set,
    exp.Transaction, exp.Commit, exp.Rollback, exp.Export, exp.LoadData, exp.Lock,
)  # fmt: skip

# Read-only does not mean harmless: these read server files, sleep, run a SQL string
# (query_to_xml), reach other databases, or change session settings.
_FORBIDDEN_FUNCTIONS = {
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_read_file", "pg_read_binary_file",
    "pg_ls_dir", "pg_stat_file", "lo_import", "lo_export", "lo_get", "dblink",
    "dblink_exec", "set_config", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_advisory_lock", "pg_advisory_xact_lock", "query_to_xml",
    "query_to_xml_and_xmlschema", "cursor_to_xml", "table_to_xml", "external_query",
}  # fmt: skip


def validate(sql: str, *, role: str, dialect: str, max_rows: int) -> ValidatedSQL:
    """Return the statement to run, or raise SQLRejected with the first rule broken."""
    tree = _parse_single_select(sql, dialect)
    _reject_forbidden_nodes(tree)
    _reject_forbidden_functions(tree)
    _reject_star(tree)
    tables = _check_tables(tree, role)
    _check_columns(tree, role, dialect)
    tree = _enforce_limit(tree, max_rows)
    return ValidatedSQL(sql=tree.sql(dialect=dialect, comments=False), tables=tables)


def _parse_single_select(sql: str, dialect: str) -> exp.Query:
    if not sql or not sql.strip():
        raise SQLRejected("empty query")
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except SqlglotError as e:
        raise SQLRejected(f"could not parse SQL ({dialect}): {e}") from e
    if len(statements) != 1:
        raise SQLRejected(f"exactly one statement allowed, got {len(statements)}")
    tree = statements[0]
    # Select or UNION/INTERSECT/EXCEPT of selects. WITH ... SELECT is a Select too.
    if not isinstance(tree, exp.Select | exp.SetOperation):
        raise SQLRejected(f"only SELECT queries are allowed, got {tree.key.upper()}")
    return tree


def _reject_forbidden_nodes(tree: exp.Expr) -> None:
    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise SQLRejected(f"{node.key.upper()} is not allowed in a read-only query")


def _reject_forbidden_functions(tree: exp.Expr) -> None:
    for func in tree.find_all(exp.Func):
        # Unknown functions parse as Anonymous and carry their name in `this`.
        name = func.name if isinstance(func, exp.Anonymous) else func.sql_name()
        if name.lower() in _FORBIDDEN_FUNCTIONS:
            raise SQLRejected(f"function {name} is not allowed")


def _reject_star(tree: exp.Expr) -> None:
    # SELECT * reads every column: in BigQuery that is billed, and it would also read
    # columns the role may not see. COUNT(*) reads no column and stays allowed.
    for star in tree.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            raise SQLRejected("SELECT * is not allowed: list the columns you need")


def _check_tables(tree: exp.Expr, role: str) -> tuple[str, ...]:
    allowed = visible_schema(role)
    cte_names = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    tables: list[str] = []
    for table in tree.find_all(exp.Table):
        if not table.db and not table.catalog and table.name in cte_names:
            continue  # a reference to a CTE defined in this query, not a real table
        if table.catalog or table.db != DATASET:
            # Blocks other datasets/projects and system catalogs (information_schema,
            # pg_catalog). Unqualified names are rejected too: they would resolve via
            # the search path or default dataset, which we do not control.
            raise SQLRejected(f"table {table.sql()} is outside the {DATASET} dataset")
        if table.name not in allowed:
            raise SQLRejected(f"role {role} cannot read table {DATASET}.{table.name}")
        if table.name not in tables:
            tables.append(table.name)
    return tuple(tables)


def _check_columns(tree: exp.Expr, role: str, dialect: str) -> None:
    # qualify() resolves every column to its source table through aliases, joins and
    # CTEs. Given only the columns this role may see, any other column fails to
    # resolve, so `SELECT u.email FROM voltgrid.users AS u` cannot slip through.
    try:
        qualify(
            tree.copy(),
            schema={DATASET: visible_schema(role)},
            dialect=dialect,
            validate_qualify_columns=True,
        )
    except OptimizeError as e:
        raise SQLRejected(f"column not allowed for role {role} or does not exist: {e}") from e


def _enforce_limit(tree: exp.Query, max_rows: int) -> exp.Query:
    limit = tree.args.get("limit")
    current = limit.expression if isinstance(limit, exp.Limit) else None
    if isinstance(current, exp.Literal) and current.is_int and int(current.this) <= max_rows:
        return tree  # an explicit, smaller LIMIT is kept as written
    return tree.limit(max_rows, copy=True)
