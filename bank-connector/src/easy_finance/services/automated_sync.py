"""Drive only the bank's visible UI after manual authentication."""

import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
from easy_finance.auth.provider import AuthenticationOutcome, AuthenticationProvider
from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore


class AuthorizationState(StrEnum):
    ACTIVE = "active_session"
    PIN_REQUIRED = "pin_required"
    EXPIRED = "session_expired"
    AUTH_REQUIRED = "authentication_required"
    ADDITIONAL_CHECK = "additional_verification"
    UNKNOWN = "unknown"


_AUTH_PATHS = ("/auth/login", "/login")
_ACCOUNT_LINK = re.compile(
    r"(\u0441\u0447\u0435\u0442|\u043a\u0430\u0440\u0442|"
    r"\u043f\u0440\u043e\u0434\u0443\u043a\u0442|account|card)", re.I
)
_OPERATIONS_LINK = re.compile(
    r"(\u043e\u043f\u0435\u0440\u0430\u0446|\u0438\u0441\u0442\u043e\u0440|"
    r"\u043f\u043e\u043a\u0443\u043f|\u0432\u044b\u043f\u0438\u0441\u043a|"
    r"operation|history|transaction)", re.I
)
_OPERATIONS_UI_URL = "https://www.tbank.ru/mybank/operations/"
_OPERATIONS_UI_PATH = "/mybank/operations"
_ACCOUNTS_CAPTURE_PATH = "/api/common/v1/accounts_light_ib"
_OPERATIONS_CAPTURE_PATH = "/mybank/api/operations/timeline/public/legacy/v1/operations"
_PIN_SELECTOR = (
    "input[aria-label*='pin' i], input[aria-label*='пин' i], "
    "input[placeholder*='pin' i], input[placeholder*='пин' i], "
    "input[name*='pin' i]"
)
_T_ID_QUICK_LOGIN_SELECTOR = (
    'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible'
)
_ADDITIONAL_CHECK_SELECTOR = (
    "input[autocomplete='one-time-code'], input[name*='otp' i], "
    "iframe[src*='captcha' i], [data-testid*='captcha' i]"
)
_SYSTEM_NAV_SELECTOR = (
    "nav a, nav button, nav [role='link'], nav [role='button'], nav [role='menuitem'], "
    "[role='navigation'] a, [role='navigation'] button, "
    "[role='navigation'] [role='link'], [role='navigation'] [role='button'], "
    "[role='navigation'] [role='menuitem']"
)
_NAV_DIAGNOSTIC_WORDS = {
    "accounts": re.compile(r"счет|карт|продукт|account|card", re.I),
    "operations": re.compile(r"операц|истор|покуп|выписк|operation|history|transaction", re.I),
}

_AUTH_DIAGNOSTIC_EVENTS = {
    "check_started", "state_detected", "form_detected", "policy_selected",
    "provider_selected", "provider_result", "authorization_confirmed",
    "authorization_missing", "authorization_wait_started",
    "authorization_wait_finished", "check_finished",
}
_AUTH_DIAGNOSTIC_FORMS = {
    "signed_in", "login", "pin", "additional_check", "unknown",
}
_AUTH_DIAGNOSTIC_PROVIDERS = {"manual_browser", "t_id_credential_manager"}
_AUTH_DIAGNOSTIC_OUTCOMES = {
    "authenticated", "auth_required", "invalid_credentials", "not_confirmed",
    "provider_error", "not_invoked", "stabilized", "timeout",
}
_AUTH_DIAGNOSTIC_REASONS = {
    "authorization_timeout", "authorization_not_confirmed", "auth_required",
    "pin_required", "session_expired", "additional_verification_required",
    "unknown_authorization_state", "credential_missing", "provider_error",
    "invalid_credentials", "authentication_provider_error", "quick_login_form_not_detected",
    "t_id_credential_missing", "t_id_form_not_ready", "unexpected_auth_origin",
    "quick_login_form_mismatch", "credential_store_unavailable", "credential_invalid_format",
    "quick_login_form_not_ready", "quick_login_form_not_empty", "quick_login_cell_not_active",
    "quick_login_input_not_confirmed", "quick_login_next_cell_not_active",
    "authorization_policy_not_applicable",
}
_QUICK_ACCESS_FORM_WAIT_SECONDS = 60.0
_EXISTING_SESSION_REDIRECT_WAIT_SECONDS = 8.0
_UI_NAVIGATION_TIMEOUT_SECONDS = 120.0
_DATASET_TIMEOUT_SECONDS = 120.0


def _authorization_form(state: AuthorizationState, quick_login_form: bool) -> str:
    if quick_login_form:
        return "pin"
    if state is AuthorizationState.ACTIVE:
        return "signed_in"
    if state is AuthorizationState.PIN_REQUIRED:
        return "pin"
    if state is AuthorizationState.ADDITIONAL_CHECK:
        return "additional_check"
    if state in {AuthorizationState.AUTH_REQUIRED, AuthorizationState.EXPIRED}:
        return "login"
    return "unknown"


def _visible_count(page: Any, selector: str) -> int:
    locator = page.locator(selector)
    return sum(1 for index in range(locator.count()) if locator.nth(index).is_visible())


def _nav_matches(page: Any, pattern: re.Pattern[str]) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    for role in ("link", "button", "menuitem"):
        locator = page.get_by_role(role, name=pattern)
        for index in range(locator.count()):
            item = locator.nth(index)
            if item.is_visible():
                found.append((role, item))
    return found


def _safe_path(href: str) -> str:
    try:
        path = urlsplit(href).path
    except ValueError:
        return "/<redacted>"
    parts = [part for part in path.split("/") if part]
    if not parts:
        return "/"
    clean = [
        part if re.fullmatch(r"[A-Za-zА-Яа-я_-]{1,40}", part)
        and not re.fullmatch(r"[a-fA-F0-9]{12,}", part)
        else "<redacted>"
        for part in parts[:8]
    ]
    return "/" + "/".join(clean)


def _safe_nav_text(value: str) -> str | None:
    text = " ".join(value.split())
    if not text or len(text) > 80 or re.search(r"\d{4,}|@", text):
        return None
    if not any(pattern.search(text) for pattern in _NAV_DIAGNOSTIC_WORDS.values()):
        return None
    if len(text.split()) > 5:
        return None
    return text


