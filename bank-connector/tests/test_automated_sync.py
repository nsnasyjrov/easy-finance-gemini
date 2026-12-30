import re
import threading
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import sync_playwright

import easy_finance.desktop.app as desktop_app
from easy_finance.auth.pin import TerminalPinReader, TkPinReader, fill_synthetic_pin_field
from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
from easy_finance.auth.provider import AuthenticationOutcome
from easy_finance.desktop.access_manager import AccessManager, AccessState
from easy_finance.desktop.app import DesktopApplication, _desktop_sync_prompt, _scheduled_outcome
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler
from easy_finance.models import BalanceSnapshot, BankAccount, Direction, Transaction
from easy_finance.services.automated_sync import (
    AuthorizationState,
    CredentialManagerTIdProvider,
    _current_page,
    _wait_for_dataset,
    authorization_state,
    classify_sync_failure,
    run_automated_sync_flow,
)
from easy_finance.services.tbank_capture import (
    CapturedAccount,
    CapturedOperation,
    DatasetStatus,
    TBankCapture,
)
from easy_finance.storage.repository import SQLiteRepository
from easy_finance.storage.sync import persist_capture


class FakeLocator:
    def __init__(
        self, *, visible: bool = False, click=None, count: int = 1,
        href: str | None = None, current: bool = False,
    ) -> None:
        self.visible = visible
        self.callback = click
        self.match_count = count
        self.href = href
        self.current = current

    def count(self) -> int:
        return self.match_count if self.visible else 0

    def nth(self, _index: int) -> "FakeLocator":
        return self

    def is_visible(self) -> bool:
        return self.visible

    def get_attribute(self, name: str) -> str | None:
        if name == "href":
            return self.href
        if name == "aria-current" and self.current:
            return "page"
        return None

    def click(self, *, timeout: int) -> None:
        assert timeout == 120_000
        if self.callback is not None:
            self.callback()


class FakePage:
    def __init__(self, capture: TBankCapture, *, signed_in: bool = False) -> None:
        self.capture = capture
        self.url = (
            "https://www.tbank.ru/" if signed_in else "https://www.tbank.ru/auth/login/"
        )
        self.signed_in = signed_in
        self.promote_on_wait = False
        self.challenge = False
        self.pin = False
        self.refuse = False
        self.missing: set[str] = set()
        self.nav_counts: dict[str, int] = {}
        self.nav_items: list[dict[str, str]] = []
        self.current_section: str | None = None
        self.visited: list[str] = []

    def locator(self, selector: str) -> FakeLocator:
        if selector.startswith("nav a,"):
            return FakeNavCollection(self.nav_items)
        lowered = selector.casefold()
        return FakeLocator(
            visible=(
                self.challenge and ("captcha" in lowered or "one-time-code" in lowered)
            ) or (self.pin and ("pin" in lowered or "пин" in lowered))
        )

    def get_by_role(self, role: str, name: re.Pattern[str]) -> FakeLocator:
        label = "accounts" if name is not None and name.search("Счета") else "operations"
        available = role == "link" and self.signed_in

        def click() -> None:
            self.visited.append(label)
            self.current_section = label
            self.url = f"https://www.tbank.ru/mybank/{label}"
            if label == "accounts":
                if self.refuse:
                    self.capture._stop("access_denied")
                    return
                self.capture.accounts_status.status = "success"
                self.capture.accounts_status.received_at = datetime.now(UTC)
                account = BankAccount(
                    id="synthetic-account-id", connection_id="tbank", name="Synthetic",
                    account_type="debit", currency="RUB",
                )
                self.capture.accounts.append(CapturedAccount(
                    account=account,
                    balance=BalanceSnapshot(
                        account_id=account.id, amount=Decimal("0"), currency="RUB",
                    ),
                    credit_debt=None,
                    debt_currency=None,
                ))
                self.capture.account_payload_rows = 1
            else:
                if label in self.missing:
                    return
                self.capture.operations_status.status = (
                    "partial" if self.capture.history_has_more else "success"
                )
                self.capture.operations_status.received_at = datetime.now(UTC)
                self.capture.sync_lifecycle.operations_response_state = "received"
                self.capture.sync_lifecycle.operations_response_at = (
                    self.capture.operations_status.received_at
                )
                self.capture.operation_payload_rows = 1
                transaction = Transaction(
                    bank_operation_id="synthetic-operation-id",
                    account_id="synthetic-account-id",
                    occurred_at=datetime.now(UTC),
                    amount=Decimal("1.25"),
                    currency="RUB",
                    direction=Direction.OUT,
                    status="OK",
                )
                self.capture.transactions.append(transaction)
                self.capture.captured_operations.append(CapturedOperation(
                    transaction=transaction,
                    row_identifier="synthetic-row-id",
                    amount_value=Decimal("-1.25"),
                    account_amount=None,
                    account_currency=None,
                    cashback_amount=None,
                    operation_type="Debit",
                    status="OK",
                    description="Synthetic purchase",
                    category_info_present=False,
                    brand_present=None,
                ))

        return FakeLocator(
            visible=available,
            click=click,
            count=self.nav_counts.get(label, 1),
            href=f"/mybank/{label}",
            current=self.current_section == label,
        )

    def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
        assert url == "https://www.tbank.ru/mybank/operations/"
        assert wait_until == "domcontentloaded"
        assert timeout == 120_000
        self.signed_in = True
        self.get_by_role("link", re.compile(r"Операции", re.I)).click(timeout=120_000)
        self.url = url

    def wait_for_timeout(self, _milliseconds: int) -> None:
        if self.promote_on_wait:
            self.promote_on_wait = False
            self.signed_in = True
            self.url = "https://www.tbank.ru/"
        if (
            self.current_section == "operations"
            and "operations" not in self.missing
            and self.capture.operations_status.received_at is None
        ):
            self.capture.operations_status.status = "success"
            self.capture.operations_status.received_at = datetime.now(UTC)
            self.capture.sync_lifecycle.operations_response_state = "received"
            self.capture.sync_lifecycle.operations_response_at = (
                self.capture.operations_status.received_at
            )


class FakeNavCollection(FakeLocator):
    def __init__(self, rows: list[dict[str, str]]) -> None:
        super().__init__(visible=bool(rows))
        self.rows = rows

    def evaluate_all(self, _script: str) -> list[dict[str, str]]:
        return self.rows


class FakeContext:
    def __init__(self, page: FakePage) -> None:
        self.pages = [page]

    def wait_for_event(self, event: str, *, predicate=None, timeout: int):
        assert timeout > 0
        if event == "page":
            return self.pages[0]
        if event == "response":
            if "operations" in self.pages[0].missing:
                raise TimeoutError("synthetic response timeout")
            self.pages[0].capture.operations_status = DatasetStatus(
                status="success", received_at=datetime.now(UTC)
            )
            response = type("Response", (), {
                "url": "https://www.tbank.ru/mybank/api/operations/timeline/public/legacy/v1/operations",
                "request": type("Request", (), {"method": "GET"})(),
            })()
            assert predicate is not None and predicate(response)
            return response
        raise AssertionError(f"unexpected event: {event}")


