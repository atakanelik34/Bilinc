"""Fixes from the whole-module review of Trace M1 (round 3): one test per finding.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set (two runtime managers on one
database stand in for two workers).
"""

import asyncio
import time
from uuid import uuid4

import pytest

from bilinc.cloud import runtime as runtime_module
from bilinc.cloud import trace_log
from bilinc.core.trace import key_digest
from tests.test_trace_purge_review_fixes import pending_for
from tests.test_trace_purged import (
    DSN,
    KEY,
    KINDS,
    TRACE,
    close_backend,
    manager_for,
    mark_committed,
    names_key,
    open_backend,
    recall_row,
    seeded,
    stored_text,
)

PGKINDS = [pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]


# --- 4: a mutation never waits for another project's plane open ---


@pytest.mark.asyncio
async def test_a_slow_plane_open_of_one_project_does_not_delay_a_commit_on_another(tmp_path, monkeypatch):
    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    a, b = str(uuid4()), str(uuid4())
    await manager.commit(a, key="seed", value="v")  # A's plane is open and cached
    release = asyncio.Event()
    entered = asyncio.Event()
    real_init = runtime_module.StatePlane.init
    b_dir = str(manager.project_dir(manager.normalize_project_id(b)))

    async def slow_init(self):
        if b_dir in str(getattr(self.backend, "db_path", "")):
            entered.set()
            await release.wait()
        return await real_init(self)

    monkeypatch.setattr(runtime_module.StatePlane, "init", slow_init)
    opening = asyncio.create_task(manager.get_plane(b))  # holds the manager-wide lock for the whole open
    await asyncio.wait_for(entered.wait(), 5)
    try:
        started = time.monotonic()
        await asyncio.wait_for(manager.commit(a, key="k", value="v2"), 2)
        assert time.monotonic() - started < 2
    finally:
        release.set()
        await opening
        await manager.close()


# --- 1: the stored-row tombstone reads the ledger cutoff inside its UPDATE ---


def second_worker(kind, manager, tmp_path, monkeypatch):
    """Another worker on the same project: a separate manager on Postgres; on SQLite (one process) the same manager."""
    return manager_for(kind, tmp_path, monkeypatch) if kind == "postgres" else manager


async def purged_with_a_straggler(kind, tmp_path, monkeypatch):
    """A committed, cleaned purge of KEY plus one stored row that still names it (a straggler of a lost worker)."""
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    straggler = recall_row(backend, at=time.time() - 5)
    await backend.append_trace_events([straggler])
    assert names_key(straggler)
    return manager, project_id, backend, straggler


async def rewrite_on_the_other_worker(other, project_id):
    await other.commit(project_id, key=KEY, value="a brand new note")  # stamps the ledger
    await other.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)  # built after the stamp
    await other.trace_recorder.drain()


