"""Local, read-only Telegram views of the existing financial domain."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from easy_finance.financial_domain.engine import Category, Direction, Kind
from easy_finance.financial_domain.orchestrator import FlowBatch, FlowQuery, analyze_flows
from easy_finance.services.financial_reader import FinancialSQLiteReader
from easy_finance.storage.repository import SQLiteRepository

_KINDS = {
    Kind.PURCHASE: "Покупка",
    Kind.SALARY: "Зарплата",
    Kind.BONUS: "Бонус",
    Kind.FAMILY_SUPPORT: "Поступление",
    Kind.OTHER_INCOME: "Поступление",
    Kind.CASHBACK: "Кэшбэк",
    Kind.INTEREST_INCOME: "Проценты",
    Kind.REFUND: "Возврат",
    Kind.INTERNAL_TRANSFER: "Свой перевод",
    Kind.TRANSFER: "Перевод",
    Kind.TRANSFER_CANDIDATE: "Возможный перевод",
    Kind.SAVINGS: "Накопления",
    Kind.INVESTMENT: "Инвестиции",
    Kind.TECHNICAL: "Техническая операция",
    Kind.NOT_BOOKED: "Не проведена",
    Kind.FEE: "Комиссия",
    Kind.INTEREST_EXPENSE: "Проценты",
    Kind.CASH: "Наличные",
}
_CATEGORIES = dict(
    zip(
        Category,
        (
            "Продукты",
            "Питание вне дома",
            "Жильё",
            "Транспорт",
            "Здоровье",
            "Образование",
            "Техника",
            "Одежда",
            "Подписки",
            "Развлечения",
            "Спорт",
            "Путешествия",
            "Подарки",
            "Связь",
            "Налоги и комиссии",
            "Другое",
        ),
        strict=True,
    )
)
_STATUS = {
    "booked": "Проведена",
    "pending": "В обработке",
    "failed": "Отклонена",
    "unknown": "Неизвестен",
}
_KIND_ICONS = {
    Kind.PURCHASE: "🧾",
    Kind.REFUND: "↩️",
    Kind.INTERNAL_TRANSFER: "🔄",
    Kind.TRANSFER: "🔄",
    Kind.SALARY: "💵",
    Kind.OTHER_INCOME: "💵",
    Kind.SAVINGS: "🐷",
    Kind.INVESTMENT: "📈",
    Kind.TECHNICAL: "⚙️",
}


def safe_text(value: str, limit: int = 70) -> str:
    """Plain text only. Mask long numeric sequences, including spaced card numbers."""
    clean = " ".join(value.split())
    clean = re.sub(r"\d(?:[\s-]*\d){7,}", "••••", clean)
    clean = "".join(c for c in clean if c.isprintable())
    return clean[:limit] or "Без описания"


def money(amount: Decimal, currency: str) -> str:
    """Format display amounts without changing stored precision."""
    places = {"JPY": 0, "KRW": 0, "KWD": 3, "BHD": 3}.get(currency, 2)
    rounded = amount.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    formatted = f"{rounded:,f}".replace(",", "\u202f").replace(".", ",")
    if rounded == rounded.to_integral_value() and "," in formatted:
        formatted = formatted.split(",")[0]
    return formatted + " " + ("₽" if currency == "RUB" else currency)


@dataclass(frozen=True)
class FinanceView:
    text: str
    previous: bool = False
    next: bool = False
    page: int = 0


@dataclass(frozen=True)
class OperationNotice:
    identity: str
    status: str
    kind: Kind
    text: str
    amount: Decimal
    occurred_at: datetime
    notifiable: bool = True

    def notification_text(self, *, now: datetime, timezone: str) -> str:
        """Identify a newly discovered operation that occurred well before delivery."""
        if now - self.occurred_at > timedelta(hours=2):
            occurred = self.occurred_at.astimezone(ZoneInfo(timezone))
            return f"Догружена · операция от {occurred:%d.%m %H:%M}\n{self.text}"
        return self.text


class TelegramFinanceReader:
    def __init__(
        self,
        database: Path,
        *,
        timezone: str | Callable[[], str] = "Europe/Moscow",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.reader = FinancialSQLiteReader(database)
        self.repository = SQLiteRepository(database, read_only=True)
        self._timezone = timezone
        self.clock = clock

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self._timezone() if callable(self._timezone) else self._timezone)

    def _batch(self, start: date, end: date) -> FlowBatch:
        return self.reader.load_flows((FlowQuery(start, end, self.zone.key),))[0]

    def _all(self) -> FlowBatch:
        return self._batch(
            date(1900, 1, 1), self.clock().astimezone(self.zone).date() + timedelta(days=1)
        )

    def operations(self) -> tuple[OperationNotice, ...]:
        batch = self._all()
        # Domain decisions include confirmed corrections and transfer pairing.
        decisions = {d.event_id: d for d in analyze_flows(batch).audit.decisions}
        result = []
        for row in batch.rows:
            f = row.fact
            decision = decisions.get(f.id)
            try:
                kind = Kind(decision.kind) if decision else Kind.UNRESOLVED
            except ValueError:
                kind = Kind.UNRESOLVED
            sign = (
                "−" if f.direction == Direction.OUT else "+" if f.direction == Direction.IN else ""
            )
            category = next(
                (v for k, v in _CATEGORIES.items() if k.value == f.persisted_category), None
            )
            label = _KINDS.get(kind) or "Операция"
            heading = f"{_KIND_ICONS.get(kind, '🧾')} {label} · "
            text = (
                f"{heading}{sign}{money(f.amount, f.currency)}\n"
                f"{safe_text(f.description, 120)}\n"
                f"{f.occurred_at.astimezone(self.zone):%d.%m.%Y %H:%M} · "
                f"{_STATUS[f.status.value]}"
            )
            if category:
                text += f"\nКатегория: {category}"
            notifiable = bool(
                f.occurred_at <= self.clock()
                and decision
                and (
                    decision.reason
                    in {
                        "purchase",
                        "financial_expense",
                        "income",
                        "refund_unallocated",
                        "internal_transfer",
                        "capital_movement",
                        "technical_nonzero",
                    }
                    or (kind == Kind.TRANSFER and decision.reason == "unresolved_transfer")
                    or (
                        kind == Kind.TECHNICAL
                        and not f.identity_uncertain
                        and decision.reason in {"technical_zero", "invalid_classification"}
                    )
                )
            )
            result.append(
                OperationNotice(
                    f.id, f.status.value, kind, text, f.amount, f.occurred_at, notifiable
                )
            )
        return tuple(sorted(result, key=lambda x: (x.occurred_at, x.identity), reverse=True))

    def priority_operations(self, account_id: str) -> tuple[str, ...]:
        """Return at most three recent rows from one locally persisted account."""
        rows = self.repository.list_persisted_transactions(account_id=account_id, limit=3)
        result: list[str] = []
        for row in rows:
            currency = row.get("currency")
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
                continue
            try:
                amount = Decimal(str(row.get("amount")))
                occurred = datetime.fromisoformat(str(row.get("occurred_at")))
            except (ValueError, ArithmeticError):
                continue
            if (
                not amount.is_finite()
                or abs(amount.adjusted()) > 18
                or occurred.tzinfo is None
                or occurred.utcoffset() is None
            ):
                continue
            direction = str(row.get("direction"))
            sign = "−" if direction == Direction.OUT.value else (
                "+" if direction == Direction.IN.value else "±"
            )
            result.append(
                f"{occurred.astimezone(self.zone):%d.%m.%Y %H:%M} · "
                f"{safe_text(str(row.get('description') or ''), 120)}\n"
                f"{sign}{money(abs(amount), currency)}"
            )
        return tuple(result)

    def _balance(self, page: int = 0) -> FinanceView:
        rows = {r["account_id"]: r for r in self.repository.latest_balance_snapshots()}
        credits = {r["account_id"]: r for r in self.repository.latest_credit_snapshots()}
        total = self.repository.count_accounts()
        accounts = self.repository.list_accounts(limit=max(1, total), offset=0)
        page = max(0, min(page, max(0, (total - 1) // 10)))

        def value(row: dict[str, object], amount_key: str, currency_key: str) -> str | None:
            currency = row.get(currency_key)
            if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
                return None
            try:
                amount = Decimal(str(row.get(amount_key)))
                return money(amount, currency) if amount.is_finite() else None
            except (ValueError, ArithmeticError):
                return None

        available = sum(
            value(r, "available_balance", "available_currency") is not None for r in rows.values()
        )
        bank_amount = sum(
            value(r, "money_amount", "money_currency") is not None for r in rows.values()
        )
        sync = self.repository.latest_sync()
        lines = [
            "💰 Баланс",
            "",
            "📊 Полнота данных",
            f"Доступные остатки · {available} из {total}",
            f"Суммы банка · {bank_amount} из {total}",
        ]
        totals: dict[str, Decimal] = {}
        for row in rows.values():
            currency = row.get("available_currency")
            if value(row, "available_balance", "available_currency") is not None and isinstance(
                currency, str
            ):
                totals[currency] = totals.get(currency, Decimal(0)) + Decimal(
                    str(row["available_balance"])
                )
        if totals:
            lines.extend(("", "📌 Доступно по валютам"))
        for currency, amount in sorted(totals.items()):
            lines.append(f"• {currency} · {money(amount, currency)}")
        if totals:
            lines.append("Доступный остаток может включать кредитный лимит.")
        if not sync or sync.get("accounts_complete") != 1 or available < total:
            lines.append("⚠️ Данные неполные. Доступный остаток может отсутствовать в ответе банка.")
        stamps = []
        for row in rows.values():
            try:
                stamp = datetime.fromisoformat(str(row["as_of"]))
                if stamp.utcoffset() is not None:
                    stamps.append(stamp)
            except ValueError:
                continue
        if not rows:
            lines.append("Остатки недоступны. Сохранённых снимков нет.")
        if stamps:
            lines.append(
                f"Последнее обновление · {max(stamps).astimezone(self.zone):%d.%m.%Y %H:%M}"
            )
            if min(stamps) != max(stamps):
                lines.append(
                    f"Самый ранний снимок · {min(stamps).astimezone(self.zone):%d.%m.%Y %H:%M}"
                )
        if accounts:
            lines.extend(("", "🏦 Счета"))
        for account in accounts[page * 10 : (page + 1) * 10]:
            row = rows.get(account["id"], {})
            credit = credits.get(account["id"], {})
            lines.append("\n• " + safe_text(str(account["name"])))
            lines.append(
                "Доступно · "
                + (
                    value(row, "available_balance", "available_currency")
                    or "банк не передал остаток с валютой"
                )
            )
            for label, amount_key, currency_key, source in (
                ("Сумма банка", "money_amount", "money_currency", row),
                ("Собственные средства", "own_funds", "own_funds_currency", row),
                ("Кредитный лимит", "credit_limit", "credit_limit_currency", credit),
            ):
                formatted = value(source, amount_key, currency_key)
                if formatted is not None:
                    lines.append(f"{label} · {formatted}")
        return FinanceView("\n".join(lines), page > 0, (page + 1) * 10 < total, page)

    def view(self, section: str, page: int = 0) -> FinanceView:
        try:
            if section == "balance":
                return self._balance(page)
            if section == "accounts":
                total = self.repository.count_accounts()
                page = max(0, min(page, max(0, (total - 1) // 10)))
                accounts = self.repository.list_accounts(limit=10, offset=page * 10)
                lines = [
                    f"{safe_text(str(a['name']))} · {safe_text(str(a['currency']), 3)}"
                    for a in accounts
                ]
                return FinanceView(
                    "💳 Счета\n"
                    + ("\n".join(lines) or "Счетов пока нет.")
                    + "\nПолнота списка счетов не подтверждена.",
                    page > 0,
                    (page + 1) * 10 < total,
                    page,
                )
            if section == "transactions":
                rows = self.operations()
                page = max(0, min(page, max(0, (len(rows) - 1) // 10)))
                items = rows[page * 10 : (page + 1) * 10]
                return FinanceView(
                    f"🧾 Последние операции · стр. {page + 1}\n\n"
                    + ("\n\n".join(x.text for x in items) or "Операций пока нет."),
                    page > 0,
                    (page + 1) * 10 < len(rows),
                    page,
                )
            today = self.clock().astimezone(self.zone).date()
            starts = {
                "today": today,
                "week": today - timedelta(days=today.weekday()),
                "month": today.replace(day=1),
            }
            start = starts[section]
            batch = self._batch(start, today + timedelta(days=1))
            report = analyze_flows(batch)
            months = (
                "января",
                "февраля",
                "марта",
                "апреля",
                "мая",
                "июня",
                "июля",
                "августа",
                "сентября",
                "октября",
                "ноября",
                "декабря",
            )
            title = {"today": "☀️ Сегодня", "week": "📊 Неделя", "month": "🗓 Месяц"}[section]
            date_label = (
                f"{today.day} {months[today.month - 1]}"
                if section == "today"
                else f"{start:%d.%m}–{today:%d.%m.%Y}"
            )
            lines = [f"{title} · {date_label}"]
            for period in report.periods:
                lines.append("")
                if len(report.periods) > 1:
                    lines.append(period.currency)
                lines.extend(
                    (
                        f"🔴 Расходы · {money(period.expense, period.currency)}",
                        f"🟢 Доходы · {money(period.income, period.currency)}",
                    )
                )
                cats = sorted(
                    (
                        (v, c)
                        for (cur, c), v in report.categories.items()
                        if cur == period.currency and c != Category.OTHER
                    ),
                    reverse=True,
                )[:3]
                if cats:
                    lines.append("\n🛒 Категории")
                    lines.extend(f"{_CATEGORIES[c]} · {money(v, period.currency)}" for v, c in cats)
            if not report.periods:
                lines.append("Нет данных за период.")
            for bucket in report.audit.buckets:
                label = {
                    "refund_unallocated": "Возвраты",
                    "capital_movement": "Накопления и инвестиции",
                    "internal_transfer": "Свои переводы",
                }.get(bucket.reason)
                if label:
                    lines.append(f"{label} · {money(bucket.amount, bucket.currency)}")
            ids = {
                d.event_id
                for d in report.audit.decisions
                if d.reason in {"purchase", "income", "refund_unallocated"}
            }
            all_operations = self.operations()
            recent = [r for r in all_operations if r.identity in ids and r.kind == Kind.PURCHASE]
            if recent:
                parts = recent[0].text.splitlines()
                if len(parts) == 3:
                    stamp = recent[0].occurred_at.astimezone(self.zone)
                    lines.append(
                        f"\n🧾 Последняя покупка\n{parts[1]}\n"
                        f"{stamp:%H:%M} · {parts[2].rsplit(' · ', 1)[-1]}"
                    )
            latest = max((r.fact.occurred_at for r in batch.rows), default=None)
            lines.append(
                "Последняя операция · "
                + (
                    latest.astimezone(self.zone).strftime("%d.%m.%Y %H:%M")
                    if latest
                    else "нет данных"
                )
            )
            lines.append("По локальным данным. Полнота всех счетов и истории не подтверждена.")
            if not all_operations or self.clock() - all_operations[0].occurred_at > timedelta(
                days=1
            ):
                lines.append("Данные могут быть устаревшими. Время синхронизации не подтверждено.")
            return FinanceView("\n".join(lines))
        except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError, ArithmeticError):
            return FinanceView("Локальные финансовые данные временно недоступны.")
