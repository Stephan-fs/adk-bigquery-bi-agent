"""Audit log: one JSON line per query attempt, allowed or blocked.

Stage 5 extends this module with per-request structured logs and `make stats`.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def audit_log_path() -> Path:
    return Path(os.getenv("AUDIT_LOG_PATH", "logs/audit.jsonl"))


def audit(record: dict[str, Any]) -> None:
    """Append one record. Written for blocked queries too: those are the interesting ones."""
    path = audit_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"ts": datetime.now(UTC).isoformat(), "event": "query", **record}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, default=str) + "\n")
