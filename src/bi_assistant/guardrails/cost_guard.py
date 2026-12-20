"""Cost and size limits applied to every query, and the decision taken on a dry-run estimate.

Two independent layers on BigQuery:
  1. Before running: the dry-run estimate is compared to the thresholds below. Over the
     hard cap the query is rejected; between the confirm threshold and the cap the user
     must confirm first.
  2. While running: `maximum_bytes_billed` is set on the job itself, so BigQuery fails
     the job rather than bill more, even if the estimate was wrong or skipped.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import StrEnum

MB = 1_000_000


@dataclass(frozen=True)
class CostLimits:
    # The whole seeded dataset is a few tens of MB, so these leave headroom for real
    # questions while catching runaway scans. Override per deployment via env.
    confirm_above_bytes: int = 50 * MB
    max_bytes_billed: int = 500 * MB
    max_rows: int = 1000  # rows fetched from the database
    rows_to_model: int = 50  # rows passed back to the LLM and shown in the answer
    timeout_s: float = 30.0
    # run_query calls per user turn: the first try plus two retries. Without a cap the
    # model kept probing other queries after a role block (12 calls on one question).
    max_attempts: int = 3

    @classmethod
    def from_env(cls) -> CostLimits:
        d = cls()
        return cls(
            confirm_above_bytes=int(os.getenv("COST_CONFIRM_ABOVE_BYTES", d.confirm_above_bytes)),
            max_bytes_billed=int(os.getenv("COST_MAX_BYTES_BILLED", d.max_bytes_billed)),
            max_rows=int(os.getenv("QUERY_MAX_ROWS", d.max_rows)),
            rows_to_model=int(os.getenv("QUERY_ROWS_TO_MODEL", d.rows_to_model)),
            timeout_s=float(os.getenv("QUERY_TIMEOUT_S", d.timeout_s)),
            max_attempts=int(os.getenv("QUERY_MAX_ATTEMPTS", d.max_attempts)),
        )


class Verdict(StrEnum):
    ALLOW = "allow"
    CONFIRM = "needs_confirmation"
    BLOCK = "blocked"


@dataclass(frozen=True)
class CostDecision:
    verdict: Verdict
    reason: str


def decide(estimated_bytes: int | None, limits: CostLimits, *, confirmed: bool) -> CostDecision:
    if estimated_bytes is None:
        # No estimate (the backend could not produce one). maximum_bytes_billed still
        # caps the real job on BigQuery, so allowing is bounded.
        return CostDecision(Verdict.ALLOW, "no estimate available; job-level byte cap applies")
    if estimated_bytes > limits.max_bytes_billed:
        return CostDecision(
            Verdict.BLOCK,
            f"estimated {_fmt(estimated_bytes)} exceeds the hard cap of "
            f"{_fmt(limits.max_bytes_billed)}; narrow the date range or select fewer columns",
        )
    if estimated_bytes > limits.confirm_above_bytes and not confirmed:
        return CostDecision(
            Verdict.CONFIRM,
            f"estimated {_fmt(estimated_bytes)} is above {_fmt(limits.confirm_above_bytes)}; "
            "ask the user to confirm before running",
        )
    return CostDecision(Verdict.ALLOW, f"estimated {_fmt(estimated_bytes)}")


def job_labels(*, role: str, request_id: str, component: str = "bi_assistant") -> dict[str, str]:
    """Labels attached to every job, so JOBS_BY_PROJECT can attribute cost per role."""
    labels = {"app": "voltgrid", "component": component, "role": role, "request_id": request_id}
    return {_label(k): _label(v) for k, v in labels.items()}


def _label(value: str) -> str:
    # BigQuery labels: lowercase letters, digits, '_' and '-', at most 63 characters.
    return re.sub(r"[^a-z0-9_-]", "_", value.lower())[:63]


def _fmt(n: int) -> str:
    return f"{n / MB:,.1f} MB"
