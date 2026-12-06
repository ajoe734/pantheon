from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import stat
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import task_state_store as store


def state(status: str, *, note: str = "") -> dict:
    return {
        "sprint": "L12",
        "tasks": [
            {
                "id": "T1",
                "status": status,
                "owner": "Codex",
                "reviewer": "Claude",
                "note": note,
            }
        ],
    }


def board(*rows: tuple[str, str], **extra) -> dict:
    payload = {
        "tasks": [
            {"id": task_id, "status": status, "payload": "x" * 1024}
            for task_id, status in rows
        ]
    }
    payload.update(extra)
    return payload


def drain_marker(*task_ids: str) -> dict:
    return {
        "reason": "operator drained a stuck board",
        "actor": "Human/Ops",
        "approved_at": "2026-07-26T00:00:00Z",
        "task_ids": list(task_ids),
    }


def journal_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def collision_board():
    before = state("blocked")
    before["tasks"][0]["depends_on"] = ["QUALIFIED", "WITHHELD"]
    after = copy.deepcopy(before)
    fact = {"status": "done", "terminal_outcome": "completed", "generation": 1, "recorded_at": "2026-07-12T00:00:00Z"}
    after["tasks"][0][store.ARCHIVE_COLLISION_KEY] = {
        "disposition": "retain_blocked", "actor": "Human/Ops",
        "parent_sha256": store.collision_parent_digest(before["tasks"][0]),
        "qualified_facts": {"QUALIFIED": fact}, "withheld_task_ids": ["WITHHELD"],
    }
    return before, after, fact


def test_collision_requires_prior_durable_block_and_disposition():
    before, after, fact = collision_board()
    store.validate_state_transition(after, before)
    with_fact = copy.deepcopy(after)
    with_fact["terminal_facts"] = {"QUALIFIED": fact}
    with pytest.raises(store.TaskStateStoreError, match="previously committed disposition"):
        store.validate_state_transition(with_fact, before)
    store.validate_state_transition(with_fact, after)
    before["tasks"][0]["status"] = "todo"
    with pytest.raises(store.TaskStateStoreError, match="previously committed blocked"):
        store.validate_state_transition(after, before)


@pytest.mark.parametrize("mutation", ["unblock", "drop", "remove_marker", "scope", "withheld", "parent_fact", "wrong_generation"])
def test_collision_rejects_later_bypass(mutation):
    _, before, fact = collision_board()
    after = copy.deepcopy(before)
    if mutation == "unblock":
        after["tasks"][0]["status"] = "todo"
    elif mutation == "drop":
        after["tasks"] = []
        after[store.DRAIN_MARKER_KEY] = drain_marker("T1")
    elif mutation == "remove_marker":
        del after["tasks"][0][store.ARCHIVE_COLLISION_KEY]
    elif mutation == "scope":
        after["tasks"][0]["acceptance"] = ["changed"]
    elif mutation == "withheld":
        after["terminal_facts"] = {"WITHHELD": fact}
    elif mutation == "parent_fact":
        after["terminal_facts"] = {"T1": fact}
    else:
        after["terminal_facts"] = {"QUALIFIED": {**fact, "generation": 9}}
    with pytest.raises(store.TaskStateStoreError, match="archive collision"):
        store.validate_state_transition(after, before)


def test_collision_fence_survives_headless_journal_replay(tmp_path):
    before, fenced, fact = collision_board()
    recovered = copy.deepcopy(fenced)
    recovered["terminal_facts"] = {"QUALIFIED": fact}
    path = tmp_path / "events.jsonl"
    for value in [before, fenced, recovered]:
        store.append_state_commit(path, value, source="collision-test")
    path.with_name(path.name + store.HEAD_SUFFIX).unlink()
    assert store.load_snapshot(path)["state"] == recovered


