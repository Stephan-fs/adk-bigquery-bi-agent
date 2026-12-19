"""Backend interface shared by BigQuery (primary) and Postgres (local fallback).

The tools and guardrails only talk to this interface. Everything engine-specific (dry
run, byte caps, job history, table layout) lives in the two adapters.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]  # at most max_rows
    truncated: bool  # True if the database had more rows than were fetched
    duration_ms: float
    billed_bytes: int | None = None  # BigQuery only; Postgres has no billing
    job_id: str | None = None


@dataclass(frozen=True)
class JobStat:
    """One query text from the job history, aggregated over its runs."""

    query: str
    runs: int
    # Ranking uses bytes processed, not billed: BigQuery bills at least 10 MB per table,
    # so on small tables a full scan and a pruned scan bill the same and look identical.
    bytes_processed: int  # Postgres: buffer blocks touched * block size
    avg_ms: float
    bytes_billed: int | None = None  # BigQuery only
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TableInfo:
    name: str
    num_rows: int
    size_bytes: int
    partition_column: str | None = None  # BigQuery time partitioning field
    cluster_columns: list[str] = field(default_factory=list)  # Postgres: indexed columns


class Backend(ABC):
    name: str  # "bigquery" | "postgres"
    dialect: str  # sqlglot dialect name

    @abstractmethod
    def estimate_bytes(self, sql: str) -> int | None:
        """Bytes the query would read, without running it (BigQuery dry run)."""

    @abstractmethod
    def execute(
        self,
        sql: str,
        *,
        max_rows: int,
        timeout_s: float,
        max_bytes_billed: int,
        labels: dict[str, str],
    ) -> QueryResult:
        """Run a validated, read-only SELECT with all limits applied."""

    @abstractmethod
    def recent_jobs(self, *, days: int, limit: int) -> list[JobStat]:
        """Most expensive query texts in the recent job history, costliest first."""

    @abstractmethod
    def table_info(self) -> list[TableInfo]:
        """Size and physical layout (partitioning, clustering) of the dataset tables."""
