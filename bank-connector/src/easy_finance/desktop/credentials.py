"""Fail-closed storage for the restricted tunnel key in Windows Credential Manager."""

from __future__ import annotations

import os
from enum import StrEnum
from typing import Protocol

SERVICE_NAME = "EasyFinance.Tunnel"
ACCOUNT_NAME = "CONTROL_PLANE_API_KEY"
MAX_KEY_LENGTH = 8192


class CredentialPurpose(StrEnum):
    TUNNEL_API_KEY = "tunnel_api_key"
    LOCAL_TEST = "local_test"
    AUTHORIZED_EXTERNAL = "authorized_external"
    TBANK_QUICK_LOGIN = "tbank_quick_login"
    TELEGRAM_BOT_TOKEN = "telegram_bot_token"


_PURPOSE_TARGETS = {
    CredentialPurpose.TUNNEL_API_KEY: (SERVICE_NAME, ACCOUNT_NAME),
    CredentialPurpose.LOCAL_TEST: ("EasyFinance.LocalTest", "LOCAL_TEST_CREDENTIAL"),
    CredentialPurpose.AUTHORIZED_EXTERNAL: (
        "EasyFinance.AuthorizedExternal", "AUTHORIZED_EXTERNAL_CREDENTIAL"
    ),
    CredentialPurpose.TBANK_QUICK_LOGIN: ("EASY_FINANCE_TRUE", "sharykk"),
    CredentialPurpose.TELEGRAM_BOT_TOKEN: (
        "EasyFinance.Telegram", "TELEGRAM_BOT_TOKEN"
    ),
}


class CredentialBackend(Protocol):
    def get_password(self, service_name: str, username: str) -> str | None: ...

    def set_password(self, service_name: str, username: str, password: str) -> None: ...

    def delete_password(self, service_name: str, username: str) -> None: ...


class CredentialStore:
    def __init__(self, backend: CredentialBackend | None = None) -> None:
        if backend is None:
            if os.name != "nt":
                raise RuntimeError("Windows Credential Manager is required")
            import keyring

            backend = keyring.get_keyring()
            backend_module = backend.__class__.__module__
            backend_name = backend.__class__.__name__
            if not backend_module.endswith("Windows") or backend_name != "WinVaultKeyring":
                raise RuntimeError("Windows Credential Manager backend is unavailable")
        self._backend = backend

    def get(self) -> str | None:
        return self.get_for(CredentialPurpose.TUNNEL_API_KEY)

    def set(self, secret: str) -> None:
        self.set_for(CredentialPurpose.TUNNEL_API_KEY, secret)

    def delete(self) -> None:
        self.delete_for(CredentialPurpose.TUNNEL_API_KEY)

    def has(self, purpose: CredentialPurpose) -> bool:
        return self.get_for(purpose) is not None

    def get_for(self, purpose: CredentialPurpose) -> str | None:
        service, account = _PURPOSE_TARGETS[purpose]
        return self._backend.get_password(service, account)

    def set_for(self, purpose: CredentialPurpose, secret: str) -> None:
        if not secret or len(secret) > MAX_KEY_LENGTH or "\0" in secret:
            raise ValueError("credential is empty or invalid")
        service, account = _PURPOSE_TARGETS[purpose]
        self._backend.set_password(service, account, secret)

    def delete_for(self, purpose: CredentialPurpose) -> None:
        service, account = _PURPOSE_TARGETS[purpose]
        if self._backend.get_password(service, account) is None:
            return
        try:
            self._backend.delete_password(service, account)
        except Exception:
            raise RuntimeError("could not delete the credential") from None
