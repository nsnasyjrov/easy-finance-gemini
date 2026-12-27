"""Allowlisted browser diagnostics without URLs or exception messages."""

from __future__ import annotations

_NAVIGATION_CODES = {
    "NS_ERROR_UNKNOWN_HOST": "dns_failure",
    "ERR_NAME_NOT_RESOLVED": "dns_failure",
    "NS_ERROR_CONNECTION_REFUSED": "connection_refused",
    "ERR_CONNECTION_REFUSED": "connection_refused",
    "NS_ERROR_NET_RESET": "connection_reset",
    "ERR_CONNECTION_RESET": "connection_reset",
    "NS_ERROR_NET_INTERRUPT": "connection_interrupted",
    "ERR_CONNECTION_CLOSED": "connection_interrupted",
    "NS_ERROR_OFFLINE": "offline",
    "ERR_INTERNET_DISCONNECTED": "offline",
    "NS_ERROR_NET_TIMEOUT": "navigation_timeout",
    "ERR_TIMED_OUT": "navigation_timeout",
    "SEC_ERROR_UNKNOWN_ISSUER": "tls_failure",
    "SSL_ERROR_BAD_CERT_DOMAIN": "tls_failure",
    "ERR_CERT_AUTHORITY_INVALID": "tls_failure",
    "ERR_CERT_COMMON_NAME_INVALID": "tls_failure",
}
NAVIGATION_CATEGORIES = frozenset(_NAVIGATION_CODES.values()) | {"unknown"}
_STAGES = {
    "start_playwright", "launch_firefox_context", "install_network_guard",
    "open_sync_login", "open_bank_homepage", "automated_auth_and_navigation",
    "close_browser_context", "accounts", "operations", "authorization", "capture",
}
_CATEGORIES = {"timeout", "target_closed", "playwright_error", "os_error", "unexpected_error"}


def navigation_error_category(error: Exception) -> str:
    """Extract only known transport categories. Never retain the exception text."""
    if isinstance(error, TimeoutError) or type(error).__name__ == "TimeoutError":
        return "navigation_timeout"
    message = str(error)
    for code, category in _NAVIGATION_CODES.items():
        if code in message:
            return category
    return "unknown"


def safe_browser_diagnostic(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    allowed = {
        "stage": _STAGES,
        "exception_category": _CATEGORIES,
        "cleanup_exception_category": _CATEGORIES,
        "navigation_error": NAVIGATION_CATEGORIES,
    }
    return {
        key: item for key, choices in allowed.items()
        if isinstance(item := value.get(key), str) and item in choices
    }
