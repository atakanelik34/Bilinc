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
import time
import types

import pytest

from bilinc.cloud.trace_log import TraceRecorder
from bilinc.core.trace import key_digest
from bilinc.storage.sqlite import SQLiteBackend
from tests.test_trace_purged import (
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
