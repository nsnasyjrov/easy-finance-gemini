import sys
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace

import pytest

from easy_finance.auth.browser import (
    PROFILE_MARKER,
    BlockedRequestInfo,
    BrowserUnavailable,
    ProfileOwnershipError,
    _guard_browser_request,
    blocked_request_info,
    browser_exception_category,
    delete_local_profile,
    ensure_browser_profile,
    is_allowed_bank_url,
    is_allowed_browser_request,
    local_profile_status,
    open_manual_login,
    persistent_firefox_context,
)
from easy_finance.models import SessionStatus
from easy_finance.security.diagnostics import safe_error_message
from easy_finance.security.paths import browser_profile_dir, data_dir


def test_existing_profile_is_unknown_until_supported_check_exists(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    browser_profile_dir().mkdir(parents=True)

    assert local_profile_status() is SessionStatus.UNKNOWN


def test_existing_unowned_profile_cannot_be_opened_or_deleted(tmp_path, monkeypatch) -> None:
    from contextlib import nullcontext

    import playwright.sync_api

    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: nullcontext(None))
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    profile = browser_profile_dir()
    profile.mkdir(parents=True)
    marker = profile / "existing-user-data"
    marker.write_text("preserve", encoding="utf-8")
    (profile / PROFILE_MARKER).write_text("easy-finance:tbank-profile:v1\n", encoding="utf-8")

    with pytest.raises(ProfileOwnershipError):
        ensure_browser_profile()
    with pytest.raises(ProfileOwnershipError):
        open_manual_login()
    with pytest.raises(ProfileOwnershipError):
        delete_local_profile()

    assert marker.read_text(encoding="utf-8") == "preserve"


def test_connector_created_profile_has_ownership_marker_and_can_be_deleted(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    profile = ensure_browser_profile()
    assert (tmp_path / ".tbank-firefox-profile-owner").is_file()
    database = data_dir() / "finance.sqlite3"
    database.write_text("keep", encoding="utf-8")

    assert local_profile_status() is SessionStatus.UNKNOWN
    delete_local_profile()

    assert not profile.exists()
    assert database.read_text(encoding="utf-8") == "keep"


def test_corrupt_profile_marker_is_unknown_and_preserved(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    profile = browser_profile_dir()
    profile.mkdir(parents=True)
    (profile / ".easy-finance-profile").write_text("unexpected", encoding="utf-8")

    assert local_profile_status() is SessionStatus.UNKNOWN
    with pytest.raises(ProfileOwnershipError):
        delete_local_profile()
    assert profile.exists()


def test_profile_path_that_is_a_regular_file_is_unknown(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    profile = browser_profile_dir()
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("not a directory", encoding="utf-8")

    assert local_profile_status() is SessionStatus.UNKNOWN


def test_orphaned_owner_record_is_unknown_and_not_deleted(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    owner = tmp_path / ".tbank-firefox-profile-owner"
    owner.write_text("stale", encoding="utf-8")

    assert local_profile_status() is SessionStatus.UNKNOWN
    with pytest.raises(ProfileOwnershipError):
        delete_local_profile()
    assert owner.exists()


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://www.tbank.ru/", True),
        ("https://id.tbank.ru/login", True),
        ("https://tbank.ru.evil.example/login", False),
        ("https://example.com/collect", False),
        ("http://www.tbank.ru/", False),
        ("https://www.tbank.ru:4443/", False),
        ("https://synthetic-user:synthetic-password@www.tbank.ru/", False),
    ],
)
def test_manual_browser_network_allowlist(url: str, allowed: bool) -> None:
    assert is_allowed_bank_url(url) is allowed


def test_external_browser_request_is_aborted() -> None:
    class Request:
        url = "https://example.com/collect"
        method = "GET"
        resource_type = "fetch"

    class Route:
        request = Request()
        aborted = False
        continued = False

        def abort(self, _reason: str) -> None:
            self.aborted = True

        def continue_(self) -> None:
            self.continued = True

    route = Route()
    _guard_browser_request(route)

    assert route.aborted is True
    assert route.continued is False


def test_blocked_request_diagnostic_excludes_url_details() -> None:
    class Request:
        url = "https://www.example.invalid/script.js?token=synthetic-secret"
        method = "GET"
        resource_type = "script"

    class Route:
        request = Request()
        aborted = False

        def abort(self, _reason: str) -> None:
            self.aborted = True

        def continue_(self) -> None:
            raise AssertionError("External requests must be blocked")

    diagnostics: set[BlockedRequestInfo] = set()
    route = Route()
    _guard_browser_request(route, diagnostics)

    assert diagnostics == {
        BlockedRequestInfo(
            domain="www.example.invalid",
            resource_type="script",
            reason="domain_not_allowlisted",
        )
    }
    assert "synthetic-secret" not in repr(diagnostics)


def test_tbank_auth_subdomain_is_allowed_without_adding_external_hosts() -> None:
    assert blocked_request_info(
        "https://id.tbank.ru/login?token=synthetic-secret", "document"
    ).reason == ""
    assert is_allowed_bank_url("https://id.tbank.ru/login?token=synthetic-secret")


def test_documented_tid_widget_script_is_narrowly_allowed() -> None:
    class Request:
        url = "https://sso-forms-prod.t-static.ru/tid/widget.js"
        method = "GET"
        resource_type = "script"

    class Route:
        request = Request()
        continued = False
        aborted = False
        abort_reason = ""

        def continue_(self) -> None:
            self.continued = True

        def abort(self, reason: str) -> None:
            self.aborted = True
            self.abort_reason = reason

    route = Route()
    diagnostics: set[BlockedRequestInfo] = set()
    _guard_browser_request(route, diagnostics)
    assert route.continued is True
    assert route.aborted is False
    assert diagnostics == set()


@pytest.mark.parametrize(
    ("url", "method", "resource_type", "allowed"),
    [
        ("https://sso-forms-prod.t-static.ru/tid/widget.js", "GET", "script", True),
        ("https://sso-forms-prod.t-static.ru/tid/widget.css?v=2", "GET", "stylesheet", True),
        ("https://sso-forms-prod.t-static.ru/other.js", "GET", "fetch", False),
        ("https://id.tbank-online.com/auth/init", "GET", "fetch", True),
        ("https://api-common.tbank-online.com/config", "GET", "fetch", True),
        ("https://web2web.tbank-online.com/auth/config", "GET", "fetch", True),
        ("https://id.tbank-online.com/auth/step", "GET", "document", True),
        ("https://id.tbank-online.com/auth/step", "POST", "document", False),
        ("https://id.tbank-online.com/auth/bootstrap", "POST", "fetch", True),
        ("https://id.tbank-online.com/auth/submit", "PUT", "fetch", False),
        ("https://id.tbank-online.com/auth/init", "GET", "xhr", False),
        ("https://evil.example/auth/init", "GET", "fetch", False),
        ("https://sso-forms-prod.t-static.ru/font.woff2", "GET", "font", True),
        ("https://sso-forms-prod.t-static.ru/icon.svg", "GET", "image", True),
        ("https://sso-forms-prod.t-static.ru/worker", "GET", "other", False),
        ("https://sso-captcha-0.t-static.ru/captcha.js", "GET", "script", True),
        ("https://fingerprint.t-static.ru/fingerprint.js", "GET", "script", True),
        ("https://fingerprint.t-static.ru/pixel", "GET", "image", False),
        ("https://other.t-static.ru/tid/widget.js", "GET", "script", False),
        ("http://sso-forms-prod.t-static.ru/tid/widget.js", "GET", "script", False),
        ("https://sso-forms-prod.t-static.ru:444/tid/widget.js", "GET", "script", False),
        ("https://sso-forms-prod.t-static.ru/tid/widget.js", "POST", "script", False),
    ],
)
def test_t_id_allowlist_is_limited_to_official_styles_and_scripts(
    url: str, method: str, resource_type: str, allowed: bool
) -> None:
    assert is_allowed_browser_request(url, method, resource_type) is allowed


def test_missing_profile_is_reported_as_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))

    assert local_profile_status() is SessionStatus.MISSING


