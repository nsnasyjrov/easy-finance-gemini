"""Credential Manager provider confined to the synthetic test origin."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from easy_finance.auth.provider import AuthenticationOutcome, AuthenticationProvider
from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore

_AUTHENTICATED_SELECTOR = '[data-authenticated="true"]'
_CREDENTIAL_SELECTOR = 'input[name="credential"]'
_SUBMIT_SELECTOR = 'button[type="submit"]'
_INVALID_CREDENTIALS_SELECTOR = '[data-auth-error="invalid_credentials"]'
_QUICK_CODE_SELECTOR = "input[data-quick-code-index]"
_ADDITIONAL_CHECK_SELECTOR = '[data-auth-challenge="required"]'


class SyntheticCredentialAuthenticationProvider(AuthenticationProvider):
    def __init__(self, credentials: CredentialStore, *, field_timeout_ms: int = 1000) -> None:
        if field_timeout_ms < 1:
            raise ValueError("field timeout must be positive")
        self.credentials = credentials
        self.field_timeout_ms = field_timeout_ms

    def is_authenticated(self, page: Any) -> bool:
        try:
            if not _is_synthetic_origin(page.url):
                return False
            return _selector_visible(page, _AUTHENTICATED_SELECTOR)
        except Exception:
            return False

    def authenticate(self, page: Any) -> AuthenticationOutcome:
        try:
            if not _is_synthetic_origin(page.url):
                return AuthenticationOutcome.PROVIDER_ERROR
            secret = self.credentials.get_for(CredentialPurpose.LOCAL_TEST)
            if not secret:
                return AuthenticationOutcome.AUTH_REQUIRED
            fields = page.locator(_QUICK_CODE_SELECTOR)
            field_count = fields.count()
            if field_count:
                if field_count != 4 or len(secret) != 4 or not secret.isdecimal():
                    return AuthenticationOutcome.PROVIDER_ERROR
                for index in range(4):
                    field = fields.nth(index)
                    field.wait_for(state="visible", timeout=self.field_timeout_ms)
                    if not field.is_enabled():
                        return AuthenticationOutcome.AUTH_REQUIRED
                    field.fill(secret[index])
            else:
                page.locator(_CREDENTIAL_SELECTOR).fill(secret)
                page.locator(_SUBMIT_SELECTOR).click()
            if _selector_visible(page, _ADDITIONAL_CHECK_SELECTOR):
                return AuthenticationOutcome.AUTH_REQUIRED
            if _selector_visible(page, _INVALID_CREDENTIALS_SELECTOR):
                return AuthenticationOutcome.INVALID_CREDENTIALS
            if self.is_authenticated(page):
                return AuthenticationOutcome.AUTHENTICATED
            return AuthenticationOutcome.AUTH_REQUIRED
        except Exception:
            # Browser and credential-backend failures are contained at this boundary.
            return AuthenticationOutcome.PROVIDER_ERROR


def _is_synthetic_origin(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == "synthetic.invalid"
        and port in {None, 443}
        and parsed.username is None
        and parsed.password is None
    )


def _selector_visible(page: Any, selector: str) -> bool:
    locator = page.locator(selector)
    if locator.count() == 0:
        return False
    first = getattr(locator, "first", locator)
    is_visible = getattr(first, "is_visible", None)
    return bool(is_visible()) if callable(is_visible) else True