def _run(
    page: FakePage,
    capture: TBankCapture,
    *,
    prior_profile: bool = False,
    auth_timeout_seconds: float = 0.1,
    dataset_timeout_seconds: float = 0.1,
    prompt=lambda _message: "",
) -> list[str]:
    notices: list[str] = []
    capture.sync_lifecycle.browser_session_state = "open"
    try:
        run_automated_sync_flow(
            page,
            capture,
            context=FakeContext(page),
            prior_profile=prior_profile,
            prompt=prompt,
            on_stage=notices.append,
            auth_timeout_seconds=auth_timeout_seconds,
            dataset_timeout_seconds=dataset_timeout_seconds,
            poll_interval_ms=1,
            authorization_policy=AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT,
            authorization_source=AuthorizationSource.TRAY,
        )
    finally:
        capture.sync_lifecycle.browser_session_state = "closed"
        capture.sync_lifecycle.browser_session_closed_at = datetime.now(UTC)
        capture.record_stage_event("BROWSER_CONTEXT_CLOSED")
    return notices


@pytest.mark.parametrize("required_load_ms", [30_000, 90_000])
def test_slow_operations_navigation_has_bounded_load_budget(required_load_ms: int) -> None:
    class SlowOperationsPage(FakePage):
        def goto(self, url: str, *, wait_until: str, timeout: int) -> None:
            if timeout < required_load_ms:
                raise TimeoutError("synthetic slow page")
            super().goto(url, wait_until=wait_until, timeout=timeout)

    capture = TBankCapture()
    page = SlowOperationsPage(capture, signed_in=True)
    _run(page, capture)

    assert page.visited == ["operations", "accounts"]
    assert capture.operations_status.status == "success"
    assert capture.stopped is False


def test_automated_sync_saves_normalized_capture_after_both_ui_pages(tmp_path) -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)

    notices = _run(page, capture)
    repository = SQLiteRepository(tmp_path / "finance.sqlite3")
    result = persist_capture(repository, capture)

    assert page.visited == ["operations", "accounts"]
    assert capture.accounts_status.status == "success"
    assert capture.operations_status.status == "success"
    assert capture.stopped is False
    assert any("active session" in notice for notice in notices)
    assert result["accounts"] == 1
    assert result["operations"] == 1
    assert len(repository.list_persisted_transactions()) == 1
    assert result["sync_lifecycle"]["authorization_state"] == "authenticated"
    assert result["sync_lifecycle"]["operations_navigation_state"] == "reached"
    assert result["sync_lifecycle"]["operations_response_state"] == "received"
    assert result["sync_lifecycle"]["persistence_state"] == "saved"


def test_desktop_sync_continues_after_manual_auth_without_terminal_prompt() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=False)
    page.promote_on_wait = True

    _run(page, capture, prompt=_desktop_sync_prompt)

    assert page.visited == ["operations", "accounts"]
    assert capture.operations_status.received_at is not None


def test_bank_landing_without_positive_auth_controls_is_not_authorized() -> None:
    capture = TBankCapture()
    capture.accounts_status.status = "success"
    capture.accounts_status.received_at = datetime.now(UTC)
    page = FakePage(capture)
    page.url = "https://www.tbank.ru/"

    _run(page, capture)

    assert page.visited == []
    assert page.url == "https://www.tbank.ru/"
    assert capture.summary()["stop_reason"] == "authorization_not_confirmed"
    assert capture.stopped is True


def test_unknown_bank_landing_is_not_authorization_evidence() -> None:
    capture = TBankCapture()
    page = FakePage(capture)
    page.url = "https://www.tbank.ru/mybank/"

    _run(page, capture, prior_profile=True)

    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "authorization_not_confirmed"
    assert page.visited == []


def test_existing_session_unknown_state_does_not_claim_session_expired() -> None:
    capture = TBankCapture()
    page = FakePage(capture)
    page.url = "https://www.tbank.ru/mybank/"

    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: "",
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.EXISTING_SESSION_ONLY,
        authorization_source=AuthorizationSource.SCHEDULED,
    )

    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "authorization_not_confirmed"
    assert page.visited == []


def test_current_page_prefers_latest_open_tab_over_stale_active_tab() -> None:
    capture = TBankCapture()
    stale_active = FakePage(capture, signed_in=True)
    latest_unknown = FakePage(capture)
    latest_unknown.url = "https://www.tbank.ru/mybank/"
    context = FakeContext(stale_active)
    context.pages = [stale_active, latest_unknown]

    assert _current_page(stale_active, context, prior_profile=True) is latest_unknown


def test_stale_active_tab_does_not_authorize_latest_unknown_tab() -> None:
    capture = TBankCapture()
    stale_active = FakePage(capture, signed_in=True)
    latest_unknown = FakePage(capture)
    latest_unknown.url = "https://www.tbank.ru/mybank/"
    context = FakeContext(stale_active)
    context.pages = [stale_active, latest_unknown]
    notices: list[str] = []

    run_automated_sync_flow(
        stale_active,
        capture,
        context=context,
        prior_profile=True,
        prompt=lambda _message: "",
        on_stage=notices.append,
        authorization_policy=AuthorizationPolicy.EXISTING_SESSION_ONLY,
        authorization_source=AuthorizationSource.SCHEDULED,
    )

    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "authorization_not_confirmed"
    assert stale_active.visited == []
    assert latest_unknown.visited == []
    assert not any("active session detected" in message for message in notices)


def test_authorization_state_accepts_semantic_accessible_navigation_names() -> None:
    html = """<!doctype html><html><body>
      <nav aria-label="Personal account">
        <a href="/mybank/accounts" aria-label="Account products">Products</a>
        <a href="/mybank/operations/" aria-label="History and purchases">History and purchases</a>
      </nav>
    </body></html>"""
    with sync_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.exists():
            pytest.skip("local Playwright Chromium is not installed")
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()

            def serve_synthetic(route) -> None:
                if route.request.url.startswith("https://www.tbank.ru/"):
                    route.fulfill(status=200, content_type="text/html", body=html)
                else:
                    route.abort()

            page.route("**/*", serve_synthetic)
            page.goto("https://www.tbank.ru/mybank/", wait_until="domcontentloaded")
            assert authorization_state(page, prior_profile=False) is AuthorizationState.ACTIVE
        finally:
            browser.close()


