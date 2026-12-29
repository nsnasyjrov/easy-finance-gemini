"""Privacy-limited synchronization summaries."""

from __future__ import annotations

from easy_finance.desktop.sync_classification import (
    ERROR_REASON_LABELS,
    format_reason_label,
)

_REASONS = {
    "missing_currency": "у счетов отсутствует валюта",
    "missing_or_invalid_id": "у счетов отсутствует идентификатор",
    "missing_name": "у счетов отсутствует название",
    "missing_account_type": "у счетов отсутствует тип",
    "non_object_row": "строки имеют неверный формат",
    "invalid_account_row": "строки счетов не прошли проверку",
    "invalid_money_field": "неверный денежный формат",
    "invalid_legacy_credit_debt": "неверный формат кредитных данных",
    "missing_or_invalid_account_id": "у операций нет корректного счёта",
    "missing_or_invalid_amount": "у операций нет корректной суммы",
    "missing_or_invalid_currency": "у операций отсутствует валюта",
    "missing_or_invalid_date": "у операций нет корректной даты",
    "ambiguous_field": "противоречивые поля",
    "duplicate_operation": "конфликт идентификаторов операций",
    "other_row_error": "строки не прошли проверку",
}
_ERRORS = ERROR_REASON_LABELS

_SCHEDULER_REASONS = {
    "sync_blocked": "предыдущий запуск заблокировал планировщик",
    "persistence_unconfirmed": "планировщик заблокирован, lifecycle не подтвердил запись SQLite",
    "context_close_failed": "не подтверждено закрытие предыдущего экземпляра Firefox",
    "auth_required": "требуется вход в банк",
    "user_paused": "приостановлено пользователем",
    "local_access_required": "требуется локальный допуск",
    "coordinator_busy": "координатор занят",
    "state_unavailable": "состояние координатора недоступно",
}


def scheduler_reason(state: dict[str, object]) -> str | None:
    reason = state.get("scheduler_reason")
    lifecycle = state.get("last_sync_lifecycle")
    if (state.get("scheduler_state") == "blocked" and reason in (None, "sync_blocked")
            and state.get("last_sync_outcome") in ("success", "partial")
            and isinstance(lifecycle, dict) and lifecycle.get("persistence_state") != "saved"):
        return "persistence_unconfirmed"
    if isinstance(reason, str) and (reason in _SCHEDULER_REASONS or reason in _ERRORS):
        return reason
    return {"blocked": "sync_blocked", "AUTH_REQUIRED": "auth_required",
            "paused": "user_paused"}.get(str(state.get("scheduler_state")))


def scheduler_explanation(state: dict[str, object]) -> str | None:
    reason = scheduler_reason(state)
    if not reason:
        return None
    return _SCHEDULER_REASONS.get(reason) or format_reason_label(reason)


def scheduled_time_available(state: dict[str, object], *, mode: str, paused: bool) -> bool:
    return (not paused and mode in {"scheduled", "hybrid"}
            and state.get("scheduler_state") in {"waiting", "idle", "degraded"})


def sync_summary_data(result: dict[str, object] | None) -> dict[str, object]:
    data = result or {}
    safe: dict[str, object] = {"status": "partial" if data.get("status") == "partial" else "failed"}
    for key in (
        "accounts",
        "operations",
        "accounts_received_this_sync",
        "operations_received_this_sync",
        "identity_conflicts",
    ):
        value = data.get(key)
        if type(value) is int and value >= 0:
            safe[key] = value
    for key in (
        "accounts_complete",
        "operations_complete",
        "history_has_more",
        "accounts_response_received",
        "operations_response_received",
    ):
        if type(data.get(key)) is bool:
            safe[key] = data[key]
    code = data.get("last_error_code")
    if isinstance(code, str) and code in _ERRORS:
        safe["last_error_code"] = code
    lifecycle = data.get("sync_lifecycle")
    persistence = lifecycle.get("persistence_state") if isinstance(lifecycle, dict) else None
    if persistence in ("saved", "saving", "failed", "not_started"):
        safe["persistence_state"] = persistence
    elif data.get("persistence_state") in ("saved", "saving", "failed", "not_started"):
        safe["persistence_state"] = data["persistence_state"]
    for key in ("account_rejection_counts", "operation_rejection_counts"):
        counts = data.get(key)
        if isinstance(counts, dict):
            safe[key] = {
                code: count
                for code in _REASONS
                if type(count := counts.get(code)) is int and count > 0
            }
    return safe