async def rows_written_after_the_stamp(backend, stored):
    [ledger] = await backend.trace_purge_rows(digests=[key_digest(backend.trace_salt, KEY)])
    assert ledger["rewritten_at"] is not None
    return [row for row in stored.values() if row["kind"] == "recall" and row["at"] >= ledger["rewritten_at"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_seal_never_tombstones_rows_written_after_a_rewrite_that_landed_after_its_ledger_read(kind, tmp_path, monkeypatch):
    manager, project_id, backend, straggler = await purged_with_a_straggler(kind, tmp_path, monkeypatch)
    other = second_worker(kind, manager, tmp_path, monkeypatch)
    real = backend.trace_purged_digests
    fired = []

    async def read_then_rewrite(digests, **kwargs):
        found = await real(digests, **kwargs)
        if kwargs.get("committed_only") and not fired:
            fired.append(True)
            await rewrite_on_the_other_worker(other, project_id)  # the stamp lands between the read and the UPDATE
        return found

    monkeypatch.setattr(backend, "trace_purged_digests", read_then_rewrite)
    await trace_log.seal_pending(backend)

    assert fired
    stored = {row["id"]: row for row in await backend.list_trace_events()}
    assert not names_key(stored[straggler["id"]])  # built before the key came back: scrubbed
    fresh = await rows_written_after_the_stamp(backend, stored)
    assert fresh and all(names_key(row) for row in fresh)  # built after the stamp: keep the name
    await manager.close()
    if other is not manager:
        await other.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_finishing_a_stale_ledger_row_never_tombstones_rows_written_after_the_stamp(kind, tmp_path, monkeypatch):
    manager, project_id, backend, straggler = await purged_with_a_straggler(kind, tmp_path, monkeypatch)
    other = second_worker(kind, manager, tmp_path, monkeypatch)
    [stale] = await backend.trace_purge_rows(digests=[key_digest(backend.trace_salt, KEY)])
    assert stale["rewritten_at"] is None
    await rewrite_on_the_other_worker(other, project_id)  # the sweep / finish_purge read `stale` before this

    await trace_log._finish_ledger_row(backend, stale)

    stored = {row["id"]: row for row in await backend.list_trace_events()}
    assert not names_key(stored[straggler["id"]])
    fresh = await rows_written_after_the_stamp(backend, stored)
    assert fresh and all(names_key(row) for row in fresh)
    await manager.close()
    if other is not manager:
        await other.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_tombstone_by_digest_rewrites_nothing_for_a_pending_or_unknown_row(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    await backend.append_trace_events([recall_row(backend, at=1.0)])
    digest = key_digest(salt, KEY)
    assert await backend.tombstone_trace_digest(digest) == 0  # no ledger row
    await backend.mark_trace_purged(KEY)
    assert await backend.tombstone_trace_digest(digest) == 0  # pending
    assert KEY in await stored_text(kind, backend)
    await mark_committed(backend)
    assert await backend.tombstone_trace_digest(digest) == 1
    assert KEY not in await stored_text(kind, backend)
    await close_backend(kind, backend)


# --- 2: every wait the sweep makes while it holds the project's exclusion is short and bounded ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_sweep_that_cannot_get_the_trace_lane_gives_the_exclusion_back_and_a_commit_goes_through(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await pending_for(kind, backend, "customer:other@acme.com:note")  # a committed purge whose tombstone is unfinished
    monkeypatch.setattr(trace_log, "SWEEP_LANE_WAIT", 0.3, raising=False)
    state = manager.trace_recorder._state(backend)
    await state.sem.acquire()  # a long trace job holds the lane
    try:
        sweep = asyncio.create_task(manager.trace_recorder._sweep_purges(backend))
        await asyncio.sleep(0.1)  # the sweep holds the exclusion and waits for the lane
        started = time.monotonic()
        commit = asyncio.create_task(manager.commit(project_id, key="during", value="v"))
        assert await asyncio.wait_for(sweep, 3) is True  # skipped, still pending
        await asyncio.wait_for(commit, 3)
        assert time.monotonic() - started < 2  # bounded by the lane wait, not by the 30 s lock wait
    finally:
        state.sem.release()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", PGKINDS)
async def test_a_sweep_on_an_exhausted_pool_skips_within_the_bound_and_frees_the_exclusion(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await pending_for(kind, backend, "customer:other@acme.com:note")
    monkeypatch.setattr(type(backend), "SWEEP_POOL_ACQUIRE_WAIT", 0.3, raising=False)
    other = manager_for(kind, tmp_path, monkeypatch)  # another worker: its own pool, its own in-process lock
    other_plane = await other.get_plane(project_id)
    held = [await backend.pool.acquire() for _ in range(4)]  # the try-guard gets the last one, the seal guard none
    try:
        started = time.monotonic()
        sweep = asyncio.create_task(manager.trace_recorder._sweep_purges(backend))
        await asyncio.sleep(0.15)  # the sweep holds the advisory lock and waits for a pool connection
        commit = asyncio.create_task(other.commit(project_id, key="during", value="v"))  # queued behind that lock
        assert await asyncio.wait_for(sweep, 5) is True
        await asyncio.wait_for(commit, 5)  # not blocked beyond the bound (it would wait out the 30 s lock wait)
        assert time.monotonic() - started < 3
        async with other_plane.backend.project_mutation_try_guard() as locked:
            assert locked is True  # the advisory lock is free again
        await other.close()
    finally:
        for conn in held:
            await backend.pool.release(conn)
    await manager.close()


# --- 3: purge_project takes the project's cross-process lock before it drops the schema ---


async def schema_exists(schema):
    import asyncpg

    conn = await asyncpg.connect(DSN)
    try:
        return bool(await conn.fetchval("SELECT 1 FROM information_schema.schemata WHERE schema_name = $1", schema))
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", PGKINDS)
async def test_purge_project_waits_for_a_mutation_in_flight_on_another_worker_and_then_drops(kind, tmp_path, monkeypatch):
    from bilinc.storage.postgres_tenancy import project_schema

    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    a = manager_for(kind, tmp_path, monkeypatch)
    b = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await b.commit(project_id, key="seed", value="v")
    plane_b = await b.get_plane(project_id)
    inside, release = asyncio.Event(), asyncio.Event()
    real = plane_b.commit_with_agm_async

    async def slow_commit(**kwargs):
        inside.set()
        await release.wait()
        return await real(**kwargs)

    plane_b.commit_with_agm_async = slow_commit
    mutation = asyncio.create_task(b.commit(project_id, key="in-flight", value="v"))  # holds B's advisory lock
    await asyncio.wait_for(inside.wait(), 5)
    purge = asyncio.create_task(a.purge_project(project_id))
    await asyncio.sleep(0.5)
    assert not purge.done()  # it waits for the mutation on the other worker
    assert await schema_exists(project_schema(project_id))
    release.set()
    await mutation  # the in-flight mutation finished before the drop
    receipt = await asyncio.wait_for(purge, 10)
    assert receipt["purged"] is True and receipt["schema"] is True
    assert not await schema_exists(project_schema(project_id))
    await a.close()
    await b.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", PGKINDS)
async def test_purge_project_answers_a_retryable_error_when_the_lock_or_the_drop_times_out(kind, tmp_path, monkeypatch):
    from bilinc.core import postgres_chain_lock
    from bilinc.storage.postgres_tenancy import project_schema

    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    monkeypatch.setattr(postgres_chain_lock, "PROJECT_MUTATION_LOCK_TIMEOUT", "300ms")
    monkeypatch.setattr(postgres_chain_lock, "PROJECT_DROP_LOCK_TIMEOUT", "300ms", raising=False)
    a = manager_for(kind, tmp_path, monkeypatch)
    b = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await b.commit(project_id, key="seed", value="v")
    backend_b = (await b.get_plane(project_id)).backend

    async with backend_b.project_mutation_guard():  # another worker is mid-mutation
        with pytest.raises(ValueError, match="audit_store_unavailable"):
            await a.purge_project(project_id)
    assert await schema_exists(project_schema(project_id))

    async with backend_b.pool.acquire() as holder:  # a reader idles in a transaction on a table of the project
        tx = holder.transaction()
        await tx.start()
        await holder.fetchval("SELECT count(*) FROM bilinc_entries")
        try:
            with pytest.raises(ValueError, match="audit_store_unavailable"):
                await a.purge_project(project_id)
        finally:
            await tx.rollback()
    assert await schema_exists(project_schema(project_id))

    receipt = await a.purge_project(project_id)  # nothing holds it any more
    assert receipt["purged"] is True
    assert not await schema_exists(project_schema(project_id))
    await a.close()
    await b.close()


@pytest.mark.parametrize("kind", PGKINDS)
def test_both_sides_derive_the_project_lock_key_from_the_schema_name(kind):
    from bilinc.core import postgres_chain_lock

    for sql in (
        postgres_chain_lock.project_mutation_lock_sql(wait=True),
        postgres_chain_lock.project_mutation_lock_sql(wait=False),
        postgres_chain_lock.project_mutation_unlock_sql(),
    ):
        assert "current_schema" not in sql and "$1" in sql


# --- 5: a SQLite delete that fails part way leaves nothing half done ---


def derived_counts(backend, key):
    conn = backend._get_conn()
    return {
        table: conn.execute(f"SELECT count(*) FROM {table} WHERE memory_key = ?", (key,)).fetchone()[0]
        for table in ("claims", "entity_mentions")
    }


@pytest.mark.asyncio
async def test_a_failed_delete_leaves_the_claims_mentions_and_embeddings_of_the_key_in_place(tmp_path, monkeypatch):
    manager = manager_for("sqlite", tmp_path, monkeypatch)
    project_id = str(uuid4())
    key = "customer:Jane Doe:note"
    await manager.commit(project_id, key=key, value="Jane Doe from Berlin works at Acme Corp and prefers email.")
    backend = (await manager.get_plane(project_id)).backend
    conn = backend._get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS memory_embeddings (memory_key TEXT, vector BLOB)")
    conn.execute("INSERT INTO memory_embeddings (memory_key, vector) VALUES (?, ?)", (key, b"\x00"))
    conn.commit()
    before = derived_counts(backend, key)
    assert sum(before.values()) > 0
    conn.execute(
        "CREATE TRIGGER no_delete BEFORE DELETE ON memories BEGIN SELECT RAISE(ABORT, 'store hiccup'); END"
    )  # the last DELETE of backend.delete fails
    conn.commit()

    with pytest.raises(Exception):
        await manager.forget(project_id, key=key, reason="erasure request", purge=True, trace=TRACE)

    assert derived_counts(backend, key) == before  # the earlier DELETEs were rolled back, not left open
    assert conn.execute("SELECT count(*) FROM memory_embeddings WHERE memory_key = ?", (key,)).fetchone()[0] == 1
    assert not conn.in_transaction
    assert await backend.load(key) is not None  # alive, so the purge was undone, not half done
    assert await backend.trace_purge_rows() == []  # and its ledger row went back (restore) without committing a delete
    await manager.close()


# --- 6: a mark that commits its ledger row and then fails still settles ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_mark_that_commits_and_then_raises_leaves_no_pending_row_for_a_live_key(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real = backend.mark_trace_purged

    async def commits_then_fails(key, **kwargs):
        await real(key, **kwargs)  # the ledger row is written (pending) ...
        raise RuntimeError("connection reset")  # ... but the caller never gets the mark

    monkeypatch.setattr(backend, "mark_trace_purged", commits_then_fails)
    with pytest.raises(RuntimeError, match="connection reset"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await backend.load(KEY) is not None  # nothing was removed
    assert await backend.trace_purge_rows() == []  # and the pending row is gone
    stored = await backend.list_trace_events()
    assert any(names_key(row) for row in stored)  # the key's stored history is intact
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_mark_that_commits_and_then_raises_for_a_key_already_gone_undoes_its_row_and_a_retry_purges(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="plain forget")  # the key is gone; its trace is not purged yet
    real = backend.mark_trace_purged

    async def commits_then_fails(key, **kwargs):
        await real(key, **kwargs)
        raise RuntimeError("connection reset")

    monkeypatch.setattr(backend, "mark_trace_purged", commits_then_fails)
    with pytest.raises(RuntimeError, match="connection reset"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    # This call removed nothing (the mark comes first), so its own row is undone whether the key is alive or not.
    assert await backend.trace_purge_rows() == []
    monkeypatch.setattr(backend, "mark_trace_purged", real)
    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert retry["success"] is True
    assert not any(names_key(r) for r in await backend.list_trace_events())
    await manager.close()


# --- 8: a key a rollback brings back keeps its name in the rows built afterwards ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("committed", [True, False])
async def test_a_key_recreated_by_a_rollback_stamps_the_ledger_and_keeps_its_name_in_new_rows(kind, committed, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    snapshot = await manager.create_snapshot(project_id)
    await manager.forget(project_id, key=KEY, reason="plain forget")  # gone, so the rollback has to re-create it
    if committed:
        await mark_committed(backend)  # a purge of the name that happened elsewhere
    else:
        await backend.mark_trace_purged(KEY)  # a purge that is pending
    [before] = await backend.trace_purge_rows()
    assert before["rewritten_at"] is None

    await manager.rollback_execute(project_id, snapshot_id=snapshot.id, reason="restore", expected_current_root=None)
    assert await backend.load(KEY) is not None

    [after] = await backend.trace_purge_rows()
    assert after["rewritten_at"] is not None  # stamped
    await asyncio.sleep(0.01)  # a recall that starts within 1 ms of the stamp is scrubbed by design (the stamp is >= purged_at + 1 ms)
    await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)
    fresh = [r for r in await backend.list_trace_events() if r["kind"] == "recall" and r["at"] >= after["rewritten_at"]]
    assert fresh and all(names_key(r) for r in fresh)
    await manager.close()


# --- 9: a stamp lost because the store has no usable salt is counted, not dropped silently ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_stamp_lost_to_a_pepper_mismatch_is_counted_and_logged_and_the_write_still_succeeds(kind, tmp_path, monkeypatch, caplog):
    import logging

    from bilinc.core.trace import PEPPER_ENV

    first = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await first.commit(project_id, key=KEY, value="private note")
    await first.trace_recorder.drain()
    await first.close()
    monkeypatch.setenv(PEPPER_ENV, "cd" * 32)  # another pepper: the store is found mismatched when it opens

    manager = manager_for(kind, tmp_path, monkeypatch)
    plane = await manager.get_plane(project_id)
    assert plane.backend.trace_salt is None and plane.backend.trace_pepper_mismatch is True
    with pytest.raises(ValueError, match="trace_pepper_unavailable"):
        await plane.backend.mark_trace_rewritten(KEY)  # no longer a silent 0

    with caplog.at_level(logging.DEBUG, logger="bilinc.cloud.runtime"):
        result = await manager.commit(project_id, key=KEY, value="a new note")
    assert result["success"] is True  # the write itself is untouched
    assert manager.trace_recorder.ledger_failure_total == 1
    messages = " ".join(r.getMessage() for r in caplog.records if r.name == "bilinc.cloud.runtime")
    assert "ledger stamp" in messages and "ValueError" in messages and "private note" not in messages
    await manager.close()
