"""Entry point for `adk web` / `adk run`: ADK looks for `root_agent` in agent.py.

Run from the repo root: `uv run adk web src/bi_assistant` (or `make run`).
ADK loads the repo's .env by walking up from this folder.
"""

from bi_assistant.agents.router import router as root_agent

__all__ = ["root_agent"]
