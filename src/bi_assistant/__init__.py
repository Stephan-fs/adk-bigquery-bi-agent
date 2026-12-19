"""VoltGrid BI and BigQuery cost-observability assistant."""

# ADK convention: `adk eval` loads an agent package through its __init__.py and looks
# for `agent.root_agent` (`adk web` reads agent.py directly).
from . import agent as agent