def _navigation_diagnostic(page: Any, endpoint: str, target_count: int) -> dict[str, Any]:
    try:
        rows = page.locator(_SYSTEM_NAV_SELECTOR).evaluate_all(
            """elements => elements.map(el => ({
                type: (el.getAttribute('role') || el.tagName || 'unknown').toLowerCase(),
                text: (el.getAttribute('aria-label') || el.innerText || '').trim(),
                href: el.getAttribute('href') || ''
            }))"""
        )
    except Exception:
        rows = []
    elements: list[dict[str, str]] = []
    keyword = _NAV_DIAGNOSTIC_WORDS[endpoint]
    if isinstance(rows, list):
        for row in rows[:80]:
            if not isinstance(row, dict):
                continue
            text = row.get("text")
            element_type = row.get("type")
            href = row.get("href")
            safe_text = _safe_nav_text(text) if isinstance(text, str) else None
            if safe_text is None or not keyword.search(safe_text):
                continue
            elements.append({
                "type": element_type[:24] if isinstance(element_type, str) else "unknown",
                "text": safe_text,
                "path": _safe_path(href) if isinstance(href, str) else "/",
            })
    return {
        "endpoint": endpoint,
        "target_match_count": target_count,
        "related_navigation_count": len(elements),
        "elements": elements[:20],
    }


def _section_is_open(page: Any, matches: list[tuple[str, Any]]) -> bool:
    current_path = urlsplit(page.url).path.rstrip("/") or "/"
    for _role, locator in matches:
        if locator.get_attribute("aria-current") in {"page", "true"}:
            return True
        href = locator.get_attribute("href")
        if isinstance(href, str) and urlsplit(href).path.rstrip("/") == current_path:
            return True
    return False


def classify_sync_failure(summary: dict[str, Any]) -> str | None:
    reason = summary.get("stop_reason")
    if reason is None:
        return None
    if reason in {
        "authorization_timeout", "additional_verification_required", "session_expired",
        "auth_required", "pin_required",
        "invalid_credentials", "authentication_provider_error", "authorization_not_confirmed",
        "quick_login_form_not_detected", "t_id_credential_missing", "t_id_form_not_ready",
        "authorization_policy_not_applicable",
    }:
        return "authorization"
    if isinstance(reason, str) and (
        reason.endswith("_navigation_unavailable")
        or reason.endswith("_manual_navigation_cancelled")
    ):
        return "navigation"
    if reason in {"access_denied", "unexpected_response", "invalid_response"}:
        return "bank_access"
    if isinstance(reason, str) and reason.endswith("_response_timeout"):
        return "network_timeout"
    if reason == "browser_error":
        return "browser"
    if isinstance(reason, str) and reason.startswith("browser_"):
        return "browser"
    return "capture"


def _current_page(page: Any, context: Any | None, *, prior_profile: bool) -> Any:
    def open_pages() -> list[Any]:
        candidates = list(context.pages) if context is not None else [page]
        result: list[Any] = []
        for candidate in candidates:
            is_closed = getattr(candidate, "is_closed", None)
            if callable(is_closed) and is_closed():
                continue
            result.append(candidate)
        return result

    pages = open_pages()
    if context is not None and not pages:
        # A redirect may close its source page before Firefox publishes the
        # replacement. Wait on the context event; never manufacture a page or
        # repeat authentication.
        new_page = None
        try:
            new_page = context.wait_for_event("page", timeout=3_000)
        except Exception as error:
            if type(error).__name__ != "TimeoutError":
                raise
        pages = open_pages()
        if not pages and new_page is not None:
            is_closed = getattr(new_page, "is_closed", None)
            if not callable(is_closed) or not is_closed():
                pages = [new_page]
    # Playwright preserves creation order in BrowserContext.pages. After a
    # redirect/popup, the newest live page is the candidate the user now sees.
    # Never let an older ACTIVE page authorize a newer UNKNOWN page.
    return pages[-1] if pages else page


def _t_id_form_page(
    page: Any, context: Any | None, *, prior_profile: bool
) -> tuple[Any, bool, bool]:
    """Return the active page, whether it is authenticated, and whether T-ID form is ready."""
    current = _current_page(page, context, prior_profile=prior_profile)
    active = authorization_state(current, prior_profile=prior_profile) is AuthorizationState.ACTIVE
    parsed = urlsplit(current.url)
    if (
        active
        or parsed.scheme != "https"
        or parsed.hostname not in {"id.tbank.ru", "id.tbank-online.com"}
    ):
        return current, active, False
    return current, False, current.locator(_T_ID_QUICK_LOGIN_SELECTOR).count() == 4


def _is_transient_login_url(page: Any) -> bool:
    """True when the page is still on www.tbank.ru/auth/login without an explicit auth control."""
    parsed = urlsplit(page.url)
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold().rstrip("/") or "/"
    return (
        host == "www.tbank.ru"
        and any(path == candidate or path.startswith(candidate + "/") for candidate in _AUTH_PATHS)
        and not _visible_count(page, _PIN_SELECTOR)
        and not _visible_count(page, _ADDITIONAL_CHECK_SELECTOR)
    )


def authorization_state(page: Any, *, prior_profile: bool) -> AuthorizationState:
    """Classify by URL and visible semantic controls only; never read page text."""
    parsed = urlsplit(page.url)
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold().rstrip("/") or "/"
    if _visible_count(page, _ADDITIONAL_CHECK_SELECTOR):
        return AuthorizationState.ADDITIONAL_CHECK
    if _visible_count(page, _PIN_SELECTOR):
        return AuthorizationState.PIN_REQUIRED
    is_login = any(
        path == candidate or path.startswith(candidate + "/") for candidate in _AUTH_PATHS
    )
    if host != "www.tbank.ru":
        if host in {"id.tbank.ru", "id.tbank-online.com"} or is_login:
            return AuthorizationState.AUTH_REQUIRED
        return AuthorizationState.UNKNOWN
    has_account_nav = bool(_nav_matches(page, _ACCOUNT_LINK))
    has_operations_nav = bool(_nav_matches(page, _OPERATIONS_LINK))
    if has_account_nav and has_operations_nav:
        return AuthorizationState.ACTIVE
    if is_login or host.startswith("id."):
        return AuthorizationState.AUTH_REQUIRED
    return AuthorizationState.UNKNOWN


