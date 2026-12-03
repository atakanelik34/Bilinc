"""A purge and every other durable mutation of a project are mutually exclusive, across processes; the sweep honours it.

The invariant: a purge's whole sequence, and every durable mutation of the same project, hold one exclusion (the
runtime's per-project lock, and on Postgres an advisory lock shared by every worker), and the background purge sweep
finishes a ledger row only while it holds that exclusion in try mode. So no writer can re-create the key mid-purge and
the sweep cannot overtake a purge in flight.

SQLite always (one process: the asyncio lock is the whole exclusion); the Postgres variants run only when
BILINC_TEST_POSTGRES_DSN is set, with two separate runtime managers on one database standing in for two workers.
"""

import asyncio
import time
from uuid import uuid4

import pytest

from bilinc.cloud.trace_log import seal_pending
from bilinc.core import postgres_chain_lock
from bilinc.storage.sqlite import SQLiteBackend
from tests.test_trace_purged import (
    DSN,
    KEY,
    KINDS,
    TRACE,
    cleaned_at_of,
    committed_at_of,
    ledger_full,
    manager_for,
    mark_committed,
    names_key,
    purged_rows,
    recall_row,
    seeded,
)

OTHER_KEY = "customer:other@acme.com:note"
BOUNDARIES = [
    "after_mark",
    "after_removal",
    "after_audit_purge",
    "after_snapshot_purge",
    "before_finish_purge",
    "after_finish_purge",
]


def second_worker(kind, manager, tmp_path, monkeypatch):
    """Another worker on the same project: a separate manager on Postgres; on SQLite (one process) the same manager."""
    return manager_for(kind, tmp_path, monkeypatch) if kind == "postgres" else manager


async def settle(rounds=10):
    for _ in range(rounds):
        await asyncio.sleep(0.01)


# --- a commit injected at every await boundary of the purge waits for it ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("boundary", BOUNDARIES)
@pytest.mark.parametrize("target", ["same_key", "other_key"])
async def test_a_commit_injected_at_any_boundary_of_a_purge_completes_only_after_the_purge(
    kind, boundary, target, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = second_worker(kind, manager, tmp_path, monkeypatch)
    recorder = manager.trace_recorder
    events: list = []
    injected: dict = {}
    key = KEY if target == "same_key" else OTHER_KEY

    async def inject():
        async def commit():
            await other.commit(project_id, key=key, value="a brand new note")
            events.append("commit_done")

        injected["task"] = asyncio.create_task(commit())
        await settle()  # every await the purge has gives the commit its turns: it must still be waiting
        events.append(("still_waiting", not injected["task"].done()))

    if boundary == "after_mark":
        real_mark = recorder.mark_purge

        async def hook_mark(backend_, name, **kwargs):
            out = await real_mark(backend_, name, **kwargs)
            await inject()
            return out

        monkeypatch.setattr(recorder, "mark_purge", hook_mark)
    elif boundary == "after_removal":
        real_forget = plane.forget

        async def hook_forget(name):
            out = await real_forget(name)
            await inject()
            return out

        monkeypatch.setattr(plane, "forget", hook_forget)
    elif boundary == "after_audit_purge":
        real_events = backend.purge_memory_event_payloads  # the step right after the audit rows are purged

        async def hook_events(name):
            await inject()
            return await real_events(name)

        monkeypatch.setattr(backend, "purge_memory_event_payloads", hook_events)
    elif boundary == "after_snapshot_purge":
        real_purge = manager._purge_key

        async def hook_purge_key(*args, **kwargs):
            out = await real_purge(*args, **kwargs)
            await inject()
            return out

        monkeypatch.setattr(manager, "_purge_key", hook_purge_key)
    else:
        real_finish = recorder.finish_purge

        async def hook_finish(backend_, name, **kwargs):
            if boundary == "before_finish_purge":
                await inject()
            out = await real_finish(backend_, name, **kwargs)
            if boundary == "after_finish_purge":
                await inject()
            return out

        monkeypatch.setattr(recorder, "finish_purge", hook_finish)

    try:
        result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
        events.append("purge_returned")
        await asyncio.wait_for(injected["task"], 20)

        assert [e for e in events if isinstance(e, tuple)] == [("still_waiting", True)]
        assert events.index("purge_returned") < events.index("commit_done")
        assert result["purged"]["trace_events"] == 3  # revise, recall and the purge's own event, all tombstoned
        assert (await cleaned_at_of(kind, backend))[(await backend_digest(backend))] is not None

        await other.revise(project_id, key=key, value="a brand new note, revised", trace=TRACE)
        await manager.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)
        await recorder.drain()
        await other.trace_recorder.drain()
        rows = await backend.list_trace_events()
        [(_, _, rewritten_at)] = await purged_rows(kind, backend)

        if target == "same_key":
            assert await backend.load(KEY) is not None  # the commit's new life stands
            assert rewritten_at is not None
            old = [r for r in rows if r["at"] < rewritten_at]
            new = [r for r in rows if r["at"] >= rewritten_at]
            assert old and not any(names_key(r) for r in old), "every pre-purge row is tombstoned"
            assert any(names_key(r) and r["kind"] == "write" for r in new), "the re-created key's new rows keep the name"
        else:
            assert await backend.load(KEY) is None and await backend.load(OTHER_KEY) is not None
            assert rewritten_at is None  # the other key's commit does not stamp the purged key
            assert not any(names_key(r) for r in rows), "the purged key's name is gone everywhere"
            assert any(names_key(r, OTHER_KEY) and r["kind"] == "write" for r in rows)  # the other key keeps its name
    finally:
        if kind == "postgres":
            await other.close()
        await manager.close()


