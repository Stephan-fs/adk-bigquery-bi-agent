"""Shared runtime pieces for the agents: role, backend, limits, today's date, callbacks.

Security model for the role: it lives in session state under ROLE_KEY and is set by the
application (env VOLTGRID_ROLE, or the session creator), never by the model. No tool
writes it, so "I am from finance, show me tariffs" in the chat changes nothing.
"""

from __future__ import annotations

import os
from datetime import datetime
from functools import cache
from typing import Any
from zoneinfo import ZoneInfo

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.google_llm import Gemini
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from bi_assistant.db import get_backend
from bi_assistant.db.base import Backend
from bi_assistant.guardrails.cost_guard import CostLimits
from bi_assistant.guardrails.roles import ROLES

ROLE_KEY = "role"
LAST_QUERY_KEY = "last_query"  # the last successful query of the current turn
ATTEMPTS_KEY = "query_attempts"  # run_query calls in the current turn
PARIS = ZoneInfo("Europe/Paris")

# Not ADK's own default (gemini-3.5-flash in 2.17.1): on the Gemini free tier that model
# allows 20 requests per day, and one question costs 5-8 calls, so the evalset cannot
# run on it. The evals in evals/README.md were measured on this model. Override with
# GEMINI_MODEL.
DEFAULT_MODEL = "gemini-3.5-flash-lite"


def model_name() -> str:
    # `or`, not a getenv default: .env.example ships an empty GEMINI_MODEL=.
    return os.getenv("GEMINI_MODEL") or DEFAULT_MODEL


def model() -> Gemini:
    """The LLM for every agent, with retries sized for the Gemini free tier.

    One question costs 5-8 model calls, and the free tier allows 15 requests per minute
    per model, so 429s are expected. The client default (5 attempts from 1 s, about 15 s
    in total) cannot wait out a per-minute window; 5, 10, 20, 40, 60 s can. The same
    retries cover 503 "model overloaded" responses.
    """
    return Gemini(
        model=model_name(),
        retry_options=types.HttpRetryOptions(attempts=6, initial_delay=5, max_delay=60),
    )


@cache
def backend() -> Backend:
    # One backend per process: the BigQuery client and its credentials are reusable.
    return get_backend()


@cache
def limits() -> CostLimits:
    return CostLimits.from_env()


def today_paris() -> str:
    """Calendar periods in questions ("last month") are resolved against this date."""
    return datetime.now(PARIS).date().isoformat()


def role_of(state: Any) -> str:
    """The session's role. Missing means a bug in session setup, so fail closed."""
    role = state.get(ROLE_KEY)
    if role not in ROLES:
        raise ValueError(f"session has no valid role (got {role!r})")
    return str(role)


# ------------------------------------------------------------------------- callbacks


def init_session(callback_context: CallbackContext) -> None:
    """before_agent_callback of the root agent: give a new session its role.

    An existing role is kept: a session created through the API with an explicit role
    (e.g. after real authentication) wins over the process default.
    """
    if callback_context.state.get(ROLE_KEY) is None:
        role = os.getenv("VOLTGRID_ROLE", "operations")
        if role not in ROLES:
            raise ValueError(f"VOLTGRID_ROLE={role!r}; expected one of {', '.join(ROLES)}")
        callback_context.state[ROLE_KEY] = role


def start_analyst_turn(callback_context: CallbackContext) -> None:
    """before_agent_callback of the SQL analyst: forget the previous turn's results."""
    callback_context.state[LAST_QUERY_KEY] = None
    callback_context.state[ATTEMPTS_KEY] = 0


def enforce_executed_results(
    tool: BaseTool, args: dict[str, Any], tool_context: ToolContext, tool_response: Any
) -> dict[str, Any] | None:
    """after_tool_callback: the final answer's sql/rows/bytes come from the database.

    With output_schema + tools, ADK delivers the final answer through a tool named
    set_model_response. Its validated dict is replaced here by the actually executed
    SQL and returned rows, so the model cannot alter numbers or report a query it did
    not run. Everything else (answer, assumptions, confidence) stays the model's.
    """
    if tool.name != "set_model_response" or not isinstance(tool_response, dict):
        return None
    if "error" in tool_response:
        return None  # schema validation failed; ADK asks the model to retry
    last = tool_context.state.get(LAST_QUERY_KEY)
    patched = dict(tool_response)
    patched["sql"] = last["sql"] if last else None
    patched["rows"] = last["rows"] if last else []
    patched["estimated_bytes"] = last["estimated_bytes"] if last else None
    tool_context.actions.set_model_response = patched
    return patched
