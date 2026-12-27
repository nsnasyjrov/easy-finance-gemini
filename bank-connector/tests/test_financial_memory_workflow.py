import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from easy_finance.financial_domain.financial_memory import MemoryKind
from easy_finance.financial_domain.memory_workflow import (
    MemoryChangeService,
    confirm_existing_preview_locally,
)

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)


def _service(tmp_path, clock=lambda: NOW):
    return MemoryChangeService(tmp_path / "memory.sqlite3", clock=clock)


def test_preview_is_not_persisted_and_apply_requires_server_confirmation(tmp_path):
    service = _service(tmp_path)
    preview = service.preview(
        kind=MemoryKind.RULE,
        key="classification:shop",
        value={
            "description": "Synthetic Shop",
            "direction": "out",
            "kind": "purchase",
            "category": "groceries",
        },
        expected_revision=None,
    )

    assert service.history() == ()
    assert preview.current_value is None
    assert preview.value is not None and preview.value["category"] == "groceries"
    with pytest.raises(ValueError, match="confirmation"):
        service.apply(preview.id, "idempotency-1", expected_revision=None)

    service.confirm(preview.id, preview.challenge)
    applied = service.apply(preview.id, "idempotency-1", expected_revision=None)
    assert applied.value is not None
    assert json.loads(applied.value)["category"] == "groceries"
    assert len(service.history()) == 1


def test_stale_revision_is_rejected_and_retry_is_idempotent(tmp_path):
    service = _service(tmp_path)
    first = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:reserve",
        value={"name": "Reserve"},
        expected_revision=None,
    )
    service.confirm(first.id, first.challenge)
    written = service.apply(first.id, "idem-1", expected_revision=None)
    assert service.apply(first.id, "idem-1", expected_revision=None) == written

    restarted = _service(tmp_path)
    assert restarted.apply(first.id, "idem-1", expected_revision=None) == written
    assert len(restarted.history()) == 1

    stale = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:reserve",
        value={"name": "Revised"},
        expected_revision=written.id,
    )
    service.confirm(stale.id, stale.challenge)
    other = _service(tmp_path)
    changed = other.preview(
        kind=MemoryKind.GOAL,
        key="goal:reserve",
        value={"name": "Other"},
        expected_revision=written.id,
    )
    other.confirm(changed.id, changed.challenge)
    other.apply(changed.id, "idem-other", expected_revision=written.id)
    with pytest.raises(ValueError, match="revision"):
        service.apply(stale.id, "idem-2", expected_revision=written.id)
    assert len(service.history()) == 2


def test_expired_confirmation_and_content_mismatch_are_rejected(tmp_path):
    now = [NOW]
    service = _service(tmp_path, clock=lambda: now[0])
    preview = service.preview(
        kind=MemoryKind.FACT,
        key="fact:currency",
        value={"label": "currency", "value": "RUB"},
        expected_revision=None,
    )
    with pytest.raises(ValueError, match="challenge"):
        service.confirm(preview.id, "confirmed=true")
    with pytest.raises(ValueError, match="does not match"):
        service.confirm_digest(preview.id, "0" * 64)
    now[0] += timedelta(minutes=16)
    with pytest.raises(ValueError, match="expired"):
        service.confirm(preview.id, preview.challenge)
    assert service.history() == ()


def test_declined_preview_cannot_be_applied_and_expired_rows_are_cleaned(tmp_path):
    now = [NOW]
    service = _service(tmp_path, clock=lambda: now[0])
    declined = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:declined",
        value={"name": "No"},
        expected_revision=None,
    )
    service.decline(declined.id, declined.digest)
    with pytest.raises(ValueError, match="confirmation"):
        service.apply(declined.id, "declined", expected_revision=None)
    expired = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:expired",
        value={"name": "No"},
        expected_revision=None,
    )
    now[0] += timedelta(minutes=16)
    with pytest.raises(ValueError, match="missing or expired"):
        service.preview_details(expired.id)
    assert service.pending_count == 0


