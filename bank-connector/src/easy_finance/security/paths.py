"""Locations of local data and browser state."""

from pathlib import Path

from easy_finance.config import browser_profile_dir as _browser_profile_dir
from easy_finance.config import data_dir as _data_dir


def data_dir() -> Path:
    return _data_dir()


def browser_profile_dir() -> Path:
    return _browser_profile_dir()
