"""Per-request log plugin and the `make stats` summary, driven through the ADK hooks."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google.adk.models.llm_response import LlmResponse
from google.genai import types

from bi_assistant.agent import app
from bi_assistant.observability import RequestLogPlugin, audit, summarize


def ctx(invocation_id: str = "inv-1") -> Any:
    # The fields of InvocationContext / CallbackContext / ToolContext the plugin reads.
    session = SimpleNamespace(id="sess-1", state={"role": "finance"})
    return SimpleNamespace(invocation_id=invocation_id, session=session)


def tool(name: str) -> Any:
    return SimpleNamespace(name=name)


def usage(prompt: int, output: int, thoughts: int = 0) -> LlmResponse:
    return LlmResponse(
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt,
            candidates_token_count=output,
            thoughts_token_count=thoughts,
            total_token_count=prompt + output + thoughts,
        )
    )


def requests_log() -> list[dict[str, Any]]:
    path = Path(os.environ["REQUEST_LOG_PATH"])
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def one_analytics_request(plugin: RequestLogPlugin) -> None:
    c = ctx()
    await plugin.before_run_callback(invocation_context=c)
    await plugin.after_model_callback(callback_context=c, llm_response=usage(100, 10))
    await plugin.after_tool_callback(
        tool=tool("transfer_to_agent"),
        tool_args={"agent_name": "sql_analyst"},
        tool_context=c,
        result={},
    )
    blocked = {"status": "blocked", "reason": "SELECT * is not allowed", "sql": None}
    await plugin.after_tool_callback(
        tool=tool("run_query"), tool_args={"sql": "SELECT *"}, tool_context=c, result=blocked
    )
    ok = {"status": "ok", "sql": "SELECT 1 LIMIT 1000", "estimated_bytes": 2048, "reason": None}
    await plugin.after_tool_callback(
        tool=tool("run_query"), tool_args={"sql": "SELECT 1"}, tool_context=c, result=ok
    )
    await plugin.after_model_callback(callback_context=c, llm_response=usage(200, 20, 5))
    await plugin.after_model_callback(callback_context=c, llm_response=LlmResponse())  # chunk
    await plugin.after_tool_callback(
        tool=tool("set_model_response"),
        tool_args={"answer": "42", "clarifying_question": None},
        tool_context=c,
        result={},
    )
    await plugin.after_run_callback(invocation_context=c)


def test_request_record_has_every_field_the_spec_asks_for() -> None:
    plugin = RequestLogPlugin()
    asyncio.run(one_analytics_request(plugin))
    [record] = requests_log()
    assert record["event"] == "request" and record["request_id"] == "inv-1"
    assert record["role"] == "finance" and record["status"] == "ok"
    assert record["route"] == "sql_analyst"
    assert record["answer_kind"] == "answer"
    assert record["sql"] == "SELECT 1 LIMIT 1000"  # the query that ran, not the attempts
    assert record["estimated_bytes"] == 2048
    assert record["query_attempts"] == 2
    assert record["blocked_reasons"] == ["SELECT * is not allowed"]
    assert record["model_calls"] == 2  # the usage-less chunk is not a call
    assert record["tokens"] == {"prompt": 300, "output": 35, "total": 335}
    assert record["latency_ms"] >= 0
    assert plugin._open == {}  # nothing left behind in a long-running server


def test_router_answer_and_failed_run() -> None:
    plugin = RequestLogPlugin()

    async def run() -> None:
        c = ctx("inv-2")
        await plugin.before_run_callback(invocation_context=c)
        await plugin.after_tool_callback(
            tool=tool("set_model_response"),
            tool_args={"answer": "Which city?", "clarifying_question": "Which city?"},
            tool_context=c,
            result={},
        )
        await plugin.on_run_error_callback(invocation_context=c, error=RuntimeError("429"))

    asyncio.run(run())
    [record] = requests_log()
    assert record["route"] == "router" and record["answer_kind"] == "clarifying_question"
    assert record["status"] == "error" and record["error"] == "RuntimeError: 429"
    assert record["sql"] is None and record["query_attempts"] == 0


def test_app_registers_the_plugin() -> None:
    assert app.name == "bi_assistant"
    assert any(isinstance(p, RequestLogPlugin) for p in app.plugins)


def test_summary_counts_routes_and_blocks(audit_log: Path) -> None:
    asyncio.run(one_analytics_request(RequestLogPlugin()))
    audit({"role": "operations", "status": "blocked", "allowed": False, "reason": "no tariffs"})
    audit({"role": "finance", "status": "ok", "allowed": True, "estimated_bytes": 10})
    queries = [json.loads(line) for line in audit_log.read_text(encoding="utf-8").splitlines()]
    text = summarize(requests_log(), queries)
    assert "requests: 1" in text and "'sql_analyst': 1" in text
    assert "query attempts (audit): 2" in text
    assert "blocked by role: {'operations': 1}" in text
    assert "1 x no tariffs" in text


def test_summary_of_empty_logs() -> None:
    assert summarize([], []) == "requests: 0\nquery attempts (audit): 0"
