from __future__ import annotations

from pathlib import Path
from time import perf_counter

import pytest
from playwright.sync_api import sync_playwright

from easy_finance.auth.provider import AuthenticationOutcome
from easy_finance.auth.synthetic_provider import SyntheticCredentialAuthenticationProvider
from easy_finance.desktop.credentials import CredentialStore

_FIXTURE = Path(__file__).parent / "fixtures" / "auth" / "synthetic_quick_login.html"
_ORIGIN = "https://synthetic.invalid"


class MemoryCredentialBackend:
    def __init__(self, value: str) -> None:
        self.value = value
        self.lookups: list[tuple[str, str]] = []

    def get_password(self, service: str, username: str) -> str | None:
        self.lookups.append((service, username))
        return self.value

    def set_password(self, _service: str, _username: str, password: str) -> None:
        self.value = password

    def delete_password(self, _service: str, _username: str) -> None:
        self.value = None


def _route_synthetic_only(page, html: str) -> None:
    def fulfill_or_abort(route) -> None:
        if route.request.url.startswith(_ORIGIN + "/"):
            route.fulfill(status=200, content_type="text/html", body=html)
        else:
            route.abort()

    page.route("**/*", fulfill_or_abort)


def test_playwright_fills_dynamic_four_digit_form_and_classifies_failures() -> None:
    with sync_playwright() as playwright:
        executable = Path(playwright.chromium.executable_path)
        if not executable.exists():
            pytest.skip("local Playwright Chromium is not installed")
        browser = playwright.chromium.launch(headless=True)
        try:
            html = _FIXTURE.read_text(encoding="utf-8")

            success_backend = MemoryCredentialBackend("2468")
            success_provider = SyntheticCredentialAuthenticationProvider(
                CredentialStore(backend=success_backend), field_timeout_ms=250
            )
            page = browser.new_page()
            _route_synthetic_only(page, html)
            page.goto(_ORIGIN + "/login", wait_until="domcontentloaded", timeout=2000)
            fields = page.locator("input[data-quick-code-index]")
            assert fields.count() == 4
            assert fields.nth(0).is_enabled()
            assert not fields.nth(1).is_enabled()

            started = perf_counter()
            success = success_provider.authenticate(page)
            elapsed_ms = (perf_counter() - started) * 1000
            print(f"synthetic four-field fill completed in {elapsed_ms:.1f} ms")
            assert success is AuthenticationOutcome.AUTHENTICATED
            assert success_provider.is_authenticated(page)
            assert success_backend.lookups == [("EasyFinance.LocalTest", "LOCAL_TEST_CREDENTIAL")]
            assert [fields.nth(i).input_value() for i in range(4)] == list("2468")
            page.close()

            wrong_provider = SyntheticCredentialAuthenticationProvider(
                CredentialStore(backend=MemoryCredentialBackend("9999")),
                field_timeout_ms=250,
            )
            wrong_page = browser.new_page()
            _route_synthetic_only(wrong_page, html)
            wrong_page.goto(_ORIGIN + "/login", wait_until="domcontentloaded", timeout=2000)
            assert (
                wrong_provider.authenticate(wrong_page)
                is AuthenticationOutcome.INVALID_CREDENTIALS
            )
            wrong_page.close()

            challenge_provider = SyntheticCredentialAuthenticationProvider(
                CredentialStore(backend=MemoryCredentialBackend("2468")),
                field_timeout_ms=250,
            )
            challenge_page = browser.new_page()
            _route_synthetic_only(challenge_page, html)
            challenge_page.goto(
                _ORIGIN + "/login?challenge=1",
                wait_until="domcontentloaded",
                timeout=2000,
            )
            assert (
                challenge_provider.authenticate(challenge_page)
                is AuthenticationOutcome.AUTH_REQUIRED
            )
            assert challenge_page.locator('[data-auth-challenge="required"]').is_visible()
            challenge_page.close()

            timeout_provider = SyntheticCredentialAuthenticationProvider(
                CredentialStore(backend=MemoryCredentialBackend("2468")),
                field_timeout_ms=100,
            )
            timeout_page = browser.new_page()
            _route_synthetic_only(timeout_page, html)
            timeout_page.goto(
                _ORIGIN + "/login?stuck=1",
                wait_until="domcontentloaded",
                timeout=2000,
            )
            started = perf_counter()
            assert (
                timeout_provider.authenticate(timeout_page)
                is AuthenticationOutcome.PROVIDER_ERROR
            )
            timeout_ms = (perf_counter() - started) * 1000
            assert timeout_ms < 1000
            timeout_page.close()
        finally:
            browser.close()
