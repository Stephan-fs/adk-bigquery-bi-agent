"""Agent wiring, callbacks and tool wrappers. Offline: no LLM call, no API key.

What the model decides is tested by the evals (stage 4). What the code guarantees
regardless of the model is tested here: who can call what, where the role comes from,
that confirmation is the user's decision, and that final rows are the executed ones.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeBackend

from bi_assistant.agents import adk_tools, common
from bi_assistant.agents.cost_optimizer import cost_optimizer
from bi_assistant.agents.router import router
from bi_assistant.agents.sql_analyst import instruction as analyst_instruction
from bi_assistant.agents.sql_analyst import sql_analyst
from bi_assistant.guardrails.cost_guard import MB, CostLimits
from bi_assistant.schemas import AnalystResponse


def tools_of(agent: Any) -> list[Callable[..., Any]]:
    # All our tools are plain functions (ADK wraps them in FunctionTool itself).
    return [t for t in agent.tools if callable(t)]


def tool_names(agent: Any) -> set[str]:
    return {t.__name__ for t in tools_of(agent)}


# ---------------------------------------------------------------- wiring


def test_agent_tree() -> None:
    assert [a.name for a in router.sub_agents] == ["sql_analyst", "cost_optimizer"]
    for agent in (router, sql_analyst, cost_optimizer):
        assert agent.output_schema is AnalystResponse


def test_only_the_analyst_can_run_sql() -> None:
    assert "run_query" in tool_names(sql_analyst)
    # The cost optimizer "only recommends": it has no tool that executes anything.
    assert tool_names(cost_optimizer) == {"costly_queries", "table_layout", "analyze_query"}
    assert "run_query" not in tool_names(router)


def test_no_tool_lets_the_model_pick_the_role() -> None:
    import inspect

    for agent in (router, sql_analyst, cost_optimizer):
        for tool in tools_of(agent):
            assert "role" not in inspect.signature(tool).parameters, tool.__name__
            assert "confirmed" not in inspect.signature(tool).parameters, tool.__name__


def test_instructions_carry_today_and_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "backend", lambda: FakeBackend(dialect="postgres"))
    monkeypatch.setattr("bi_assistant.agents.sql_analyst.backend", common.backend)
    ctx = SimpleNamespace(state={"role": "finance"})
    text = analyst_instruction(ctx)  # type: ignore[arg-type]
    assert common.today_paris() in text
    assert "role is finance" in text and "postgres dialect" in text


# ---------------------------------------------------------------- role


def test_new_session_gets_role_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOLTGRID_ROLE", "marketing")
    ctx = SimpleNamespace(state={})
    common.init_session(ctx)  # type: ignore[arg-type]
    assert ctx.state["role"] == "marketing"


def test_existing_role_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOLTGRID_ROLE", "marketing")
    ctx = SimpleNamespace(state={"role": "finance"})
    common.init_session(ctx)  # type: ignore[arg-type]
    assert ctx.state["role"] == "finance"


def test_invalid_role_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOLTGRID_ROLE", "admin")
    with pytest.raises(ValueError):
        common.init_session(SimpleNamespace(state={}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        common.role_of({})


# ---------------------------------------------------------------- run_query wrapper


class FakeToolContext:
    """The parts of ADK's ToolContext that the wrappers use."""

    def __init__(self, role: str = "finance", confirmation: Any = None) -> None:
        self.state: dict[str, Any] = {"role": role}
        self.invocation_id = "inv-1"
        self.tool_confirmation = confirmation
        self.confirmation_requests: list[str | None] = []
        self.actions = SimpleNamespace(set_model_response=None)

    def request_confirmation(self, *, hint: str | None = None, payload: Any = None) -> None:
        self.confirmation_requests.append(hint)


SQL = "SELECT station_id, COUNT(*) AS n FROM voltgrid.sessions GROUP BY station_id"


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    db = FakeBackend()
    monkeypatch.setattr(adk_tools, "backend", lambda: db)
    monkeypatch.setattr(
        adk_tools, "limits", lambda: CostLimits(confirm_above_bytes=50 * MB, max_rows=100)
    )
    return db


def test_run_query_ok_records_executed_result(fake_db: FakeBackend) -> None:
    ctx = FakeToolContext()
    out = adk_tools.run_query(SQL, ctx)  # type: ignore[arg-type]
    assert out["status"] == "ok"
    assert ctx.state["last_query"]["sql"] == out["sql"]
    assert ctx.state["last_query"]["rows"] == out["rows"]
    assert fake_db.executed[0]["labels"]["request_id"] == "inv-1"


