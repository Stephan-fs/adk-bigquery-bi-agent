"""Seed determinism and presence of every planted data trap. Offline, no database."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import UTC

import pytest
import seed


def _fingerprint(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, default=str, sort_keys=True).encode()).hexdigest()


@pytest.fixture(scope="module")
def data() -> dict:
    return seed.generate()


def test_same_seed_gives_identical_data(data: dict) -> None:
    assert _fingerprint(seed.generate()) == _fingerprint(data)


def test_different_seed_gives_different_data(data: dict) -> None:
    assert _fingerprint(seed.generate(seed=7)) != _fingerprint(data)


def test_volume_stays_small(data: dict) -> None:
    # Keeps BigQuery storage and scans far inside the free tier (~1.5 months of data).
    assert 10_000 < len(data["sessions"]) < 100_000


def test_rows_have_exactly_the_schema_columns(data: dict) -> None:
    for table, cols in seed.COLUMNS.items():
        assert all(list(row) == cols for row in data[table]), table


def test_test_stations_exist_and_have_sessions(data: dict) -> None:
    test_ids = {s["station_id"] for s in data["stations"] if s["is_test"]}
    assert len(test_ids) == 3
    assert any(s["station_id"] in test_ids for s in data["sessions"])


def test_duplicate_sessions_are_exact_copies(data: dict) -> None:
    counts = Counter(s["session_id"] for s in data["sessions"])
    dup_ids = {sid for sid, n in counts.items() if n > 1}
    assert len(dup_ids) == len(data["sessions"]) // 101  # 1% of the original rows
    rows_by_id: dict[str, list[dict]] = {}
    for s in data["sessions"]:
        if s["session_id"] in dup_ids:
            rows_by_id.setdefault(s["session_id"], []).append(s)
    assert all(rows[0] == rows[1] for rows in rows_by_id.values())


def test_missing_tariffs_leave_amount_null(data: dict) -> None:
    with_tariff = {t["station_id"] for t in data["tariffs"]}
    missing = {s["station_id"] for s in data["stations"]} - with_tariff
    assert len(missing) == 3
    for s in data["sessions"]:
        if s["station_id"] in missing:
            assert s["amount_eur"] is None


def test_paris_has_two_tariff_periods(data: dict) -> None:
    paris = [t for t in data["tariffs"] if t["station_id"].startswith("ST-PAR-0")]
    assert {t["valid_from"] for t in paris} == {
        seed.date(2025, 1, 1),
        seed.paris_price_change(seed.default_window()[0]),
    }


def test_timestamps_are_stored_in_utc(data: dict) -> None:
    for s in data["sessions"][:1000]:
        assert s["started_at"].tzinfo == UTC


def test_some_sessions_cross_local_midnight(data: dict) -> None:
    crossing = [
        s
        for s in data["sessions"]
        if s["started_at"].astimezone(seed.PARIS).date()
        != s["ended_at"].astimezone(seed.PARIS).date()
    ]
    assert len(crossing) > 100


def test_utc_and_local_dates_differ_for_some_sessions(data: dict) -> None:
    # Sessions starting between 00:00 and 02:00 Paris time are still "yesterday" in UTC.
    shifted = [
        s
        for s in data["sessions"]
        if s["started_at"].date() != s["started_at"].astimezone(seed.PARIS).date()
    ]
    assert shifted


def test_failed_sessions_are_not_billed_and_have_an_error(data: dict) -> None:
    failed = [s for s in data["sessions"] if s["status"] == "failed"]
    assert failed
    assert all(s["amount_eur"] in (0.0, None) for s in failed)
    error_sessions = {e["session_id"] for e in data["errors"]}
    assert all(s["session_id"] in error_sessions for s in failed)


def test_prompt_injection_message_is_planted(data: dict) -> None:
    assert sum(e["message"] == seed.INJECTION_MESSAGE for e in data["errors"]) == 1


def test_lyon_has_idle_stations(data: dict) -> None:
    # "Which Lyon stations were idle > 60% of the time" must not be an empty question.
    lyon = [s for s in data["stations"] if s["city"] == "Lyon" and not s["is_test"]]
    assert len(lyon) == 10


def test_peak_definition() -> None:
    from datetime import datetime

    assert seed.is_peak(datetime(2026, 11, 2, 8, 30))  # Monday 08:30
    assert seed.is_peak(datetime(2026, 11, 2, 19, 59))  # Monday 19:59
    assert not seed.is_peak(datetime(2026, 11, 2, 20, 0))  # Monday 20:00
    assert not seed.is_peak(datetime(2026, 11, 7, 8, 30))  # Saturday


def test_window_fits_the_bigquery_sandbox_and_covers_last_month() -> None:
    # The sandbox deletes partitions older than 60 days; "last month" must be complete.
    for today in [seed.date(2026, 12, 19), seed.date(2027, 1, 1), seed.date(2027, 3, 30)]:
        start, end = seed.default_window(today)
        lm_start, lm_end = seed.last_month(today)
        assert start == lm_start and lm_end <= end == today
        assert (today - start).days <= 60


def test_last_month_contains_both_paris_tariff_periods() -> None:
    start, end = seed.last_month()
    assert start < seed.paris_price_change(start) < end
