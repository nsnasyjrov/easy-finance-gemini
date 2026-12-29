"""Manual sign-in using an isolated, persistent Playwright profile."""

import hashlib
import os
import re
import secrets
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from easy_finance.models import SessionStatus
from easy_finance.security.paths import browser_profile_dir, data_dir


class BrowserUnavailable(RuntimeError):
    """Raised when the Playwright browser cannot be opened."""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "unknown",
        category: str = "unavailable",
        cleanup_category: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.category = category
        self.cleanup_category = cleanup_category


class ProfileOwnershipError(BrowserUnavailable):
    """Raised when the isolated browser profile is unowned, corrupt, or redirected."""

    def __init__(self, message: str) -> None:
        super().__init__(message, stage="profile_validation", category="profile_ownership")


PROFILE_MARKER = ".easy-finance-profile"
OWNER_MARKER = ".tbank-firefox-profile-owner"
PROFILE_DIR_NAME = "tbank-firefox-profile"
LEGACY_CHROMIUM_PROFILE_DIR = "tbank-browser-profile"
LEGACY_CHROMIUM_OWNER_MARKER = ".tbank-browser-profile-owner"
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_RESOURCE_TYPES = {
    "document",
    "stylesheet",
    "image",
    "media",
    "font",
    "script",
    "texttrack",
    "xhr",
    "fetch",
    "eventsource",
    "websocket",
    "manifest",
    "other",
}
_AUTH_FETCH_HOSTS = {
    "api-common.tbank-online.com",
    "id.tbank-online.com",
    "web2web.tbank-online.com",
}
_AUTH_DOCUMENT_HOSTS = {"id.tbank-online.com"}
_AUTH_STATIC_RESOURCES = {
    "fingerprint.t-static.ru": {"script"},
    "sso-captcha-0.t-static.ru": {"script"},
    "sso-forms-prod.t-static.ru": {"script", "stylesheet", "font", "image"},
}


@dataclass(frozen=True, order=True)
class BlockedRequestInfo:
    domain: str
    resource_type: str
    reason: str


def _is_reparse_point(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT)


def _assert_no_reparse_components(path: Path) -> None:
    absolute = path.absolute()
    components = [*reversed(absolute.parents), absolute]
    for component in components:
        if _is_reparse_point(component):
            raise ProfileOwnershipError("Refusing a redirected browser profile path")


def _is_owned_profile(profile: Path, owner_marker_name: str = OWNER_MARKER) -> bool:
    try:
        root = data_dir().absolute()
        owner = root / owner_marker_name
        _assert_no_reparse_components(root)
        _assert_no_reparse_components(profile)
        _assert_no_reparse_components(owner)
        if not profile.is_dir():
            return False
        marker = profile / PROFILE_MARKER
        if _is_reparse_point(marker) or not marker.is_file() or not owner.is_file():
            return False
        token = marker.read_bytes()
        return token == owner.read_bytes() and re.fullmatch(rb"[0-9a-f]{64}\n", token) is not None
    except (OSError, ProfileOwnershipError):
        return False


