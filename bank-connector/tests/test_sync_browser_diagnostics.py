from pathlib import Path
from uuid import uuid4

from easy_finance.auth.browser_diagnostics import (
    navigation_error_category,
    safe_browser_diagnostic,
)
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications


def test_navigation_diagnostics_do_not_retain_exception_text() -> None:
    error = RuntimeError("NS_ERROR_UNKNOWN_HOST https://private.example/?token=secret")
    assert navigation_error_category(error) == "dns_failure"
    assert navigation_error_category(TimeoutError("secret")) == "navigation_timeout"
    assert navigation_error_category(RuntimeError("secret")) == "unknown"
    assert safe_browser_diagnostic({
        "stage": "open_sync_login", "exception_category": "playwright_error",
        "navigation_error": "dns_failure", "message": str(error),
        "cleanup_exception_category": "secret",
    }) == {
        "stage": "open_sync_login", "exception_category": "playwright_error",
        "navigation_error": "dns_failure",
    }


def test_browser_failure_is_preserved_in_local_state(tmp_path: Path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    assert coordinator.begin_cli_browser_session()
    coordinator.finish_manual_refresh({
        "status": "failed", "bank_sync_id": str(uuid4()),
        "last_error_code": "browser_playwright_error", "last_error_stage": "open_sync_login",
        "browser_diagnostic": {
            "stage": "open_sync_login", "exception_category": "playwright_error",
            "navigation_error": "dns_failure", "message": "secret",
        },
    }, failed=True)
    state = coordinator.status(last_sync_at=None)
    assert state["last_error_code"] == "browser_playwright_error"
    assert state["last_sync_browser_diagnostic"] == {
        "stage": "open_sync_login", "exception_category": "playwright_error",
        "navigation_error": "dns_failure",
    }
    events = coordinator.activity_events()
    assert any(event["event_type"] == "sync_browser_diagnostic"
               and event["reason"] == "navigation_dns_failure" for event in events)


def test_operational_notifications_distinguish_outcomes() -> None:
    policy = OperationalNotifications()
    policy.observe({}, authorized=True)
    policy.observe({"last_sync_run_id": "failed", "last_sync_outcome": "failed",
                    "last_sync_notice": {"status": "failed"}}, authorized=True)
    assert policy.peek() == NotificationKind.SYNC_FAILED
    assert policy.notice() == "⚠️ Синхронизация не завершена"
    assert "Банк не передал" not in (policy.notice() or "")
    policy.acknowledge()
    policy.observe({"last_sync_run_id": "partial", "last_sync_outcome": "partial",
                    "last_sync_notice": {"status": "partial", "accounts": 2}}, authorized=True)
    assert "частичная" in (policy.notice() or "")
    policy.acknowledge()
    policy.observe({"last_sync_run_id": "success", "last_sync_outcome": "success"}, authorized=True)
    assert policy.peek() == NotificationKind.SYNC_SUCCESS

def test_capture_navigation_failure_records_only_safe_category(monkeypatch, tmp_path: Path) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import playwright.sync_api

    from easy_finance.auth import browser
    from easy_finance.services.tbank_capture import capture_with_browser
    from easy_finance.storage.repository import SQLiteRepository
    from easy_finance.storage.sync import persist_capture

    class Error(Exception):
        pass

    page = MagicMock()
    page.goto.side_effect = Error("NS_ERROR_NET_RESET https://private.example/?token=secret")
    context = MagicMock()
    context.pages = [page]

    @contextmanager
    def fake_context(*_args, **_kwargs):
        yield context

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: MagicMock())
    monkeypatch.setattr(browser, "persistent_firefox_context", fake_context)
    monkeypatch.setattr(browser, "local_profile_status", lambda: SimpleNamespace(value="unknown"))
    saved = []
    repository = SQLiteRepository(tmp_path / "synthetic.sqlite3")
    result = capture_with_browser(
        automated=True, prompt=lambda _message: "",
        on_capture=lambda capture: saved.append(persist_capture(repository, capture)),
    )
    assert saved[0]["status"] == "failed"
    assert saved[0]["last_error_code"] == "browser_playwright_error"
    assert saved[0]["browser_diagnostic"]["navigation_error"] == "connection_reset"
    assert result["browser_diagnostic"] == {
        "stage": "open_sync_login", "exception_category": "playwright_error",
        "navigation_error": "connection_reset",
    }
    assert "secret" not in str(result["browser_diagnostic"])
    assert result["sync_lifecycle"]["authorization_state"] == "not_checked"

def test_coordinator_preserves_partial_and_failed_status(tmp_path: Path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    assert coordinator.begin_cli_browser_session()
    coordinator.finish_manual_refresh({"status": "partial"}, failed=True)
    assert coordinator.status(last_sync_at=None)["last_sync_outcome"] == "partial"
    assert coordinator.begin_cli_browser_session()
    coordinator.finish_manual_refresh({"status": "failed"})
    assert coordinator.status(last_sync_at=None)["last_sync_outcome"] == "failed"
    assert coordinator.begin_cli_browser_session()
    coordinator.finish_manual_refresh({"status": "success"})
    assert coordinator.status(last_sync_at=None)["last_sync_outcome"] == "success"
