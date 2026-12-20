"""Run a model-written query through every guardrail, in a fixed order.

    validate (sqlglot, role) -> dry run -> cost decision -> execute (limits, labels) -> audit

A step that says no stops the pipeline: a rejected query is never dry-run, and a query
over the byte cap is never executed. Every attempt is audited, whatever the outcome.
"""

from __future__ import annotations

import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from bi_assistant.db.base import Backend
from bi_assistant.guardrails.cost_guard import CostLimits, Verdict, decide, job_labels
from bi_assistant.guardrails.roles import UnknownRoleError
from bi_assistant.guardrails.sql_validator import SQLRejected, validate
from bi_assistant.observability import audit
from bi_assistant.schemas import QueryOutcome


def run_query(
    sql: str,
    *,
    role: str,
    backend: Backend,
    limits: CostLimits,
    request_id: str,
    confirmed: bool = False,
    attempt: int = 1,
) -> QueryOutcome:
    """`attempt` is this call's number within the user's turn (1 = first try)."""
    start = time.perf_counter()
    if attempt > limits.max_attempts:
        outcome = QueryOutcome(
            status="blocked",
            reason=f"query attempt limit reached ({limits.max_attempts} per question); "
            "do not call run_query again: answer with what you have or explain the problem",
        )
    else:
        outcome = _run(sql, role, backend, limits, request_id, confirmed)
    audit(
        {
            "request_id": request_id,
            "role": role,
            "backend": backend.name,
            "submitted_sql": sql,
            "executed_sql": outcome.sql,
            "status": outcome.status,
            "allowed": outcome.status == "ok",
            "reason": outcome.reason,
            "estimated_bytes": outcome.estimated_bytes,
            "billed_bytes": outcome.billed_bytes,
            "rows": outcome.row_count,
            "duration_ms": round((time.perf_counter() - start) * 1000, 1),
        }
    )
    return outcome


def _run(
    sql: str, role: str, backend: Backend, limits: CostLimits, request_id: str, confirmed: bool
) -> QueryOutcome:
    try:
        checked = validate(sql, role=role, dialect=backend.dialect, max_rows=limits.max_rows)
    except (SQLRejected, UnknownRoleError) as e:
        return QueryOutcome(status="blocked", reason=str(e))

    # Database errors (bad column, timeout, byte cap hit, network) are returned to the
    # agent as data so it can fix the query or explain, instead of crashing the turn.
    try:
        estimated = backend.estimate_bytes(checked.sql)
    except Exception as e:
        return QueryOutcome(status="error", reason=f"dry run failed: {e}", sql=checked.sql)

    decision = decide(estimated, limits, confirmed=confirmed)
    if decision.verdict is not Verdict.ALLOW:
        return QueryOutcome(
            status="blocked" if decision.verdict is Verdict.BLOCK else "needs_confirmation",
            reason=decision.reason,
            sql=checked.sql,
            estimated_bytes=estimated,
        )

    try:
        result = backend.execute(
            checked.sql,
            max_rows=limits.max_rows,
            timeout_s=limits.timeout_s,
            max_bytes_billed=limits.max_bytes_billed,
            labels=job_labels(role=role, request_id=request_id),
        )
    except Exception as e:
        return QueryOutcome(
            status="error", reason=f"query failed: {e}", sql=checked.sql, estimated_bytes=estimated
        )

    shown = result.rows[: limits.rows_to_model]
    return QueryOutcome(
        status="ok",
        sql=checked.sql,
        columns=result.columns,
        rows=[{k: _jsonable(v) for k, v in row.items()} for row in shown],
        row_count=len(result.rows),
        truncated=result.truncated or len(result.rows) > len(shown),
        estimated_bytes=estimated,
        billed_bytes=result.billed_bytes,
        duration_ms=round(result.duration_ms, 1),
    )


def _jsonable(value: Any) -> Any:
    # Rows go back to the LLM as JSON: Decimal and datetimes are not JSON types.
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value
