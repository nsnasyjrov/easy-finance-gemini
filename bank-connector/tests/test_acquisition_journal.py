"""Synthetic tests for the acquisition journal."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from easy_finance.storage.acquisition_journal import AcquisitionJournal


def record(journal: AcquisitionJournal, shapes: object) -> bool:
    return journal.record(
        run_id=uuid4(), component="desktop", dataset="accounts",
        received_at=datetime.now(UTC), build_id="easy-finance-0123456789abcdef",
        status="partial", shapes=shapes, rows_received=2, rows_parsed=1,
        rows_rejected=1, rejections={"missing_currency": 1, "private-value": 10},
        persistence="saved",
    )


def test_known_shapes_only_and_drift(tmp_path) -> None:
    journal = AcquisitionJournal(tmp_path)
    assert record(journal, {
        "accounts.currency": "string",
        "accounts.private-value": "string",
        "accounts.name": "private-value",
    })
    assert record(journal, {"accounts.currency": "object"})
    assert record(journal, {"accounts.currency": "object"})
    assert record(journal, {
        "accounts.currency": "object", "accounts.name": "string",
    })
    assert record(journal, {"accounts.currency": "object"})
    events = [
        json.loads(line) for line in (tmp_path / "acquisition.jsonl").read_text().splitlines()
    ]
    assert events[0]["fields"] == {"accounts.currency": "string"}
    assert events[0]["schema_changed"] is None
    assert events[1]["schema_changed"] is True
    assert events[2]["schema_changed"] is False
    assert events[3]["schema_changed"] is True
    assert events[4]["schema_changed"] is True
    assert "private-value" not in str(events)


def test_rotation_keeps_total_bounded(tmp_path) -> None:
    journal = AcquisitionJournal(tmp_path, file_bytes=1500, file_count=3)
    for _ in range(20):
        assert record(journal, {"accounts.currency": "string"})
    files = list(tmp_path.iterdir())
    assert len(files) == 3
    assert sum(path.stat().st_size for path in files) <= 4500
    for path in files:
        for line in path.read_text().splitlines():
            assert json.loads(line)["dataset"] == "accounts"


def test_unwritable_location_does_not_raise(tmp_path) -> None:
    path = tmp_path / "not-a-directory"
    path.touch()
    assert not record(AcquisitionJournal(path), {"accounts.currency": "string"})


def test_total_byte_limit_evicts_oldest_events_first(tmp_path) -> None:
    journal = AcquisitionJournal(tmp_path, file_bytes=1000, file_count=4, max_total_bytes=1000)
    for index in range(12):
        assert journal.record(
            run_id=uuid4(), component="cli", dataset="accounts",
            received_at=datetime(2026, 1, 1, 0, index, tzinfo=UTC),
            build_id="easy-finance-0123456789abcdef", status="success",
            shapes={"accounts.currency": "string"}, rows_received=index,
            rows_parsed=index, rows_rejected=0, rejections={}, persistence="saved",
        )

    files = sorted(tmp_path.glob("acquisition.jsonl*"))
    events = [json.loads(line) for path in files for line in path.read_text().splitlines()]
    assert sum(path.stat().st_size for path in files) <= 1000
    assert len(events) < 12
    assert max(event["rows_received"] for event in events) == 11
    assert min(event["rows_received"] for event in events) > 0


def test_rejects_symlinked_journal_directory(tmp_path) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    linked = tmp_path / "logs"
    try:
        linked.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable")

    assert not record(AcquisitionJournal(linked), {"accounts.currency": "string"})
    assert list(target.iterdir()) == []


def test_rejects_symlinked_managed_file_without_writing_target(tmp_path) -> None:
    target = tmp_path / "outside.jsonl"
    target.write_text("untouched\n")
    managed = tmp_path / "acquisition.jsonl"
    try:
        managed.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks are unavailable")

    assert not record(AcquisitionJournal(tmp_path), {"accounts.currency": "string"})
    assert target.read_text() == "untouched\n"


def test_exact_file_limit_is_accepted_then_rotated(tmp_path) -> None:
    boundary = AcquisitionJournal(tmp_path, file_bytes=1000, file_count=2)
    assert record(boundary, {"accounts.currency": "string"})
    first_size = (tmp_path / "acquisition.jsonl").stat().st_size
    assert record(boundary, {"accounts.currency": "string"})
    exact_size = (tmp_path / "acquisition.jsonl").stat().st_size
    assert first_size < exact_size <= 1000

    boundary.file_bytes = exact_size
    (tmp_path / "acquisition.jsonl").unlink()
    assert record(boundary, {"accounts.currency": "string"})
    active = tmp_path / "acquisition.jsonl"
    assert active.stat().st_size <= exact_size
    assert record(boundary, {"accounts.currency": "string"})
    assert record(boundary, {"accounts.currency": "string"})
    assert (tmp_path / "acquisition.jsonl.1").stat().st_size <= exact_size


def test_rejects_reparse_directory_and_non_regular_journal_file(tmp_path, monkeypatch) -> None:
    directory = tmp_path / "owned-elsewhere"
    directory.mkdir()
    monkeypatch.setattr(Path, "is_junction", lambda path: path == directory)
    assert not record(AcquisitionJournal(directory), {"accounts.currency": "string"})
    assert list(directory.iterdir()) == []

    monkeypatch.undo()
    (tmp_path / "acquisition.jsonl").mkdir()
    assert not record(AcquisitionJournal(tmp_path), {"accounts.currency": "string"})
    assert (tmp_path / "acquisition.jsonl").is_dir()


def test_rejects_hardlinked_managed_file(tmp_path) -> None:
    target = tmp_path / "outside.jsonl"
    target.write_text("untouched\n")
    managed = tmp_path / "acquisition.jsonl"
    try:
        managed.hardlink_to(target)
    except OSError:
        pytest.skip("hard links are unavailable")

    assert not record(AcquisitionJournal(tmp_path), {"accounts.currency": "string"})
    assert target.read_text() == "untouched\n"