def test_playwright_synthetic_partial_accounts_operations_sqlite_and_context_close(
    tmp_path,
) -> None:
    html = """<!doctype html><html><body>
      <nav aria-label="Personal account">
        <a href="/mybank/accounts" aria-label="Account products">Products</a>
        <a href="/mybank/operations/" aria-label="History and purchases">History</a>
      </nav>
      <script>
        const path = location.pathname;
        const endpoint = path.includes('/operations')
          ? '/mybank/api/operations/timeline/public/legacy/v1/operations'
          : path.includes('/accounts') || path === '/mybank/'
            ? '/api/common/v1/accounts_light_ib'
            : null;
        if (endpoint) fetch(endpoint);
      </script>
    </body></html>"""
    accounts_body = '{"payload":[{"name":"incomplete synthetic row"}]}'
    operations_body = (
        '{"hasMore":false,"payload":[{"operationId":"synthetic-operation",'
        '"accountId":"synthetic-account","amount":{"amount":"12.34",'
        '"currency":"RUB"},"operationDate":"2026-12-01T10:00:00+03:00",'
        '"direction":"OUT","status":"COMPLETED"}]}'
    )
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("local Playwright Chromium is not installed")
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        capture = TBankCapture()
        context.on("response", capture.on_response)

        def serve_synthetic(route) -> None:
            parsed = urlsplit(route.request.url)
            if parsed.hostname != "www.tbank.ru":
                route.abort()
            elif parsed.path == "/api/common/v1/accounts_light_ib":
                route.fulfill(status=200, content_type="application/json", body=accounts_body)
            elif parsed.path == (
                "/mybank/api/operations/timeline/public/legacy/v1/operations"
            ):
                route.fulfill(status=200, content_type="application/json", body=operations_body)
            else:
                route.fulfill(status=200, content_type="text/html", body=html)

        context.route("**/*", serve_synthetic)
        try:
            page.goto("https://www.tbank.ru/mybank/", wait_until="domcontentloaded")
            run_automated_sync_flow(
                page,
                capture,
                context=context,
                prior_profile=True,
                prompt=lambda _message: "",
                on_stage=lambda _message: None,
                auth_timeout_seconds=0.1,
                dataset_timeout_seconds=3,
                poll_interval_ms=10,
            )

            assert capture.accounts_status.status == "partial"
            assert capture.operations_status.status == "success"
            assert capture.sync_lifecycle.operations_navigation_state == "reached"
            assert capture.sync_lifecycle.operations_response_state == "received"
            context.close()
            capture.sync_lifecycle.browser_session_state = "closed"
            capture.sync_lifecycle.browser_session_closed_at = datetime.now(UTC)
            capture.record_stage_event("BROWSER_CONTEXT_CLOSED")
            result = persist_capture(
                SQLiteRepository(tmp_path / "synthetic-finance.sqlite3"), capture
            )
            assert result["status"] == "partial"
            assert result["operations"] == 1
            assert len(
                SQLiteRepository(tmp_path / "synthetic-finance.sqlite3")
                .list_persisted_transactions()
            ) == 1
        finally:
            if not page.is_closed():
                context.close()
            browser.close()

        assert page.is_closed()


def test_operations_is_attempted_after_ambiguous_accounts_navigation(tmp_path) -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    page.nav_counts["accounts"] = 2

    _run(page, capture)

    assert page.visited[0] == "operations"
    assert capture.operations_status.received_at is not None
    assert capture.sync_lifecycle.operations_navigation_state == "reached"
    assert capture.sync_lifecycle.operations_response_state == "received"
    result = persist_capture(SQLiteRepository(tmp_path / "finance.sqlite3"), capture)
    latest = SQLiteRepository(tmp_path / "finance.sqlite3").latest_sync()
    assert result["status"] == "partial"
    assert result["last_error_code"] == "accounts_navigation_unavailable"
    assert result["last_error_stage"] == "accounts_navigation"
    assert latest is not None
    assert latest["operations_status"] == "success"
    assert latest["operations_received_at"] is not None


def test_partial_accounts_response_does_not_block_operations_or_sqlite_save(tmp_path) -> None:
    capture = TBankCapture()
    capture.accounts_status.status = "partial"
    capture.accounts_status.received_at = datetime.now(UTC)
    page = FakePage(capture, signed_in=True)

    _run(page, capture)

    repository = SQLiteRepository(tmp_path / "finance.sqlite3")
    result = persist_capture(repository, capture)

    assert page.visited == ["operations"]
    assert capture.operations_status.status == "success"
    assert capture.sync_lifecycle.operations_navigation_state == "reached"
    assert capture.sync_lifecycle.operations_response_state == "received"
    assert result["status"] == "partial"
    assert len(repository.list_persisted_transactions()) == 1
    assert [event["name"] for event in result["stage_events"]] == [
        "AUTHORIZED_UI_DETECTED",
        "OPERATIONS_NAVIGATION_STARTED",
        "OPERATIONS_ROUTE_REACHED",
        "OPERATIONS_RESPONSE_RECEIVED",
        "OPERATIONS_RESPONSE_VALIDATED",
        "BROWSER_CONTEXT_CLOSED",
        "SQLITE_COMMIT_COMPLETED",
    ]


def test_manual_partial_sync_closes_auth_episode_with_existing_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from easy_finance.services.automated_sync import ManualBrowserAuthenticationProvider

    def unexpected_auth(*_args, **_kwargs):
        pytest.fail("An existing authenticated session must not request credentials")

    monkeypatch.setattr(ManualBrowserAuthenticationProvider, "authenticate", unexpected_auth)
    monkeypatch.setattr(CredentialManagerTIdProvider, "authenticate", unexpected_auth)
    monkeypatch.setattr(desktop_app, "SyncResourceMonitor", MagicMock)

    def synthetic_capture(*, on_capture, **_kwargs):
        capture = TBankCapture()
        _run(FakePage(capture, signed_in=True), capture, prior_profile=True)
        capture.accounts_status.status = "partial"
        capture.account_invalid_rows = 5
        capture.account_rejection_counts = {"missing_currency": 5}
        summary = capture.summary()
        on_capture(capture)
        return summary

    monkeypatch.setattr(
        "easy_finance.services.tbank_capture.capture_with_browser", synthetic_capture,
    )
    app = DesktopApplication.__new__(DesktopApplication)
    app.database = tmp_path / "synthetic.sqlite3"
    app.coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    app._sync_completed = threading.Event()
    app.scheduler = SimpleNamespace(clear_auth_required=lambda: None, clear_blocked=lambda: None)
    app.coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    assert app.coordinator.status(last_sync_at=None)["bank_auth_episode"]
    assert app.coordinator.begin_manual_refresh()

    app._run_manual_sync()

    result = app._sync_result
    assert result["status"] == "partial"
    assert result["account_rejection_counts"] == {"missing_currency": 5}
    assert result["sync_lifecycle"]["authorization_state"] == "authenticated"
    assert result["sync_lifecycle"]["operations_response_state"] == "received"
    assert result["sync_lifecycle"]["persistence_state"] == "saved"
    assert SQLiteRepository(app.database).count_transactions() == 1
    assert app.coordinator.status(last_sync_at=None)["bank_auth_episode"] is None


