"""Pydantic models for tool outputs and the final agent response."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class QueryOutcome(BaseModel):
    """What query_tool returns to the agent, whatever happened."""

    status: Literal["ok", "blocked", "needs_confirmation", "error"]
    reason: str | None = None  # why it was blocked / needs confirmation / failed
    sql: str | None = None  # the statement actually sent to the database
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)  # first rows only
    row_count: int = 0  # rows fetched from the database (before trimming for the model)
    truncated: bool = False  # more rows existed than were fetched or returned
    estimated_bytes: int | None = None
    billed_bytes: int | None = None
    duration_ms: float | None = None


class Recommendation(BaseModel):
    pattern: str  # e.g. select_star, missing_partition_filter, unpartitioned_table
    table: str | None = None
    severity: Literal["high", "medium", "low"]
    explanation: str
    ddl: str | None = None  # suggested PARTITION BY / CLUSTER BY DDL; never executed
    rewrite: str | None = None  # how to change the query


class Chart(BaseModel):
    type: Literal["bar", "line"]
    x: str  # column name
    y: str  # column name
    title: str


class AnalystResponse(BaseModel):
    """The structured answer every agent turn ends with."""

    answer: str
    sql: str | None = None
    rows: list[dict[str, Any]] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"]
    estimated_bytes: int | None = None
    recommendations: list[Recommendation] | None = None
    chart: Chart | None = None
    clarifying_question: str | None = None