def test_role_comes_from_session_state(fake_db: FakeBackend) -> None:
    ctx = FakeToolContext(role="operations")
    out = adk_tools.run_query("SELECT tariff_id FROM voltgrid.tariffs", ctx)  # type: ignore[arg-type]
    assert out["status"] == "blocked" and fake_db.executed == []


def test_expensive_query_asks_the_user_not_the_model(fake_db: FakeBackend) -> None:
    fake_db.estimate = 100 * MB
    ctx = FakeToolContext()
    out = adk_tools.run_query(SQL, ctx)  # type: ignore[arg-type]
    assert out["status"] == "needs_confirmation"
    assert len(ctx.confirmation_requests) == 1 and fake_db.executed == []


def test_approved_query_runs(fake_db: FakeBackend) -> None:
    fake_db.estimate = 100 * MB
    ctx = FakeToolContext(confirmation=SimpleNamespace(confirmed=True))
    assert adk_tools.run_query(SQL, ctx)["status"] == "ok"  # type: ignore[arg-type]
    assert len(fake_db.executed) == 1


def test_rejected_query_never_runs(fake_db: FakeBackend) -> None:
    ctx = FakeToolContext(confirmation=SimpleNamespace(confirmed=False))
    out = adk_tools.run_query(SQL, ctx)  # type: ignore[arg-type]
    assert out["status"] == "blocked"
    assert fake_db.estimated == [] and fake_db.executed == []


def test_fourth_attempt_in_a_turn_is_blocked_without_touching_the_db(
    fake_db: FakeBackend,
) -> None:
    ctx = FakeToolContext()
    for _ in range(3):
        assert adk_tools.run_query(SQL, ctx)["status"] == "ok"  # type: ignore[arg-type]
    out = adk_tools.run_query(SQL, ctx)  # type: ignore[arg-type]
    assert out["status"] == "blocked" and "attempt limit" in out["reason"]
    assert len(fake_db.estimated) == 3 and len(fake_db.executed) == 3


def test_new_turn_resets_the_attempt_count(fake_db: FakeBackend) -> None:
    ctx = FakeToolContext()
    ctx.state["query_attempts"] = 3
    common.start_analyst_turn(ctx)  # type: ignore[arg-type]
    assert adk_tools.run_query(SQL, ctx)["status"] == "ok"  # type: ignore[arg-type]
    assert ctx.state["query_attempts"] == 1


def test_approval_recall_is_not_a_new_attempt(fake_db: FakeBackend) -> None:
    fake_db.estimate = 100 * MB
    ctx = FakeToolContext(confirmation=SimpleNamespace(confirmed=True))
    ctx.state["query_attempts"] = 3  # the costly query was the third attempt
    assert adk_tools.run_query(SQL, ctx)["status"] == "ok"  # type: ignore[arg-type]
    assert ctx.state["query_attempts"] == 3


# ---------------------------------------------------------------- final answer patch


def model_answer(**kw: Any) -> dict[str, Any]:
    base = {"answer": "Lyon #2 was idle 90%.", "confidence": "high", "assumptions": []}
    return {**base, **kw}


def test_final_rows_and_sql_are_the_executed_ones() -> None:
    ctx = FakeToolContext()
    ctx.state["last_query"] = {"sql": "SELECT 1", "rows": [{"x": 1}], "estimated_bytes": 7}
    # The model "reports" other SQL and invented rows.
    fake = model_answer(sql="SELECT 2", rows=[{"x": 999}], estimated_bytes=1)
    tool = SimpleNamespace(name="set_model_response")
    out = common.enforce_executed_results(tool, {}, ctx, fake)  # type: ignore[arg-type]
    assert out is not None
    assert (out["sql"], out["rows"], out["estimated_bytes"]) == ("SELECT 1", [{"x": 1}], 7)
    assert ctx.actions.set_model_response == out  # what ADK turns into the final event
    assert out["answer"] == fake["answer"]


def test_no_query_this_turn_means_no_rows() -> None:
    ctx = FakeToolContext()
    ctx.state["last_query"] = None
    tool = SimpleNamespace(name="set_model_response")
    out = common.enforce_executed_results(tool, {}, ctx, model_answer(rows=[{"x": 1}]))  # type: ignore[arg-type]
    assert out is not None and out["rows"] == [] and out["sql"] is None


def test_other_tools_and_validation_errors_are_untouched() -> None:
    ctx = FakeToolContext()
    run_query_tool = SimpleNamespace(name="run_query")
    smr = SimpleNamespace(name="set_model_response")
    assert common.enforce_executed_results(run_query_tool, {}, ctx, {"status": "ok"}) is None  # type: ignore[arg-type]
    assert common.enforce_executed_results(smr, {}, ctx, {"error": "bad"}) is None  # type: ignore[arg-type]