def test_expired_session_waits_for_manual_auth_then_continues() -> None:
    capture = TBankCapture()
    page = FakePage(capture)
    page.promote_on_wait = True

    notices = _run(page, capture, prior_profile=True)

    assert any("Sign-in required" in notice for notice in notices)
    assert page.visited == ["operations", "accounts"]
    assert capture.stopped is False


def test_saved_active_session_on_start_url_is_not_called_expired() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    page.url = "https://www.tbank.ru/auth/login/"

    assert authorization_state(page, prior_profile=True) is AuthorizationState.ACTIVE


def test_confirmed_manual_authentication_continues_without_terminal_input() -> None:
    capture = TBankCapture()
    page = FakePage(capture)
    page.promote_on_wait = True
    notices = _run(
        page,
        capture,
        prior_profile=True,
        prompt=lambda _message: (_ for _ in ()).throw(AssertionError("unexpected prompt")),
    )

    assert any("continuing synchronization" in notice for notice in notices)
    assert capture.operations_status.status == "success"


def test_incomplete_operation_response_is_kept_as_partial() -> None:
    capture = TBankCapture()
    capture.history_has_more = True
    page = FakePage(capture, signed_in=True)

    _run(page, capture)

    assert capture.operations_status.status == "partial"
    assert capture.operations_status.received_at is not None
    assert capture.stopped is False


def test_preobserved_operations_response_still_opens_operations_section() -> None:
    capture = TBankCapture()
    capture.accounts_status.status = "success"
    capture.accounts_status.received_at = datetime.now(UTC)
    capture.operations_status.status = "success"
    earlier_response_at = datetime(2026, 1, 1, tzinfo=UTC)
    capture.operations_status.received_at = earlier_response_at
    page = FakePage(capture, signed_in=True)

    _run(page, capture)

    assert page.visited == ["operations"]
    assert capture.operations_status.received_at > earlier_response_at
    assert page.url == "https://www.tbank.ru/mybank/operations/"


def test_currently_open_operations_target_is_waited_on_without_click() -> None:
    capture = TBankCapture()
    capture.accounts_status.status = "success"
    capture.accounts_status.received_at = datetime.now(UTC)
    page = FakePage(capture, signed_in=True)
    page.current_section = "operations"
    page.url = "https://www.tbank.ru/mybank/operations"

    _run(page, capture)

    assert capture.operations_status.received_at is not None
    assert page.visited == []


def test_operations_wait_observes_replaced_response_state_object() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    context = FakeContext(page)

    received = _wait_for_dataset(
        page, context, capture, endpoint="operations", timeout_seconds=1
    )

    assert received is True
    assert capture.operations_status.received_at is not None


def test_closed_redirect_page_waits_for_context_page_event(monkeypatch) -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    context = FakeContext(page)
    context.pages.clear()

    def wait_for_event(event: str, *, predicate=None, timeout: int):
        assert event == "page"
        assert timeout == 3_000
        context.pages.append(page)
        return page

    context.wait_for_event = wait_for_event
    monkeypatch.setattr("easy_finance.services.automated_sync.time.sleep", lambda _delay: None)

    current = _current_page(page, context, prior_profile=False)

    assert current is page
    assert current.signed_in is True


def test_confirmed_operations_route_does_not_depend_on_ambiguous_menu() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    page.nav_counts["operations"] = 2
    page.nav_items = [
        {
            "type": "a",
            "text": "История операций",
            "href": "/mybank/operations/123456789?session=synthetic-secret",
        }
    ]
    prompts: list[str] = []

    def unexpected_prompt(message: str) -> str:
        prompts.append(message)
        raise AssertionError("unexpected prompt")

    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=False,
        prompt=unexpected_prompt,
        on_stage=lambda _message: None,
        auth_timeout_seconds=0.1,
        dataset_timeout_seconds=0.1,
        poll_interval_ms=1,
    )

    assert capture.navigation_diagnostics == []
    assert page.visited == ["operations", "accounts"]
    assert prompts == []
    assert capture.stopped is False


def test_bank_refusal_stops_after_read_only_operations_capture() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    page.refuse = True

    _run(page, capture)

    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "access_denied"
    assert page.visited == ["operations", "accounts"]


def test_existing_session_only_stops_on_auth_state_without_prompt_or_navigation() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=False)
    page.url = "https://id.tbank.ru/auth/step"
    prompts: list[str] = []
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda message: prompts.append(message) or "",
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.EXISTING_SESSION_ONLY,
        authorization_source=AuthorizationSource.SCHEDULED,
    )
    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "auth_required"
    assert prompts == []
    assert page.visited == []


def test_authorization_diagnostics_are_structured_allowlisted_and_timed() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=False)
    page.url = "https://www.tbank.ru/auth/login/?token=must-not-be-recorded"
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: "sensitive text must not be recorded",
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.EXISTING_SESSION_ONLY,
        authorization_source=AuthorizationSource.MCP,
    )

    events = capture.summary()["authorization_diagnostics"]
    assert events[0]["event"] == "check_started"
    assert any(event["event"] == "policy_selected" for event in events)
    assert any(event["event"] == "authorization_missing" for event in events)
    assert all(isinstance(event["duration_ms"], int) for event in events)
    assert all(event["source"] == "mcp" for event in events)
    assert all(
        "token" not in str(event) and "sensitive text" not in str(event)
        for event in events
    )


def test_noninteractive_policy_never_invokes_tid_credential_provider(monkeypatch) -> None:
    calls = []

    class TIdFormPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://id.tbank.ru/auth/step"

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=True, count=4)
            return super().locator(selector)

    class ForbiddenProvider:
        def __init__(self, *, context) -> None:
            pass

        def authenticate(self, _page):
            calls.append("called")
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider", ForbiddenProvider
    )
    capture = TBankCapture()
    page = TIdFormPage(capture)
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: "",
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.EXISTING_SESSION_ONLY,
        authorization_source=AuthorizationSource.SCHEDULED,
    )

    assert calls == []
    assert capture.summary()["stop_reason"] == "auth_required"