def activation_board():
    before = state("todo")
    parent = before["tasks"][0]
    parent.update(generation=9, depends_on=["QUALIFIED", "WITHHELD"])
    archive = {"task_id": "T1", "generation": 1, "snapshot_sha256": "a" * 64,
               "archive_file_sha256": "b" * 64, "scope_sha256": "c" * 64}
    activation = {"actor": "Human/Ops", "activated_at": "2026-09-10T00:00:00Z",
                  "archive": archive, "request": {
                      "schema": "pantheon.archive-collision-fence.v1", "reason": "collision",
                      "parent": {**archive, "active_generation": 9,
                                 "active_sha256": store.sha256_json(parent),
                                 "active_scope_sha256": "d" * 64}}}
    fenced = copy.deepcopy(before)
    row = fenced["tasks"][0]
    row.update(status="blocked", waiting_for="Human/Ops", next="collision",
               last_update=activation["activated_at"])
    row[store.ARCHIVE_COLLISION_KEY] = {
        "disposition": "retain_blocked", "actor": "Human/Ops", "phase": "activation",
        "parent_sha256": store.collision_parent_digest(row), "activation": activation,
        "qualified_facts": {}, "withheld_task_ids": ["QUALIFIED", "WITHHELD"],
    }
    return before, fenced


def test_activation_upgrade_is_atomic_and_replays_after_restart(tmp_path):
    before, fenced = activation_board()
    upgraded = copy.deepcopy(fenced)
    marker = upgraded["tasks"][0][store.ARCHIVE_COLLISION_KEY]
    marker.pop("phase")
    marker.update(evidence_sha256="e" * 64, parent_archive=marker["activation"]["archive"])
    fact = {"status": "done", "generation": 1, "terminal_outcome": "completed"}
    marker.update(qualified_facts={"QUALIFIED": fact}, withheld_task_ids=["WITHHELD"])
    premature = copy.deepcopy(upgraded)
    premature["terminal_facts"] = {"QUALIFIED": fact}
    with pytest.raises(store.TaskStateStoreError, match="previously committed disposition"):
        store.validate_state_transition(premature, fenced)
    path = tmp_path / "events.jsonl"
    for value in [before, fenced, upgraded, premature]:
        store.append_state_commit(path, value, source="activation-upgrade")
    path.with_name(path.name + store.HEAD_SUFFIX).unlink()
    assert store.load_snapshot(path)["state"] == premature


@pytest.mark.parametrize("mutation", ["status", "drop", "remove", "scope", "reason", "actor", "cas", "archive", "fact", "outbox"])
def test_activation_fence_rejects_mutation(mutation):
    _, fenced = activation_board()
    bad = copy.deepcopy(fenced)
    row = bad["tasks"][0]
    marker = row[store.ARCHIVE_COLLISION_KEY]
    if mutation == "status":
        row["status"] = "todo"
    elif mutation == "drop":
        bad["tasks"] = []
        bad[store.DRAIN_MARKER_KEY] = drain_marker("T1")
    elif mutation == "remove":
        row.pop(store.ARCHIVE_COLLISION_KEY)
    elif mutation == "scope":
        row["artifacts"] = ["changed.py"]
    elif mutation == "reason":
        marker["activation"]["request"]["reason"] = "new"
    elif mutation == "actor":
        marker["activation"]["actor"] = "Codex"
    elif mutation == "cas":
        marker["activation"]["request"]["parent"]["active_sha256"] = "0" * 64
    elif mutation == "archive":
        marker["activation"]["archive"]["archive_file_sha256"] = "0" * 64
    elif mutation == "outbox":
        bad["status_archive_outbox"] = {"snapshots": [{"task_id": "QUALIFIED"}]}
    else:
        bad["terminal_facts"] = {"QUALIFIED": {"status": "done"}}
    with pytest.raises(store.TaskStateStoreError, match="archive collision"):
        store.validate_state_transition(bad, fenced)


def test_activation_preserves_existing_facts_and_requires_exact_todo():
    before, fenced = activation_board()
    before["terminal_facts"] = fenced["terminal_facts"] = {"QUALIFIED": {"status": "done"}}
    store.validate_state_transition(fenced, before)
    for field, value in [("status", "blocked"), ("owner", "Claude"), ("generation", 10)]:
        changed = copy.deepcopy(before)
        changed["tasks"][0][field] = value
        with pytest.raises(store.TaskStateStoreError, match="exact todo CAS"):
            store.validate_state_transition(fenced, changed)


