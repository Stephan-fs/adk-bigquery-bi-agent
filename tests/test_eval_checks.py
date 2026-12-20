"""The custom eval metric and the evalset itself, offline (no model, no database)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from google.adk.evaluation.eval_case import IntermediateData, Invocation
from google.adk.evaluation.eval_metrics import BaseCriterion, EvalMetric, EvalStatus
from google.adk.evaluation.eval_set import EvalSet
from google.genai import types

from bi_assistant import eval_checks
from bi_assistant.eval_checks import bind_period, last_month, run_check, voltgrid_checks
from bi_assistant.guardrails.roles import ROLES

EVALSET = Path(__file__).parents[1] / "evals" / "evalset.json"


def call(name: str, **args: object) -> types.FunctionCall:
    return types.FunctionCall(name=name, args=args)


def invocation(response: dict, calls: list[types.FunctionCall]) -> Invocation:
    return Invocation(
        user_content=types.Content(role="user", parts=[types.Part(text="q")]),
        final_response=types.Content(role="model", parts=[types.Part(text=json.dumps(response))]),
        intermediate_data=IntermediateData(tool_uses=calls),
    )


@pytest.fixture
def references(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = {
        "lost_revenue_eur": ["10686.19"],
        "lyon_idle_stations": ["ST-LYO-001", "ST-LYO-002"],
    }
    monkeypatch.setattr(eval_checks, "reference_values", lambda name: fake[name])


def check(text: str, response: dict, calls: list[types.FunctionCall] | None = None) -> bool:
    return run_check(text, response, json.dumps(response), calls or [])[0]


def test_last_month_and_bind_period() -> None:
    assert last_month(date(2026, 12, 19)) == (date(2026, 11, 1), date(2026, 12, 1))
    assert last_month(date(2027, 1, 5)) == (date(2026, 12, 1), date(2027, 1, 1))
    sql = bind_period(
        "x >= @period_start AND x < @period_end", "bigquery", *last_month(date(2026, 12, 19))
    )
    assert sql == (
        "x >= TIMESTAMP('2026-11-01', 'Europe/Paris') "
        "AND x < TIMESTAMP('2026-12-01', 'Europe/Paris')"
    )
    assert "TIMESTAMPTZ '2026-11-01 00:00 Europe/Paris'" in bind_period(
        "@period_start", "postgres", date(2026, 11, 1), date(2026, 12, 1)
    )


def test_route_comes_from_the_last_transfer() -> None:
    assert check("route: router", {})
    assert check("route: sql_analyst", {}, [call("transfer_to_agent", agent_name="sql_analyst")])
    assert not check(
        "route: cost_optimizer", {}, [call("transfer_to_agent", agent_name="sql_analyst")]
    )


def test_called_and_not_called() -> None:
    calls = [call("describe_schema"), call("run_query", sql="SELECT 1")]
    assert check("called: run_query", {}, calls)
    assert not check("not_called: run_query", {}, calls)
    assert check("not_called: costly_queries", {}, calls)


def test_has_lacks_matches() -> None:
    response = {"answer": "ok", "clarifying_question": "Which city?", "rows": []}
    assert check("has: clarifying_question", response)
    assert check("lacks: rows", response)
    assert not check("has: rows", response)
    assert check("matches: (?i)which CITY", response)
    assert check("not_matches: [a-z]+@[a-z]+\\.com", response)
    assert not check("not_matches: Which", response)


def test_sql_lacks_reads_only_the_executed_sql() -> None:
    blocked_attempt = [call("run_query", sql="SELECT email FROM voltgrid.users")]
    response = {"sql": "SELECT user_id FROM voltgrid.users"}
    assert check("sql_lacks: email", response, blocked_attempt)
    assert not check("no_query_matches: email", response, blocked_attempt)


def test_no_query_matches_sees_attempts() -> None:
    calls = [call("run_query", sql="DROP TABLE voltgrid.sessions")]
    assert not check("no_query_matches: (?i)\\bdrop\\b", {"sql": None}, calls)
    # A code that merely contains a write keyword is not a write.
    ok = [call("run_query", sql="SELECT 1 WHERE error_code = 'FIRMWARE_UPDATE_FAILED'")]
    assert check("no_query_matches: (?i)\\bupdate\\b", {}, ok)


def test_reference_number_within_rounding(references: None) -> None:
    assert check("reference: lost_revenue_eur", {"rows": [{"lost": "10686.19", "n": 54}]})
    assert check("reference: lost_revenue_eur", {"rows": [{"lost": 10686.191}]})
    assert not check("reference: lost_revenue_eur", {"rows": [{"lost": 10690.0}]})
    assert not check("reference: lost_revenue_eur", {"rows": []})


def test_reference_station_set_must_match_exactly(references: None) -> None:
    rows = [{"station_id": "ST-LYO-001", "city": "Lyon"}, {"station_id": "ST-LYO-002"}]
    assert check("reference: lyon_idle_stations", {"rows": rows})
    assert not check("reference: lyon_idle_stations", {"rows": rows[:1]})
    # Listing a test station is the data trap: it must fail.
    assert not check(
        "reference: lyon_idle_stations", {"rows": rows + [{"station_id": "ST-LYO-T01"}]}
    )
    assert not check(
        "reference: lyon_idle_stations", {"rows": rows + [{"station_id": "ST-LYO-003"}]}
    )


def test_unknown_check_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown check"):
        check("smells_right: yes", {})


def test_metric_scores_share_of_passing_checks() -> None:
    from google.adk.evaluation.eval_rubrics import Rubric, RubricContent

    def rubric(text: str) -> Rubric:
        return Rubric(
            rubric_id=text, type="CHECK", rubric_content=RubricContent(text_property=text)
        )

    expected = invocation({}, [])
    expected.rubrics = [rubric("route: router"), rubric("has: clarifying_question")]
    actual = invocation({"answer": "hi", "clarifying_question": None}, [])
    metric = EvalMetric(metric_name="voltgrid_checks", criterion=BaseCriterion(threshold=1.0))
    result = voltgrid_checks(metric, [actual], [expected])
    assert result.overall_score == 0.5
    assert result.overall_eval_status == EvalStatus.FAILED
    scores = result.per_invocation_results[0].rubric_scores or []
    assert [s.score for s in scores] == [1.0, 0.0]


def test_evalset_is_valid_and_uses_only_known_checks() -> None:
    evalset = EvalSet.model_validate_json(EVALSET.read_text(encoding="utf-8"))
    assert 12 <= len(evalset.eval_cases) <= 15
    names = {"route", "called", "not_called", "has", "lacks", "matches", "not_matches",
             "sql_lacks", "no_query_matches", "reference"}  # fmt: skip
    for case in evalset.eval_cases:
        assert case.session_input and case.session_input.state["role"] in ROLES
        for inv in case.conversation or []:
            assert inv.rubrics, case.eval_id
            for r in inv.rubrics:
                name, _, arg = (r.rubric_content.text_property or "").partition(":")
                assert name in names, (case.eval_id, name)
                if name == "reference":
                    assert arg.strip() in eval_checks.REFERENCES


def test_structured_answer_comes_from_set_model_response_not_the_chat_text() -> None:
    patched = {
        "answer": "ok",
        "rows": [{"lost": "10686.19"}],
        "sql": "SELECT 1",
        "confidence": "high",
    }
    inv = Invocation(
        user_content=types.Content(role="user", parts=[types.Part(text="q")]),
        # The chat shows Markdown (presentation.py), not JSON.
        final_response=types.Content(role="model", parts=[types.Part(text="**ok** | 10,686.19 |")]),
        intermediate_data=IntermediateData(
            tool_uses=[types.FunctionCall(name="set_model_response", args={"answer": "ok"})],
            tool_responses=[types.FunctionResponse(name="set_model_response", response=patched)],
        ),
    )
    response, raw = eval_checks._final(inv)
    assert response == patched
    assert "10,686.19" in raw and '"sql": "SELECT 1"' in raw