@pytest.mark.parametrize(
    "source", [AuthorizationSource.SCHEDULED, AuthorizationSource.MCP]
)
def test_bank_supported_policy_recovers_expired_session_before_read_only_capture(
    monkeypatch, source, tmp_path
) -> None:
    class ReadyFormPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://id.tbank.ru/auth/step"

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=True, count=4)
            return super().locator(selector)

    calls: list[str] = []

    class Provider:
        failure_code = None

        def __init__(self, *, context) -> None:
            pass

        def authenticate(self, page):
            calls.append("one-shot")
            assert page.url == "https://id.tbank.ru/auth/step"
            assert page.locator(
                'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible'
            ).count() == 4
            page.signed_in = True
            page.url = "https://www.tbank.ru/"
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider", Provider
    )
    capture = TBankCapture()
    page = ReadyFormPage(capture)

    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: pytest.fail("noninteractive refresh prompted"),
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=source,
    )

    assert calls == ["one-shot"]
    assert page.visited == ["operations", "accounts"]
    assert capture.operations_status.status == "success"
    assert capture.accounts_status.status == "success"
    diagnostics = capture.summary()["authorization_diagnostics"]
    assert any(
        event["event"] == "state_detected"
        and event["state"] == AuthorizationState.AUTH_REQUIRED.value
        for event in diagnostics
    )
    assert any(event["event"] == "authorization_confirmed" for event in diagnostics)
    assert all(event["source"] == source.value for event in diagnostics)
    assert any(
        event["event"] == "provider_selected"
        and event["provider"] == "t_id_credential_manager"
        for event in diagnostics
    )
    assert any(
        event["event"] == "provider_result" and event["outcome"] == "authenticated"
        for event in diagnostics
    )
    assert all(isinstance(event["duration_ms"], int) for event in diagnostics)
    capture.accounts_data_received_at = capture.accounts_status.received_at
    capture.operations_data_received_at = capture.operations_status.received_at
    repository = SQLiteRepository(tmp_path / "synthetic-expired-session.sqlite3")
    result = persist_capture(repository, capture)
    latest = repository.latest_sync()
    assert result["operations"] == 1
    assert result["accounts"] == 1
    assert latest is not None
    assert latest["operations_received_at"] is not None
    assert latest["accounts_received_at"] is not None
    assert len(repository.list_persisted_transactions()) == 1


@pytest.mark.parametrize("wait_step_seconds", [0.01, 5.0])
def test_bank_supported_policy_waits_for_delayed_tid_redirect_and_form(
    monkeypatch, wait_step_seconds: float,
) -> None:
    calls: list[str] = []
    clock = [0.0]
    monkeypatch.setattr(
        "easy_finance.services.automated_sync.time.monotonic", lambda: clock[0]
    )

    class DelayedTIdPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.wait_count = 0
            self.quick_form_ready = False

        def wait_for_timeout(self, milliseconds: int) -> None:
            super().wait_for_timeout(milliseconds)
            self.wait_count += 1
            clock[0] += wait_step_seconds
            if self.wait_count == 4:
                self.url = "https://id.tbank.ru/auth/step"
                self.quick_form_ready = True

        def locator(self, selector: str) -> FakeLocator:
            if (
                selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible'
                and self.quick_form_ready
            ):
                return FakeLocator(visible=True, count=4)
            return super().locator(selector)

    class Provider:
        failure_code = None

        def __init__(self, *, context) -> None:
            pass

        def authenticate(self, page):
            calls.append("one-shot")
            assert page.url == "https://id.tbank.ru/auth/step"
            assert page.locator(
                'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible'
            ).count() == 4
            page.signed_in = True
            page.url = "https://www.tbank.ru/"
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider", Provider
    )
    capture = TBankCapture()
    page = DelayedTIdPage(capture)

    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: pytest.fail("noninteractive refresh prompted"),
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.MCP,
        auth_timeout_seconds=60,
        poll_interval_ms=10,
    )

    assert page.wait_count == 4
    assert calls == ["one-shot"]
    assert capture.stopped is False
    assert page.visited == ["operations", "accounts"]
    events = capture.summary()["authorization_diagnostics"]
    event_names = [event["event"] for event in events]
    wait_finished = next(
        event for event in events if event["event"] == "authorization_wait_finished"
    )
    form_events = [event for event in events if event["event"] == "form_detected"]
    provider_index = event_names.index("provider_selected")
    assert wait_finished["outcome"] == "stabilized"
    assert wait_finished["form"] == "pin"
    assert form_events[-1]["form"] == "pin"
    assert event_names.index("authorization_wait_finished") < provider_index
    assert event_names.index("provider_selected") < event_names.index("authorization_confirmed")
    assert all(isinstance(event["duration_ms"], int) for event in events)
    assert all(
        set(event) == {
            "event", "source", "policy", "state", "form", "provider", "outcome",
            "reason", "duration_ms",
        }
        for event in events
    )


def test_bank_supported_policy_fails_closed_when_login_ui_never_stabilizes(
    monkeypatch,
) -> None:
    calls: list[str] = []

    class ForbiddenProvider:
        def __init__(self, *, context) -> None:
            pass

        def authenticate(self, _page):
            calls.append("called")
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider",
        ForbiddenProvider,
    )
    capture = TBankCapture()
    page = FakePage(capture, signed_in=False)

    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: pytest.fail("noninteractive refresh prompted"),
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.SCHEDULED,
        auth_timeout_seconds=0.01,
        poll_interval_ms=1,
    )

    assert calls == []
    assert capture.stopped is True
    assert capture._stop_message == "quick_login_form_not_detected"
    assert page.visited == []
    finished = next(
        event for event in capture.summary()["authorization_diagnostics"]
        if event["event"] == "authorization_wait_finished"
    )
    assert finished["outcome"] == "timeout"
    assert finished["reason"] == "quick_login_form_not_detected"


@pytest.mark.parametrize(
    "failure_code,outcome,stop_reason",
    [
        (
            "additional_verification_required",
            AuthenticationOutcome.AUTH_REQUIRED,
            "additional_verification_required",
        ),
        ("credential_missing", AuthenticationOutcome.AUTH_REQUIRED, "t_id_credential_missing"),
        ("provider_error", AuthenticationOutcome.PROVIDER_ERROR, "authentication_provider_error"),
        (
            "authorization_not_confirmed",
            AuthenticationOutcome.NOT_CONFIRMED,
            "authorization_not_confirmed",
        ),
        ("invalid_credentials", AuthenticationOutcome.INVALID_CREDENTIALS, "invalid_credentials"),
    ],
)
def test_bank_supported_policy_fails_closed_when_recovery_needs_more_checks(
    monkeypatch, failure_code, outcome, stop_reason
) -> None:
    class ReadyFormPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://id.tbank.ru/auth/step"

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=True, count=4)
            return super().locator(selector)

    class ChallengeProvider:
        def __init__(self, *, context) -> None:
            self.failure_code = failure_code

        def authenticate(self, _page):
            return outcome

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider",
        ChallengeProvider,
    )
    capture = TBankCapture()
    page = ReadyFormPage(capture)
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: pytest.fail("must stop instead of prompting"),
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.MCP,
    )

    assert capture.stopped is True
    assert capture._stop_message == stop_reason
    assert page.visited == []
    assert capture.operations_status.received_at is None
    assert capture.accounts_status.received_at is None


def test_bank_supported_policy_rejects_non_automatic_launch_source() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=False)
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: pytest.fail("unsupported policy/source pair prompted"),
        on_stage=lambda _message: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.TRAY,
    )

    assert capture._stop_message == "authorization_policy_not_applicable"
    assert capture.sync_lifecycle.authorization_state == "auth_required"
    assert page.visited == []


