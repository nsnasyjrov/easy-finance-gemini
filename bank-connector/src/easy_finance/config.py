"""Non-sensitive application paths and configuration."""

import os
from pathlib import Path


def data_dir() -> Path:
    configured = os.environ.get("EASY_FINANCE_DATA_DIR")
    if configured:
        return Path(configured).expanduser().absolute()
    root = os.environ.get("LOCALAPPDATA")
    if root:
        return Path(root) / "EasyFinance"
    return Path.home() / "AppData" / "Local" / "EasyFinance"


def database_path() -> Path:
    configured = os.environ.get("EASY_FINANCE_DB_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return data_dir() / "finance.sqlite3"


def browser_profile_dir() -> Path:
    return data_dir() / "tbank-firefox-profile"