def test_existing_sidecar_schema_is_preserved_when_preview_table_is_added(tmp_path):
    path = tmp_path / "memory.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE ef_memory_v1 (
            id TEXT PRIMARY KEY NOT NULL, memory_key TEXT NOT NULL, kind TEXT NOT NULL,
            value TEXT, confirmed_at TEXT NOT NULL, evidence_ref TEXT NOT NULL, supersedes TEXT
        )""")
        connection.execute(
            "INSERT INTO ef_memory_v1 VALUES(?,?,?,?,?,?,?)",
            (
                "legacy-id",
                "goal:legacy",
                "goal",
                '{"name":"legacy"}',
                NOW.isoformat(),
                "legacy",
                None,
            ),
        )
    restarted = _service(tmp_path)
    assert restarted.history()[0].id == "legacy-id"
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM ef_memory_preview_v1").fetchone()[0] == 0


def test_revert_appends_a_new_revision_and_preserves_history(tmp_path):
    service = _service(tmp_path)
    original = service.preview(
        kind=MemoryKind.DECISION,
        key="decision:budget",
        value={"statement": "monthly"},
        expected_revision=None,
    )
    service.confirm(original.id, original.challenge)
    original_entry = service.apply(original.id, "idem-original", expected_revision=None)

    changed = service.preview(
        kind=MemoryKind.DECISION,
        key="decision:budget",
        value={"statement": "weekly"},
        expected_revision=original_entry.id,
    )
    service.confirm(changed.id, changed.challenge)
    changed_entry = service.apply(changed.id, "idem-changed", expected_revision=original_entry.id)

    reverted = service.preview_revert(
        kind=MemoryKind.DECISION,
        key="decision:budget",
        target_revision=original_entry.id,
        expected_revision=changed_entry.id,
    )
    service.confirm(reverted.id, reverted.challenge)
    final = service.apply(reverted.id, "idem-revert", expected_revision=changed_entry.id)

    assert json.loads(final.value or "{}") == {"statement": "monthly"}
    assert final.supersedes == changed_entry.id
    assert len(service.history()) == 3


def test_removing_memory_is_a_tombstone_revision_and_allows_later_restore(tmp_path):
    service = _service(tmp_path)
    with pytest.raises(ValueError, match="remove missing"):
        service.preview(
            kind=MemoryKind.FACT,
            key="fact:currency",
            value=None,
            expected_revision=None,
        )
    original = service.preview(
        kind=MemoryKind.FACT,
        key="fact:currency",
        value={"label": "currency", "value": "RUB"},
        expected_revision=None,
    )
    service.confirm(original.id, original.challenge)
    first = service.apply(original.id, "remove-seed", expected_revision=None)

    removal = service.preview(
        kind=MemoryKind.FACT,
        key="fact:currency",
        value=None,
        expected_revision=first.id,
    )
    service.confirm(removal.id, removal.challenge)
    tombstone = service.apply(removal.id, "remove-fact", expected_revision=first.id)
    assert tombstone.value is None and tombstone.supersedes == first.id
    assert len(service.history()) == 2

    restored = service.preview(
        kind=MemoryKind.FACT,
        key="fact:currency",
        value={"label": "currency", "value": "RUB"},
        expected_revision=tombstone.id,
    )
    service.confirm(restored.id, restored.challenge)
    final = service.apply(restored.id, "restore-fact", expected_revision=tombstone.id)
    assert final.supersedes == tombstone.id
    assert len(service.history()) == 3


def test_store_failure_does_not_leave_partial_revision(tmp_path):
    service = _service(tmp_path)
    preview = service.preview(
        kind=MemoryKind.RULE,
        key="classification:atomic",
        value={"description": "Synthetic", "direction": "out", "kind": "purchase"},
        expected_revision=None,
    )
    service.confirm(preview.id, preview.challenge)

    with sqlite3.connect(tmp_path / "memory.sqlite3") as connection:
        connection.execute("""CREATE TRIGGER reject_memory_insert
            BEFORE INSERT ON ef_memory_v1 BEGIN SELECT RAISE(ABORT, 'synthetic'); END""")
        connection.commit()
    with pytest.raises(sqlite3.IntegrityError):
        service.apply(preview.id, "atomic", expected_revision=None)
    assert service.history() == ()
    with sqlite3.connect(tmp_path / "memory.sqlite3") as connection:
        connection.execute("DROP TRIGGER reject_memory_insert")
        connection.commit()
    assert service.apply(preview.id, "atomic", expected_revision=None).id == preview.id


def test_repeated_apply_checks_idempotency_key_and_expected_revision(tmp_path):
    service = _service(tmp_path)
    preview = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:repeat",
        value={"name": "Reserve"},
        expected_revision=None,
    )
    service.confirm(preview.id, preview.challenge)
    written = service.apply(preview.id, "repeat-key", expected_revision=None)

    with pytest.raises(ValueError, match="idempotency"):
        service.apply(preview.id, "different-key", expected_revision=None)
    with pytest.raises(ValueError, match="revision"):
        service.apply(preview.id, "repeat-key", expected_revision="wrong-revision")
    assert service.history() == (written,)


def test_concurrent_same_idempotency_request_is_atomically_deduplicated(tmp_path):
    services = (_service(tmp_path), _service(tmp_path))
    previews = [
        service.preview(
            kind=MemoryKind.GOAL,
            key="goal:concurrent",
            value={"name": "Reserve"},
            expected_revision=None,
        )
        for service in services
    ]
    for service, preview in zip(services, previews, strict=True):
        service.confirm(preview.id, preview.challenge)

    barrier = Barrier(2)

    def apply(pair):
        service, preview = pair
        barrier.wait()
        return service.apply(preview.id, "one-request", expected_revision=None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, zip(services, previews, strict=True)))

    assert results[0] == results[1]
    assert len(services[0].history()) == 1


def test_distinct_preview_ids_resolve_after_concurrent_apply_and_restart(tmp_path):
    services = (_service(tmp_path), _service(tmp_path))
    previews = [
        service.preview(
            kind=MemoryKind.GOAL,
            key="goal:second-preview",
            value={"name": "Reserve"},
            expected_revision=None,
        )
        for service in services
    ]
    for service, preview in zip(services, previews, strict=True):
        service.confirm(preview.id, preview.challenge)
    barrier = Barrier(2)

    def apply(pair):
        service, preview = pair
        barrier.wait()
        return service.apply(preview.id, "shared-request", expected_revision=None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, zip(services, previews, strict=True)))
    assert results[0] == results[1]

    restarted = _service(tmp_path)
    unrepresented_preview = next(preview for preview in previews if preview.id != results[0].id)
    assert (
        restarted.apply(unrepresented_preview.id, "shared-request", expected_revision=None)
        == results[0]
    )
    with pytest.raises(ValueError, match="idempotency"):
        restarted.apply(unrepresented_preview.id, "wrong-request", expected_revision=None)
    with pytest.raises(ValueError, match="revision"):
        restarted.apply(unrepresented_preview.id, "shared-request", expected_revision="wrong")
    assert len(restarted.history()) == 1


def test_concurrent_reuse_of_idempotency_key_with_different_payload_is_rejected(tmp_path):
    services = (_service(tmp_path), _service(tmp_path))
    values = ({"name": "Reserve"}, {"name": "Holiday"})
    previews = [
        service.preview(
            kind=MemoryKind.GOAL,
            key="goal:conflicting",
            value=value,
            expected_revision=None,
        )
        for service, value in zip(services, values, strict=True)
    ]
    for service, preview in zip(services, previews, strict=True):
        service.confirm(preview.id, preview.challenge)

    barrier = Barrier(2)

    def apply(pair):
        service, preview = pair
        barrier.wait()
        try:
            return service.apply(preview.id, "shared-key", expected_revision=None)
        except ValueError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(apply, zip(services, previews, strict=True)))

    assert sum(isinstance(result, ValueError) for result in results) == 1
    assert sum(not isinstance(result, ValueError) for result in results) == 1
    assert len(services[0].history()) == 1


def test_preview_cache_is_bounded_and_completed_entries_are_recovered_from_store(tmp_path):
    service = _service(tmp_path)
    completed = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:cached",
        value={"name": "Reserve"},
        expected_revision=None,
    )
    service.confirm(completed.id, completed.challenge)
    written = service.apply(completed.id, "cached-key", expected_revision=None)

    for index in range(300):
        preview = service.preview(
            kind=MemoryKind.GOAL,
            key=f"goal:cache-{index}",
            value={"name": "Reserve"},
            expected_revision=None,
        )
        service.confirm(preview.id, preview.challenge)
        service.apply(preview.id, f"cache-key-{index}", expected_revision=None)

    with sqlite3.connect(tmp_path / "memory.sqlite3") as connection:
        assert connection.execute("SELECT count(*) FROM ef_memory_preview_v1").fetchone()[0] <= 192
    assert service.apply(completed.id, "cached-key", expected_revision=None) == written


def test_pending_previews_are_bounded_without_dropping_confirmation_requirements(tmp_path):
    service = _service(tmp_path)
    service.preview(
        kind=MemoryKind.GOAL,
        key="goal:unconfirmed",
        value={"name": "Reserve"},
        expected_revision=None,
    )
    for index in range(127):
        service.preview(
            kind=MemoryKind.GOAL,
            key=f"goal:pending-{index}",
            value={"name": "Reserve"},
            expected_revision=None,
        )
    assert service.pending_count == 128
    with pytest.raises(ValueError, match="capacity"):
        service.preview(
            kind=MemoryKind.GOAL,
            key="goal:overflow",
            value={"name": "Reserve"},
            expected_revision=None,
        )


def test_preview_confirm_apply_survive_independent_service_instances(tmp_path):
    process_a = _service(tmp_path)
    preview = process_a.preview(
        kind=MemoryKind.RULE,
        key="classification:shop",
        value={
            "description": "Synthetic Shop",
            "direction": "out",
            "kind": "purchase",
            "category": "groceries",
        },
        expected_revision=None,
    )
    process_b = _service(tmp_path)
    assert process_b.preview_details(preview.id)["digest"] == preview.digest
    process_b.confirm_digest(preview.id, preview.digest)
    process_c = _service(tmp_path)
    applied = process_c.apply(preview.id, "cross-process", expected_revision=None)
    restarted = _service(tmp_path)
    assert restarted.apply(preview.id, "cross-process", expected_revision=None) == applied
    assert len(restarted.history()) == 1


def test_preview_confirm_apply_survive_process_restart_boundaries(tmp_path):
    database = tmp_path / "memory.sqlite3"
    project = Path(__file__).resolve().parents[1]

    def run(script, *args):
        return subprocess.run(
            [sys.executable, "-c", script, str(database), *args],
            cwd=project,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    preview_json = run(
        "import json,sys; from pathlib import Path; "
        "from easy_finance.financial_domain.memory_workflow import MemoryChangeService; "
        "from easy_finance.financial_domain.financial_memory import MemoryKind; "
        "p=MemoryChangeService(Path(sys.argv[1])).preview(kind=MemoryKind.RULE, "
        "key='classification:process', value={'description':'Synthetic', 'direction':'out', "
        "'kind':'purchase','category':'groceries'}, expected_revision=None); "
        "print(json.dumps({'id':p.id,'digest':p.digest}))"
    )
    preview = json.loads(preview_json)
    run(
        "import sys; from pathlib import Path; "
        "from easy_finance.financial_domain.memory_workflow import MemoryChangeService; "
        "MemoryChangeService(Path(sys.argv[1])).confirm_digest(sys.argv[2],sys.argv[3])",
        preview["id"], preview["digest"],
    )
    applied_id = run(
        "import sys; from pathlib import Path; "
        "from easy_finance.financial_domain.memory_workflow import MemoryChangeService; "
        "print(MemoryChangeService(Path(sys.argv[1])).apply(sys.argv[2],'process-key', "
        "expected_revision=None).id)",
        preview["id"],
    )
    replay_id = run(
        "import sys; from pathlib import Path; "
        "from easy_finance.financial_domain.memory_workflow import MemoryChangeService; "
        "print(MemoryChangeService(Path(sys.argv[1])).apply(sys.argv[2],'process-key', "
        "expected_revision=None).id)",
        preview["id"],
    )
    assert applied_id == replay_id == preview["id"]


def test_local_confirmation_reviews_existing_preview_and_checks_digest_revision(tmp_path):
    service = _service(tmp_path)
    preview = service.preview(
        kind=MemoryKind.RULE,
        key="classification:local",
        value={
            "description": "Augustina",
            "direction": "out",
            "kind": "purchase",
            "category": "groceries",
            "provider": "tbank",
        },
        expected_revision=None,
    )
    displayed = []
    assert (
        confirm_existing_preview_locally(
            tmp_path / "memory.sqlite3",
            preview.id,
            input_fn=lambda _prompt: "APPLY MEMORY " + preview.digest[:12],
            output_fn=displayed.append,
            clock=lambda: NOW,
        )
        == "confirmed"
    )
    assert '"category": "groceries"' in displayed[0]
    assert _service(tmp_path).apply(preview.id, "local-confirmed", expected_revision=None)


def test_local_confirmation_rejects_decline_and_stale_revision(tmp_path):
    service = _service(tmp_path)
    preview = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:local",
        value={"name": "first"},
        expected_revision=None,
    )
    with pytest.raises(ValueError, match="did not match"):
        confirm_existing_preview_locally(
            tmp_path / "memory.sqlite3",
            preview.id,
            input_fn=lambda _prompt: "no",
            output_fn=lambda _text: None,
            clock=lambda: NOW,
        )
    service.confirm(preview.id, preview.challenge)
    service.apply(preview.id, "first", expected_revision=None)
    second = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:local",
        value={"name": "second"},
        expected_revision=preview.id,
    )
    competing = service.preview(
        kind=MemoryKind.GOAL,
        key="goal:local",
        value={"name": "third"},
        expected_revision=preview.id,
    )
    service.confirm(competing.id, competing.challenge)
    service.apply(competing.id, "competing", expected_revision=preview.id)
    with pytest.raises(ValueError, match="revision"):
        confirm_existing_preview_locally(
            tmp_path / "memory.sqlite3",
            second.id,
            input_fn=lambda _prompt: "APPLY MEMORY " + second.digest[:12],
            output_fn=lambda _text: None,
            clock=lambda: NOW,
        )