def test_manual_login_does_not_accept_credentials() -> None:
    with pytest.raises(TypeError):
        open_manual_login("password")  # type: ignore[call-arg]


def test_logout_removes_only_connector_owned_browser_profile(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    profile = ensure_browser_profile()
    (profile / "profile-data").write_text("synthetic secret", encoding="utf-8")
    database = data_dir() / "finance.sqlite3"
    database.write_text("keep", encoding="utf-8")

    delete_local_profile()

    assert not profile.exists()
    assert database.read_text(encoding="utf-8") == "keep"


def test_explicit_logout_removes_owned_legacy_chromium_profile(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    token = b"a" * 64 + b"\n"
    legacy_profile = tmp_path / "tbank-browser-profile"
    legacy_profile.mkdir()
    (legacy_profile / PROFILE_MARKER).write_bytes(token)
    (tmp_path / ".tbank-browser-profile-owner").write_bytes(token)
    ensure_browser_profile()

    delete_local_profile()

    assert not legacy_profile.exists()
    assert not browser_profile_dir().exists()


@pytest.mark.parametrize("headless", [False, True])
def test_firefox_persistent_context_reuses_profile_and_keeps_state_after_close(
    tmp_path, monkeypatch, headless: bool
) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    opened_paths: list[str] = []

    class Context:
        def __init__(self, path: str) -> None:
            self.path = Path(path)

        def close(self) -> None:
            (self.path / "synthetic-session-state").write_text("kept", encoding="utf-8")

    class Firefox:
        def launch_persistent_context(self, path: str, **kwargs: object) -> Context:
            opened_paths.append(path)
            assert kwargs == {
                "headless": headless,
                "accept_downloads": False,
                "service_workers": "block",
            }
            return Context(path)

    class Playwright:
        firefox = Firefox()

    for raise_error in (False, True):
        try:
            with persistent_firefox_context(Playwright(), headless=headless) as _context:
                if raise_error:
                    raise ValueError("synthetic failure")
        except ValueError:
            assert raise_error

    profile = ensure_browser_profile()
    assert opened_paths == [str(profile), str(profile)]
    assert (profile / "synthetic-session-state").read_text(encoding="utf-8") == "kept"
    assert profile.exists()


def test_diagnostics_do_not_include_exception_text() -> None:
    message = safe_error_message(ValueError("token=secret and Coffee Shop 42.00"))

    assert "secret" not in message
    assert "Coffee Shop" not in message


def test_browser_exception_categories_are_specific_and_sanitized() -> None:
    class TimeoutError(Exception):
        pass

    class Error(Exception):
        pass

    assert browser_exception_category(TimeoutError("secret url")) == "timeout"
    assert browser_exception_category(Error("Target page, context or browser has been closed")) == (
        "target_closed"
    )
    assert browser_exception_category(Error("secret url")) == "playwright_error"
    assert (
        blocked_request_info(
            "https://sso-forms-prod.t-static.ru/form.js?token=secret", "fetch"
        ).reason
        == "resource_type_not_allowlisted"
    )
    assert (
        blocked_request_info(
            "https://sso-forms-prod.t-static.ru/form.js", "script", "POST"
        ).reason
        == "method_not_allowlisted"
    )


def test_login_goto_uses_domcontentloaded_and_logs_only_safe_blocked_fields(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))

    class Error(Exception):
        pass

    class TimeoutError(Error):
        pass

    class Page:
        def on(self, _event, _callback) -> None:
            pass

        def goto(self, _url, **kwargs) -> None:
            assert kwargs == {"wait_until": "domcontentloaded", "timeout": 30_000}
            raise TimeoutError("sensitive page URL")

    class Request:
        url = "https://tracker.example/pixel?token=synthetic-secret"
        method = "GET"
        resource_type = "image"

    class Route:
        request = Request()

        def abort(self, _reason) -> None:
            pass

        def continue_(self) -> None:
            raise AssertionError("external request must stay blocked")

    class Context:
        pages = [Page()]

        def __init__(self) -> None:
            self.close_calls = 0

        def route(self, _pattern, handler) -> None:
            handler(Route())

        def on(self, _event, _callback) -> None:
            pass

        def close(self) -> None:
            self.close_calls += 1
            raise Error("synthetic close failure")

    context = Context()

    class Firefox:
        def launch_persistent_context(self, _path, **_kwargs):
            return context

    class SyncPlaywright:
        def __enter__(self):
            return SimpleNamespace(firefox=Firefox())

        def __exit__(self, *_args):
            return False

    sync_api = ModuleType("playwright.sync_api")
    sync_api.Error = Error
    sync_api.sync_playwright = SyncPlaywright
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)

    with pytest.raises(BrowserUnavailable) as raised:
        open_manual_login()

    assert raised.value.stage == "open_bank_homepage"
    assert raised.value.category == "timeout"
    assert raised.value.cleanup_category == "playwright_error"
    assert context.close_calls == 1
    assert browser_profile_dir().exists()
    output = capsys.readouterr().out
    assert "domain=tracker.example type=image reason=domain_not_allowlisted" in output
    assert "synthetic-secret" not in output
    assert "pixel" not in output


