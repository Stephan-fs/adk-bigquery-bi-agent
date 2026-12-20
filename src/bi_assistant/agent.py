"""Entry point for `adk web` / `adk run` / `adk eval`: ADK looks for `app` (or
`root_agent`) here.

Run from the repo root: `uv run adk web src/bi_assistant` (or `make run`).
ADK loads the repo's .env by walking up from this folder.
"""

from google.adk.apps import App

from bi_assistant.agents.router import router as root_agent
from bi_assistant.observability import RequestLogPlugin

# An App (not a bare root_agent) so the request-log plugin sees every agent of the run.
# The name must match the folder name, which ADK uses as the app name.
app = App(name="bi_assistant", root_agent=root_agent, plugins=[RequestLogPlugin()])

__all__ = ["app", "root_agent"]
