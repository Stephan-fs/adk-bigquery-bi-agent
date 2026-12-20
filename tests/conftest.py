"""Shared fixtures. Unit tests here need no network, database or API key."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bi_assistant.db.base import Backend, JobStat, QueryResult, TableInfo


@pytest.fixture(autouse=True)
def audit_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Send the audit log to a temp file so tests never write into the repo."""
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    monkeypatch.setenv("REQUEST_LOG_PATH", str(tmp_path / "requests.jsonl"))
    return path


class FakeBackend(Backend):
    """In-memory backend that records every call, for testing the guardrail pipeline."""

    name = "fake"

    def __init__(
        self,
        *,
        dialect: str = "bigquery",
        estimate: int | None = 1_000,
        rows: list[dict[str, Any]] | None = None,
        fail_execute: Exception | None = None,
    ) -> None:
        self.dialect = dialect
        self.estimate = estimate
        self.rows = rows if rows is not None else [{"station_id": "ST-LYO-001", "n": 3}]
        self.fail_execute = fail_execute
        self.estimated: list[str] = []
        self.executed: list[dict[str, Any]] = []

    def estimate_bytes(self, sql: str) -> int | None:
        self.estimated.append(sql)
        return self.estimate

    def execute(
        self,
        sql: str,
        *,
        max_rows: int,
        timeout_s: float,
        max_bytes_billed: int,
        labels: dict[str, str],
    ) -> QueryResult:
        self.executed.append(
            {
                "sql": sql,
                "max_rows": max_rows,
                "timeout_s": timeout_s,
                "max_bytes_billed": max_bytes_billed,
                "labels": labels,
            }
        )
        if self.fail_execute:
            raise self.fail_execute
        rows = self.rows[:max_rows]
        return QueryResult(
            columns=list(rows[0]) if rows else [],
            rows=rows,
            truncated=len(self.rows) > max_rows,
            duration_ms=1.0,
            billed_bytes=self.estimate,
        )

    def recent_jobs(self, *, days: int, limit: int) -> list[JobStat]:
        return []

    def table_info(self) -> list[TableInfo]:
        return []