async def backend_digest(backend):
    from bilinc.core.trace import key_digest

    return key_digest(backend.trace_salt, KEY)


# --- a failed purge settles by whether the key is alive ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_purge_of_a_live_key_restores_the_ledger_exactly_even_with_a_sweep_attempt_in_flight(
    kind, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = second_worker(kind, manager, tmp_path, monkeypatch)
    other_backend = (await other.get_plane(project_id)).backend
    await manager.trace_recorder.seal(backend)  # sealed rows: only the sweep could still touch them (a seal never rewrites
    # a pending mark's rows either: only committed ledger rows are tombstoned in stored rows)
    before = [tuple(r) for r in await ledger_full(kind, backend)]

    async def failing_removal(name):
        await other.trace_recorder.seal(other_backend)  # a sweep round while the purge is in flight (and its mark is set)
        assert [tuple(r)[3] for r in await ledger_full(kind, backend)] == [None]  # not finished: the exclusion is held
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "forget", failing_removal)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await backend.load(KEY) is not None
    assert [tuple(r) for r in await ledger_full(kind, backend)] == before == []  # exactly as it was (no row)
    await other.trace_recorder.seal(other_backend)
    assert any(names_key(r) for r in await backend.list_trace_events()), "the live key's history kept its names"
    if kind == "postgres":
        await other.close()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_purge_after_the_removal_keeps_the_ledger_row_pending_and_a_retry_commits_and_finishes_it(
    kind, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)

    async def broken(name):
        raise RuntimeError("store hiccup")

    real = backend.purge_memory_event_payloads
    monkeypatch.setattr(backend, "purge_memory_event_payloads", broken)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert await backend.load(KEY) is None
    [(digest, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is None and (await cleaned_at_of(kind, backend))[digest] is None  # in force, not finished
    assert (await committed_at_of(kind, backend))[digest] is None  # and still pending: its history purge never succeeded

    monkeypatch.setattr(backend, "purge_memory_event_payloads", real)
    await manager.trace_recorder.seal(backend)  # the sweep leaves a pending row alone (the ledger has no key name to check)
    assert (await cleaned_at_of(kind, backend))[digest] is None
    assert any(names_key(r) for r in await backend.list_trace_events())

    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)  # the retry
    assert retry["success"] is True
    assert (await committed_at_of(kind, backend))[digest] is not None
    assert (await cleaned_at_of(kind, backend))[digest] is not None
    assert not any(names_key(r) for r in await backend.list_trace_events())
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_purge_of_an_already_forgotten_key_whose_history_purge_fails_leaves_the_ledger_row_in_force(
    kind, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="plain forget", purge=False, trace=TRACE)  # forgotten, history remains
    assert await backend.load(KEY) is None

    async def broken(name):
        raise RuntimeError("store hiccup")

    real = backend.purge_memory_event_payloads
    monkeypatch.setattr(backend, "purge_memory_event_payloads", broken)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    [(digest, _, rewritten_at)] = await purged_rows(kind, backend)  # fails toward hiding names: the row stays
    assert rewritten_at is None
    monkeypatch.setattr(backend, "purge_memory_event_payloads", real)
    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)  # retryable
    assert retry["success"] is True
    assert not any(names_key(r) for r in await backend.list_trace_events())
    assert (await cleaned_at_of(kind, backend))[digest] is not None
    await manager.close()


