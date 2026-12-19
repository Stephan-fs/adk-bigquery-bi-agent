"""Read metric definitions from data/metrics.yaml, the single semantic layer.

The agent must take formulas from here. An unknown metric returns `defined: False` and
the list of known ones, so the agent asks a clarifying question instead of inventing.
"""

from __future__ import annotations

from functools import cache
from typing import Any

import yaml

from bi_assistant.catalog import DATA_DIR

# How to fill the @period_start / @period_end placeholders, per dialect.
PARAMETER_EXAMPLES = {
    "bigquery": "@period_start -> TIMESTAMP('2026-11-01', 'Europe/Paris')",
    "postgres": "@period_start -> TIMESTAMPTZ '2026-11-01 00:00 Europe/Paris'",
}


@cache
def _load() -> dict[str, Any]:
    with (DATA_DIR / "metrics.yaml").open(encoding="utf-8") as f:
        data: dict[str, Any] = yaml.safe_load(f)
    return data


def global_rules() -> list[dict[str, str]]:
    rules: list[dict[str, str]] = _load()["global_rules"]["rules"]
    return [{"id": r["id"], "text": r["text"].strip()} for r in rules]


def list_metrics() -> list[dict[str, str]]:
    return [
        {"name": m["name"], "label": m["label"], "description": m["description"].strip()}
        for m in _load()["metrics"]
    ]


def get_metric_definition(name: str, dialect: str) -> dict[str, Any]:
    metrics = {m["name"]: m for m in _load()["metrics"]}
    metric = metrics.get(name.strip().lower())
    if metric is None:
        return {
            "defined": False,
            "message": (
                f"Metric {name!r} is not defined in the semantic layer. Do not invent a "
                "formula: ask the user a clarifying question or use one of the defined metrics."
            ),
            "available": sorted(metrics),
        }
    return {
        "defined": True,
        "name": metric["name"],
        "label": metric["label"],
        "description": metric["description"].strip(),
        "formula": metric["formula"].strip(),
        "grain": metric.get("grain"),
        "unit": metric.get("unit"),
        "depends_on": metric.get("depends_on", []),
        "caveats": metric.get("caveats", []),
        "reference_sql": metric["reference_sql"][dialect],
        "parameters": PARAMETER_EXAMPLES[dialect] + " (half-open period, Europe/Paris)",
        "global_rules": global_rules(),
    }