def ensure_browser_profile() -> Path:
    """Create an owned profile once, or reuse only a marked non-redirected profile."""
    root = data_dir().absolute()
    profile = browser_profile_dir().absolute()
    owner = root / OWNER_MARKER
    if profile.parent != root or profile.name != PROFILE_DIR_NAME:
        raise ProfileOwnershipError("Refusing an unexpected browser profile path")
    _assert_no_reparse_components(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ProfileOwnershipError(
            "Unable to prepare the local browser profile directory"
        ) from error
    _assert_no_reparse_components(root)
    _assert_no_reparse_components(owner)
    if not profile.exists() and owner.exists():
        raise ProfileOwnershipError("A browser profile ownership record already exists")

    try:
        profile.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError:
        if _is_owned_profile(profile):
            return profile
        raise ProfileOwnershipError(
            "Existing browser profile is not owned by Easy Finance"
        ) from None
    except OSError as error:
        raise ProfileOwnershipError("Unable to create the isolated browser profile") from error

    token = secrets.token_hex(32).encode("ascii") + b"\n"
    marker = profile / PROFILE_MARKER
    try:
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(token)
        descriptor = os.open(owner, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(token)
    except OSError as error:
        raise ProfileOwnershipError("Unable to establish browser profile ownership") from error
    return profile


def _url_block_reason(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "unknown", "invalid_url"
    host = (parsed.hostname or "unknown").casefold()
    try:
        port = parsed.port
    except ValueError:
        return host, "invalid_port"
    if parsed.username is not None or parsed.password is not None:
        return host, "userinfo_not_allowed"
    if parsed.scheme != "https":
        return host, "https_required"
    if port not in (None, 443):
        return host, "port_not_allowed"
    if host != "tbank.ru" and not host.endswith(".tbank.ru"):
        return host, "domain_not_allowlisted"
    return host, ""


def is_allowed_bank_url(url: str) -> bool:
    """Allow the official site's own navigation resources; API capture is narrower."""
    _, reason = _url_block_reason(url)
    return not reason


def is_allowed_browser_request(
    url: str, method: str = "GET", resource_type: str = "other"
) -> bool:
    """Allow bank navigation and narrowly scoped T-ID bootstrap resources."""
    if is_allowed_bank_url(url):
        return True
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    static_types = _AUTH_STATIC_RESOURCES.get(parsed.hostname or "", set())
    if static_types:
        return method == "GET" and resource_type in static_types
    if parsed.hostname in _AUTH_DOCUMENT_HOSTS and resource_type == "document":
        return method == "GET"
    return (
        parsed.hostname in _AUTH_FETCH_HOSTS
        and resource_type == "fetch"
        and method in {"GET", "POST"}
    )


def blocked_request_info(
    url: str, resource_type: str, method: str = "GET"
) -> BlockedRequestInfo:
    domain, reason = _url_block_reason(url)
    if reason == "domain_not_allowlisted":
        static_types = _AUTH_STATIC_RESOURCES.get(domain)
        if static_types is not None:
            reason = (
                "method_not_allowlisted"
                if method != "GET"
                else "resource_type_not_allowlisted"
            )
        elif domain in _AUTH_FETCH_HOSTS | _AUTH_DOCUMENT_HOSTS:
            if domain in _AUTH_DOCUMENT_HOSTS and resource_type == "document":
                reason = "method_not_allowlisted"
            elif domain in _AUTH_FETCH_HOSTS and resource_type == "fetch":
                reason = "method_not_allowlisted"
            else:
                reason = "resource_type_not_allowlisted"
    safe_type = resource_type if resource_type in _RESOURCE_TYPES else "other"
    return BlockedRequestInfo(domain=domain, resource_type=safe_type, reason=reason)


def browser_exception_category(error: Exception) -> str:
    """Classify browser failures without retaining exception text or URLs."""
    name = type(error).__name__
    if isinstance(error, TimeoutError) or name == "TimeoutError":
        return "timeout"
    if name == "TargetClosedError":
        return "target_closed"
    is_closed_message = "target page, context or browser has been closed" in str(error).casefold()
    if name == "Error" and is_closed_message:
        return "target_closed"
    if isinstance(error, OSError):
        return "os_error"
    if name == "Error":
        return "playwright_error"
    return "unexpected_error"


def _guard_browser_request(
    route: Any, blocked_requests: set[BlockedRequestInfo] | None = None
) -> None:
    request = route.request
    try:
        resource_type = request.resource_type
    except Exception:
        resource_type = "other"
    if is_allowed_browser_request(request.url, request.method, resource_type):
        route.continue_()
    else:
        if blocked_requests is not None:
            blocked_requests.add(
                blocked_request_info(request.url, resource_type, request.method)
            )
        route.abort("blockedbyclient")


def local_profile_status() -> SessionStatus:
    profile = browser_profile_dir()
    try:
        _assert_no_reparse_components(data_dir())
        _assert_no_reparse_components(profile)
        _assert_no_reparse_components(data_dir() / OWNER_MARKER)
        if not profile.exists():
            owner = data_dir() / OWNER_MARKER
            return SessionStatus.UNKNOWN if owner.exists() else SessionStatus.MISSING
        return SessionStatus.UNKNOWN
    except (OSError, ProfileOwnershipError):
        return SessionStatus.UNKNOWN


def browser_runtime_metadata(executable: object, *, headless: bool) -> dict[str, str]:
    """Compare local paths without logging usernames or reading profile contents."""
    def reference(path: str) -> str:
        normalized = os.path.normcase(os.path.abspath(path))
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]

    metadata = {
        "engine": "firefox",
        "mode": "headless" if headless else "headful",
        "profile_ref": reference(str(browser_profile_dir())),
    }
    if isinstance(executable, str) and executable:
        metadata["executable_ref"] = reference(executable)
    return metadata


def is_app_firefox_profile_active(profile: Path | None = None) -> bool:
    """Fail-closed check whether the app-owned Firefox profile is still held by a live process.

    Read-only/non-destructive: never terminates processes and never deletes lock files.
    Returns True whenever the profile state cannot be reliably verified as idle.
    """
    try:
        target = profile if profile is not None else browser_profile_dir()
        normalized_target = os.path.normcase(os.path.abspath(str(target)))
    except Exception:
        return True
    try:
        import psutil
    except Exception:
        return True
    try:
        for proc in psutil.process_iter():
            try:
                name = proc.name()
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except Exception:
                # Fail closed if a live process cannot be identified.
                return True
            if "firefox" not in (name or "").casefold():
                continue
            try:
                cmdline = proc.cmdline()
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except Exception:
                # Cannot verify whether this Firefox instance owns our profile.
                return True
            if not cmdline:
                return True
            for arg in cmdline:
                if not isinstance(arg, str):
                    continue
                normalized_arg = (
                    os.path.normcase(os.path.abspath(arg))
                    if (os.path.isabs(arg) or target.name in arg)
                    else os.path.normcase(arg)
                )
                if normalized_target in normalized_arg:
                    return True
    except Exception:
        return True
    try:
        if not target.exists():
            return False
    except OSError:
        return True
    for lock_name in ("parent.lock", "lock"):
        lock_path = target / lock_name
        try:
            exists = lock_path.exists()
        except OSError:
            return True
        if not exists:
            continue
        try:
            with lock_path.open("r+b"):
                pass
        except OSError:
            return True
    return False


@contextmanager
def persistent_firefox_context(
    playwright: Any, *, headless: bool = False
) -> Iterator[Any]:
    """Open and close the app-owned Firefox context without deleting its profile."""
    profile = ensure_browser_profile()
    context = playwright.firefox.launch_persistent_context(
        str(profile),
        headless=headless,
        accept_downloads=False,
        service_workers="block",
    )
    try:
        yield context
    except BaseException as primary_error:
        try:
            context.close()
        except Exception as close_error:
            try:
                cast(Any, primary_error).context_close_category = browser_exception_category(
                    close_error
                )
            except Exception:
                pass
        raise
    else:
        try:
            context.close()
        except Exception as error:
            if browser_exception_category(error) != "target_closed":
                raise


def open_manual_login() -> None:
    """Open the official site for a person; this function never enters credentials."""
    from threading import Event, Thread

    stage = "load_playwright"
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise BrowserUnavailable(
            "Playwright is not installed", stage=stage, category="dependency_missing"
        ) from error
    try:
        stage = "start_playwright"
        with sync_playwright() as playwright:
            blocked_requests: set[BlockedRequestInfo] = set()
            try:
                stage = "launch_firefox_context"
                with persistent_firefox_context(playwright) as context:
                    stage = "install_network_guard"
                    context.route(
                        "**/*",
                        lambda route: _guard_browser_request(route, blocked_requests),
                    )
                    page = context.pages[0] if context.pages else context.new_page()
                    browser_closed = Event()
                    finished = Event()
                    context.on("close", browser_closed.set)
                    page.on("close", browser_closed.set)
                    stage = "open_bank_homepage"
                    try:
                        page.goto(
                            "https://www.tbank.ru/",
                            wait_until="domcontentloaded",
                            timeout=30_000,
                        )
                    except PlaywrightError as error:
                        if not (
                            browser_exception_category(error) == "target_closed"
                            and browser_closed.is_set()
                        ):
                            raise

                    if not browser_closed.is_set():
                        def wait_for_enter() -> None:
                            try:
                                input(
                                    "Complete sign-in yourself in the opened T-Bank browser. "
                                    "If the bank blocks access or requires an extra check, "
                                    "follow its instructions. Press Enter to close. "
                                )
                            except (EOFError, OSError):
                                pass
                            finally:
                                finished.set()

                        Thread(target=wait_for_enter, daemon=True).start()
                        stage = "wait_for_manual_sign_in"
                        while not finished.is_set():
                            try:
                                page.wait_for_timeout(100)
                            except PlaywrightError as error:
                                if (
                                    browser_exception_category(error) == "target_closed"
                                    and browser_closed.is_set()
                                ):
                                    finished.set()
                                    break
                                raise
                    stage = "close_browser_context"
                    if browser_closed.is_set():
                        print("Browser window closed; session validity was not checked.")
            finally:
                for item in sorted(blocked_requests):
                    print(
                        "Blocked request: "
                        f"domain={item.domain} type={item.resource_type} reason={item.reason}"
                    )
    except (OSError, PlaywrightError) as error:
        raise BrowserUnavailable(
            "Playwright could not complete the browser operation",
            stage=stage,
            category=browser_exception_category(error),
            cleanup_category=getattr(error, "context_close_category", None),
        ) from None


def delete_local_profile() -> None:
    """Delete only verifiably owned Easy Finance profiles on explicit logout."""
    root = data_dir().absolute()
    profiles = (
        (browser_profile_dir().absolute(), OWNER_MARKER),
        (root / LEGACY_CHROMIUM_PROFILE_DIR, LEGACY_CHROMIUM_OWNER_MARKER),
    )
    _assert_no_reparse_components(root)
    for profile, owner_name in profiles:
        owner = root / owner_name
        _assert_no_reparse_components(profile)
        _assert_no_reparse_components(owner)
        if not profile.exists():
            if owner.exists():
                raise ProfileOwnershipError("Orphaned profile ownership record; refusing cleanup")
        elif not _is_owned_profile(profile, owner_name):
            raise ProfileOwnershipError("Refusing to delete a profile not owned by Easy Finance")
    for profile, owner_name in profiles:
        if profile.exists():
            shutil.rmtree(profile)
            (root / owner_name).unlink()
