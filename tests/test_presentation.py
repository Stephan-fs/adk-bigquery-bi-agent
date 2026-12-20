"""The final JSON answer is shown as Markdown, and the structured data is kept."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from conftest import FakeBackend
from google.adk.events.event import Event
from google.genai import types

from bi_assistant import presentation
from bi_assistant.presentation import MarkdownAnswerPlugin, parse_response, render_markdown
from bi_assistant.schemas import AnalystResponse, Recommendation

ANSWER = AnalystResponse(
    answer="We lost €11,534.92 last month.",
    sql="SELECT ROUND(SUM(x), 2) AS lost FROM voltgrid.sessions WHERE a = 1 LIMIT 1000",
    rows=[{"lost": 11534.92, "unpriced": 56, "ratio": 0.98236066}],
    assumptions=["Period: November 2026, Europe/Paris."],
    confidence="high",
    estimated_bytes=3_317_760,
)


def event(text: str, **kw: Any) -> Event:
    return Event(
        author="sql_analyst",
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        **kw,
    )


def test_markdown_has_answer_table_assumptions_and_sql() -> None:
    md = render_markdown(ANSWER, "postgres")
    assert md.startswith("We lost €11,534.92 last month.")
    assert "| lost | unpriced | ratio |" in md
    assert "| 11,534.92 | 56 | 0.9824 |" in md
    assert "**Assumptions**\n- Period: November 2026, Europe/Paris." in md
    assert "```sql\nSELECT\n" in md  # pretty-printed
    assert "_Confidence: high · estimated scan: 3.3 MB_" in md
    assert "{" not in md.split("```sql")[0]  # no raw JSON before the SQL block


def test_clarification_and_recommendations() -> None:
    r = AnalystResponse(
        answer="I need one detail.",
        clarifying_question="Which city do you mean?",
        confidence="low",
        recommendations=[
            Recommendation(
                pattern="unpartitioned_table",
                table="sessions_raw",
                severity="high",
                explanation="Full scans.",
                ddl="CREATE TABLE t PARTITION BY DATE(started_at) AS SELECT 1",
            )
        ],
    )
    md = render_markdown(r)
    assert "**Question:** Which city do you mean?" in md
    assert "**1. unpartitioned_table** on `sessions_raw` (high): Full scans." in md
    assert "\n```sql\nCREATE TABLE t" in md  # fence at column 0
    assert "PARTITION BY DATE(started_at)" in md
    assert "**SQL**" not in md


def test_long_results_are_cut_in_chat_only() -> None:
    r = AnalystResponse(answer="Many.", rows=[{"n": i} for i in range(25)], confidence="high")
    md = render_markdown(r)
    assert "| 19 |" in md and "| 20 |" not in md
    assert "_5 more rows not shown._" in md


def test_cells_cannot_break_the_table_or_inject_html() -> None:
    r = AnalystResponse(answer="x", rows=[{"msg": "a | b\nc <img src=x>"}], confidence="high")
    assert "| a \\| b c &lt;img src=x&gt; |" in render_markdown(r)


def test_question_is_not_shown_twice() -> None:
    q = "Which city do you mean?"
    r = AnalystResponse(
        answer="Could you clarify which city?", clarifying_question=q, confidence="low"
    )
    assert render_markdown(r).startswith(q + "\n\n_Confidence")


def test_only_final_structured_answers_are_parsed() -> None:
    assert parse_response(event(ANSWER.model_dump_json())) == ANSWER
    assert parse_response(event("Plain text answer")) is None
    assert parse_response(event('{"not": "an answer"}')) is None
    assert parse_response(event(ANSWER.model_dump_json(), partial=True)) is None
    call = Event(
        author="router",
        content=types.Content(parts=[types.Part(function_call=types.FunctionCall(name="x"))]),
    )
    assert parse_response(call) is None


def test_plugin_rewrites_text_and_keeps_structured_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(presentation, "backend", lambda: FakeBackend(dialect="postgres"))
    ev = event(ANSWER.model_dump_json())
    out = asyncio.run(MarkdownAnswerPlugin().on_event_callback(invocation_context=None, event=ev))  # type: ignore[arg-type]
    assert out is ev
    assert ev.content and ev.content.parts and ev.content.parts[0].text
    assert ev.content.parts[0].text.startswith("We lost")
    assert ev.custom_metadata
    assert AnalystResponse.model_validate(ev.custom_metadata["analyst_response"]) == ANSWER
    assert ev.is_final_response()


def test_plugin_leaves_other_events_alone() -> None:
    ev = event("Just text")
    out = asyncio.run(MarkdownAnswerPlugin().on_event_callback(invocation_context=None, event=ev))  # type: ignore[arg-type]
    assert out is None and ev.content and ev.content.parts[0].text == "Just text"  # type: ignore[index]
