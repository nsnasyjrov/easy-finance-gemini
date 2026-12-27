"""Authentication abstractions kept independent of scheduling policy."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Protocol


class AuthenticationOutcome(StrEnum):
    AUTHENTICATED = "authenticated"
    AUTH_REQUIRED = "auth_required"
    INVALID_CREDENTIALS = "invalid_credentials"
    PROVIDER_ERROR = "provider_error"
    NOT_CONFIRMED = "not_confirmed"


class AuthenticationProvider(Protocol):
    def is_authenticated(self, page: Any) -> bool: ...

    def authenticate(self, page: Any) -> AuthenticationOutcome: ...
