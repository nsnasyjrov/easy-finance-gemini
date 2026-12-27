from datetime import date

import pytest

from easy_finance.desktop.activity_journal import ActivityJournal
from easy_finance.desktop.overview import inclusive_period


@pytest.mark.parametrize("reason", [
    "disabled", "quiet_hours", "access_unavailable", "owner_unbound", "worker_unavailable",
])
def test_sync_journal_retains_only_safe_suppression_metadata(tmp_path, reason):
    journal = ActivityJournal(tmp_path / "activity.sqlite3")
    assert journal.record(
        "telegram_sync_notification", "telegram", "suppressed", reason=reason,
        request_id="synthetic-secret", run_id="synthetic-secret", action="get_accounts",
        build_id="synthetic-secret", access_id="synthetic-secret",
        access_expires_at="2026-12-01T00:00:00+00:00", duration_ms=10,
        message="synthetic financial text",
    )
    event, = journal.list_events()
    assert event["reason"] == reason
    for field in ("request_id", "run_id", "action", "build_id", "access_id",
                  "access_expires_at", "duration_ms"):
        assert event[field] is None


@pytest.mark.parametrize("status", ["queued", "sent", "failed"])
def test_sync_journal_drops_reasons_for_delivery_states(tmp_path, status):
    journal = ActivityJournal(tmp_path / "activity.sqlite3")
    assert journal.record("telegram_sync_notification", "telegram", status, reason="disabled")
    event, = journal.list_events()
    assert event["status"] == status and event["reason"] is None


def test_sync_journal_rejects_unrecognized_suppression_and_status(tmp_path):
    journal = ActivityJournal(tmp_path / "activity.sqlite3")
    assert journal.record("telegram_sync_notification", "telegram", "suppressed",
                          reason="synthetic-secret") is None
    assert journal.record("telegram_sync_notification", "telegram", "success") is None
    assert journal.record("telegram_sync_notification", "system", "queued") is None
    assert journal.list_events() == []


@pytest.mark.parametrize(("start", "end", "expected"), [
    (date(2026, 12, 1), date(2026, 12, 24), "1–23 декабря 2026"),
    (date(2026, 12, 1), date(2026, 12, 2), "1 декабря 2026"),
    (date(2026, 12, 1), date(2027, 1, 1), "1–31 декабря 2026"),
    (date(2026, 12, 31), date(2027, 1, 3), "31.12.2026–02.01.2027"),
])
def test_desktop_period_is_inclusive(start, end, expected):
    assert inclusive_period(start, end) == expected


def test_empty_period_is_rejected():
    with pytest.raises(ValueError):
        inclusive_period(date(2026, 12, 1), date(2026, 12, 1))
