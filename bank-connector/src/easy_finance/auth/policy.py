"""Typed authorization participation contracts and request origins."""

from __future__ import annotations

from enum import StrEnum


class AuthorizationPolicy(StrEnum):
    BOUNDED_INTERACTIVE_WAIT = "bounded_interactive_wait"
    EXISTING_SESSION_ONLY = "existing_session_only"
    BANK_SUPPORTED_QUICK_ACCESS = "bank_supported_quick_access"


class AuthorizationSource(StrEnum):
    TRAY = "tray"
    SCHEDULED = "scheduled"
    MCP = "mcp"
    CLI = "local_cli"

def uses_background_browser(
    policy: AuthorizationPolicy, source: AuthorizationSource
) -> bool:
    """Non-interactive scheduled/MCP runs stay headless for quick access and session checks."""
    return policy in {
        AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        AuthorizationPolicy.EXISTING_SESSION_ONLY,
    } and source in {
        AuthorizationSource.SCHEDULED,
        AuthorizationSource.MCP,
    }