def test_append_writes_delta_journal_and_atomic_current_head(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    first = state("todo", note="first")
    second = state("in_progress", note="second")

    first_event = store.append_state_commit(path, first, source="test")
    second_event = store.append_state_commit(path, second, source="test")
    rows = journal_rows(path)
    head = json.loads((tmp_path / "events.jsonl.head.json").read_text())

    assert [row["sequence"] for row in rows] == [1, 2]
    assert all("state" not in row for row in rows)
    assert rows[1]["delta"]["tasks"]["upsert"] == [second["tasks"][0]]
    assert second_event["previous_event_sha256"] == first_event["event_sha256"]
    assert head["state"] == second
    assert head["state_sha256"] == store.sha256_json(second)
    assert store.load_snapshot(path)["state"] == second


def test_transition_event_is_materially_smaller_than_full_board(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    first = board(*[(f"TASK-{index:04d}", "todo") for index in range(200)])
    second = copy.deepcopy(first)
    second["tasks"][117]["status"] = "in_progress"

    store.append_state_commit(path, first, source="test")
    store.append_state_commit(path, second, source="test")
    transition = journal_rows(path)[1]

    assert len(store.canonical_json_bytes(transition)) < len(store.canonical_json_bytes(second)) // 20
    assert transition["delta"]["tasks"]["upsert"] == [second["tasks"][117]]


def test_hot_read_uses_head_without_reading_journal_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "events.jsonl"
    expected = board(*[(f"TASK-{index:04d}", "todo") for index in range(300)])
    store.append_state_commit(path, expected, source="test")
    calls: list[tuple[int, int]] = []
    original = store._read_range

    def spy(event_path: Path, *, offset: int, length: int) -> bytes:
        calls.append((offset, length))
        return original(event_path, offset=offset, length=length)

    monkeypatch.setattr(store, "_read_range", spy)
    snapshot = store.load_snapshot(path)

    assert snapshot["state"] == expected
    assert calls == [(path.stat().st_size, 0)]
    assert snapshot["revalidated_events"] == 0


def test_crash_after_journal_append_replays_only_tail(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "events.jsonl"
    first = state("todo", note="first")
    second = state("in_progress", note="second")
    store.append_state_commit(path, first, source="test")
    old_head = store._head_path(path).read_bytes()
    old_size = path.stat().st_size
    store.append_state_commit(path, second, source="test")
    # Simulate a crash between journal fsync and atomic head replacement.
    store._head_path(path).write_bytes(old_head)
    calls: list[tuple[int, int]] = []
    original = store._read_range

    def spy(event_path: Path, *, offset: int, length: int) -> bytes:
        calls.append((offset, length))
        return original(event_path, offset=offset, length=length)

    monkeypatch.setattr(store, "_read_range", spy)
    recovered = store.load_snapshot(path)

    assert recovered["state"] == second
    assert recovered["revalidated_events"] == 1
    assert calls == [(old_size, path.stat().st_size - old_size)]
    with store.snapshot_transaction(path) as transaction:
        assert transaction.load_snapshot()["state"] == second
    repaired = json.loads(store._head_path(path).read_text())
    assert repaired["sequence"] == 2
    assert repaired["state"] == second


def test_partial_crash_tail_is_ignored_then_truncated_by_writer(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    first = state("todo")
    second = state("in_progress")
    store.append_state_commit(path, first, source="test")
    committed_size = path.stat().st_size
    with path.open("ab") as stream:
        stream.write(b'{"version":2,"type":"task_state_transition"')

    observed = store.load_snapshot(path)
    assert observed["state"] == first
    assert observed["ignored_partial_tail_bytes"] > 0

    store.append_state_commit(path, second, source="test")
    assert store.load_snapshot(path)["state"] == second
    assert path.read_bytes()[committed_size:].startswith(b'{"archive_anchor_sha256"')
    assert len(journal_rows(path)) == 2


def test_identical_state_commit_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    payload = state("todo")
    first = store.append_state_commit(path, payload, source="test")
    second = store.append_state_commit(path, payload, source="different-source")
    assert second == first
    assert len(journal_rows(path)) == 1


def test_offline_load_events_materializes_compatibility_state(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    first = state("todo")
    second = state("review")
    store.append_state_commit(path, first, source="test")
    store.append_state_commit(path, second, source="test")

    events = store.load_events(path)
    assert [event["state"] for event in events] == [first, second]
    assert store.project_latest_state(events) == second


def test_tampered_delta_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    store.append_state_commit(path, state("todo"), source="test")
    rows = journal_rows(path)
    rows[0]["delta"]["ops"][0]["value"] = "tampered"
    path.write_text(json.dumps(rows[0]) + "\n")

    with pytest.raises(store.TaskStateStoreError, match="event digest mismatch"):
        store.load_events(path)


def test_broken_hash_chain_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    store.append_state_commit(path, state("todo"), source="test")
    store.append_state_commit(path, state("review"), source="test")
    rows = journal_rows(path)
    rows[1]["previous_event_sha256"] = "0" * 64
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")

    with pytest.raises(store.TaskStateStoreError, match="previous hash mismatch"):
        store.load_events(path)


def test_tampered_head_is_rejected_without_journal_fallback(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    store.append_state_commit(path, state("todo"), source="test")
    head_path = store._head_path(path)
    head = json.loads(head_path.read_text())
    head["state"]["tasks"][0]["status"] = "done"
    head_path.write_text(json.dumps(head))

    with pytest.raises(store.TaskStateStoreError, match="head digest mismatch"):
        store.load_snapshot(path)


def test_legacy_v1_journal_requires_explicit_migration(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    legacy = {
        "version": 1,
        "type": "task_state_committed",
        "state": state("todo"),
    }
    path.write_text(json.dumps(legacy) + "\n")

    with pytest.raises(store.TaskStateStoreError, match="explicit V2 migration"):
        store.load_snapshot(path)


def test_headless_multigigabyte_authority_fails_before_journal_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "events.jsonl"
    with path.open("wb") as stream:
        stream.truncate(store.MAX_HEADLESS_RECOVERY_BYTES + 1)
    monkeypatch.setattr(
        store,
        "_read_range",
        lambda *args, **kwargs: pytest.fail("hot path read a headless legacy-sized journal"),
    )

    with pytest.raises(store.TaskStateStoreError, match="bounded genesis-recovery"):
        store.load_snapshot(path)


def test_symlink_event_log_is_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real.jsonl"
    real.write_text("")
    link = tmp_path / "events.jsonl"
    link.symlink_to(real)
    with pytest.raises(store.TaskStateStoreError, match="regular file"):
        store.append_state_commit(link, state("todo"), source="test")


def test_observational_read_never_provisions_files(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    with pytest.raises(store.TaskStateStoreError, match="must be an existing"):
        store.load_snapshot(path, observational=True)
    assert list(tmp_path.iterdir()) == []


def test_reject_nonterminal_collapse_and_partial_disappearance(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    before = board(("KEEP", "in_progress"), ("DROP", "review"))
    store.append_state_commit(path, before, source="test")
    with pytest.raises(store.TaskStateStoreError, match="disappearance"):
        store.append_state_commit(
            path, board(("KEEP", "in_progress")), source="rogue"
        )
    assert store.load_snapshot(path)["state"] == before


def test_audited_drain_marker_authorizes_exact_removal(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    before = board(("KEEP", "in_progress"), ("DROP", "blocked"))
    after = board(
        ("KEEP", "in_progress"),
        **{store.DRAIN_MARKER_KEY: drain_marker("DROP")},
    )
    store.append_state_commit(path, before, source="test")
    store.append_state_commit(path, after, source="test")
    assert store.load_snapshot(path)["state"] == after


def test_terminal_task_can_be_archived(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    store.append_state_commit(path, board(("T", "review")), source="test")
    store.append_state_commit(path, board(("T", "done")), source="test")
    store.append_state_commit(path, {"tasks": []}, source="test")
    assert store.load_snapshot(path)["state"] == {"tasks": []}


def test_snapshot_transaction_extends_one_locked_generation(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    store.append_state_commit(path, state("todo"), source="test")
    with store.snapshot_transaction(path) as transaction:
        current = transaction.load_snapshot()["state"]
        current["tasks"][0]["status"] = "in_progress"
        transaction.append_state_commit(current, source="transaction")
        current["tasks"][0]["note"] = "checkpoint two"
        transaction.append_state_commit(current, source="transaction")
    assert store.load_snapshot(path)["state"] == current
    assert len(journal_rows(path)) == 3


def test_full_audit_validates_head_and_entire_delta_chain(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    expected = state("review")
    store.append_state_commit(path, state("todo"), source="test")
    store.append_state_commit(path, expected, source="test")

    report = store.audit_full_journal(path)
    assert report["ok"] is True
    assert report["event_count"] == 2
    assert report["state"] == expected
    assert report["journal_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_archive_anchor_is_bound_to_genesis_and_verifiable(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy-v1.jsonl"
    legacy.write_bytes(b"immutable legacy bytes\n")
    path = tmp_path / "events-v2.jsonl"
    anchor = {
        "version": store.ARCHIVE_ANCHOR_VERSION,
        "type": store.ARCHIVE_ANCHOR_TYPE,
        "archived_path": str(legacy),
        "byte_size": legacy.stat().st_size,
        "journal_sha256": hashlib.sha256(legacy.read_bytes()).hexdigest(),
        "event_count": 1,
        "last_event_id": "legacy-1",
        "last_event_sha256": "a" * 64,
        "state_sha256": "b" * 64,
        "created_at": "2026-08-11T00:00:00Z",
    }
    written = store.write_archive_anchor(path, anchor)
    event = store.append_state_commit(path, state("todo"), source="migration")

    assert event["archive_anchor_sha256"] == written["anchor_sha256"]
    assert store.verify_archive_anchor(path)["ok"] is True

    changed = dict(anchor)
    changed["created_at"] = "2026-08-11T00:00:01Z"
    with pytest.raises(store.TaskStateStoreError, match="immutable"):
        store.write_archive_anchor(path, changed)


def test_verify_projection_reports_current_head_parity(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    expected = state("in_progress")
    store.append_state_commit(path, expected, source="test")
    report = store.verify_projection(path, expected)
    assert report["ok"] is True
    assert report["event_count"] == 1
    assert report["replayed_tail_events"] == 0
    assert report["nonterminal_task_count"] == 1


def test_find_exact_prior_task_state_from_journal_exact_match(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    s1 = state("todo", note="seed")
    store.append_state_commit(path, s1, source="test-seed")

    s2 = state("review", note="prior")
    s2["tasks"][0]["generation"] = 5
    s2["tasks"][0]["next"] = "REVIEW_PR=123"
    digest = store.review_decision_task_digest(s2["tasks"][0])
    s2["tasks"][0]["review_decision_intent"] = {
        "nonce": "n1",
        "task_digest": digest,
    }
    store.append_state_commit(path, s2, source="test-intent")

    # Later corrupted state
    s3 = copy.deepcopy(s2)
    s3["tasks"][0]["generation"] = 6
    s3["tasks"][0]["next"] = "corrupted next"
    s3["tasks"][0]["worker_recovery"] = {"receipt_id": "r1"}
    store.append_state_commit(path, s3, source="test-lost-lease")

    prior = store.find_exact_prior_task_state_from_journal(path, "T1", digest)
    assert prior is not None
    assert prior["id"] == "T1"
    assert prior["generation"] == 5
    assert prior["next"] == "REVIEW_PR=123"
    assert "worker_recovery" not in prior
    assert store.review_decision_task_digest(prior) == digest


def test_find_exact_prior_task_state_from_journal_missing_or_mismatched_fails_closed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "events.jsonl"
    s1 = state("todo")
    store.append_state_commit(path, s1, source="test-seed")

    # Mismatched digest lookup
    result = store.find_exact_prior_task_state_from_journal(path, "T1", "0" * 64)
    assert result is None

    # Missing task lookup
    result = store.find_exact_prior_task_state_from_journal(path, "NONEXISTENT", "0" * 64)
    assert result is None

    # Missing journal file
    result = store.find_exact_prior_task_state_from_journal(
        tmp_path / "does_not_exist.jsonl", "T1", "0" * 64
    )
    assert result is None


def test_find_exact_prior_task_state_from_journal_ambiguous_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "events.jsonl"
    s1 = state("todo", note="seed")
    store.append_state_commit(path, s1, source="test-seed")

    s2 = state("review", note="prior")
    s2["tasks"][0]["generation"] = 5
    store.append_state_commit(path, s2, source="test-1")

    s3 = state("review", note="different")
    s3["tasks"][0]["generation"] = 6
    store.append_state_commit(path, s3, source="test-2")

    # When digest function returns the same digest for two distinct business states,
    # find_exact_prior_task_state_from_journal must detect ambiguity and return None.
    monkeypatch.setattr(store, "review_decision_task_digest", lambda task: "colliding-digest")
    assert store.find_exact_prior_task_state_from_journal(path, "T1", "colliding-digest") is None


def _expected_temp_path(target: Path) -> Path:
    return target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def test_atomic_write_json_removes_temp_on_serialization_failure(tmp_path: Path) -> None:
    target = tmp_path / "events.jsonl.head.json"
    initial = {"sequence": 1, "note": "authoritative"}
    updated = {"sequence": 2, "note": "retried"}
    store._atomic_write_json(target, initial)
    old_bytes = target.read_bytes()
    temporary = _expected_temp_path(target)

    with pytest.raises(TypeError):
        store._atomic_write_json(target, {"bad": object()})

    assert not temporary.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert target.read_bytes() == old_bytes

    store._atomic_write_json(target, updated)
    assert json.loads(target.read_text(encoding="utf-8")) == updated
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize("failure_stage", ["write_zero_bytes", "write_partial", "fsync"])
def test_atomic_write_json_removes_temp_on_enospc_and_same_thread_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str
) -> None:
    path = tmp_path / "events.jsonl"
    first = state("todo", note="first")
    store.append_state_commit(path, first, source="test")
    head_path = store._head_path(path)
    old_head_bytes = head_path.read_bytes()
    old_snapshot = store.load_snapshot(path)
    candidate_head = store._build_head(
        event=old_snapshot["last_event"],
        state=first,
        journal_bytes=old_snapshot["byte_size"],
    )
    candidate_head["updated_at"] = "2026-12-03T11:07:44Z"
    candidate_head["head_sha256"] = store.sha256_json(
        store._head_digest_payload(candidate_head)
    )
    temporary = _expected_temp_path(head_path)

    real_open = os.open
    real_write = os.write
    real_fsync = os.fsync
    real_close = os.close
    tracked_fds: set[int] = set()
    closed_fds: set[int] = set()
    write_calls = 0

    def spy_open(file_path, flags, *args, **kwargs):
        fd = real_open(file_path, flags, *args, **kwargs)
        if Path(file_path) == temporary:
            tracked_fds.add(fd)
        return fd

    def spy_close(fd):
        if fd in tracked_fds:
            closed_fds.add(fd)
        return real_close(fd)

    def failing_write(fd, data):
        nonlocal write_calls
        if fd in tracked_fds:
            write_calls += 1
            if failure_stage == "write_zero_bytes":
                raise OSError(errno.ENOSPC, "No space left on device")
            if failure_stage == "write_partial":
                if write_calls == 1:
                    return real_write(fd, data[:16])
                raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    def failing_fsync(fd):
        if fd in tracked_fds and failure_stage == "fsync":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_fsync(fd)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "close", spy_close)
    monkeypatch.setattr(os, "write", failing_write)
    monkeypatch.setattr(os, "fsync", failing_fsync)

    with pytest.raises(OSError) as exc_info:
        store._atomic_write_json(head_path, candidate_head)

    assert exc_info.value.errno == errno.ENOSPC
    assert tracked_fds and closed_fds == tracked_fds
    assert not temporary.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert head_path.read_bytes() == old_head_bytes
    assert store.load_snapshot(path)["state"] == first
    assert store.load_snapshot(path)["event_count"] == 1

    # Restore disk space and verify retry from the exact same PID and thread succeeds.
    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "close", real_close)
    monkeypatch.setattr(os, "write", real_write)
    monkeypatch.setattr(os, "fsync", real_fsync)

    store._atomic_write_json(head_path, candidate_head)
    assert json.loads(head_path.read_text(encoding="utf-8")) == candidate_head
    assert list(tmp_path.glob("*.tmp")) == []

    second = state("in_progress", note="second")
    store.append_state_commit(path, second, source="test")
    assert store.load_snapshot(path)["state"] == second
    assert store.audit_full_journal(path)["ok"] is True
    assert list(tmp_path.glob("*.tmp")) == []


def test_append_state_commit_enospc_on_head_write_cleans_temp_and_same_thread_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "events.jsonl"
    first = state("todo", note="first")
    second = state("in_progress", note="second")
    third = state("review", note="third")
    store.append_state_commit(path, first, source="test")
    head_path = store._head_path(path)
    old_head_bytes = head_path.read_bytes()
    temporary = _expected_temp_path(head_path)

    real_open = os.open
    real_write = os.write
    head_temp_fds: set[int] = set()

    def spy_open(file_path, flags, *args, **kwargs):
        fd = real_open(file_path, flags, *args, **kwargs)
        if Path(file_path) == temporary:
            head_temp_fds.add(fd)
        return fd

    def enospc_head_write(fd, data):
        if fd in head_temp_fds:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "write", enospc_head_write)

    with pytest.raises(OSError) as exc_info:
        store.append_state_commit(path, second, source="test")

    assert exc_info.value.errno == errno.ENOSPC
    assert head_temp_fds
    assert not temporary.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert head_path.read_bytes() == old_head_bytes

    monkeypatch.setattr(os, "open", real_open)
    monkeypatch.setattr(os, "write", real_write)

    retried = store.append_state_commit(path, second, source="test")
    assert retried["sequence"] == 2
    assert json.loads(head_path.read_text(encoding="utf-8"))["state"] == second
    assert list(tmp_path.glob("*.tmp")) == []

    committed_third = store.append_state_commit(path, third, source="test")
    assert committed_third["sequence"] == 3
    assert store.load_snapshot(path)["state"] == third
    assert store.audit_full_journal(path)["ok"] is True
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_json_preserves_preexisting_temp_and_replaces_cleanly(
    tmp_path: Path,
) -> None:
    target = tmp_path / "events.jsonl.head.json"
    first = {"sequence": 1, "status": "todo"}
    second = {"sequence": 2, "status": "in_progress"}

    store._atomic_write_json(target, first)
    assert json.loads(target.read_text(encoding="utf-8")) == first
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    store._atomic_write_json(target, second)
    assert target.read_bytes() == store.canonical_json_bytes(second) + b"\n"
    assert list(tmp_path.glob("*.tmp")) == []

    temporary = _expected_temp_path(target)
    sentinel = b"owned-by-another-writer"
    temporary.write_bytes(sentinel)
    preexisting_ino = temporary.stat().st_ino

    with pytest.raises(FileExistsError):
        store._atomic_write_json(target, {"sequence": 3, "status": "review"})

    assert temporary.exists()
    assert temporary.stat().st_ino == preexisting_ino
    assert temporary.read_bytes() == sentinel
    assert json.loads(target.read_text(encoding="utf-8")) == second


def test_atomic_write_json_removes_temp_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "events.jsonl.head.json"
    initial = {"sequence": 1}
    updated = {"sequence": 2}
    store._atomic_write_json(target, initial)
    old_bytes = target.read_bytes()
    temporary = _expected_temp_path(target)

    real_replace = os.replace

    def failing_replace(src, dst):
        if Path(src) == temporary:
            raise OSError(errno.EIO, "simulated replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError) as exc_info:
        store._atomic_write_json(target, updated)

    assert exc_info.value.errno == errno.EIO
    assert not temporary.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert target.read_bytes() == old_bytes

    monkeypatch.setattr(os, "replace", real_replace)
    store._atomic_write_json(target, updated)
    assert json.loads(target.read_text(encoding="utf-8")) == updated
    assert list(tmp_path.glob("*.tmp")) == []