def test_cli_manual_wait_does_not_invoke_tid_provider_when_form_appears(monkeypatch) -> None:
    calls = []

    class TIdFormPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://id.tbank.ru/auth/step"

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=True, count=4)
            return super().locator(selector)

    class ForbiddenProvider:
        def __init__(self, *, context) -> None:
            pass

        def authenticate(self, _page):
            calls.append("called")
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider", ForbiddenProvider
    )
    capture = TBankCapture()
    page = TIdFormPage(capture)
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _message: "",
        on_stage=lambda _message: None,
        auth_timeout_seconds=0,
        authorization_policy=AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT,
        authorization_source=AuthorizationSource.CLI,
    )

    assert calls == []
    assert capture.summary()["stop_reason"] == "auth_required"


def test_missing_endpoint_response_stops_at_bounded_timeout() -> None:
    capture = TBankCapture()
    page = FakePage(capture, signed_in=True)
    page.missing.add("operations")

    _run(page, capture, dataset_timeout_seconds=0.01)

    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "operations_response_timeout"


def test_unconfirmed_auth_stops_before_any_read_navigation() -> None:
    capture = TBankCapture()
    page = FakePage(capture)

    _run(page, capture, prior_profile=True, auth_timeout_seconds=0)

    assert capture.stopped is True
    assert capture.summary()["stop_reason"] == "auth_required"
    assert page.visited == []


def test_authorization_state_detects_pin_and_additional_verification() -> None:
    capture = TBankCapture()
    page = FakePage(capture)
    page.pin = True
    assert authorization_state(page, prior_profile=True) is AuthorizationState.PIN_REQUIRED
    page.pin = False
    page.challenge = True
    assert (
        authorization_state(page, prior_profile=True)
        is AuthorizationState.ADDITIONAL_CHECK
    )


def test_terminal_pin_reader_can_fill_only_a_synthetic_page(monkeypatch, capsys) -> None:
    monkeypatch.setattr("easy_finance.auth.pin.getpass", lambda _prompt: "synthetic-pin")

    class SyntheticPage:
        url = "http://synthetic.invalid/pin"

        def __init__(self) -> None:
            self.value = ""

        def fill(self, value: str) -> None:
            self.value = value

    page = SyntheticPage()
    fill_synthetic_pin_field(TerminalPinReader(), page)

    assert page.url.startswith("http://synthetic.invalid/")
    assert page.value == "synthetic-pin"
    assert capsys.readouterr().out == ""


def test_terminal_pin_field_refuses_the_bank_origin_before_reading_pin(monkeypatch) -> None:
    class BankLikePage:
        url = "https://www.tbank.ru/auth/login/"

        def fill(self, _value: str) -> None:
            raise AssertionError("bank page must never receive terminal PIN")

    def reject_pin_read(_prompt: str) -> str:
        raise AssertionError("PIN must not be read")

    monkeypatch.setattr("easy_finance.auth.pin.getpass", reject_pin_read)
    try:
        fill_synthetic_pin_field(TerminalPinReader(), BankLikePage())
    except ValueError as error:
        assert "synthetic test page" in str(error)
    else:
        raise AssertionError("bank origin was accepted")


def test_gui_pin_reader_uses_masked_input_on_synthetic_page(monkeypatch) -> None:
    from tkinter import simpledialog

    calls: list[dict[str, object]] = []

    def askstring(title: str, prompt: str, **kwargs: object) -> str:
        calls.append({"title": title, "prompt": prompt, **kwargs})
        return "synthetic-gui-pin"

    monkeypatch.setattr(simpledialog, "askstring", askstring)

    class SyntheticPage:
        url = "http://synthetic.invalid/pin"
        value = ""

        def fill(self, value: str) -> None:
            self.value = value

    page = SyntheticPage()
    fill_synthetic_pin_field(TkPinReader(), page)

    assert calls[0]["show"] == "*"
    assert "synthetic.invalid" in str(calls[0]["prompt"])
    assert page.value == "synthetic-gui-pin"


def test_sync_failure_categories_separate_auth_navigation_and_network() -> None:
    assert classify_sync_failure({"stop_reason": "authorization_timeout"}) == "authorization"
    assert (
        classify_sync_failure({"stop_reason": "operations_manual_navigation_cancelled"})
        == "navigation"
    )
    assert classify_sync_failure({"stop_reason": "access_denied"}) == "bank_access"
    assert (
        classify_sync_failure({"stop_reason": "operations_response_timeout"})
        == "network_timeout"
    )


@pytest.mark.parametrize(
    "stop_reason",
    [
        "additional_verification_required",
        "session_expired",
        "auth_required",
        "pin_required",
        "invalid_credentials",
        "t_id_credential_missing",
    ],
)
def test_desktop_auth_gate_and_scheduler_use_same_auth_failure_set(stop_reason: str) -> None:
    from easy_finance.desktop.app import _requires_manual_auth

    result: dict[str, object] = {"stop_reason": stop_reason}
    assert _requires_manual_auth(result) is True
    assert classify_sync_failure(result) == "authorization"


@pytest.mark.parametrize(
    "stop_reason",
    [
        "authorization_timeout",
        "authorization_not_confirmed",
        "quick_login_form_not_detected",
        "t_id_form_not_ready",
    ],
)
def test_uncertain_auth_outcomes_do_not_require_manual_relogin(stop_reason: str) -> None:
    from easy_finance.desktop.app import _requires_manual_auth, _scheduled_outcome

    result: dict[str, object] = {"stop_reason": stop_reason}
    assert _requires_manual_auth(result) is False
    assert _scheduled_outcome(result) == f"RETRY_TRANSIENT:{stop_reason}"


