"""Keep every test isolated from the owner's configured financial data path."""

import os
import socket
import sys
from collections.abc import Callable

import pytest

# Priority identities in tests are always synthetic, regardless of the host environment.
os.environ["EASY_FINANCE_PRIORITY_ACCOUNT_B_NAME"] = "Example Daily"
os.environ["EASY_FINANCE_PRIORITY_ACCOUNT_K_NAME"] = "Example Credit"


_BROWSER_INTEGRATION_TESTS = {
    "test_manual_and_automatic_firefox_reuse_synthetic_session",
    "test_authorization_state_accepts_semantic_accessible_navigation_names",
    "test_playwright_synthetic_partial_accounts_operations_sqlite_and_context_close",
    "test_playwright_fills_dynamic_four_digit_form_and_classifies_failures",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.name in _BROWSER_INTEGRATION_TESTS:
            item.add_marker(pytest.mark.skip(reason="Requires a real browser or network"))


@pytest.fixture(autouse=True)
def prohibit_external_io(monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.sync_api._context_manager import PlaywrightContextManager

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Real browser and network access are prohibited in unit tests")

    block: Callable[..., None] = forbidden
    original_connect = socket.socket.connect

    def connect(sock: socket.socket, address: object) -> None:
        # Windows asyncio implements socketpair with a private loopback TCP pair.
        caller = sys._getframe(1)
        if (
            caller.f_code.co_name == "_fallback_socketpair"
            and caller.f_globals.get("__name__") == "socket"
            and isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1")
        ):
            original_connect(sock, address)
            return
        forbidden()

    monkeypatch.setattr(PlaywrightContextManager, "__enter__", block)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", block)
    monkeypatch.setattr(socket, "create_connection", block)
    monkeypatch.setattr(socket, "getaddrinfo", block)


@pytest.fixture(autouse=True)
def isolate_easy_finance_paths(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path / "easy-finance-test-data"))
    monkeypatch.delenv("EASY_FINANCE_DB_PATH", raising=False)