# --- the sweep never finishes a row while a mutation holds the exclusion ---


async def pending_purge(kind, backend):
    """A ledger row whose tombstone is unfinished, with a stored row that still names the key."""
    await backend.append_trace_events([recall_row(backend, at=time.time())])
    await seal_pending(backend)  # sealed: a seal's own write-time scrub of unsealed rows leaves them, only the sweep can finish them
    await mark_committed(backend)  # a committed purge a dead worker left behind


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_sweep_skips_its_round_while_a_mutation_of_the_project_is_in_progress_and_stays_armed(
    kind, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = second_worker(kind, manager, tmp_path, monkeypatch)
    other_backend = (await other.get_plane(project_id)).backend
    await pending_purge(kind, backend)
    started, release = asyncio.Event(), asyncio.Event()
    real_commit = plane.commit_with_agm_async

    async def slow_commit(**kwargs):
        started.set()
        await release.wait()  # a mutation of the project, in progress
        return await real_commit(**kwargs)

    monkeypatch.setattr(plane, "commit_with_agm_async", slow_commit)
    mutation = asyncio.create_task(manager.commit(project_id, key=OTHER_KEY, value="v"))
    await asyncio.wait_for(started.wait(), 10)

    # the sweeping worker: this manager (in-process lock) and, on Postgres, the other one (advisory lock)
    sweeper, sweeper_backend = (other, other_backend) if kind == "postgres" else (manager, backend)
    await sweeper.trace_recorder.seal(sweeper_backend)
    assert all(row[3] is None for row in await ledger_full(kind, backend)), "no ledger row was finished"
    assert any(names_key(r) for r in await backend.list_trace_events())
    state = sweeper.trace_recorder._seals[id(sweeper_backend)]
    assert state.timer is not None, "the sweep stays armed: it looks again in one interval"

    release.set()
    await mutation
    await sweeper.trace_recorder.seal(sweeper_backend)
    assert all(row[3] is not None for row in await ledger_full(kind, backend))
    assert not any(names_key(r) for r in await backend.list_trace_events())
    if kind == "postgres":
        await other.close()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_sweep_cannot_overtake_a_purge_in_flight(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = second_worker(kind, manager, tmp_path, monkeypatch)
    other_backend = (await other.get_plane(project_id)).backend
    seen = []
    real = plane.forget

    async def removal_with_a_sweep_round(name):
        out = await real(name)
        await other.trace_recorder.seal(other_backend)  # the key is removed, the ledger row is marked, the purge is in flight
        seen.append([tuple(r)[3] for r in await ledger_full(kind, backend)])
        return out

    monkeypatch.setattr(plane, "forget", removal_with_a_sweep_round)
    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert seen == [[None]]  # the sweep did not finish the row under the purge's feet
    assert result["success"] is True and not any(names_key(r) for r in await backend.list_trace_events())
    assert all(row[3] is not None for row in await ledger_full(kind, backend))
    if kind == "postgres":
        await other.close()
    await manager.close()


@pytest.mark.asyncio
async def test_the_sweep_runs_when_nothing_holds_the_exclusion_and_a_recorder_without_a_guard_is_unchanged(tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded("sqlite", tmp_path, monkeypatch)
    await pending_purge("sqlite", backend)
    lock = await manager._project_mutation_lock(project_id)
    async with lock:  # held: skipped
        await manager.trace_recorder.seal(backend)
    assert all(row[3] is None for row in await ledger_full("sqlite", backend))
    assert not lock.locked()
    await manager.trace_recorder.seal(backend)  # free: finished
    assert all(row[3] is not None for row in await ledger_full("sqlite", backend))
    assert not lock.locked()  # the try-guard gave the lock back
    await manager.close()


# --- the Postgres cross-process lock itself ---


@pytest.mark.asyncio
async def test_sqlite_has_no_cross_process_guard():
    assert not hasattr(SQLiteBackend, "project_mutation_guard") and not hasattr(SQLiteBackend, "project_mutation_try_guard")


needs_postgres = pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")


@pytest.mark.asyncio
@needs_postgres
async def test_a_mutation_that_cannot_get_the_project_lock_in_time_answers_a_retryable_error_and_changes_nothing(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(postgres_chain_lock, "PROJECT_MUTATION_LOCK_TIMEOUT", "300ms")
    manager, project_id, plane, backend = await seeded("postgres", tmp_path, monkeypatch)
    other = manager_for("postgres", tmp_path, monkeypatch)
    started, release = asyncio.Event(), asyncio.Event()
    real_commit = plane.commit_with_agm_async

    async def slow_commit(**kwargs):
        started.set()
        await release.wait()
        return await real_commit(**kwargs)

    monkeypatch.setattr(plane, "commit_with_agm_async", slow_commit)
    holder = asyncio.create_task(manager.commit(project_id, key="held", value="v"))
    await asyncio.wait_for(started.wait(), 10)

    began = time.monotonic()
    with pytest.raises(ValueError, match="audit_store_unavailable"):
        await other.commit(project_id, key=OTHER_KEY, value="never written")
    assert 0.2 < time.monotonic() - began < 5  # bounded by lock_timeout, not by the holder
    other_backend = (await other.get_plane(project_id)).backend
    assert await other_backend.load(OTHER_KEY) is None

    release.set()
    await holder
    await other.commit(project_id, key=OTHER_KEY, value="written now")  # the lock was neither lost nor leaked
    assert await other_backend.load(OTHER_KEY) is not None
    await other.close()
    await manager.close()


def test_the_lock_timeout_code_is_public_and_a_503():
    from bilinc.cloud.service import _ERROR_STATUS, _PUBLIC_RUNTIME_ERRORS

    assert "audit_store_unavailable" in _PUBLIC_RUNTIME_ERRORS and _ERROR_STATUS["audit_store_unavailable"] == 503


@pytest.mark.asyncio
@needs_postgres
async def test_the_project_lock_is_released_when_the_mutation_fails_and_a_connection_that_cannot_unlock_is_discarded(
    tmp_path, monkeypatch, caplog
):
    manager, project_id, plane, backend = await seeded("postgres", tmp_path, monkeypatch)
    other = manager_for("postgres", tmp_path, monkeypatch)
    other_backend = (await other.get_plane(project_id)).backend

    with pytest.raises(ValueError, match="memory_not_found"):  # fails inside the guard
        await manager.revise(project_id, key="no-such-key", value="v")
    async with other_backend.project_mutation_try_guard() as held:
        assert held is True  # released

    with monkeypatch.context() as patch:  # only this patch is undone; the Postgres env from `seeded` stays
        patch.setattr(postgres_chain_lock, "project_mutation_unlock_sql", lambda: "SELECT not_a_function()")
        with caplog.at_level("WARNING", logger="bilinc.storage.postgres"):
            await manager.commit(project_id, key=OTHER_KEY, value="v")  # unlock fails: that connection is discarded
    assert "project mutation lock could not be released" in caplog.text  # the discard path really ran
    # terminate() closes the socket and returns; the server drops the session's advisory lock when its backend
    # notices and exits, a few ms later on a busy runner. So wait for it, bounded: a leaked lock still fails here.
    deadline, tries = time.monotonic() + 5, 0
    while True:
        tries += 1
        async with other_backend.project_mutation_try_guard() as held:
            pass
        if held or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.05)
    assert held is True, f"project lock still held after {tries} tries (leaked lock, or no free pool connection)"
    await other.close()
    await manager.close()


@pytest.mark.asyncio
@needs_postgres
async def test_a_purge_never_waits_for_its_own_project_lock(tmp_path, monkeypatch):
    """The purge's inner writes (plane, audit, ledger) are not decorated: a self-deadlock would show as a timeout."""
    monkeypatch.setattr(postgres_chain_lock, "PROJECT_MUTATION_LOCK_TIMEOUT", "300ms")
    manager, project_id, plane, backend = await seeded("postgres", tmp_path, monkeypatch)

    result = await asyncio.wait_for(
        manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE), 20
    )

    assert result["purged"]["trace_events"] == 3
    await manager.close()


@pytest.mark.asyncio
async def test_two_managers_two_projects_do_not_block_each_other(tmp_path, monkeypatch):
    manager = manager_for("postgres" if DSN else "sqlite", tmp_path, monkeypatch)
    a, b = str(uuid4()), str(uuid4())
    started, release = asyncio.Event(), asyncio.Event()
    plane_a = await manager.get_plane(a)
    real = plane_a.commit_with_agm_async

    async def slow(**kwargs):
        started.set()
        await release.wait()
        return await real(**kwargs)

    monkeypatch.setattr(plane_a, "commit_with_agm_async", slow)
    held = asyncio.create_task(manager.commit(a, key="k", value="v"))
    await asyncio.wait_for(started.wait(), 10)
    await asyncio.wait_for(manager.commit(b, key="k", value="v"), 10)  # another project is not blocked
    release.set()
    await held
    await manager.close()