def test_manual_browser_close_finishes_login_without_double_close(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    input_finished = Event()

    class Error(Exception):
        pass

    class Page:
        def on(self, event, callback) -> None:
            self.close_callback = callback if event == "close" else None

        def goto(self, _url, **_kwargs) -> None:
            pass

        def wait_for_timeout(self, _timeout) -> None:
            input_finished.set()
            self.close_callback()
            raise Error("Target page, context or browser has been closed")

    page = Page()

    class Context:
        pages = [page]

        def __init__(self) -> None:
            self.close_calls = 0
            self.close_callback = None

        def route(self, _pattern, _handler) -> None:
            pass

        def on(self, event, callback) -> None:
            self.close_callback = callback if event == "close" else None

        def close(self) -> None:
            self.close_calls += 1
            if self.close_callback:
                self.close_callback()
            raise Error("Target page, context or browser has been closed")

    context = Context()

    class Firefox:
        def launch_persistent_context(self, _path, **_kwargs):
            return context

    class SyncPlaywright:
        def __enter__(self):
            return SimpleNamespace(firefox=Firefox())

        def __exit__(self, *_args):
            return False

    sync_api = ModuleType("playwright.sync_api")
    sync_api.Error = Error
    sync_api.sync_playwright = SyncPlaywright
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr("builtins.input", lambda _prompt: input_finished.wait(1))

    open_manual_login()

    assert context.close_calls == 1
    assert browser_profile_dir().exists()
    assert "Browser window closed" in capsys.readouterr().out


def test_close_target_closed_does_not_mask_primary_context_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    class Error(Exception):
        pass

    class Context:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            raise Error("Target page, context or browser has been closed")

    context = Context()
    playwright = SimpleNamespace(
        firefox=SimpleNamespace(launch_persistent_context=lambda *_args, **_kwargs: context)
    )

    with pytest.raises(ValueError, match="primary"):
        with persistent_firefox_context(playwright):
            raise ValueError("primary")

    assert context.close_calls == 1