@pytest.mark.parametrize("ui_delay_seconds", [0.0, 20.0, 59.0, 61.0])
def test_t_id_provider_types_only_masked_digits_and_continues_after_confirmed_auth(
    monkeypatch, ui_delay_seconds: float,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(
        "easy_finance.services.automated_sync.time.monotonic", lambda: clock[0]
    )

    class Cell:
        def __init__(self, page, index: int) -> None:
            self.page = page
            self.index = index

        def input_value(self) -> str:
            if self.index == 3 and self.page.authenticated:
                raise RuntimeError("synthetic form navigated after submission")
            return self.page.values[self.index]

        def is_enabled(self) -> bool:
            return self.index == 0 or bool(self.page.values[self.index - 1])

        def press_sequentially(self, _character: str) -> None:
            self.page.values[self.index] = "•"
            if self.index == 3:
                self.page.submitted = True
                self.page.url = "https://www.tbank.ru/"
                self.page.authenticated = ui_delay_seconds == 0

    class Fields:
        def __init__(self, page) -> None:
            self.page = page

        def count(self) -> int:
            return 4

        def nth(self, index: int) -> Cell:
            return Cell(self.page, index)

    class Page:
        url = "https://id.tbank.ru/auth/step"

        def __init__(self) -> None:
            self.values = ["", "", "", ""]
            self.authenticated = False
            self.submitted = False

        def locator(self, selector: str):
            if "input[type=\"text\"]" in selector:
                return Fields(self)
            return FakeLocator(visible=False, count=0)

        def get_by_role(self, role: str, name):
            authenticated_navigation = (
                self.authenticated
                and role == "link"
                and (name.search("Account") or name.search("History"))
            )
            return FakeLocator(visible=authenticated_navigation, count=1)

        def wait_for_timeout(self, milliseconds: int) -> None:
            clock[0] += milliseconds / 1000
            if self.submitted and clock[0] >= ui_delay_seconds:
                self.authenticated = True

    class Context:
        def __init__(self, page) -> None:
            self.pages = [page]

    class Credentials:
        def get_for(self, _purpose):
            return "1234"

    page = Page()
    provider = CredentialManagerTIdProvider(Credentials(), context=Context(page))

    result = provider.authenticate(page)

    assert page.values == ["•", "•", "•", "•"]
    assert page.submitted
    if ui_delay_seconds < 60:
        assert result is AuthenticationOutcome.AUTHENTICATED, provider.failure_code
        assert provider.failure_code is None
    else:
        assert result is AuthenticationOutcome.NOT_CONFIRMED
        assert provider.failure_code == "authorization_not_confirmed"


def test_t_id_provider_reports_missing_credential_without_revealing_data() -> None:
    class Fields:
        def count(self) -> int:
            return 4

    class Page:
        url = "https://id.tbank.ru/auth/step"

        def locator(self, _selector: str) -> Fields:
            return Fields()

    class Credentials:
        def get_for(self, _purpose):
            return None

    provider = CredentialManagerTIdProvider(Credentials())
    result = provider.authenticate(Page())

    assert result is AuthenticationOutcome.AUTH_REQUIRED
    assert provider.failure_code == "credential_missing"


def test_current_page_skips_a_closed_redirect_tab_when_an_open_tab_remains() -> None:
    class TargetClosedError(Exception):
        pass

    class ClosedPage:
        url = "https://id.tbank.ru/auth/step"

        def is_closed(self) -> bool:
            return True

        def locator(self, _selector: str):
            raise TargetClosedError("target page, context or browser has been closed")

    capture = TBankCapture()
    active_page = FakePage(capture, signed_in=True)
    closed_page = ClosedPage()
    context = FakeContext(active_page)
    context.pages = [active_page, closed_page]

    assert _current_page(closed_page, context, prior_profile=True) is active_page


def test_current_page_waits_briefly_for_redirect_tab_registration() -> None:
    class ClosedPage:
        url = "https://www.tbank.ru/auth/login/"

        def is_closed(self) -> bool:
            return True

    capture = TBankCapture()
    active_page = FakePage(capture, signed_in=True)

    class Context:
        @property
        def pages(self):
            return []

        def wait_for_event(self, event: str, *, timeout: int):
            assert event == "page"
            assert timeout == 3_000
            return active_page

    assert _current_page(ClosedPage(), Context(), prior_profile=True) is active_page


def test_automated_sync_waits_for_dynamically_mounted_tid_fields(monkeypatch) -> None:
    class DelayedFormPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://id.tbank.ru/auth/step"
            self.form_ready = False

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=self.form_ready, count=4)
            return super().locator(selector)

        def wait_for_timeout(self, milliseconds: int) -> None:
            self.form_ready = True
            super().wait_for_timeout(milliseconds)

    calls: list[bool] = []

    class Provider:
        def __init__(self, *, context) -> None:
            self.context = context

        def authenticate(self, page):
            calls.append(True)
            page.signed_in = True
            page.url = "https://www.tbank.ru/"
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider", Provider
    )
    capture = TBankCapture()
    page = DelayedFormPage(capture)

    notices = _run(page, capture, prior_profile=True)

    assert calls == [True]
    assert any("T-ID quick-login form detected" in message for message in notices)
    assert page.visited == ["operations", "accounts"]


def test_automated_sync_autofills_tid_form_that_appears_during_manual_auth_wait(
    monkeypatch,
) -> None:
    class DelayedRedirectPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://www.tbank.ru/auth/login/"
            self.form_ready = False

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=self.form_ready, count=4)
            return super().locator(selector)

        def wait_for_timeout(self, milliseconds: int) -> None:
            if not self.form_ready:
                self.url = "https://id.tbank.ru/auth/step"
                self.form_ready = True
            super().wait_for_timeout(milliseconds)

    calls: list[bool] = []

    class Provider:
        def __init__(self, *, context) -> None:
            self.context = context

        def authenticate(self, page):
            calls.append(True)
            page.signed_in = True
            page.url = "https://www.tbank.ru/"
            return AuthenticationOutcome.AUTHENTICATED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider", Provider
    )
    capture = TBankCapture()
    page = DelayedRedirectPage(capture)

    notices = _run(page, capture, prior_profile=True)

    assert calls == [True]
    assert any("T-ID returned to the bank UI" in message for message in notices)
    assert page.visited == ["operations", "accounts"]


def test_missing_tid_credential_stops_without_manual_fallback(monkeypatch) -> None:
    class ReadyFormPage(FakePage):
        def __init__(self, capture) -> None:
            super().__init__(capture)
            self.url = "https://id.tbank.ru/auth/step"

        def locator(self, selector: str) -> FakeLocator:
            if selector == 'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible':
                return FakeLocator(visible=True, count=4)
            return super().locator(selector)

    calls: list[bool] = []

    class MissingCredentialProvider:
        def __init__(self, *, context) -> None:
            self.failure_code = "credential_missing"

        def authenticate(self, _page):
            calls.append(True)
            return AuthenticationOutcome.AUTH_REQUIRED

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider",
        MissingCredentialProvider,
    )
    capture = TBankCapture()
    page = ReadyFormPage(capture)

    _run(page, capture, prior_profile=True)

    assert calls == [True]
    assert capture._stop_message == "t_id_credential_missing"
    assert page.visited == []


def test_refresh_paths_reuse_the_same_persistent_profile(tmp_path, monkeypatch) -> None:
    from easy_finance.auth.browser import persistent_firefox_context
    from easy_finance.auth.policy import uses_background_browser

    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    launches = []
    closes = []

    class Context:
        def close(self):
            closes.append(True)

    class Firefox:
        def launch_persistent_context(self, path, **options):
            launches.append((path, options))
            return Context()

    class Playwright:
        firefox = Firefox()

    paths = [
        (AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT, AuthorizationSource.TRAY, False),
        (AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS, AuthorizationSource.SCHEDULED, True),
        (AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS, AuthorizationSource.MCP, True),
    ]
    for policy, source, expected_headless in paths:
        headless = uses_background_browser(policy, source)
        assert headless is expected_headless
        with persistent_firefox_context(Playwright(), headless=headless):
            pass
    assert launches == [
        (
            str(tmp_path / "tbank-firefox-profile"),
            {"headless": headless, "accept_downloads": False, "service_workers": "block"},
        )
        for _, _, headless in paths
    ]
    assert len(closes) == 3


