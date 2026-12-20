"""Entry point for `adk web` / `adk run` / `adk eval`: ADK looks for `app` (or
`root_agent`) here.

Run from the repo root: `uv run adk web src/bi_assistant` (or `make run`).
ADK loads the repo's .env by walking up from this folder.
"""

from google.adk.apps import App

from bi_assistant.agents.router import router as root_agent
from bi_assistant.observability import RequestLogPlugin
from bi_assistant.presentation import MarkdownAnswerPlugin

# An App (not a bare root_agent) so the plugins see every agent of the run: request logs,
# and the final JSON answer shown as Markdown in chat. The name must match the folder
# name, which ADK uses as the app name.
app = App(
    name="bi_assistant",
    root_agent=root_agent,
    plugins=[RequestLogPlugin(), MarkdownAnswerPlugin()],
)

__all__ = ["app", "root_agent"]
