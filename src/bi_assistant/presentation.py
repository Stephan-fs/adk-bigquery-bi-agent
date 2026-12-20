"""Show the structured answer as readable Markdown in chat.

With output_schema, ADK turns the validated set_model_response result into a final
model message whose text is the raw JSON, and chat UIs (adk web) print it as is. This
plugin rewrites only that message, just before it is stored and sent to the client:

- the text becomes Markdown: answer, a table of rows, assumptions, recommendations, SQL;
- the structured AnalystResponse moves to event.custom_metadata["analyst_response"], so
  API clients still get every field.

The set_model_response tool result (with the executed sql/rows) and the output_key in
session state are written before this hook runs, so they keep the structured data.
"""

from __future__ import annotations

import json
from typing import Any

import sqlglot
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types
from pydantic import ValidationError

from bi_assistant.agents.common import backend
from bi_assistant.schemas import AnalystResponse

METADATA_KEY = "analyst_response"
MAX_TABLE_ROWS = 20  # the full rows stay in the metadata; chat shows the first ones


def _cell(value: Any) -> str:
    if isinstance(value, float):
        value = f"{value:,.4f}".rstrip("0").rstrip(".")  # 0.982360... -> 0.9824
    # Cells are database content, i.e. untrusted: no HTML, and no breaking the table.
    text = str(value).replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("|", "\\|").replace("\n", " ")


def _table(rows: list[dict[str, Any]]) -> list[str]:
    columns = list(rows[0])
    lines = [
        "| " + " | ".join(columns) + " |",
        "|" + "---|" * len(columns),
        *(
            "| " + " | ".join(_cell(r.get(c)) for c in columns) + " |"
            for r in rows[:MAX_TABLE_ROWS]
        ),
    ]
    if len(rows) > MAX_TABLE_ROWS:
        lines.append(f"\n_{len(rows) - MAX_TABLE_ROWS} more rows not shown._")
    return lines


def _pretty_sql(sql: str, dialect: str | None) -> str:
    try:
        return sqlglot.parse_one(sql, read=dialect).sql(dialect=dialect, pretty=True)
    except sqlglot.errors.ParseError:
        return sql  # display only: show the original rather than fail the answer


def _megabytes(n: int) -> str:
    return f"{n / 1_000_000:,.1f} MB"


def render_markdown(r: AnalystResponse, dialect: str | None = None) -> str:
    if r.clarifying_question and "?" in r.answer:
        parts = [r.clarifying_question]  # the answer is the same question in other words
    elif r.clarifying_question:
        parts = [r.answer, f"**Question:** {r.clarifying_question}"]
    else:
        parts = [r.answer]
    if r.rows:
        parts.append("\n".join(_table(r.rows)))
    if r.recommendations:
        parts.append("**Recommendations**")
        for i, rec in enumerate(r.recommendations, 1):
            where = f" on `{rec.table}`" if rec.table else ""
            # One paragraph per item, code at column 0: no fences nested in a list.
            text = f"**{i}. {rec.pattern}**{where} ({rec.severity}): {rec.explanation}"
            if rec.rewrite:
                text += f"\nRewrite: {rec.rewrite}"
            parts.append(text)
            if rec.ddl:
                parts.append(f"```sql\n{rec.ddl}\n```")
    if r.assumptions:
        parts.append("**Assumptions**\n" + "\n".join(f"- {a}" for a in r.assumptions))
    if r.sql:
        parts.append(f"**SQL**\n```sql\n{_pretty_sql(r.sql, dialect)}\n```")
    footer = [f"Confidence: {r.confidence}"]
    if r.estimated_bytes is not None:
        footer.append(f"estimated scan: {_megabytes(r.estimated_bytes)}")
    parts.append("_" + " · ".join(footer) + "_")
    return "\n\n".join(parts)


def parse_response(event: Event) -> AnalystResponse | None:
    """The AnalystResponse if this event is the final structured answer, else None."""
    if event.partial or not event.content or not event.content.parts:
        return None
    if any(p.function_call or p.function_response for p in event.content.parts):
        return None
    text = "".join(p.text or "" for p in event.content.parts if not p.thought)
    if not text.lstrip().startswith("{"):
        return None
    try:
        return AnalystResponse.model_validate_json(text)
    except ValidationError:
        return None


class MarkdownAnswerPlugin(BasePlugin):
    def __init__(self) -> None:
        super().__init__(name="markdown_answer")

    async def on_event_callback(
        self, *, invocation_context: InvocationContext, event: Event
    ) -> Event | None:
        response = parse_response(event)
        if response is None:
            return None
        # Looked up here, not at import: creating the backend may need credentials.
        dialect = backend().dialect if response.sql else None
        event.content = types.Content(
            role="model", parts=[types.Part(text=render_markdown(response, dialect))]
        )
        event.custom_metadata = {
            **(event.custom_metadata or {}),
            METADATA_KEY: json.loads(response.model_dump_json()),
        }
        return event
