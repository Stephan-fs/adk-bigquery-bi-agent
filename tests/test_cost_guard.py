"""Cost decisions on dry-run estimates, env overrides and job labels."""

from __future__ import annotations

import pytest

from bi_assistant.guardrails.cost_guard import MB, CostLimits, Verdict, decide, job_labels

LIMITS = CostLimits(confirm_above_bytes=50 * MB, max_bytes_billed=500 * MB)


@pytest.mark.parametrize(
    ("estimate", "confirmed", "verdict"),
    [
        (10 * MB, False, Verdict.ALLOW),
        (50 * MB, False, Verdict.ALLOW),  # thresholds are inclusive upper bounds
        (51 * MB, False, Verdict.CONFIRM),
        (51 * MB, True, Verdict.ALLOW),
        (501 * MB, False, Verdict.BLOCK),
        (501 * MB, True, Verdict.BLOCK),  # confirmation cannot lift the hard cap
        (None, False, Verdict.ALLOW),  # no estimate: job-level cap still applies
    ],
)
def test_decide(estimate: int | None, confirmed: bool, verdict: Verdict) -> None:
    assert decide(estimate, LIMITS, confirmed=confirmed).verdict is verdict


def test_limits_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COST_MAX_BYTES_BILLED", "123")
    monkeypatch.setenv("QUERY_TIMEOUT_S", "2.5")
    monkeypatch.setenv("QUERY_MAX_ATTEMPTS", "5")
    limits = CostLimits.from_env()
    assert limits.max_bytes_billed == 123
    assert limits.timeout_s == 2.5
    assert limits.max_attempts == 5
    assert limits.max_rows == CostLimits().max_rows


def test_labels_follow_bigquery_rules() -> None:
    labels = job_labels(role="Finance", request_id="Req 42/ABC" + "x" * 100)
    assert labels["role"] == "finance"
    for key, value in labels.items():
        assert len(value) <= 63
        assert all(c.islower() or c.isdigit() or c in "_-" for c in key + value)
