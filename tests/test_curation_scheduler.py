"""FOR-44 scheduled curation: interval/off-peak parsing, dedupe, stale recovery."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from foresight import server
from foresight.tenant_context import reset_tenant_context, set_current_account_id, set_current_user_id

TENANT = "_test_"
USER = "_test_user_"
_INTERVAL_ENV_VALUE = "3600"
_INTERVAL_SECONDS = 3600.0
_EXPECTED_SCOPES = 2


@pytest.fixture(autouse=True)
def setup_test_ctx():
    set_current_user_id(USER)
    set_current_account_id(TENANT)
    yield
    reset_tenant_context()


def test_schedule_interval_defaults_disabled(monkeypatch):
    monkeypatch.delenv(server.CURATION_SCHEDULE_ENV, raising=False)
    assert server.curation_schedule_interval_seconds() == 0.0

    monkeypatch.setenv(server.CURATION_SCHEDULE_ENV, _INTERVAL_ENV_VALUE)
    assert server.curation_schedule_interval_seconds() == _INTERVAL_SECONDS

    for bad in ("bogus", "-5", "nan", "inf"):
        monkeypatch.setenv(server.CURATION_SCHEDULE_ENV, bad)
        assert server.curation_schedule_interval_seconds() == 0.0


def test_offpeak_window_parsing_and_membership(monkeypatch):
    monkeypatch.delenv(server.CURATION_OFFPEAK_ENV, raising=False)
    assert server._offpeak_window() is None
    assert server.in_curation_offpeak_window() is True

    # Overnight window wraps past midnight.
    monkeypatch.setenv(server.CURATION_OFFPEAK_ENV, "22:00-06:00")
    assert server._offpeak_window() == (22 * 60, 6 * 60)
    night = datetime(2026, 1, 1, 23, 30, tzinfo=UTC)
    noon = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert server.in_curation_offpeak_window(night) is True
    assert server.in_curation_offpeak_window(noon) is False

    # Same-day window.
    monkeypatch.setenv(server.CURATION_OFFPEAK_ENV, "01:00-05:00")
    assert server.in_curation_offpeak_window(datetime(2026, 1, 1, 3, 0, tzinfo=UTC)) is True
    assert server.in_curation_offpeak_window(datetime(2026, 1, 1, 10, 0, tzinfo=UTC)) is False

    # Invalid values disable the restriction entirely.
    for bad in ("99:99-00:00", "not-a-window", "22:00"):
        monkeypatch.setenv(server.CURATION_OFFPEAK_ENV, bad)
        assert server._offpeak_window() is None
        assert server.in_curation_offpeak_window(noon) is True

    # Degenerate window (start == end) covers the whole day.
    monkeypatch.setenv(server.CURATION_OFFPEAK_ENV, "08:00-08:00")
    assert server.in_curation_offpeak_window(noon) is True


def test_create_scheduled_runs_dedupes_scopes(monkeypatch):
    """One run per (user, tenant); repeated bank rows for a scope collapse."""
    calls: list[tuple[str, str]] = []

    def fake_create(_options, uid, tenant_id):
        calls.append((uid, tenant_id))
        return '{"ok": true}'

    monkeypatch.setattr(server, "_create_curation_run", fake_create)
    pairs = [("u1", "t1", "b1"), ("u1", "t1", "b2"), ("u2", "t1", "b3")]
    assert server._create_scheduled_curation_runs(pairs) == _EXPECTED_SCOPES
    assert calls == [("u1", "t1"), ("u2", "t1")]


def test_create_scheduled_runs_skips_scopes_with_active_run(monkeypatch):
    """Scopes that already have a pending/running run are not re-scheduled."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(server, "_create_curation_run", lambda *_a: calls.append(_a[1:]) or '{"ok": true}')
    monkeypatch.setattr(server, "_has_active_curation_run", lambda *_a: True)

    pairs = [("u1", "t1", "b1"), ("u2", "t1", "b3")]
    assert server._create_scheduled_curation_runs(pairs) == 0
    assert calls == []


def _insert_curation_run(run_id: str, status: str, stamp: str) -> None:
    conn = server.get_db_connection()
    try:
        conn.execute(
            "INSERT INTO curation_runs (id, tenant_id, user_id, source_bank_id, output_bank_id, "
            "policy_mode, tool_access, output_mode, status, created_at, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                TENANT,
                USER,
                "bank-a",
                "bank-b",
                "rebalance",
                "observe",
                "reviewable_output",
                status,
                stamp,
                stamp,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _run_status(run_id: str) -> str:
    conn = server.get_db_connection()
    try:
        row = conn.execute("SELECT status FROM curation_runs WHERE id = ?", (run_id,)).fetchone()
    finally:
        conn.close()
    return row["status"]


def test_recover_stale_curation_runs_requeues_dead_runs(monkeypatch):
    """Stale pending/running runs with no live worker are requeued once."""
    monkeypatch.setattr(server, "_start_curation_worker", lambda *_a, **_k: None)
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    _insert_curation_run("run-stale", "running", old)
    _insert_curation_run("run-fresh", "pending", fresh)

    recovered = server._recover_stale_curation_runs(stale_seconds=3600)
    assert recovered == 1
    # running -> pending so the requeued worker can claim it atomically.
    assert _run_status("run-stale") == "pending"
    assert _run_status("run-fresh") == "pending"

    # Second sweep finds the fresh requeue timestamp and does nothing.
    assert server._recover_stale_curation_runs(stale_seconds=3600) == 0
