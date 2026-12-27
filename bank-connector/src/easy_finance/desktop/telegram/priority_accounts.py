"""Exact account selection and compact balance presentation for Telegram."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from easy_finance.account_targets import PRIORITY_ACCOUNTS
from easy_finance.desktop.telegram.finance import money


@dataclass(frozen=True, slots=True)
class AccountResolution:
    account_ids: dict[str, str]
    reasons: dict[str, str]


@dataclass(frozen=True, slots=True)
class PriorityBalanceNotice:
    text: str
    fingerprint: str | None
    reasons: tuple[str, ...]


def resolve_priority_account_ids(
    accounts: list[dict[str, Any]], configured: dict[str, str]
) -> AccountResolution:
    """Resolve exact identities and keep existing bindings pinned until explicit replacement."""
    account_ids: dict[str, str] = {}
    reasons: dict[str, str] = {}
    for target in PRIORITY_ACCOUNTS:
        matches = [
            row for row in accounts
            if row.get("institution_id") == target.institution_id
            and row.get("account_type") == target.account_type
            and row.get("currency") == target.currency
            and row.get("name") == target.name
        ]
        if len(matches) > 1:
            reasons[target.key] = "priority_account_ambiguous"
            continue
        candidate = matches[0].get("id") if matches else None
        previous = configured.get(target.key)
        if previous is not None and candidate != previous:
            reasons[target.key] = "priority_account_binding_invalid"
        elif isinstance(candidate, str) and candidate:
            account_ids[target.key] = candidate
        else:
            reasons[target.key] = "priority_account_not_found"
    return AccountResolution(account_ids, reasons)


def priority_balance_notice(
    rows: list[dict[str, object]],
    account_ids: dict[str, str],
    resolution_reasons: dict[str, str],
    *,
    other_accounts_incomplete: bool,
) -> PriorityBalanceNotice:
    by_id = {str(row.get("account_id")): row for row in rows}
    lines = ["💰 Приоритетные счета"]
    fingerprints: dict[str, str] = {}
    reasons = set(resolution_reasons.values())
    for target in PRIORITY_ACCOUNTS:
        account_id = account_ids.get(target.key)
        if account_id is None:
            lines.append(f"🏦 {target.name} · баланс недоступен · привязка не подтверждена")
            continue
        row = by_id.get(account_id)
        if row is None:
            lines.append(f"🏦 {target.name} · баланс недоступен · не обновлён в этом цикле")
            reasons.add("balance_unavailable")
            continue
        selected: tuple[str, Decimal] | None = None
        field_reasons: set[str] = set()
        for label, amount_key, currency_key in (
            ("Собственные средства", "own_funds", "own_funds_currency"),
            ("Доступно", "available_balance", "available_currency"),
            ("Остаток", "money_amount", "money_currency"),
        ):
            raw, currency = row.get(amount_key), row.get(currency_key)
            if raw is None:
                continue
            if currency != target.currency:
                field_reasons.add("balance_missing_currency")
                continue
            try:
                amount = Decimal(str(raw))
                if not amount.is_finite() or abs(amount.adjusted()) > 18:
                    raise ValueError
            except (ValueError, ArithmeticError):
                field_reasons.add("balance_missing_amount")
                continue
            selected = label, amount
            break
        if selected is None:
            lines.append(f"🏦 {target.name} · баланс недоступен · сумма или валюта не подтверждена")
            reasons.update(field_reasons or {"balance_missing_amount"})
            continue
        label, amount = selected
        lines.append(f"🏦 {target.name} · {money(amount, target.currency)} · {label}")
        identity = json.dumps([label, target.currency, format(amount.normalize(), "f")])
        fingerprints[target.key] = hashlib.sha256(identity.encode()).hexdigest()
    if other_accounts_incomplete and len(fingerprints) == len(PRIORITY_ACCOUNTS):
        lines.append("По остальным счетам данные неполные.")
    fingerprint = json.dumps(fingerprints, sort_keys=True) if fingerprints else None
    return PriorityBalanceNotice("\n".join(lines), fingerprint, tuple(sorted(reasons)))
