"""Load the seed into a real Postgres and check metric SQL against values computed in Python.

Marked `postgres`: skipped automatically when no database is reachable at DATABASE_URL
(start one with `make db`). The Python side recomputes each metric from the generated
rows, independently of the SQL, so a wrong join or a missed trap shows up as a mismatch.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest
import seed
import workload
from test_data_sql import METRICS, bind

pytestmark = pytest.mark.postgres

DSN = os.getenv("DATABASE_URL", "postgresql://voltgrid:voltgrid@localhost:5432/voltgrid")
# "Last month", the period the metric SQL is bound to in test_data_sql.bind().
PERIOD_START, PERIOD_END = (
    datetime.combine(d, datetime.min.time(), tzinfo=seed.PARIS) for d in seed.last_month()
)


@pytest.fixture(scope="module")
def loaded() -> Iterator[tuple[Any, dict]]:
    psycopg = pytest.importorskip("psycopg")
    try:
        conn = psycopg.connect(DSN, connect_timeout=3)
    except psycopg.OperationalError as e:
        pytest.skip(f"Postgres not reachable at DATABASE_URL: {e}")
    data = seed.generate()
    seed.load_postgres(data, DSN)
    yield conn, data
    conn.close()


def run_metric(conn: Any, name: str) -> tuple:
    metric = next(m for m in METRICS if m["name"] == name)
    return conn.execute(bind(metric["reference_sql"]["postgres"], "postgres")).fetchall()


def last_month_sessions(data: dict) -> list[dict]:
    """Distinct, non-test sessions that started last month, Paris time."""
    test_ids = {s["station_id"] for s in data["stations"] if s["is_test"]}
    seen: dict[str, dict] = {}
    for s in data["sessions"]:
        if PERIOD_START <= s["started_at"] < PERIOD_END and s["station_id"] not in test_ids:
            seen[s["session_id"]] = s
    return list(seen.values())


def test_row_counts_match(loaded: tuple) -> None:
    conn, data = loaded
    for table in [*seed.COLUMNS, "sessions_raw"]:
        expected = len(data["sessions" if table == "sessions_raw" else table])
        (count,) = conn.execute(f"SELECT COUNT(*) FROM voltgrid.{table}").fetchone()
        assert count == expected, table


def test_failed_session_metric(loaded: tuple) -> None:
    conn, data = loaded
    sessions = last_month_sessions(data)
    failed = sum(s["status"] == "failed" for s in sessions)
    [(sql_failed, sql_rate)] = run_metric(conn, "failed_session")
    assert sql_failed == failed
    assert float(sql_rate) == pytest.approx(failed / len(sessions))


def test_revenue_per_kwh_metric(loaded: tuple) -> None:
    conn, data = loaded
    done = [s for s in last_month_sessions(data) if s["status"] == "completed"]
    priced = [s for s in done if s["amount_eur"] is not None]
    expected = sum(s["amount_eur"] for s in priced) / sum(s["energy_kwh"] for s in priced)
    [(sql_value, sql_without_tariff)] = run_metric(conn, "revenue_per_kwh")
    assert float(sql_value) == pytest.approx(expected, rel=1e-6)
    assert sql_without_tariff == len(done) - len(priced)


def test_lost_revenue_metric(loaded: tuple) -> None:
    conn, data = loaded
    by_station: dict[str, list[dict]] = {}
    for t in data["tariffs"]:
        by_station.setdefault(t["station_id"], []).append(t)
    total, unpriced = 0.0, 0
    for s in last_month_sessions(data):
        if s["status"] != "failed":
            continue
        local = s["started_at"].astimezone(seed.PARIS).replace(tzinfo=None)
        price = seed._price_for(by_station, s["station_id"], local)
        if price is None:
            unpriced += 1
        else:
            total += s["requested_kwh"] * price
    [(sql_lost, sql_unpriced)] = run_metric(conn, "lost_revenue")
    assert float(sql_lost) == pytest.approx(total, abs=0.05)
    assert sql_unpriced == unpriced


def test_utilization_metric(loaded: tuple) -> None:
    conn, data = loaded
    rows = {sid: float(u) for sid, _city, u in run_metric(conn, "utilization_rate")}
    station = next(s for s in data["stations"] if s["station_id"] == "ST-LYO-001")
    seen: dict[str, dict] = {
        s["session_id"]: s for s in data["sessions"] if s["station_id"] == "ST-LYO-001"
    }
    busy = sum(
        max(
            0.0,
            (min(s["ended_at"], PERIOD_END) - max(s["started_at"], PERIOD_START)).total_seconds(),
        )
        for s in seen.values()
    )
    capacity = station["num_connectors"] * (PERIOD_END - PERIOD_START).total_seconds()
    assert rows["ST-LYO-001"] == pytest.approx(busy / capacity, rel=1e-9)
    # Use the is_test flag, not the id pattern: "-T" would also match Toulouse (ST-TOU-*).
    test_ids = {s["station_id"] for s in data["stations"] if s["is_test"]}
    assert not test_ids & rows.keys(), "test stations leaked"
    assert all(0 <= u <= 1 for u in rows.values())


def test_peak_metric_matches_python_rule(loaded: tuple) -> None:
    conn, data = loaded
    sql_slots = dict(run_metric(conn, "peak_vs_offpeak"))
    for s in last_month_sessions(data)[:2000]:
        local = s["started_at"].astimezone(seed.PARIS)
        expected = "peak" if seed.is_peak(local) else "off_peak"
        assert sql_slots[s["session_id"]] == expected


def test_workload_runs_on_postgres(loaded: tuple, capsys: pytest.CaptureFixture) -> None:
    workload.run_postgres(DSN)
    out = capsys.readouterr().out
    assert out.count("bad ") == sum(q.repeat for q in workload.QUERIES if q.quality == "bad")