def sync_notice(result: object) -> str:
    data = sync_summary_data(result if isinstance(result, dict) else None)
    partial = data["status"] == "partial"
    lines = ["⚠️ Синхронизация частичная" if partial else "⚠️ Синхронизация не завершена"]
    if "persistence_state" in data:
        bank_received = (
            data.get("accounts_response_received") is True
            or data.get("operations_response_received") is True
        )
        if data["persistence_state"] == "saved":
            persistence_label = (
                "подтверждена" if bank_received else "сохранена запись о сбое"
            )
        else:
            persistence_label = "не подтверждена"
        lines.append(f"Запись SQLite · {persistence_label}")
    for label, key, received, complete, response in (
        (
            "Операции",
            "operations",
            "operations_received_this_sync",
            "operations_complete",
            "operations_response_received",
        ),
        (
            "Счета",
            "accounts",
            "accounts_received_this_sync",
            "accounts_complete",
            "accounts_response_received",
        ),
    ):
        count, total = data.get(key), data.get(received)
        if data.get(response) is False:
            lines.append(f"⚠️ {label} · ответ не получен")
        elif type(count) is int:
            amount = f"{count}/{total}" if type(total) is int else str(count)
            lines.append(f"{'✅' if data.get(complete) is True else '⚠️'} {label} · {amount}")
    reasons: list[str] = []
    for key in ("account_rejection_counts", "operation_rejection_counts"):
        counts = data.get(key)
        if isinstance(counts, dict):
            reasons.extend(f"{_REASONS[code]} · {count}" for code, count in counts.items())
    code = data.get("last_error_code")
    if isinstance(code, str) and code in _ERRORS:
        reasons.append(_ERRORS[code])
    if data.get("history_has_more") is True:
        reasons.append("банк сообщил о продолжении истории")
    if type(data.get("identity_conflicts")) is int and data["identity_conflicts"]:
        reasons.append(f"конфликты идентификаторов · {data['identity_conflicts']}")
    lines.append("Причина · " + ("; ".join(reasons) if reasons else "не установлена"))
    return "\n".join(lines)


def telegram_summary_data(result: dict[str, object] | None, outcome: str) -> dict[str, object]:
    """Bounded, value-free metadata for a single Telegram sync event."""
    data = sync_summary_data(result)
    data["status"] = (
        outcome if outcome in {"success", "partial", "failed", "auth_required"} else "failed"
    )
    candidates = (result or {}).get("priority_currency_candidates")
    if isinstance(candidates, dict):
        data["priority_currency_candidates"] = {
            key: count for key in ("b", "k")
            if type(count := candidates.get(key)) is int and 0 < count <= 100_000
        }
    return data


def telegram_sync_notice(outcome: str, result: dict[str, object] | None) -> str:
    """Compact status for the same completed run; unknown counts are omitted."""
    data = telegram_summary_data(result, outcome)
    if outcome == "success" and (
        (result or {}).get("status") in ("partial", "failed", "auth_required")
        or any(data.get(key) is False for key in ("accounts_complete", "operations_complete",
                                                 "accounts_response_received",
                                                 "operations_response_received"))
        or any(
            type(data.get(count)) is int and type(data.get(total)) is int
            and data[count] != data[total]
            for count, total in (("accounts", "accounts_received_this_sync"),
                                 ("operations", "operations_received_this_sync"))
        )
    ):
        outcome = "partial"
    title = {
        "success": "✅ Синхронизация завершена",
        "partial": "⚠️ Синхронизация частичная",
        "auth_required": "⚠️ Требуется вход в банк",
    }.get(outcome, "⚠️ Синхронизация не завершена")
    account_reasons = data.get("account_rejection_counts")
    operation_reasons = data.get("operation_rejection_counts")
    if (
        outcome == "partial" and isinstance(account_reasons, dict)
        and set(account_reasons) == {"missing_currency"} and not operation_reasons
        and not data.get("last_error_code") and data.get("persistence_state") in (None, "saved")
        and data.get("operations_complete") is not False
    ):
        title = "ℹ️ Синхронизация частичная"
    lines = [title]
    for label, key, received in (
        ("Операции", "operations", "operations_received_this_sync"),
        ("Счета", "accounts", "accounts_received_this_sync"),
    ):
        if data.get(f"{key}_response_received") is False:
            lines.append(f"{label} · ответ не получен")
            continue
        count, total = data.get(key), data.get(received)
        if type(count) is int:
            amount = f"{count}/{total}" if type(total) is int else str(count)
            line = f"{label} · {amount}"
            reasons = data.get("account_rejection_counts" if key == "accounts"
                               else "operation_rejection_counts")
            if outcome != "success" and isinstance(reasons, dict):
                if key == "accounts" and type(reasons.get("missing_currency")) is int:
                    line += f" · у {reasons['missing_currency']} не подтверждена валюта"
                elif reasons:
                    reason, count_reason = next(iter(reasons.items()))
                    line += f" · {_REASONS[reason]} · {count_reason}"
            lines.append(line)
    if outcome == "failed":
        code = data.get("last_error_code")
        if isinstance(code, str) and code in _ERRORS:
            lines.append(f"Причина · {_ERRORS[code]}")
    elif outcome != "success" and len(lines) == 1:
        code = data.get("last_error_code")
        if isinstance(code, str) and code in _ERRORS:
            lines.append(f"Причина · {_ERRORS[code]}")
    return "\n".join(lines)