def _wait_for_operations_redirect(page: Any, context: Any | None, *, prior_profile: bool) -> Any:
    """Allow a transient login document to redirect before classifying it."""
    for _ in range(30):
        page = _current_page(page, context, prior_profile=prior_profile)
        parsed = urlsplit(page.url)
        if (
            parsed.scheme == "https"
            and parsed.hostname == "www.tbank.ru"
            and parsed.path.rstrip("/") == _OPERATIONS_UI_PATH
        ):
            break
        if (
            authorization_state(page, prior_profile=prior_profile)
            is not AuthorizationState.AUTH_REQUIRED
        ):
            break
        page.wait_for_timeout(100)
    return _current_page(page, context, prior_profile=prior_profile)


def _authorization_stop_reason(state: AuthorizationState) -> str:
    return {
        AuthorizationState.PIN_REQUIRED: "pin_required",
        AuthorizationState.EXPIRED: "session_expired",
        AuthorizationState.AUTH_REQUIRED: "auth_required",
        AuthorizationState.ADDITIONAL_CHECK: "additional_verification_required",
        AuthorizationState.UNKNOWN: "authorization_not_confirmed",
        AuthorizationState.ACTIVE: "",
    }[state]


def _manual_auth_wait(
    page: Any,
    context: Any | None,
    *,
    prior_profile: bool,
    prompt: Callable[[str], str],
    on_stage: Callable[[str], None],
    timeout_seconds: float,
    poll_interval_ms: int,
    on_page: Callable[[Any], bool] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bool:
    page = _current_page(page, context, prior_profile=prior_profile)
    state = authorization_state(page, prior_profile=prior_profile)
    if state is AuthorizationState.ACTIVE:
        on_stage("Authorization: active session detected.")
        return True
    last_state: AuthorizationState | None = None
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        page = _current_page(page, context, prior_profile=prior_profile)
        state = authorization_state(page, prior_profile=prior_profile)
        if state is AuthorizationState.ACTIVE:
            on_stage("Signed-in page detected; continuing synchronization.")
            return True
        if on_page is not None and on_page(page):
            return True
        if should_stop is not None and should_stop():
            return False
        if state is not last_state:
            messages = {
                AuthorizationState.PIN_REQUIRED: (
                    "T-ID PIN form detected; Easy Finance will try its local credential once."
                ),
                AuthorizationState.EXPIRED: (
                    "Sign-in required; complete preliminary bank steps manually. "
                    "Easy Finance will enter the saved T-ID code once when its form appears."
                ),
                AuthorizationState.ADDITIONAL_CHECK: (
                    "Authorization: additional bank verification; follow it in Firefox."
                ),
                AuthorizationState.AUTH_REQUIRED: (
                    "Sign-in required; complete preliminary bank steps manually. "
                    "Easy Finance will enter the saved T-ID code once when its form appears."
                ),
                AuthorizationState.UNKNOWN: (
                    "Authorization state unclear; inspect Firefox. Do not enter the quick PIN; "
                    "Easy Finance will try its local credential once if the T-ID form appears."
                ),
            }
            on_stage(messages[state])
            last_state = state
        page.wait_for_timeout(poll_interval_ms)
    return False


class ManualBrowserAuthenticationProvider(AuthenticationProvider):
    """Keep real-bank auth in the visible browser and delegate no secrets to callers."""

    def __init__(
        self,
        *,
        context: Any | None,
        prior_profile: bool,
        prompt: Callable[[str], str],
        on_stage: Callable[[str], None],
        timeout_seconds: float,
        poll_interval_ms: int,
    ) -> None:
        self.context = context
        self.prior_profile = prior_profile
        self.prompt = prompt
        self.on_stage = on_stage
        self.timeout_seconds = timeout_seconds
        self.poll_interval_ms = poll_interval_ms

    def is_authenticated(self, page: Any) -> bool:
        current = _current_page(page, self.context, prior_profile=self.prior_profile)
        active = (
            authorization_state(current, prior_profile=self.prior_profile)
            is AuthorizationState.ACTIVE
        )
        if active:
            self.on_stage("Authorization: active session detected.")
        return active

    def authenticate(
        self,
        page: Any,
        *,
        on_page: Callable[[Any], bool] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> AuthenticationOutcome:
        authenticated = _manual_auth_wait(
            page,
            self.context,
            prior_profile=self.prior_profile,
            prompt=self.prompt,
            on_stage=self.on_stage,
            timeout_seconds=self.timeout_seconds,
            poll_interval_ms=self.poll_interval_ms,
            on_page=on_page,
            should_stop=should_stop,
        )
        return (
            AuthenticationOutcome.AUTHENTICATED
            if authenticated
            else AuthenticationOutcome.AUTH_REQUIRED
        )


class CredentialManagerTIdProvider(AuthenticationProvider):
    """Enter the locally stored T-ID quick-login PIN once, only on its exact form."""

    def __init__(
        self, credentials: CredentialStore | None = None, *, context: Any | None = None,
        post_submit_timeout_seconds: float = 60,
    ) -> None:
        self.credentials = credentials
        self.context = context
        self.post_submit_timeout_seconds = post_submit_timeout_seconds
        self.failure_code: str | None = None

    def is_authenticated(self, page: Any) -> bool:
        return authorization_state(page, prior_profile=True) is AuthorizationState.ACTIVE

    def authenticate(self, page: Any) -> AuthenticationOutcome:
        self.failure_code = None
        parsed = urlsplit(page.url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"id.tbank.ru", "id.tbank-online.com"}
        ):
            self.failure_code = "unexpected_auth_origin"
            return AuthenticationOutcome.PROVIDER_ERROR
        fields = page.locator(
            'input[type="text"][inputmode="numeric"][autocomplete="off"]:visible'
        )
        if fields.count() != 4:
            self.failure_code = "quick_login_form_mismatch"
            return AuthenticationOutcome.PROVIDER_ERROR
        try:
            credentials = self.credentials or CredentialStore()
            pin = credentials.get_for(CredentialPurpose.TBANK_QUICK_LOGIN)
        except Exception:
            self.failure_code = "credential_store_unavailable"
            return AuthenticationOutcome.PROVIDER_ERROR
        if pin is None:
            self.failure_code = "credential_missing"
            return AuthenticationOutcome.AUTH_REQUIRED
        if len(pin) != 4 or not pin.isascii() or not pin.isdigit():
            self.failure_code = "credential_invalid_format"
            return AuthenticationOutcome.PROVIDER_ERROR
        try:
            if fields.nth(0).input_value() or not fields.nth(0).is_enabled():
                self.failure_code = "quick_login_form_not_ready"
                return AuthenticationOutcome.PROVIDER_ERROR
            if any(fields.nth(i).input_value() for i in range(1, 4)):
                self.failure_code = "quick_login_form_not_empty"
                return AuthenticationOutcome.PROVIDER_ERROR
            for index, digit in enumerate(pin):
                cell = fields.nth(index)
                if not cell.is_enabled():
                    self.failure_code = "quick_login_cell_not_active"
                    return AuthenticationOutcome.AUTH_REQUIRED
                cell.press_sequentially(digit)
                # The fourth digit can submit the form and replace the input node
                # immediately. Reading that stale locator can turn a successful
                # submission into a false browser failure, so verify masks only
                # before the final cell and confirm the resulting auth state below.
                if index < 3 and cell.input_value() != "•":
                    self.failure_code = "quick_login_input_not_confirmed"
                    return AuthenticationOutcome.PROVIDER_ERROR
                if index < 3:
                    following = fields.nth(index + 1)
                    deadline = time.monotonic() + 2
                    while not following.is_enabled() and time.monotonic() < deadline:
                        page.wait_for_timeout(25)
                    if not following.is_enabled():
                        self.failure_code = "quick_login_next_cell_not_active"
                        return AuthenticationOutcome.AUTH_REQUIRED
            del pin
            deadline = time.monotonic() + self.post_submit_timeout_seconds
            while time.monotonic() < deadline:
                pages = list(self.context.pages) if self.context is not None else [page]
                if any(
                    _visible_count(candidate, _ADDITIONAL_CHECK_SELECTOR)
                    for candidate in pages
                ):
                    self.failure_code = "additional_verification_required"
                    return AuthenticationOutcome.AUTH_REQUIRED
                current = _current_page(page, self.context, prior_profile=True)
                if self.is_authenticated(current):
                    return AuthenticationOutcome.AUTHENTICATED
                page.wait_for_timeout(100)
            # A timeout after submission does not prove that the bank rejected the PIN.
            # Stop instead of mislabeling it or attempting another authentication.
            self.failure_code = "authorization_not_confirmed"
            return AuthenticationOutcome.NOT_CONFIRMED
        except Exception as error:
            from easy_finance.auth.browser import browser_exception_category

            self.failure_code = f"browser_{browser_exception_category(error)}"
            return AuthenticationOutcome.PROVIDER_ERROR


def _click_nav_match(
    page: Any, locator: Any, context: Any | None, *, prior_profile: bool
) -> Any:
    timeout_ms = int(_UI_NAVIGATION_TIMEOUT_SECONDS * 1_000)
    opens_new_page = locator.get_attribute("target") == "_blank"
    if context is not None and opens_new_page:
        with context.expect_page(timeout=timeout_ms) as page_info:
            locator.click(timeout=timeout_ms)
        return page_info.value
    locator.click(timeout=timeout_ms)
    if context is not None:
        return _current_page(page, context, prior_profile=prior_profile)
    return page


def _wait_for_navigation_target(
    page: Any,
    context: Any | None,
    target_path: str,
    pattern: re.Pattern[str],
    *,
    prior_profile: bool,
    timeout_seconds: float,
) -> tuple[Any, bool]:
    """Wait for the route change, then verify the visible section state."""
    page = _current_page(page, context, prior_profile=prior_profile)
    current_path = urlsplit(page.url).path.rstrip("/")
    if target_path and current_path != target_path:
        try:
            page.wait_for_url(
                lambda url: urlsplit(str(url)).path.rstrip("/") == target_path,
                timeout=max(1, int(timeout_seconds * 1_000)),
            )
        except Exception as error:
            if type(error).__name__ != "TimeoutError":
                from easy_finance.auth.browser import browser_exception_category

                if browser_exception_category(error) != "target_closed":
                    raise
            page = _current_page(page, context, prior_profile=prior_profile)
    current_path = urlsplit(page.url).path.rstrip("/")
    if target_path and current_path == target_path:
        return page, True
    return page, any(_section_is_open(page, [match]) for match in _nav_matches(page, pattern))


def _wait_for_dataset(
    page: Any,
    context: Any | None,
    capture: Any,
    *,
    endpoint: str,
    timeout_seconds: float,
    received_after: datetime | None = None,
) -> bool:
    status = getattr(capture, f"{endpoint}_status")
    if capture.stopped:
        return False
    if status.received_at is not None and (
        received_after is None or status.received_at > received_after
    ):
        return True
    path = _ACCOUNTS_CAPTURE_PATH if endpoint == "accounts" else _OPERATIONS_CAPTURE_PATH

    def is_expected_response(response: Any) -> bool:
        try:
            parsed = urlsplit(response.url)
            return bool(
                response.request.method == "GET"
                and parsed.scheme == "https"
                and parsed.hostname == "www.tbank.ru"
                and parsed.path == path
            )
        except (AttributeError, ValueError):
            return False

    waiter = context if context is not None else page
    try:
        waiter.wait_for_event(
            "response",
            predicate=is_expected_response,
            timeout=max(1, int(timeout_seconds * 1_000)),
        )
    except Exception as error:
        if type(error).__name__ != "TimeoutError":
            from easy_finance.auth.browser import browser_exception_category

            if browser_exception_category(error) != "target_closed":
                raise
        updated_status = getattr(capture, f"{endpoint}_status")
        return updated_status.received_at is not None and (
            received_after is None or updated_status.received_at > received_after
        )
    updated_status = getattr(capture, f"{endpoint}_status")
    return updated_status.received_at is not None and (
        received_after is None or updated_status.received_at > received_after
    )


def run_automated_sync_flow(
    page: Any,
    capture: Any,
    *,
    context: Any | None = None,
    prior_profile: bool,
    prompt: Callable[[str], str],
    on_stage: Callable[[str], None],
    auth_timeout_seconds: float = 180,
    dataset_timeout_seconds: float = _DATASET_TIMEOUT_SECONDS,
    poll_interval_ms: int = 200,
    authorization_policy: AuthorizationPolicy = AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT,
    authorization_source: AuthorizationSource = AuthorizationSource.CLI,
    on_credential_entry_start: Callable[[], object] | None = None,
    on_credential_entry_confirmed: Callable[[], object] | None = None,
) -> None:
    """Wait for a person to authenticate, then visit read-only UI sections once."""
    diagnostic_started = perf_counter()
    diagnostic_previous = diagnostic_started

    def record_auth_diagnostic(
        event: str,
        *,
        state: AuthorizationState | None = None,
        form: str | None = None,
        provider: str | None = None,
        outcome: str | None = None,
        reason: str | None = None,
    ) -> None:
        nonlocal diagnostic_previous
        if event not in _AUTH_DIAGNOSTIC_EVENTS:
            return
        now = perf_counter()
        safe_state = state.value if state is not None else None
        safe_form = form if form in _AUTH_DIAGNOSTIC_FORMS else None
        safe_provider = provider if provider in _AUTH_DIAGNOSTIC_PROVIDERS else None
        safe_outcome = outcome if outcome in _AUTH_DIAGNOSTIC_OUTCOMES else None
        safe_reason = reason if reason in _AUTH_DIAGNOSTIC_REASONS else None
        capture.authorization_diagnostics.append({
            "event": event,
            "source": authorization_source.value,
            "policy": authorization_policy.value,
            "state": safe_state,
            "form": safe_form,
            "provider": safe_provider,
            "outcome": safe_outcome,
            "reason": safe_reason,
            "duration_ms": max(0, round((now - diagnostic_previous) * 1000)),
        })
        diagnostic_previous = now

    record_auth_diagnostic("check_started")
    capture.sync_lifecycle.authorization_state = "checking"
    record_auth_diagnostic("policy_selected")
    quick_access_allowed = (
        authorization_policy is AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS
        and authorization_source in {AuthorizationSource.SCHEDULED, AuthorizationSource.MCP}
    ) or (
        authorization_policy is AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT
        and authorization_source is AuthorizationSource.TRAY
    )
    if (
        authorization_policy is AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS
        and not quick_access_allowed
    ):
        capture.sync_lifecycle.authorization_state = "auth_required"
        capture.sync_lifecycle.authorization_at = datetime.now(UTC)
        capture._stop("authorization_policy_not_applicable")
        record_auth_diagnostic(
            "authorization_missing", outcome="auth_required",
            reason="authorization_policy_not_applicable",
        )
        record_auth_diagnostic("check_finished", outcome="auth_required")
        return
    auth_provider = ManualBrowserAuthenticationProvider(
        context=context,
        prior_profile=prior_profile,
        prompt=prompt,
        on_stage=on_stage,
        timeout_seconds=auth_timeout_seconds,
        poll_interval_ms=poll_interval_ms,
    )
    capture.browser_diagnostic = {"stage": "authorization_check"}
    auth_provider.is_authenticated(page)
    capture.browser_diagnostic = {"stage": "authorization_form_detection"}
    t_id_page, active_after_redirect, t_id_form = _t_id_form_page(
        page, context, prior_profile=prior_profile
    )
    # The latest live page is authoritative. Do not retain a positive result
    # from a previous tab if a redirect has already opened another one.
    authenticated = active_after_redirect
    initial_state = authorization_state(t_id_page, prior_profile=prior_profile)
    initial_form = _authorization_form(initial_state, t_id_form)
    initial_host = urlsplit(t_id_page.url).hostname
    record_auth_diagnostic("state_detected", state=initial_state)
    record_auth_diagnostic("form_detected", state=initial_state, form=initial_form)
    if authenticated:
        capture.sync_lifecycle.authorization_state = "authenticated"
        capture.sync_lifecycle.authorization_at = datetime.now(UTC)
    stabilization_stop_reason: str | None = None
    can_stabilize_login = (
        not authenticated
        and not t_id_form
        and initial_form == "login"
        and initial_host in {"www.tbank.ru", "id.tbank.ru", "id.tbank-online.com"}
        and (
            (
                authorization_policy is AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS
                and quick_access_allowed
            )
            or authorization_policy is AuthorizationPolicy.EXISTING_SESSION_ONLY
        )
    )
    if can_stabilize_login:
        # A bank login document can be visible before its JS redirect to an active
        # session or T-ID completes. Passively wait for a bounded interval without
        # navigating, reading page text, or invoking credentials.
        record_auth_diagnostic(
            "authorization_wait_started", state=initial_state, form=initial_form
        )
        observed_state = initial_state
        observed_form = initial_form
        wait_outcome = "timeout"
        is_existing_only = authorization_policy is AuthorizationPolicy.EXISTING_SESSION_ONLY
        wait_reason: str | None = (
            "authorization_not_confirmed" if is_existing_only else "quick_login_form_not_detected"
        )
        max_wait = (
            _EXISTING_SESSION_REDIRECT_WAIT_SECONDS
            if is_existing_only
            else _QUICK_ACCESS_FORM_WAIT_SECONDS
        )
        wait_seconds = min(max_wait, max(0.0, auth_timeout_seconds))
        step_ms = max(1, min(poll_interval_ms, 100))
        deadline = time.monotonic() + wait_seconds
        max_steps = (
            max(1, int((wait_seconds * 1000) // step_ms))
            if is_existing_only and wait_seconds > 0
            else None
        )
        steps = 0
        while (
            wait_seconds > 0
            and time.monotonic() < deadline
            and not capture.stopped
            and (max_steps is None or steps < max_steps)
        ):
            steps += 1
            t_id_page.wait_for_timeout(step_ms)
            t_id_page, active_after_redirect, t_id_form = _t_id_form_page(
                t_id_page, context, prior_profile=prior_profile
            )
            authenticated = active_after_redirect
            current_state = authorization_state(t_id_page, prior_profile=prior_profile)
            current_form = _authorization_form(current_state, t_id_form)
            if current_state is not observed_state:
                record_auth_diagnostic("state_detected", state=current_state)
                observed_state = current_state
            if current_form != observed_form:
                record_auth_diagnostic(
                    "form_detected", state=current_state, form=current_form
                )
                observed_form = current_form
            if authenticated:
                wait_outcome = "authenticated"
                wait_reason = None
                break
            if t_id_form:
                if is_existing_only:
                    wait_outcome = "auth_required"
                    wait_reason = "pin_required"
                else:
                    wait_outcome = "stabilized"
                    wait_reason = None
                break
            if current_state in {
                AuthorizationState.ADDITIONAL_CHECK, AuthorizationState.PIN_REQUIRED,
            }:
                wait_outcome = "auth_required"
                wait_reason = _authorization_stop_reason(current_state)
                break
        record_auth_diagnostic(
            "authorization_wait_finished",
            state=observed_state,
            form=observed_form,
            outcome=wait_outcome,
            reason=wait_reason,
        )
        page = t_id_page
        if not authenticated and not t_id_form and wait_reason == "quick_login_form_not_detected":
            capture.browser_diagnostic["exception_category"] = wait_reason
            stabilization_stop_reason = wait_reason
        elif not authenticated and is_existing_only:
            if wait_outcome == "auth_required" and wait_reason is not None:
                stabilization_stop_reason = wait_reason
            elif wait_outcome == "timeout" and _is_transient_login_url(page):
                stabilization_stop_reason = "authorization_not_confirmed"
    pin_provider = CredentialManagerTIdProvider(context=context)
    pin_attempted = False

    def try_t_id_form(candidate: Any) -> bool:
        nonlocal page, authenticated, pin_attempted
        if (
            pin_attempted or capture.stopped
            or not quick_access_allowed
        ):
            return False
        current, active, form_ready = _t_id_form_page(
            candidate, context, prior_profile=prior_profile
        )
        page = current
        if active:
            authenticated = True
            capture.sync_lifecycle.authorization_state = "authenticated"
            capture.sync_lifecycle.authorization_at = datetime.now(UTC)
            return True
        if not form_ready:
            return False

        pin_attempted = True
        if on_credential_entry_start is not None:
            try:
                guard_saved = on_credential_entry_start()
                if guard_saved is False:
                    raise RuntimeError("credential entry guard not saved")
            except Exception:
                capture.sync_lifecycle.authorization_state = "auth_required"
                capture.sync_lifecycle.authorization_at = datetime.now(UTC)
                capture.browser_diagnostic = {
                    "stage": "credential_authentication",
                    "exception_category": "provider_error",
                }
                capture._stop("authentication_provider_error")
                record_auth_diagnostic(
                    "authorization_missing",
                    state=AuthorizationState.AUTH_REQUIRED,
                    outcome="provider_error",
                    reason="provider_error",
                )
                record_auth_diagnostic("check_finished", outcome="provider_error")
                on_stage(
                    "Could not persist credential-entry guard; stopped before credential entry."
                )
                return False
        on_stage("T-ID quick-login form detected; checking local Credential Manager entry.")
        record_auth_diagnostic("provider_selected", provider="t_id_credential_manager")
        capture.browser_diagnostic = {"stage": "credential_authentication"}
        outcome = pin_provider.authenticate(current)
        record_auth_diagnostic(
            "provider_result", provider="t_id_credential_manager",
            outcome=outcome.value,
            reason=(
                getattr(pin_provider, "failure_code", None)
                if getattr(pin_provider, "failure_code", None) in _AUTH_DIAGNOSTIC_REASONS
                else None
            ),
        )
        if outcome is AuthenticationOutcome.AUTHENTICATED:
            authenticated = True
            capture.sync_lifecycle.authorization_state = "authenticated"
            capture.sync_lifecycle.authorization_at = datetime.now(UTC)
            on_stage("T-ID returned to the bank UI; checking access through Operations.")
            return True
        failure = pin_provider.failure_code or "provider_error"
        if (
            outcome is AuthenticationOutcome.AUTH_REQUIRED
            and failure == "additional_verification_required"
        ):
            capture.browser_diagnostic["exception_category"] = failure
            if authorization_policy is AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS:
                capture.sync_lifecycle.authorization_state = "additional_verification"
                capture.sync_lifecycle.authorization_at = datetime.now(UTC)
                capture._stop("additional_verification_required")
                record_auth_diagnostic(
                    "authorization_missing", state=AuthorizationState.ADDITIONAL_CHECK,
                    outcome=outcome.value, reason=failure,
                )
                record_auth_diagnostic("check_finished", outcome=outcome.value)
                on_stage("Bank requested an additional check; automatic sync stopped.")
                return False
            on_stage("Bank requested an additional check; complete it in Firefox.")
            return False
        capture.sync_lifecycle.authorization_state = "auth_required"
        capture.sync_lifecycle.authorization_at = datetime.now(UTC)
        capture.browser_diagnostic = {
            "stage": "credential_authentication",
            "exception_category": failure,
        }
        if outcome is AuthenticationOutcome.NOT_CONFIRMED:
            capture._stop("authorization_not_confirmed")
            on_stage("T-ID entry was not confirmed; stopped without retry.")
        elif failure == "credential_missing":
            capture._stop("t_id_credential_missing")
            on_stage("T-ID Credential Manager entry is missing; stopped before manual PIN entry.")
        elif outcome is AuthenticationOutcome.AUTH_REQUIRED:
            capture._stop("t_id_form_not_ready")
            on_stage("T-ID form was not ready for automated entry; stopped without fallback entry.")
        elif outcome is AuthenticationOutcome.INVALID_CREDENTIALS:
            capture._stop("invalid_credentials")
            on_stage("T-ID authorization failed; stopped without retry.")
        else:
            capture._stop("authentication_provider_error")
            on_stage("T-ID automatic entry failed; stopped without retry.")
        record_auth_diagnostic(
            "authorization_missing", state=AuthorizationState.AUTH_REQUIRED,
            outcome=outcome.value,
            reason=failure if failure in _AUTH_DIAGNOSTIC_REASONS else "provider_error",
        )
        record_auth_diagnostic("check_finished", outcome=outcome.value)
        return False

    # Quick access is limited to an explicit interactive tray flow or the
    # bank-supported recovery policy used by scheduled and MCP refreshes.
    if not authenticated and quick_access_allowed:
        try_t_id_form(t_id_page)
    if capture.stopped:
        return
    if authorization_policy is AuthorizationPolicy.EXISTING_SESSION_ONLY:
        page = _current_page(page, context, prior_profile=prior_profile)
        state = authorization_state(page, prior_profile=prior_profile)
        record_auth_diagnostic("state_detected", state=state)
        if state is not AuthorizationState.ACTIVE:
            capture.sync_lifecycle.authorization_state = state.value
            capture.sync_lifecycle.authorization_at = datetime.now(UTC)
            if state in {
                AuthorizationState.PIN_REQUIRED,
                AuthorizationState.ADDITIONAL_CHECK,
                AuthorizationState.EXPIRED,
            }:
                reason = _authorization_stop_reason(state)
            elif stabilization_stop_reason is not None:
                reason = stabilization_stop_reason
            elif _is_transient_login_url(page):
                reason = "authorization_not_confirmed"
            else:
                reason = _authorization_stop_reason(state)
            capture._stop(reason)
            record_auth_diagnostic(
                "authorization_missing", state=state, outcome="auth_required",
                reason=reason,
            )
            record_auth_diagnostic("check_finished", state=state, outcome="auth_required")
            on_stage("Sync stopped before reading data; existing authorization was unavailable.")
            return
    elif authorization_policy is AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS:
        if not authenticated:
            page = _current_page(page, context, prior_profile=prior_profile)
            state = authorization_state(page, prior_profile=prior_profile)
            capture.sync_lifecycle.authorization_state = state.value
            capture.sync_lifecycle.authorization_at = datetime.now(UTC)
            reason = (
                stabilization_stop_reason
                if stabilization_stop_reason == "quick_login_form_not_detected"
                and state not in {
                    AuthorizationState.PIN_REQUIRED,
                    AuthorizationState.ADDITIONAL_CHECK,
                    AuthorizationState.EXPIRED,
                }
                else (_authorization_stop_reason(state) or "auth_required")
            )
            capture._stop(reason)
            record_auth_diagnostic(
                "authorization_missing", state=state, outcome="auth_required",
                reason=reason,
            )
            record_auth_diagnostic("check_finished", state=state, outcome="auth_required")
            on_stage("Sync stopped before reading data; supported quick access was unavailable.")
            return
    elif not authenticated:
        capture.browser_diagnostic = {"stage": "manual_authorization"}
        record_auth_diagnostic("provider_selected", provider="manual_browser")
        provider_started = perf_counter()
        auth_outcome = auth_provider.authenticate(
            page,
            on_page=try_t_id_form,
            should_stop=lambda: capture.stopped,
        )
        provider_duration = max(0, round((perf_counter() - provider_started) * 1000))
        record_auth_diagnostic(
            "provider_result", provider="manual_browser", outcome=auth_outcome.value
        )
        diagnostic_previous = perf_counter()
        capture.authorization_diagnostics[-1]["duration_ms"] = provider_duration
        if capture.stopped:
            record_auth_diagnostic("check_finished", outcome="auth_required")
            return
        if auth_outcome is AuthenticationOutcome.AUTHENTICATED:
            authenticated = True
        else:
            page = _current_page(page, context, prior_profile=prior_profile)
            state = authorization_state(page, prior_profile=prior_profile)
            capture.sync_lifecycle.authorization_state = state.value
            capture.sync_lifecycle.authorization_at = datetime.now(UTC)
            reason = _authorization_stop_reason(state)
            capture._stop(reason or "authorization_not_confirmed")
            record_auth_diagnostic(
                "authorization_missing", state=state, outcome="auth_required",
                reason=reason or "authorization_not_confirmed",
            )
            record_auth_diagnostic("check_finished", state=state, outcome="auth_required")
            on_stage("Sync stopped before reading data; authentication was not confirmed.")
            return

    # Authentication may have completed while a redirect changed tabs. Recheck
    # the current page immediately before recording authorization or navigating.
    page = _current_page(page, context, prior_profile=prior_profile)
    state = authorization_state(page, prior_profile=prior_profile)
    record_auth_diagnostic("state_detected", state=state)
    if state is not AuthorizationState.ACTIVE:
        capture.sync_lifecycle.authorization_state = state.value
        capture.sync_lifecycle.authorization_at = datetime.now(UTC)
        capture._stop(_authorization_stop_reason(state))
        record_auth_diagnostic(
            "authorization_missing", state=state, outcome="auth_required",
            reason=_authorization_stop_reason(state),
        )
        record_auth_diagnostic("check_finished", state=state, outcome="auth_required")
        on_stage("Sync stopped before reading data; current bank UI did not confirm access.")
        return
    capture.sync_lifecycle.authorization_state = "authenticated"
    capture.sync_lifecycle.authorization_at = datetime.now(UTC)
    record_auth_diagnostic("authorization_confirmed", state=state, outcome="authenticated")
    record_auth_diagnostic("check_finished", state=state, outcome="authenticated")
    capture.record_stage_event("AUTHORIZED_UI_DETECTED")
    if on_credential_entry_confirmed is not None:
        try:
            on_credential_entry_confirmed()
        except Exception:
            # Keep the conservative persisted guard intact if confirmation cannot be saved.
            pass
    deferred_failure: str | None = None
    # Operations is the required post-authentication route. Accounts may have a
    # partial/background response or a navigation ambiguity; neither is allowed
    # to prevent the Operations request from starting.
    for endpoint, pattern in (
        ("operations", _OPERATIONS_LINK),
        ("accounts", _ACCOUNT_LINK),
    ):
        capture.browser_diagnostic = {"stage": f"{endpoint}_navigation"}
        if capture.stopped:
            return
        dataset_status = getattr(capture, f"{endpoint}_status")
        # Accounts may be returned while the authenticated landing page loads.
        # Still visit Operations through the bank UI before closing Firefox: an
        # early/background response does not prove the user-facing section opened.
        if endpoint == "accounts" and dataset_status.received_at is not None:
            on_stage(f"{endpoint.capitalize()} section already observed; no navigation needed.")
            continue
        if endpoint == "operations":
            capture.sync_lifecycle.operations_navigation_state = "opening"
            capture.record_stage_event("OPERATIONS_NAVIGATION_STARTED")
            previous_response_at = dataset_status.received_at
            page = _current_page(page, context, prior_profile=prior_profile)
            current_url = urlsplit(page.url)
            already_on_operations = (
                current_url.scheme == "https"
                and current_url.hostname == "www.tbank.ru"
                and current_url.path.rstrip("/") == _OPERATIONS_UI_PATH
            )
            if not already_on_operations:
                on_stage("Opening the Operations page in the bank interface.")
                try:
                    page.goto(
                        _OPERATIONS_UI_URL,
                        wait_until="domcontentloaded",
                        timeout=int(_UI_NAVIGATION_TIMEOUT_SECONDS * 1_000),
                    )
                except Exception:
                    capture.sync_lifecycle.operations_navigation_state = "failed"
                    capture.record_stage_event(
                        "OPERATIONS_ROUTE_REACHED", result="failed", reason="navigation_failed"
                    )
                    capture.browser_diagnostic = {
                        "stage": "operations_navigation",
                        "exception_category": "navigation_failed",
                    }
                    capture._stop("operations_navigation_unavailable")
                    on_stage("Sync stopped: Operations page navigation failed.")
                    return
                page = _wait_for_operations_redirect(page, context, prior_profile=prior_profile)
                target_url = urlsplit(page.url)
                if not (
                    target_url.scheme == "https"
                    and target_url.hostname == "www.tbank.ru"
                    and target_url.path.rstrip("/") == _OPERATIONS_UI_PATH
                ):
                    capture.sync_lifecycle.operations_navigation_state = "failed"
                    capture.record_stage_event(
                        "OPERATIONS_ROUTE_REACHED", result="failed", reason="route_not_reached"
                    )
                    state = authorization_state(page, prior_profile=prior_profile)
                    if state in {
                        AuthorizationState.EXPIRED,
                        AuthorizationState.AUTH_REQUIRED,
                        AuthorizationState.ADDITIONAL_CHECK,
                    }:
                        capture.sync_lifecycle.authorization_state = "auth_required"
                        capture.sync_lifecycle.authorization_at = datetime.now(UTC)
                    reason = (
                        _authorization_stop_reason(state)
                        if state
                        in {
                            AuthorizationState.ADDITIONAL_CHECK,
                            AuthorizationState.EXPIRED,
                            AuthorizationState.AUTH_REQUIRED,
                        }
                        else "operations_navigation_unavailable"
                    )
                    capture._stop(reason)
                    if reason in {
                        "additional_verification_required", "session_expired", "auth_required",
                    }:
                        record_auth_diagnostic(
                            "authorization_missing", state=state, outcome="auth_required",
                            reason=reason,
                        )
                        record_auth_diagnostic(
                            "check_finished", state=state, outcome="auth_required"
                        )
                    on_stage("Sync stopped: bank did not open the Operations page.")
                    return
                on_stage("Operations page opened; waiting for its fresh response.")
            capture.sync_lifecycle.operations_navigation_state = "reached"
            capture.sync_lifecycle.operations_navigation_at = datetime.now(UTC)
            capture.record_stage_event("OPERATIONS_ROUTE_REACHED")
            if not _wait_for_dataset(
                page,
                context,
                capture,
                endpoint="operations",
                timeout_seconds=dataset_timeout_seconds,
                received_after=previous_response_at if not already_on_operations else None,
            ):
                if capture.operations_status.received_at is None:
                    if not capture.stopped:
                        capture.sync_lifecycle.operations_response_state = "timeout"
                    capture.record_stage_event(
                        "OPERATIONS_RESPONSE_RECEIVED",
                        result="failed",
                        reason="response_timeout",
                    )
                else:
                    capture.record_stage_event("OPERATIONS_RESPONSE_RECEIVED")
                    capture.record_stage_event(
                        "OPERATIONS_RESPONSE_VALIDATED",
                        result="failed",
                        reason="invalid_response",
                    )
                if not capture.stopped:
                    capture._stop("operations_response_timeout")
                on_stage("Sync stopped while waiting for Operations data.")
                return
            capture.record_stage_event("OPERATIONS_RESPONSE_RECEIVED")
            capture.record_stage_event("OPERATIONS_RESPONSE_VALIDATED")
            on_stage(
                f"Operations response observed ({capture.operations_status.status}); "
                "closing after capture."
            )
            continue
        on_stage(f"Opening {endpoint} through the bank interface.")
        page = _current_page(page, context, prior_profile=prior_profile)
        matches = _nav_matches(page, pattern)
        already_open = any(_section_is_open(page, [match]) for match in matches)
        navigation_deadline = time.monotonic() + min(
            _UI_NAVIGATION_TIMEOUT_SECONDS, dataset_timeout_seconds
        )
        while (
            not already_open
            and len(matches) != 1
            and not capture.stopped
            and time.monotonic() < navigation_deadline
        ):
            page.wait_for_timeout(poll_interval_ms)
            page = _current_page(page, context, prior_profile=prior_profile)
            matches = _nav_matches(page, pattern)
            already_open = any(_section_is_open(page, [match]) for match in matches)
        if already_open:
            on_stage(f"{endpoint.capitalize()} section is already open; waiting for its response.")
        elif len(matches) == 1:
            target = matches[0][1]
            try:
                href = target.get_attribute("href")
                target_path = urlsplit(href).path.rstrip("/") if isinstance(href, str) else ""
            except ValueError:
                target_path = ""
            page = _click_nav_match(
                page, target, context, prior_profile=prior_profile
            )
            if capture.stopped:
                return
            page, navigation_confirmed = _wait_for_navigation_target(
                page,
                context,
                target_path,
                pattern,
                prior_profile=prior_profile,
                timeout_seconds=min(_UI_NAVIGATION_TIMEOUT_SECONDS, dataset_timeout_seconds),
            )
            if not navigation_confirmed:
                diagnostic = _navigation_diagnostic(page, endpoint, len(matches))
                capture.navigation_diagnostics.append(diagnostic)
                on_stage(f"Navigation stopped ({endpoint}): section transition was not confirmed.")
                if endpoint == "operations":
                    capture.record_stage_event(
                        "OPERATIONS_ROUTE_REACHED", result="failed", reason="route_not_reached"
                    )
                capture._stop(f"{endpoint}_navigation_unavailable")
                return
        else:
            diagnostic = _navigation_diagnostic(page, endpoint, len(matches))
            capture.navigation_diagnostics.append(diagnostic)
            on_stage(
                f"Navigation stopped ({endpoint}): no unique visible target after waiting; "
                f"targets={len(matches)}, related system items="
                f"{diagnostic['related_navigation_count']}."
            )
            if endpoint == "accounts":
                # Account navigation ambiguity must not prevent the required
                # authenticated Operations read. Defer the partial outcome
                # until Operations has had its own UI and response attempt.
                deferred_failure = "accounts_navigation_unavailable"
                continue
            capture._stop(f"{endpoint}_navigation_unavailable")
            return
        current_dataset_status = getattr(capture, f"{endpoint}_status")
        if current_dataset_status.received_at is not None:
            on_stage(f"{endpoint.capitalize()} response already observed; section opened.")
            continue
        capture.browser_diagnostic = {"stage": f"{endpoint}_response_wait"}
        if not _wait_for_dataset(
            page,
            context,
            capture,
            endpoint=endpoint,
            timeout_seconds=dataset_timeout_seconds,
        ):
            if not capture.stopped:
                capture._stop(f"{endpoint}_response_timeout")
            on_stage(f"Sync stopped while waiting for {endpoint} data.")
            return
        status = getattr(capture, f"{endpoint}_status").status
        on_stage(f"{endpoint.capitalize()} response observed ({status}).")
    if deferred_failure is not None:
        capture._stop(deferred_failure)
        capture.browser_diagnostic = {"stage": "accounts_navigation"}
        on_stage(
            "Operations response observed; account navigation remained unavailable. "
            "Saving the available data and closing Firefox."
        )
        return
    capture.browser_diagnostic = None
    on_stage("Both required responses were observed; closing Firefox and saving the session.")
