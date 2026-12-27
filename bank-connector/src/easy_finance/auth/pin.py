"""Future terminal PIN input boundary; never called by automated bank sync."""

from getpass import getpass
from typing import Any, Protocol
from urllib.parse import urlsplit

from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore


class PinReader(Protocol):
    def read_pin(self) -> str: ...


class PinField(Protocol):
    @property
    def url(self) -> str: ...

    def fill(self, value: str) -> None: ...


class TerminalPinReader:
    """Read a PIN without echoing it; callers must not log or persist the return value."""

    def read_pin(self) -> str:
        return getpass("PIN (not saved): ")


class TkPinReader:
    """Masked GUI input adapter for synthetic tests only; never used by bank sync."""

    def __init__(self, parent: Any = None) -> None:
        self.parent = parent

    def read_pin(self) -> str:
        from tkinter.simpledialog import askstring

        value = askstring(
            "Синтетическая проверка",
            "Введите тестовый PIN для локальной страницы synthetic.invalid.",
            show="*",
            parent=self.parent,
        )
        return value or ""


class LocalTestCredentialReader:
    """Read only the synthetic-test credential; never a bank credential."""

    def __init__(self, store: CredentialStore) -> None:
        self.store = store

    def read_pin(self) -> str:
        value = self.store.get_for(CredentialPurpose.LOCAL_TEST)
        if not value:
            raise RuntimeError("local synthetic credential is not configured")
        return value


def fill_synthetic_pin_field(reader: PinReader, field: PinField) -> None:
    """Exercise terminal-to-field wiring only on the reserved synthetic test origin."""
    if urlsplit(field.url).hostname != "synthetic.invalid":
        raise ValueError("PIN field integration is restricted to the synthetic test page")
    field.fill(reader.read_pin())
