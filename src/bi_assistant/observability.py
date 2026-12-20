"""Structured JSON logs: one line per query attempt (audit) and one per user request.

- logs/audit.jsonl     every run_query attempt, allowed or blocked (written by query_tool)
- logs/requests.jsonl  every user request: route, SQL, bytes, latency, tokens, blocks

Both carry the same request id (the ADK invocation id), so they can be joined.
`make stats` calls main() to print a summary.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext


def audit_log_path() -> Path:
    return Path(os.getenv("AUDIT_LOG_PATH", "logs/audit.jsonl"))


def request_log_path() -> Path:
    return Path(os.getenv("REQUEST_LOG_PATH", "logs/requests.jsonl"))


def _append(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": datetime.now(UTC).isoformat(), **record}, default=str) + "\n")


def audit(record: dict[str, Any]) -> None:
    """Append one record. Written for blocked queries too: those are the interesting ones."""
    _append(audit_log_path(), {"event": "query", **record})


# ------------------------------------------------------------------- per-request log


class RequestLogPlugin(BasePlugin):
    """Collects one request's facts from ADK's lifecycle hooks and writes them at the end.

    A plugin (not per-agent callbacks) because a request crosses agents: the router
    starts it and a specialist usually finishes it. ADK calls plugin hooks for every
    agent, model call and tool in the run.
    """

    def __init__(self) -> None:
        super().__init__(name="request_log")
        self._open: dict[str, dict[str, Any]] = {}  # invocation id -> record in progress

    @staticmethod
    def _new_record() -> dict[str, Any]:
        return {
            "start": time.perf_counter(),
            "route": "router",  # changed by transfer_to_agent
            "model_calls": 0,
            "tokens": {"prompt": 0, "output": 0, "total": 0},
            "queries": [],
            "answer_kind": None,
        }

    def _record(self, invocation_id: str) -> dict[str, Any]:
        return self._open.setdefault(invocation_id, self._new_record())

    async def before_run_callback(self, *, invocation_context: InvocationContext) -> None:
        self._record(invocation_context.invocation_id)

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> None:
        record = self._record(callback_context.invocation_id)
        usage = llm_response.usage_metadata
        if usage is None:
            return  # streaming chunks without usage; the final chunk carries it
        record["model_calls"] += 1
        record["tokens"]["prompt"] += usage.prompt_token_count or 0
        # Thinking tokens are billed as output, so they are counted with it.
        output = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
        record["tokens"]["output"] += output
        record["tokens"]["total"] += usage.total_token_count or 0

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> None:
        record = self._record(tool_context.invocation_id)
        if tool.name == "transfer_to_agent":
            record["route"] = tool_args.get("agent_name")
        elif tool.name == "run_query":
            record["queries"].append(
                {
                    "status": result.get("status"),
                    "sql": result.get("sql"),
                    "estimated_bytes": result.get("estimated_bytes"),
                    "billed_bytes": result.get("billed_bytes"),
                    "blocked_reason": result.get("reason")
                    if result.get("status") != "ok"
                    else None,
                }
            )
        elif tool.name == "set_model_response":
            record["answer_kind"] = (
                "clarifying_question" if tool_args.get("clarifying_question") else "answer"
            )

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        self._finish(invocation_context, status="ok", error=None)

    async def on_run_error_callback(
        self, *, invocation_context: InvocationContext, error: Exception
    ) -> None:
        self._finish(invocation_context, status="error", error=f"{type(error).__name__}: {error}")

    def _finish(self, ctx: InvocationContext, *, status: str, error: str | None) -> None:
        # pop: the record is finished, and the plugin lives as long as the process.
        record = self._open.pop(ctx.invocation_id, None) or self._new_record()
        queries = record["queries"]
        ran = [q for q in queries if q["status"] == "ok"]
        _append(
            request_log_path(),
            {
                "event": "request",
                "request_id": ctx.invocation_id,
                "session_id": ctx.session.id,
                "role": ctx.session.state.get("role"),
                "status": status,
                "error": error,
                "route": record["route"],
                "answer_kind": record["answer_kind"],
                "latency_ms": round((time.perf_counter() - record["start"]) * 1000, 1),
                "model_calls": record["model_calls"],
                "tokens": record["tokens"],
                "query_attempts": len(queries),
                "sql": ran[-1]["sql"] if ran else None,
                "estimated_bytes": sum(q["estimated_bytes"] or 0 for q in ran),
                "billed_bytes": sum(q["billed_bytes"] or 0 for q in ran),
                "blocked_reasons": [q["blocked_reason"] for q in queries if q["blocked_reason"]],
            },
        )


# ------------------------------------------------------------------------ make stats


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def summarize(requests: list[dict[str, Any]], queries: list[dict[str, Any]]) -> str:
    lines = [f"requests: {len(requests)}"]
    if requests:
        latency = [r["latency_ms"] for r in requests]
        tokens = [r["tokens"]["total"] for r in requests]
        lines += [
            f"  by route: {dict(Counter(r['route'] for r in requests))}",
            f"  by status: {dict(Counter(r['status'] for r in requests))}",
            f"  latency ms: p50 {statistics.median(latency):.0f}, "
            f"p95 {_pct(latency, 0.95):.0f}, max {max(latency):.0f}",
            f"  tokens per request: mean {statistics.mean(tokens):.0f}, total {sum(tokens)}",
            f"  model calls per request: mean "
            f"{statistics.mean(r['model_calls'] for r in requests):.1f}",
        ]
    lines.append(f"query attempts (audit): {len(queries)}")
    if queries:
        blocked = [q for q in queries if not q.get("allowed")]
        lines += [
            f"  by status: {dict(Counter(q['status'] for q in queries))}",
            f"  estimated bytes (allowed): "
            f"{sum(q.get('estimated_bytes') or 0 for q in queries if q.get('allowed'))}",
            f"  billed bytes: {sum(q.get('billed_bytes') or 0 for q in queries)}",
            f"  blocked by role: {dict(Counter(q['role'] for q in blocked))}",
            "  top blocked reasons:",
            *[
                f"    {n} x {reason}"
                for reason, n in Counter((q.get("reason") or "")[:90] for q in blocked).most_common(
                    5
                )
            ],
        ]
    return "\n".join(lines)


def main() -> None:
    print(summarize(_read(request_log_path()), _read(audit_log_path())))

