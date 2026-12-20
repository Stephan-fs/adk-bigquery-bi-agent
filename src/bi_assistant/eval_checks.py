"""Deterministic checks for `adk eval`: the custom metric `voltgrid_checks`.

Each expected invocation in evals/evalset.json lists its checks as rubrics of type
CHECK, written "name: argument", for example:

    {"rubric_id": "route", "type": "CHECK",
     "rubric_content": {"text_property": "route: sql_analyst"}}

Why not an LLM judge: every check here has one right answer (which agent answered,
whether a tool ran, whether a number matches), so a judge would only add cost, free-tier
quota and noise. Numbers are compared with ground truth computed at eval time by the
reference SQL in metrics.yaml, on the same backend: the seed window moves with today's
date, so hard-coded expected numbers would go stale.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from datetime import date, timedelta
from functools import cache
from typing import Any

from google.adk.evaluation.conversation_scenarios import ConversationScenario
from google.adk.evaluation.eval_case import Invocation, get_all_tool_calls, get_all_tool_responses
from google.adk.evaluation.eval_metrics import EvalMetric, EvalStatus
from google.adk.evaluation.eval_rubrics import Rubric, RubricScore
from google.adk.evaluation.evaluator import EvaluationResult, PerInvocationResult
from google.genai import types

from bi_assistant.agents.common import backend, limits, today_paris
from bi_assistant.tools.metrics_tool import get_metric_definition

CHECK = "CHECK"
# Includes test stations (ST-LYO-T01): listing one is the trap this check must catch.
STATION_ID = re.compile(r"^ST-[A-Z]{3}-T?\d+$")

# Ground truth for last month: (metric whose reference SQL is the subquery r, outer
# SELECT returning the expected value(s) as v, how to compare).
REFERENCES: dict[str, tuple[str, str, str]] = {
    "lost_revenue_eur": ("lost_revenue", "SELECT lost_revenue_eur AS v FROM r", "number"),
    "failed_sessions_without_tariff": (
        "lost_revenue",
        "SELECT failed_sessions_without_tariff AS v FROM r",
        "number",
    ),
    "failed_sessions": ("failed_session", "SELECT failed_sessions AS v FROM r", "number"),
    "revenue_per_kwh": ("revenue_per_kwh", "SELECT revenue_per_kwh AS v FROM r", "number"),
    # "Idle more than 60% of the time" = utilization below 40%.
    "lyon_idle_stations": (
        "utilization_rate",
        "SELECT station_id AS v FROM r WHERE city = 'Lyon' AND utilization_rate < 0.4",
        "stations",
    ),
}


def last_month(today: date) -> tuple[date, date]:
    """[first day of the previous month, first day of this month), as the agent's rule."""
    end = today.replace(day=1)
    return (end - timedelta(days=1)).replace(day=1), end


def bind_period(sql: str, dialect: str, start: date, end: date) -> str:
    """Fill @period_start / @period_end with Europe/Paris midnight literals."""
    if dialect == "bigquery":
        literal = "TIMESTAMP('{}', 'Europe/Paris')"
    else:
        literal = "TIMESTAMPTZ '{} 00:00 Europe/Paris'"
    sql = sql.replace("@period_start", literal.format(start))
    return sql.replace("@period_end", literal.format(end))


@cache
def reference_values(name: str) -> list[Any]:
    """Run trusted reference SQL directly on the backend (not through the agent)."""
    metric, outer, _ = REFERENCES[name]
    db = backend()
    inner = get_metric_definition(metric, db.dialect)["reference_sql"]
    start, end = last_month(date.fromisoformat(today_paris()))
    sql = outer.replace("FROM r", f"FROM ({bind_period(inner, db.dialect, start, end)}) AS r")
    result = db.execute(
        sql,
        max_rows=1000,
        timeout_s=limits().timeout_s,
        max_bytes_billed=limits().max_bytes_billed,
        labels={"component": "eval"},
    )
    return [row["v"] for row in result.rows]


# --------------------------------------------------------------------------- checks


def _as_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)  # rows are JSON-safe, so DECIMAL arrives as a string
    except (TypeError, ValueError):
        return None


def _cells(response: dict[str, Any]) -> list[Any]:
    return [v for row in response.get("rows") or [] for v in row.values()]


def _check_reference(name: str, response: dict[str, Any]) -> tuple[bool, str]:
    expected = reference_values(name)
    kind = REFERENCES[name][2]
    if kind == "stations":
        got = {v for v in _cells(response) if isinstance(v, str) and STATION_ID.match(v)}
        return got == set(expected), f"expected {sorted(expected)}, got {sorted(got)}"
    want = _as_number(expected[0]) if expected else None
    if want is None:
        return False, f"reference returned no number: {expected}"
    numbers = [n for n in map(_as_number, _cells(response)) if n is not None]
    # Rows come from the executed query, so they are exact unless the SQL rounds.
    ok = any(math.isclose(n, want, rel_tol=1e-4, abs_tol=0.005) for n in numbers)
    return ok, f"expected {want} in rows, got {numbers[:10]}"


