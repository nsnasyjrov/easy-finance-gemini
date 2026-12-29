"""Regression coverage for background-browser selection and interval defaults."""

from datetime import UTC, datetime

import pytest

from easy_finance.auth.policy import (
    AuthorizationPolicy,
    AuthorizationSource,
    uses_background_browser,
)
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler, SyncMode


@pytest.mark.parametrize("policy", list(AuthorizationPolicy))
@pytest.mark.parametrize("source", list(AuthorizationSource))
def test_background_only_for_noninteractive_quick_access(policy, source) -> None:
    assert uses_background_browser(policy, source) is (
        policy in {
            AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
            AuthorizationPolicy.EXISTING_SESSION_ONLY,
        }
        and source in {AuthorizationSource.SCHEDULED, AuthorizationSource.MCP}
    )


def test_default_interval_is_23_minutes(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    assert settings.sync_interval_seconds() == 1380
    settings.set_notifications_enabled(False)
    assert DesktopSettings(settings.path).sync_interval_seconds() == 1380
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: True, clock=lambda: 1000,
    )
    assert scheduler.next_scheduled_sync_at == datetime.fromtimestamp(2380, UTC)


def test_existing_explicit_interval_is_preserved(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_sync(SyncMode.HYBRID, 900)
    assert DesktopSettings(settings.path).sync_interval_seconds() == 900
    settings.set_sync(SyncMode.HYBRID, 1380)
    assert DesktopSettings(settings.path).sync_interval_seconds() == 1380
