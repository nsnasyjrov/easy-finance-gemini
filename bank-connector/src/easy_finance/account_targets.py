"""Exact account identities used by priority reporting and safe capture diagnostics."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PriorityAccount:
    key: str
    name: str
    institution_id: str
    account_type: str
    currency: str


def configured_priority_accounts(environment: Mapping[str, str]) -> tuple[PriorityAccount, ...]:
    """Read optional local account names from EASY_FINANCE_PRIORITY_ACCOUNT_B_NAME and _K_NAME."""
    accounts = []
    for key in ("b", "k"):
        name = environment.get(f"EASY_FINANCE_PRIORITY_ACCOUNT_{key.upper()}_NAME")
        if not name:
            continue
        if name != name.strip() or len(name) > 120 or not name.isprintable():
            raise ValueError("Invalid priority account name configuration")
        accounts.append(PriorityAccount(key, name, "tbank", "Current", "RUB"))
    return tuple(accounts)


PRIORITY_ACCOUNTS = configured_priority_accounts(os.environ)

_TYPE_LABEL_LIMIT = 32


def safe_identity_label(value: object) -> str | None:
    """Bound a stored identity label so diagnostics never echo unexpected content."""
    if not isinstance(value, str):
        return None
    clean = " ".join(value.split())
    clean = "".join(character for character in clean if character.isprintable())
    return clean[:_TYPE_LABEL_LIMIT] or None


def _counted(values: Iterable[object]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        label = safe_identity_label(value)
        if label is not None:
            counts[label] = counts.get(label, 0) + 1
    return counts


def priority_identity_report(accounts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Report which stored account types the exact priority identities actually see.

    Local diagnostics only: account types and counts, never identifiers, masked
    numbers, balances or captured responses. The report answers whether the exact
    identity resolves and, if it does not, which type labels the matching accounts
    carry. It never changes a binding and never relaxes the exact identity.
    """
    rows = [row for row in accounts if isinstance(row, Mapping)]
    report: list[dict[str, Any]] = []
    for target in PRIORITY_ACCOUNTS:
        same_name = [
            row
            for row in rows
            if row.get("institution_id") == target.institution_id
            and row.get("name") == target.name
        ]
        same_name_and_currency = [
            row for row in same_name if row.get("currency") == target.currency
        ]
        exact = [
            row for row in same_name_and_currency
            if row.get("account_type") == target.account_type
        ]
        report.append({
            "key": target.key,
            "name": target.name,
            "expected_account_type": target.account_type,
            "expected_currency": target.currency,
            "exact_matches": len(exact),
            "name_matches": len(same_name),
            "types_for_name_and_currency": _counted(
                row.get("account_type") for row in same_name_and_currency
            ),
            "types_for_name": _counted(row.get("account_type") for row in same_name),
            "currencies_for_name": _counted(row.get("currency") for row in same_name),
        })
    return report