def test_operations_login_redirect_is_not_immediately_expired() -> None:
    capture = TBankCapture()

    class RedirectPage(FakePage):
        def __init__(self):
            super().__init__(capture, signed_in=True)
            self.redirect_pending = False
            self.waits = 0

        def goto(self, url, *, wait_until, timeout):
            self.redirect_pending = True
            self.signed_in = False
            self.url = "https://www.tbank.ru/auth/login/"
            self.target = (url, wait_until, timeout)

        def wait_for_timeout(self, milliseconds):
            if self.redirect_pending:
                self.waits += 1
                if self.waits == 3:
                    self.redirect_pending = False
                    url, wait_until, timeout = self.target
                    super().goto(url, wait_until=wait_until, timeout=timeout)
            super().wait_for_timeout(milliseconds)

    page = RedirectPage()
    run_automated_sync_flow(
        page,
        capture,
        context=FakeContext(page),
        prior_profile=True,
        prompt=lambda _: pytest.fail("unexpected prompt"),
        on_stage=lambda _: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.SCHEDULED,
        dataset_timeout_seconds=0.1,
    )
    assert page.waits == 3
    assert not capture.stopped
    assert capture.sync_lifecycle.operations_navigation_state == "reached"


def test_persistent_login_after_redirect_wait_is_not_proof_of_expiry() -> None:
    capture = TBankCapture()

    class LoginPage(FakePage):
        def goto(self, url, *, wait_until, timeout):
            self.signed_in = False
            self.url = "https://www.tbank.ru/auth/login/"

    page = LoginPage(capture, signed_in=True)
    run_automated_sync_flow(
        page, capture, context=FakeContext(page), prior_profile=True,
        prompt=lambda _: pytest.fail("unexpected prompt"), on_stage=lambda _: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.MCP,
    )
    assert capture.summary()["stop_reason"] == "auth_required"


@pytest.mark.parametrize("partial", [False, True])
def test_desktop_committed_lifecycle_survives_summary_and_next_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial: bool,
) -> None:
    def synthetic_capture(*, on_capture, **_kwargs):
        capture = TBankCapture()
        _run(FakePage(capture, signed_in=True), capture)
        operation = capture.captured_operations[0]
        capture.captured_operations[0] = replace(
            operation, transaction=operation.transaction.model_copy(
                update={"occurred_at": datetime(2026, 1, 1, tzinfo=UTC)}
            ),
        )
        if partial:
            capture.accounts_status.status = "partial"
        summary = capture.summary()
        assert summary["sync_lifecycle"]["persistence_state"] == "not_started"
        on_capture(capture)
        return summary

    monkeypatch.setattr(
        "easy_finance.services.tbank_capture.capture_with_browser", synthetic_capture,
    )
    monkeypatch.setattr(desktop_app, "SyncResourceMonitor", MagicMock)
    app = DesktopApplication.__new__(DesktopApplication)
    app.database = tmp_path / "finance.sqlite3"
    now = [1000.0]
    app.coordinator = LocalSyncCoordinator(
        tmp_path / "state.json", cooldown_seconds=1, clock=lambda: now[0],
    )
    app._sync_completed = threading.Event()
    results = []

    def sync_action() -> bool | str:
        assert app.coordinator.begin_manual_refresh()
        app._run_manual_sync()
        results.append(app._sync_result)
        return _scheduled_outcome(app._sync_result)

    app.scheduler = AutonomousSyncScheduler(
        sync_action=sync_action, access_allowed=lambda: True,
        interval_seconds=900, clock=lambda: now[0],
    )
    for now[0] in (1900.0, 2800.0):
        app.scheduler.run_due()
        result = results[-1]
        assert result["status"] == ("partial" if partial else "success")
        assert result["accounts_complete"] is (not partial)
        assert result["sync_lifecycle"]["persistence_state"] == "saved"
        assert app.scheduler.state == "idle"
        state = app.coordinator.status(last_sync_at=None)
        assert state["last_sync_lifecycle"]["persistence_state"] == "saved"
        assert SQLiteRepository(app.database).count_transactions() == 1
    assert len(results) == 2


def test_sqlite_commit_failure_never_marks_capture_saved(tmp_path: Path) -> None:
    class ForeignKeyRepository(SQLiteRepository):
        def _connect(self):
            connection = super()._connect()
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

    repository = ForeignKeyRepository(tmp_path / "finance.sqlite3")
    connection = repository._connect()
    try:
        connection.executescript(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY);"
            "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id) "
            "DEFERRABLE INITIALLY DEFERRED);"
            "CREATE TRIGGER fail_commit AFTER INSERT ON sync_runs "
            "BEGIN INSERT INTO child VALUES (1); END;"
        )
    finally:
        connection.close()
    capture = TBankCapture()
    _run(FakePage(capture, signed_in=True), capture)
    result = persist_capture(repository, capture)
    assert result["status"] == "failed"
    assert capture.sync_lifecycle.persistence_state == "failed"
    assert repository.count_transactions() == 0
    assert not _scheduled_outcome(
        {"status": "failed", "sync_lifecycle": capture.sync_lifecycle.as_dict()}
    )


def test_scheduler_rejects_missing_operations_auth_revocation_and_pause(tmp_path: Path) -> None:
    capture = TBankCapture()
    capture.sync_lifecycle.authorization_state = "authenticated"
    capture.sync_lifecycle.operations_navigation_state = "reached"
    capture.sync_lifecycle.browser_session_state = "closed"
    capture.sync_lifecycle.persistence_state = "saved"
    assert _scheduled_outcome(
        {"status": "partial", "sync_lifecycle": capture.sync_lifecycle.as_dict()}
    ) is False
    assert _scheduled_outcome(
        {"status": "failed", "stop_reason": "auth_required"}
    ) == "AUTH_REQUIRED"

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    access = AccessManager(coordinator, owner_pid=123, process_exists=lambda _pid: True,
                           process_created_at=lambda _pid: 123.0)
    access.grant()
    assert access.revoke()
    assert access.status().state is AccessState.REVOKED
    calls = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: calls.append(1) or True,
        access_allowed=lambda: access.status().pass_access_on,
        interval_seconds=900, clock=lambda: 1000,
    )
    scheduler.run_due(now=1900)
    assert scheduler.state == "waiting_access"
    scheduler.set_paused(True)
    access.grant()
    scheduler.run_due(now=2800)
    scheduler.run_due(now=3700)
    assert scheduler.state == "paused"
    assert calls == []
