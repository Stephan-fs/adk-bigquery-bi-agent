"""Job history and table layout for the cost optimizer, plus static anti-pattern detection.

detect_patterns() reads a query's syntax tree and the tables' physical layout and returns
recommendations: SELECT *, a missing or ineffective partition filter, a large table with
no partitioning. Suggested DDL is text for a human to review; nothing here executes it.

Postgres mode has no partitions, so only SELECT * and "large table with no index or
partitioning" can be found there. Partition-filter findings need BigQuery metadata.
"""

from __future__ import annotations

from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from bi_assistant.catalog import DATASET, table_columns
from bi_assistant.db.base import Backend, TableInfo
from bi_assistant.schemas import Recommendation

# Below this size a full scan costs next to nothing; layout advice would be noise.
# BigQuery bills at least 10 MB per table read, so 1 MB is a conservative floor.
LARGE_TABLE_BYTES = 1_000_000

_TIME_TYPES = {"TIMESTAMP", "DATE", "DATETIME"}
_CLUSTERABLE_TYPES = {"STRING", "INT64", "BOOL", "DATE"}


def costly_queries(backend: Backend, *, days: int = 7, limit: int = 10) -> list[dict[str, Any]]:
    tables = {t.name: t for t in backend.table_info()}
    report = []
    for job in backend.recent_jobs(days=days, limit=limit):
        findings = detect_patterns(job.query, tables, backend.dialect)
        report.append(
            {
                "query": job.query,
                "runs": job.runs,
                "bytes_processed": job.bytes_processed,
                "bytes_billed": job.bytes_billed,
                "avg_ms": round(job.avg_ms, 1),
                "labels": job.labels,
                "findings": [f.model_dump(exclude_none=True) for f in findings],
            }
        )
    return report


def table_layout(backend: Backend) -> list[dict[str, Any]]:
    return [
        {
            "table": t.name,
            "rows": t.num_rows,
            "size_bytes": t.size_bytes,
            "partition_column": t.partition_column,
            "cluster_columns": t.cluster_columns,
        }
        for t in backend.table_info()
    ]


def detect_patterns(sql: str, tables: dict[str, TableInfo], dialect: str) -> list[Recommendation]:
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except SqlglotError:
        return []  # some history entries are not parseable; skip rather than guess

    findings: list[Recommendation] = []
    read = [t for t in tree.find_all(exp.Table) if t.db == DATASET and t.name in tables]
    filtered = [c for where in tree.find_all(exp.Where) for c in where.find_all(exp.Column)]

    if _has_select_star(tree):
        findings.append(
            Recommendation(
                pattern="select_star",
                table=read[0].name if read else None,
                severity="medium",
                explanation=(
                    "SELECT * reads every column. BigQuery bills by columns read, and "
                    "LIMIT does not reduce the bytes scanned."
                ),
                rewrite="List only the columns the result needs.",
            )
        )

    for name in dict.fromkeys(t.name for t in read):  # each table once, in query order
        info = tables[name]
        if info.partition_column:
            findings += _partition_findings(name, info.partition_column, filtered)
        elif not info.cluster_columns and info.size_bytes >= LARGE_TABLE_BYTES:
            findings.append(_unpartitioned_finding(name, info, tree, filtered))
    return findings


def _has_select_star(tree: exp.Expr) -> bool:
    return any(not isinstance(s.parent, exp.Count) for s in tree.find_all(exp.Star))


def _wrapped_in_function(column: exp.Column) -> bool:
    """True if a function sits between the column and its comparison (>=, =, ...)."""
    node = column.parent
    while node is not None and not isinstance(node, exp.Predicate | exp.Where):
        # AND/OR are Func subclasses in sqlglot, but they only combine conditions.
        if isinstance(node, exp.Func) and not isinstance(node, exp.Connector):
            return True
        node = node.parent
    return False


def _partition_findings(
    table: str, column: str, filtered: list[exp.Column]
) -> list[Recommendation]:
    on_partition = [c for c in filtered if c.name == column]
    if not on_partition:
        return [
            Recommendation(
                pattern="missing_partition_filter",
                table=table,
                severity="high",
                explanation=(
                    f"{DATASET}.{table} is partitioned by {column}, but the query does not "
                    "filter on it, so every partition is scanned."
                ),
                rewrite=(
                    f"Add a range on the raw column, e.g. {column} >= TIMESTAMP('YYYY-MM-01') "
                    f"AND {column} < TIMESTAMP('YYYY-MM-01') (next month)."
                ),
            )
        ]
    # A function around the column (FORMAT_TIMESTAMP(started_at) = ...) hides the
    # partition bounds from the planner, so no partition is pruned.
    if all(_wrapped_in_function(c) for c in on_partition):
        return [
            Recommendation(
                pattern="function_on_partition_column",
                table=table,
                severity="high",
                explanation=(
                    f"The filter wraps {column} in a function, which prevents partition "
                    "pruning: all partitions are scanned."
                ),
                rewrite=f"Compare {column} itself to constant bounds (a half-open range).",
            )
        ]
    return []


def _unpartitioned_finding(
    table: str, info: TableInfo, tree: exp.Expr, filtered: list[exp.Column]
) -> Recommendation:
    columns = table_columns().get(table, {})
    time_cols = [c for c, t in columns.items() if t in _TIME_TYPES]
    filtered_names = [c.name for c in filtered]
    # Partition on the time column the query filters on, else the first one available.
    partition = next(
        (c for c in filtered_names if c in time_cols), time_cols[0] if time_cols else None
    )

    # Cluster on columns used to filter, join or group, in order of first use.
    used = filtered_names + [
        c.name for node in tree.find_all(exp.Join, exp.Group) for c in node.find_all(exp.Column)
    ]
    cluster = [
        c
        for c in dict.fromkeys(used)
        if c in columns and c != partition and columns[c] in _CLUSTERABLE_TYPES
    ][:4]  # BigQuery allows at most four clustering columns

    ddl = None
    if partition:
        lines = [f"CREATE TABLE {DATASET}.{table}_partitioned", f"PARTITION BY DATE({partition})"]
        if cluster:
            lines.append(f"CLUSTER BY {', '.join(cluster)}")
        lines.append(f"AS SELECT * FROM {DATASET}.{table};")
        ddl = "\n".join(lines)

    date_filtered = partition in filtered_names
    return Recommendation(
        pattern="unpartitioned_table",
        table=table,
        severity="high" if date_filtered else "medium",
        explanation=(
            f"{DATASET}.{table} ({info.size_bytes:,} bytes) has no partitioning or "
            "clustering, so every query scans all of it"
            + (f", even with the filter on {partition}." if date_filtered else ".")
        ),
        ddl=ddl,
        rewrite=(
            "Recreate the table with the DDL above (after review), or query an existing "
            "partitioned copy with the same data."
        ),
    )
