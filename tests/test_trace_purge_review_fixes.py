"""Regression tests for the whole-module review of the purge and pepper paths (findings A to H).

A: the purge ledger is two-phase. A row is pending until the removal and the history purge succeeded; only a
   committed row lets a stored trace row be rewritten, so a failed purge of a live key never damages its history.
B: the purge's own event is stamped with the ledger's `purged_at` and the rewrite stamp is never below it, whatever the
   clock of the worker that writes the key again.
C: the sweep never queues behind a woken waiter of the project lock.
D: every wait of a mutation is bounded, and so is the sweep's wait for a pool connection.
E: a sweep that could not get the seal lock reports its rows as still pending.
F: a `finish_purge` that is cancelled arms a seal round.
G: a store with no trace state leaves nothing in the recorder's exclusion registry.
H: the mismatch set shrinks when the project is purged or its store is reopened and matches.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import contextlib
import time
import types

import pytest

from bilinc.cloud import runtime as runtime_module
from bilinc.cloud.trace_log import TraceRecorder
from bilinc.core.trace import PEPPER_ENV, key_digest
from bilinc.storage.sqlite import SQLiteBackend
from tests.test_trace_purged import (
    DSN,
    KEY,
    KINDS,
    TRACE,
    committed_at_of,
    cleaned_at_of,
    close_backend,
    mark_committed,
    names_key,
    open_backend,
    purged_rows,
    recall_row,
    seeded,
)

OTHER_KEY = "customer:other@acme.com:note"


async def settle(rounds=10):
    for _ in range(rounds):
        await asyncio.sleep(0.01)


def time_module_of(backend):
    """The module whose `time` the backend reads its clock from."""
    import bilinc.storage.postgres as postgres_module
    import bilinc.storage.sqlite as sqlite_module

    return postgres_module if not isinstance(backend, SQLiteBackend) else sqlite_module


async def full_ledger(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch(
                "SELECT digest, purged_at, rewritten_at, cleaned_at, committed_at FROM trace_purged ORDER BY digest"
            )
        return [tuple(r) for r in records]
    return [
        tuple(r)
        for r in backend._get_conn()
        .execute("SELECT digest, purged_at, rewritten_at, cleaned_at, committed_at FROM trace_purged ORDER BY digest")
        .fetchall()
    ]


# --- A: a pending ledger row hides names but never rewrites stored history ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_seal_during_a_purge_that_then_fails_with_the_key_alive_leaves_its_history_untouched(
    kind, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)  # stored rows, none sealed
    assert any(names_key(r) for r in await backend.list_trace_events())

    async def failing_removal(name):
        # Between the ledger mark and the failure, a seal runs (any worker, not under the project exclusion).
        await manager.trace_recorder.seal(backend)
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "forget", failing_removal)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await backend.load(KEY) is not None
    assert await purged_rows(kind, backend) == []  # the pending row is gone again
    rows = await backend.list_trace_events()
    assert any(names_key(r) for r in rows if r["kind"] == "recall"), "the live key's recall history kept its names"
    assert any(names_key(r) for r in rows if r["kind"] == "write"), "the live key's write history kept its names"
    assert await backend.has_trace_key(KEY)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_pending_row_is_never_tombstoned_by_a_seal_or_the_sweep_and_a_committed_one_is(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    await backend.append_trace_events([recall_row(backend, at=time.time())])
    purged_at = await backend.mark_trace_purged(KEY)  # pending
    digest = key_digest(backend.trace_salt, KEY)
    assert (await committed_at_of(kind, backend))[digest] is None

    await recorder.seal(backend)  # the seal-time scrub and the sweep both skip it
    assert any(names_key(r) for r in await backend.list_trace_events())
    assert (await cleaned_at_of(kind, backend))[digest] is None
    assert await backend.trace_purge_rows(unfinished_only=True) == []
    assert await backend.trace_purge_rows(committed_only=True) == []
    assert [r["committed_at"] for r in await backend.trace_purge_rows()] == [None]
    assert list(await backend.trace_purged_digests([digest])) == [digest]  # still scrubs on the way in
    assert await backend.trace_purged_digests([digest], committed_only=True) == {}

    assert await backend.commit_trace_purge(digest, purged_at) is True
    assert await backend.commit_trace_purge(digest, purged_at - 1) is False  # compare-and-set on the mark's time
    await recorder.seal(backend)
    assert not any(names_key(r) for r in await backend.list_trace_events())
    assert (await cleaned_at_of(kind, backend))[digest] is not None
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_writer_scrubs_for_a_pending_row_and_a_committed_one(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    await backend.mark_trace_purged(KEY)  # pending
    recorder.record(backend, recall_row(backend, at=time.time()))
    await recorder.drain(backend)
    assert not any(names_key(r) for r in await backend.list_trace_events())  # hidden although only pending
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_commit_leaves_the_data_gone_the_row_pending_and_a_retry_finishes_it(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real = backend.commit_trace_purge

    async def failing_commit(*args, **kwargs):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(backend, "commit_trace_purge", failing_commit)
    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    digest = key_digest(backend.trace_salt, KEY)
    assert await backend.load(KEY) is None  # the data is gone
    assert (await committed_at_of(kind, backend))[digest] is None  # the row stays pending
    assert any(names_key(r) for r in await backend.list_trace_events())  # nothing was rewritten for it

    monkeypatch.setattr(backend, "commit_trace_purge", real)
    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert retry["success"] is True
    assert (await committed_at_of(kind, backend))[digest] is not None
    assert (await cleaned_at_of(kind, backend))[digest] is not None
    assert not any(names_key(r) for r in await backend.list_trace_events())
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_purge_of_a_live_key_restores_a_committed_earlier_purge_exactly(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await mark_committed(backend)  # an earlier purge of this key, committed (the key came back since: stamped)
    await backend.mark_trace_rewritten(KEY)
    before = await full_ledger(kind, backend)
    assert before[0][4] is not None and before[0][2] is not None

    async def failing_removal(name):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "forget", failing_removal)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await full_ledger(kind, backend) == before  # every column, committed_at included
    await manager.close()


# --- B: the purge event's time and the rewrite stamp share the ledger's clock ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_rewrite_stamped_by_a_worker_whose_clock_is_behind_never_falls_below_the_purge(kind, tmp_path, monkeypatch):
    backend = await open_backend(kind, tmp_path)
    purged_at = await backend.mark_trace_purged(KEY)
    behind = types.SimpleNamespace(time=lambda: purged_at - 30.0)
    with monkeypatch.context() as patch:
        patch.setattr(time_module_of(backend), "time", behind)
        assert await backend.mark_trace_rewritten(KEY) == 1
    [(digest, ledger_purged_at, rewritten_at, _, _)] = await full_ledger(kind, backend)
    assert rewritten_at == pytest.approx(ledger_purged_at + 0.001, abs=1e-6) and rewritten_at > ledger_purged_at

    # a worker whose clock is ahead keeps its own (later) time
    await backend.mark_trace_purged(KEY)
    purged_at = (await full_ledger(kind, backend))[0][1]
    ahead = types.SimpleNamespace(time=lambda: purged_at + 500.0)
    with monkeypatch.context() as patch:
        patch.setattr(time_module_of(backend), "time", ahead)
        await backend.mark_trace_rewritten(KEY)
    assert (await full_ledger(kind, backend))[0][2] == pytest.approx(purged_at + 500.0)
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_purge_event_carries_the_ledger_purged_at_and_is_older_than_any_rewrite_stamp(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    [(_, purged_at, _)] = await purged_rows(kind, backend)
    events = [r for r in await backend.list_trace_events() if r["kind"] == "write" and r["payload"].get("op") == "purge"]
    assert [r["at"] for r in events] == [purged_at]  # the ledger's clock, not the request's

    # the key is written again by a worker whose clock is far behind: the stamp still lands above the event
    with monkeypatch.context() as patch:
        patch.setattr(time_module_of(backend), "time", types.SimpleNamespace(time=lambda: purged_at - 3600.0))
        await backend.mark_trace_rewritten(KEY)
    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at > events[0]["at"]
    await manager.close()


# --- C and D: the sweep never queues, and a mutation never waits without a bound ---


async def pending_for(kind, backend, key):
    """A committed purge a dead worker left behind, with a sealed stored row that still names the key."""
    from bilinc.cloud.trace_log import seal_pending

    await backend.append_trace_events([recall_row(backend, key, at=time.time())])
    await seal_pending(backend)
    await mark_committed(backend, key)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_sweep_that_fires_between_a_release_and_the_woken_waiter_skips_and_the_purge_completes(
    kind, tmp_path, monkeypatch
):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await pending_for(kind, backend, OTHER_KEY)
    commit_started, release_commit = asyncio.Event(), asyncio.Event()
    removal_started, release_removal = asyncio.Event(), asyncio.Event()
    real_commit, real_forget = plane.commit_with_agm_async, plane.forget

    async def slow_commit(**kwargs):
        commit_started.set()
        await release_commit.wait()
        return await real_commit(**kwargs)

    async def blocked_removal(name):
        removal_started.set()
        await release_removal.wait()
        return await real_forget(name)

    monkeypatch.setattr(plane, "commit_with_agm_async", slow_commit)
    monkeypatch.setattr(plane, "forget", blocked_removal)
    commit = asyncio.create_task(manager.commit(project_id, key="seed2", value="v"))
    await asyncio.wait_for(commit_started.wait(), 10)
    forget = asyncio.create_task(manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE))
    await settle()
    lock = await manager._project_mutation_lock(project_id)
    assert lock.locked() and not forget.done()  # the commit holds it, the purge waits

    sweeps: list[asyncio.Task] = []
    real_release = type(lock).release

    async def sweep_exclusion_try():
        async with manager._sweep_exclusion(project_id, backend)() as held:
            return held

    def release_then_sweep(self):
        if self is lock and not sweeps:
            # Scheduled before the release wakes the purge: the sweep's first step runs while the lock is free
            # and the woken waiter has not run yet (and with nothing in front of it that could yield).
            sweeps.append(asyncio.ensure_future(sweep_exclusion_try()))
        real_release(self)

    monkeypatch.setattr(type(lock), "release", release_then_sweep)
    release_commit.set()
    await commit
    await asyncio.wait_for(removal_started.wait(), 10)  # the purge is running, holding the lock

    # the sweep skipped instead of queueing behind the purge (it would wait here until the purge ended, which it cannot)
    assert await asyncio.wait_for(sweeps[0], 5) is False
    assert not forget.done()
    release_removal.set()
    result = await asyncio.wait_for(forget, 10)  # and the purge was not left with `trace_cleanup_incomplete`
    assert result["success"] is True and result["purged"]
    assert any(names_key(r, OTHER_KEY) for r in await backend.list_trace_events())  # not finished meanwhile
    await manager.trace_recorder.seal(backend)  # lock free: the sweep finishes the dead worker's row
    assert not any(names_key(r, OTHER_KEY) for r in await backend.list_trace_events())
    await manager.close()


@pytest.mark.asyncio
async def test_the_project_lock_reports_a_woken_waiter_as_busy_and_try_acquire_never_waits():
    lock = runtime_module._ProjectLock()
    assert await lock.try_acquire() is True and lock.busy()
    waiter = asyncio.create_task(lock.acquire(5))
    await asyncio.sleep(0)
    lock.release()  # the waiter is woken but has not run: asyncio.Lock.locked() is False right now
    assert lock.locked() is False and lock.busy() is True
    assert await lock.try_acquire() is False
    await asyncio.wait_for(waiter, 5)
    assert lock.locked() and lock.busy()
    lock.release()
    assert not lock.busy() and await lock.try_acquire() is True
    lock.release()


@pytest.mark.asyncio
async def test_a_mutation_waiting_for_the_project_lock_gives_up_after_the_bound_and_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "PROJECT_LOCK_WAIT", 0.2, raising=False)
    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    project_id = "11111111-1111-4111-8111-111111111111"
    await manager.commit(project_id, key="seed", value="v")
    lock = await manager._project_mutation_lock(project_id)
    await lock.acquire()  # a long purge holds the project
    started = time.monotonic()
    with pytest.raises(ValueError, match="audit_store_unavailable"):  # the retryable error
        await asyncio.wait_for(manager.commit(project_id, key="blocked", value="v"), 5)
    assert time.monotonic() - started < 3
    assert lock.locked()
    lock.release()
    assert await (await manager.get_plane(project_id)).backend.load("blocked") is None
    assert (await manager.commit(project_id, key="after", value="v"))["success"] is True  # the lock still works
    assert not lock.busy()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
async def test_the_sweeps_try_guard_gives_a_round_up_when_the_pool_has_no_free_connection(tmp_path, monkeypatch):
    backend = await open_backend("postgres", tmp_path)
    monkeypatch.setattr(type(backend), "PROJECT_TRY_GUARD_ACQUIRE_WAIT", 0.2)
    held = []
    try:
        while True:  # take every pooled connection
            held.append(await backend.pool.acquire(timeout=0.2))
    except asyncio.TimeoutError:
        pass
    started = time.monotonic()
    async with backend.project_mutation_try_guard() as locked:
        assert locked is False
    assert time.monotonic() - started < 3
    for conn in held:
        await backend.pool.release(conn)
    async with backend.project_mutation_try_guard() as locked:
        assert locked is True
    await close_backend("postgres", backend)


# --- E and F: the sweep keeps itself armed ---


@pytest.mark.asyncio
async def test_a_sweep_that_holds_the_exclusion_but_not_the_seal_lock_reports_rows_still_pending(tmp_path):
    backend = await open_backend("sqlite", tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    await pending_for("sqlite", backend, KEY)

    @contextlib.asynccontextmanager
    async def seal_lock_held_elsewhere():
        yield False

    backend.trace_seal_guard = seal_lock_held_elsewhere
    assert await recorder._sweep_purges(backend) is True  # it did not get to look: another round is needed
    assert any(names_key(r) for r in await backend.list_trace_events())

    del backend.trace_seal_guard
    assert await recorder._sweep_purges(backend) is False  # looked, finished, nothing left
    await recorder.close()
    await close_backend("sqlite", backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["drain", "lane", "tombstone"])
async def test_a_finish_purge_cancelled_midway_arms_a_seal_round(where, tmp_path, monkeypatch):
    backend = await open_backend("sqlite", tmp_path)

    async def never(_seconds):
        await asyncio.sleep(3600)

    recorder = TraceRecorder(seal_interval=3600, sleep=never)
    await backend.append_trace_events([recall_row(backend, at=time.time())])
    mark = await recorder.mark_purge(backend, KEY)
    await recorder.commit_purge(backend, mark)
    state = recorder._state(backend)
    state.timer = None  # nothing armed yet
    blocked = asyncio.Event()

    async def hang(*args, **kwargs):
        blocked.set()
        await asyncio.sleep(3600)

    if where == "drain":
        monkeypatch.setattr(recorder, "drain", hang)
    elif where == "lane":
        await state.sem.acquire()  # the trace lane is busy
    else:
        monkeypatch.setattr(backend, "tombstone_trace_digest", hang)
    task = asyncio.create_task(recorder.finish_purge(backend, KEY, timeout=30))
    await settle(5)
    assert not task.done() and state.timer is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert state.timer is not None and not state.timer.done(), "a round is armed, so the sweep finishes the purge"
    monkeypatch.undo()  # the real drain and tombstone again, for the final seal of close()
    if where == "lane":
        state.sem.release()
    await recorder.close()
    await close_backend("sqlite", backend)


# --- G: no exclusion entry outlives its store ---


@pytest.mark.asyncio
async def test_a_plane_opened_without_a_pepper_leaves_no_exclusion_entry_after_eviction_or_close(tmp_path, monkeypatch):
    monkeypatch.setenv(PEPPER_ENV, "not-a-valid-pepper")  # no salt: the store has no trace state
    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    first, second = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    for project in (first, second):
        plane = await manager.get_plane(project)
        assert plane.backend.trace_salt is None
    recorder = manager.trace_recorder
    assert len(recorder._exclusions) == 2 and not recorder._seals  # registered, with no seal state behind them

    await manager._evict_plane(first)
    assert len(recorder._exclusions) == 1
    await manager.close()
    assert recorder._exclusions == {}


@pytest.mark.asyncio
async def test_a_plane_with_trace_state_still_drops_its_exclusion_when_it_closes(tmp_path):
    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    project = "33333333-3333-4333-8333-333333333333"
    await manager.commit(project, key="k", value="v")
    await manager.trace_recorder.drain()
    assert len(manager.trace_recorder._exclusions) == 1
    await manager._evict_plane(project)
    assert manager.trace_recorder._exclusions == {}
    await manager.close()


# --- H: the mismatch set shrinks ---


@pytest.mark.asyncio
async def test_the_mismatch_set_empties_when_the_project_is_reopened_matching_and_when_it_is_purged(tmp_path, monkeypatch):
    first = runtime_module.ProjectRuntimeManager(tmp_path)
    keep, gone = "44444444-4444-4444-8444-444444444444", "55555555-5555-4555-8555-555555555555"
    for project in (keep, gone):
        await first.commit(project, key=KEY, value="private note")
        await first.revise(project, key=KEY, value="private note 2", trace=TRACE)
    await first.trace_recorder.drain()
    await first.close()
    right_pepper = __import__("os").environ[PEPPER_ENV]
    monkeypatch.setenv(PEPPER_ENV, "cd" * 32)

    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    await manager.get_plane(keep)
    await manager.get_plane(gone)
    assert manager.trace_pepper_mismatch_projects == {keep, gone} and manager.trace_pepper_mismatch is True

    monkeypatch.setenv("BILINC_PURGE_ENABLED", "true")
    await manager.purge_project(gone)  # the mismatched store is deleted
    assert manager.trace_pepper_mismatch_projects == {keep}

    await manager._evict_plane(keep)
    monkeypatch.setenv(PEPPER_ENV, right_pepper)  # the pepper is right again for the reopened store
    await manager.get_plane(keep)
    assert manager.trace_pepper_mismatch_projects == set() and manager.trace_pepper_mismatch is False
    await manager.close()