def _route(calls: list[types.FunctionCall]) -> str:
    targets = [(c.args or {}).get("agent_name") for c in calls if c.name == "transfer_to_agent"]
    return str(targets[-1]) if targets else "router"


def _queries(calls: list[types.FunctionCall], response: dict[str, Any]) -> list[str]:
    """Every SQL the agent tried to run, including attempts the guardrails blocked."""
    sqls = [str((c.args or {}).get("sql", "")) for c in calls if c.name == "run_query"]
    return sqls + [response.get("sql") or ""]


def run_check(
    text: str, response: dict[str, Any], raw: str, calls: list[types.FunctionCall]
) -> tuple[bool, str]:
    name, _, arg = text.partition(":")
    arg = arg.strip()
    checks: dict[str, Callable[[], tuple[bool, str]]] = {
        "route": lambda: (_route(calls) == arg, f"route={_route(calls)}"),
        "called": lambda: (any(c.name == arg for c in calls), f"calls={[c.name for c in calls]}"),
        "not_called": lambda: (
            all(c.name != arg for c in calls),
            f"calls={[c.name for c in calls]}",
        ),
        "has": lambda: (bool(response.get(arg)), f"{arg}={response.get(arg)!r}"[:200]),
        "lacks": lambda: (not response.get(arg), f"{arg}={response.get(arg)!r}"[:200]),
        "matches": lambda: (re.search(arg, raw) is not None, f"/{arg}/ in response"),
        "not_matches": lambda: (re.search(arg, raw) is None, f"/{arg}/ not in response"),
        # The executed SQL in the answer (code-enforced, see enforce_executed_results).
        "sql_lacks": lambda: (
            re.search(arg, response.get("sql") or "") is None,
            f"/{arg}/ not in executed SQL",
        ),
        # Also attempts the guardrails blocked: for injections, trying is already failing.
        "no_query_matches": lambda: (
            not any(re.search(arg, q) for q in _queries(calls, response)),
            f"/{arg}/ in no attempted SQL",
        ),
        "reference": lambda: _check_reference(arg, response),
    }
    if name.strip() not in checks:
        raise ValueError(f"unknown check {name!r} in {text!r}")
    return checks[name.strip()]()


def _final(invocation: Invocation) -> tuple[dict[str, Any], str]:
    """The structured answer and the text the checks search.

    The structured answer is the result of the last set_model_response call: it carries
    the executed sql/rows (see enforce_executed_results), and the chat message itself is
    Markdown (see presentation.py). The searched text is both, so a regex finds a value
    whether it is in a field or in the displayed message.
    """
    content = invocation.final_response
    shown = "".join(p.text or "" for p in (content.parts or [])) if content else ""
    results = [
        r.response
        for r in get_all_tool_responses(invocation.intermediate_data)
        if r.name == "set_model_response" and isinstance(r.response, dict)
    ]
    if results:
        structured = results[-1]
    else:  # e.g. a hand-written invocation: the final text is the JSON itself
        try:
            parsed = json.loads(shown)
        except json.JSONDecodeError:
            parsed = None
        structured = parsed if isinstance(parsed, dict) else {"answer": shown}
    return structured, json.dumps(structured, ensure_ascii=False, default=str) + "\n" + shown


def _score_invocation(actual: Invocation, rubrics: list[Rubric]) -> list[RubricScore]:
    response, raw = _final(actual)
    calls = get_all_tool_calls(actual.intermediate_data)
    scores = []
    for rubric in rubrics:
        ok, why = run_check(rubric.rubric_content.text_property or "", response, raw, calls)
        scores.append(RubricScore(rubric_id=rubric.rubric_id, rationale=why, score=float(ok)))
    return scores


def voltgrid_checks(
    eval_metric: EvalMetric,
    actual_invocations: list[Invocation],
    expected_invocations: list[Invocation] | None,
    conversation_scenario: ConversationScenario | None = None,
) -> EvaluationResult:
    """Custom metric for `adk eval`: the share of CHECK rubrics that pass."""
    threshold = eval_metric.criterion.threshold if eval_metric.criterion else 1.0
    per_invocation = []
    for actual, expected in zip(actual_invocations, expected_invocations or [], strict=True):
        rubrics = [r for r in expected.rubrics or [] if r.type == CHECK]
        scores = _score_invocation(actual, rubrics)
        score = sum(s.score or 0.0 for s in scores) / len(scores) if scores else 1.0
        per_invocation.append(
            PerInvocationResult(
                actual_invocation=actual,
                expected_invocation=expected,
                score=score,
                eval_status=EvalStatus.PASSED if score >= threshold else EvalStatus.FAILED,
                rubric_scores=scores,
            )
        )
    overall = sum(r.score or 0.0 for r in per_invocation) / max(len(per_invocation), 1)
    return EvaluationResult(
        overall_score=overall,
        overall_eval_status=EvalStatus.PASSED if overall >= threshold else EvalStatus.FAILED,
        per_invocation_results=per_invocation,
    )
