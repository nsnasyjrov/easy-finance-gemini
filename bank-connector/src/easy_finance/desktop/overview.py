"""Presentation-only sections for the desktop Control Center overview."""

from __future__ import annotations

from datetime import date, timedelta

from easy_finance.financial_domain.orchestrator import FlowReport

_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def inclusive_period(start: date, end_exclusive: date) -> str:
    if end_exclusive <= start:
        raise ValueError("period must contain at least one day")
    end = end_exclusive - timedelta(days=1)
    if (start.year, start.month) == (end.year, end.month):
        days = str(start.day) if start == end else f"{start.day}–{end.day}"
        return f"{days} {_MONTHS[end.month - 1]} {end.year}"
    return f"{start:%d.%m.%Y}–{end:%d.%m.%Y}"


def format_financial_overview(report: FlowReport) -> str:
    """Present classified aggregates only, with the evidence limitations intact."""
    lines = [f"Финансовый итог · {inclusive_period(report.query.start, report.query.end)}"]
    for period in report.periods:
        lines.extend((f"{period.currency}", f"Доходы · {period.income}",
                      f"Экономические расходы · {period.expense}"))
        if report.complete and period.complete:
            lines.append(f"Остаток потоков · {period.surplus}")
    if not report.periods:
        lines.append("Классифицированных потоков нет.")
    if not report.complete:
        lines.append("Данные неполные или классификация не подтверждена полностью.")
    lines.append("Полнота банковской истории не подтверждена.")
    return "\n".join(lines)


def format_overview_summary(
    *,
    sync: str,
    browser: str,
    scheduler: str,
    next_sync: str,
    accounts: str,
    operations: str,
    tunnel: str,
    local_mcp: str,
    external_mcp: str,
    guard: str,
    last_mcp: str,
    build: str,
) -> str:
    """Group already-sanitized status strings without inferring component state."""
    sections = (
        ("🔄 СИНХРОНИЗАЦИЯ", (sync, browser, scheduler, next_sync)),
        ("📦 ДАННЫЕ", (accounts, operations)),
        ("🔌 СОЕДИНЕНИЕ", (tunnel, local_mcp, external_mcp, guard)),
        ("📋 ДИАГНОСТИКА", (last_mcp, build)),
    )
    return "\n\n".join(
        "\n".join((title, *(line for line in lines if line)))
        for title, lines in sections
    )
