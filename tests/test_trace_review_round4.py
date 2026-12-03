"""Fixes from the whole-module review of Trace M1 (round 4): one test per finding.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set (a second runtime manager on one
database stands in for another worker).
"""

import asyncio
import time
import types
from uuid import uuid4

import pytest

from bilinc.cloud import runtime as runtime_module
from bilinc.core import postgres_chain_lock
from bilinc.core.trace import key_digest
from tests.test_trace_purge_review_fixes import full_ledger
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
    seeded,
)

needs_postgres = pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")


# --- 1: a mark whose outcome is unknown settles only its own row, back to the row it found ---


async def with_an_earlier_purge(kind, tmp_path, monkeypatch, *, committed):
    """KEY alive and written again after an earlier purge (stamped), whose ledger row is pending or committed-but-uncleaned."""
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    if committed:
        await mark_committed(backend)  # purge #1 committed, its tombstone not finished
    else:
        await backend.mark_trace_purged(KEY)  # purge #1 pending: its worker died after the mark
    await manager.revise(project_id, key=KEY, value="written again", trace=TRACE)  # stamps rewritten_at
    before = await full_ledger(kind, backend)
    assert before[0][2] is not None and (before[0][4] is not None) is committed
    return manager, project_id, backend, before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("committed", [False, True], ids=["pending_row", "committed_uncleaned_row"])
@pytest.mark.parametrize("write_first", [False, True], ids=["mark_fails_before_writing", "mark_writes_then_fails"])
async def test_a_purge_whose_mark_fails_leaves_an_earlier_purges_row_exactly_as_it_was(
    kind, committed, write_first, tmp_path, monkeypatch
):
    manager, project_id, backend, before = await with_an_earlier_purge(kind, tmp_path, monkeypatch, committed=committed)
    real = backend.mark_trace_purged

    async def failing(key, **kwargs):
        if write_first:
            await real(key, **kwargs)  # the ledger row is reset to this purge's (pending, unstamped, uncleaned) ...
        raise RuntimeError("connection reset")  # ... but the caller never learns

    monkeypatch.setattr(backend, "mark_trace_purged", failing)
    with pytest.raises(RuntimeError, match="connection reset"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await full_ledger(kind, backend) == before  # every column: purged_at, rewritten_at, cleaned_at, committed_at
    assert await backend.load(KEY) is not None
    assert any(names_key(row) for row in await backend.list_trace_events())  # the key's stored history is intact
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_mark_that_fails_after_another_purge_recorded_its_row_leaves_that_row_alone(kind, tmp_path, monkeypatch):
    manager, project_id, backend, before = await with_an_earlier_purge(kind, tmp_path, monkeypatch, committed=True)
    real = backend.mark_trace_purged
    other_purged_at = before[0][1] + 5.0

    async def failing(key, **kwargs):
        await real(key, purged_at=other_purged_at)  # a purge another worker recorded, not the one this call chose
        raise RuntimeError("connection reset")

    monkeypatch.setattr(backend, "mark_trace_purged", failing)
    with pytest.raises(RuntimeError, match="connection reset"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    [(_, purged_at, rewritten_at, _, committed_at)] = await full_ledger(kind, backend)
    assert purged_at == other_purged_at and rewritten_at is None and committed_at is None
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_mark_writes_exactly_the_purged_at_the_runtime_chose_and_it_is_later_than_the_row_it_found(kind, tmp_path):
    from bilinc.cloud.trace_log import TraceRecorder

    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    first = await recorder.prepare_purge(backend, KEY)
    assert first.previous is None and abs(first.purged_at - time.time()) < 5
    assert await full_ledger(kind, backend) == []  # preparing writes nothing

    assert (await recorder.mark_purge(backend, KEY, prepared=first)) == first
    [(digest, purged_at, *_)] = await full_ledger(kind, backend)
    assert purged_at == first.purged_at and digest == first.digest

    # A row from a clock that is ahead: the next purge's time is still later than it, so the two can never be confused.
    ahead = await backend.mark_trace_purged(KEY, purged_at=time.time() + 3600)
    second = await recorder.prepare_purge(backend, KEY)
    assert second.purged_at > ahead and second.previous["purged_at"] == ahead
    assert await backend.mark_trace_purged(KEY, purged_at=second.purged_at) == second.purged_at
    assert (await full_ledger(kind, backend))[0][1] == second.purged_at
    await recorder.close()
    await close_backend(kind, backend)


# --- 2: the rewrite stamp comes before the write, so it cannot be lost after it ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_lost_stamp_refuses_the_write_so_no_unstamped_key_exists_and_a_retry_keeps_the_names(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)  # committed, finished
    real = backend.mark_trace_rewritten
    calls = []

    async def flaky(key):
        calls.append(key)
        if len(calls) == 1:
            raise RuntimeError("connection reset")
        return await real(key)

    monkeypatch.setattr(backend, "mark_trace_rewritten", flaky)
    with pytest.raises(ValueError, match="audit_store_unavailable"):  # retryable: nothing was written
        await manager.commit(project_id, key=KEY, value="a new note about the customer")
    assert await backend.load(KEY) is None
    assert manager.trace_recorder.ledger_failure_total == 1

    await manager.commit(project_id, key=KEY, value="a new note about the customer")  # the retry stamps, then writes
    [(_, _, rewritten_at, _, _)] = await full_ledger(kind, backend)
    assert rewritten_at is not None
    await asyncio.sleep(0.01)
    await manager.recall(project_id, query="new note customer", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)
    await manager.trace_recorder.seal(backend)  # a seal tombstones what the ledger says is old: the new rows are not
    fresh = [r for r in await backend.list_trace_events() if r["at"] >= rewritten_at]
    assert fresh and all(names_key(r) for r in fresh)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_write_that_fails_after_its_stamp_leaves_the_key_absent_and_later_rows_fine(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    real = plane.commit_with_agm_async

    async def failing(**kwargs):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "commit_with_agm_async", failing)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.commit(project_id, key=KEY, value="a new note about the customer")
    [(_, _, rewritten_at, _, _)] = await full_ledger(kind, backend)
    assert rewritten_at is not None  # the stamp stays: the key is absent, so it is harmless
    assert await backend.load(KEY) is None

    monkeypatch.setattr(plane, "commit_with_agm_async", real)
    await manager.commit(project_id, key=KEY, value="a new note about the customer")
    await asyncio.sleep(0.01)
    await manager.recall(project_id, query="new note customer", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)
    await manager.trace_recorder.seal(backend)
    assert (await full_ledger(kind, backend))[0][2] == rewritten_at  # a later write does not move the stamp
    fresh = [r for r in await backend.list_trace_events() if r["at"] >= rewritten_at]
    assert fresh and all(names_key(r) for r in fresh)
    await manager.close()


async def purged_pair(kind, tmp_path, monkeypatch):
    """Two keys in a snapshot, both gone since and both with a committed ledger row (purged elsewhere)."""
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    first, second = "rb:a@acme.com", "rb:b@acme.com"
    await manager.commit(project_id, key=first, value="a")
    await manager.commit(project_id, key=second, value="b")
    snapshot = await manager.create_snapshot(project_id)
    for key in (first, second):
        await manager.forget(project_id, key=key, reason="plain forget")
    plane = await manager.get_plane(project_id)
    for key in (first, second):
        await mark_committed(plane.backend, key)
    return manager, project_id, plane, plane.backend, snapshot, (first, second)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_rollback_stamps_each_key_before_restoring_it_and_a_partial_failure_leaves_only_stamps(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend, snapshot, (first, second) = await purged_pair(kind, tmp_path, monkeypatch)
    order = []
    real_stamp, real_restore = backend.mark_trace_rewritten, plane._restore_backend_entry

    async def stamp(key):
        order.append(("stamp", key))
        return await real_stamp(key)

    async def restore(entry):
        order.append(("restore", entry.key))
        if entry.key == second:
            raise RuntimeError("store hiccup")
        return await real_restore(entry)

    monkeypatch.setattr(backend, "mark_trace_rewritten", stamp)
    monkeypatch.setattr(plane, "_restore_backend_entry", restore)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.rollback_execute(project_id, snapshot_id=snapshot.id, reason="restore", expected_current_root=None)

    assert order == [("stamp", first), ("stamp", second), ("restore", first), ("restore", second)]  # every stamp first
    assert await backend.load(first) is not None and await backend.load(second) is None
    stamped = {row[0]: row[2] for row in await full_ledger(kind, backend)}
    salt = backend.trace_salt
    assert stamped[key_digest(salt, first)] is not None  # restored, and stamped before it was
    assert stamped[key_digest(salt, second)] is not None  # not restored: only its stamp is left, which is harmless
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_rollback_whose_stamp_fails_restores_nothing_and_answers_retryably(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend, snapshot, (first, second) = await purged_pair(kind, tmp_path, monkeypatch)

    async def broken(key):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(backend, "mark_trace_rewritten", broken)
    with pytest.raises(ValueError, match="audit_store_unavailable"):
        await manager.rollback_execute(project_id, snapshot_id=snapshot.id, reason="restore", expected_current_root=None)

    assert await backend.load(first) is None and await backend.load(second) is None
    assert manager.trace_recorder.ledger_failure_total == 1
    await manager.close()


# --- 3: a recall's row is timed before it reads; the ledger's times come from the database's clock ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_recall_that_read_the_old_life_and_finishes_after_a_purge_and_rewrite_names_nothing(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real = manager._recall_payload

    async def read_then_purge_and_rewrite(*args, **kwargs):
        payload = await real(*args, **kwargs)  # the read: it returned the old life of KEY
        assert any(item["key"] == KEY for item in payload["results"])
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
        await manager.commit(project_id, key=KEY, value="a new note")  # the key is written again: stamped
        await asyncio.sleep(0.01)
        return payload

    monkeypatch.setattr(manager, "_recall_payload", read_then_purge_and_rewrite)
    result = await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)

    [row] = [r for r in await backend.list_trace_events() if r["id"] == result["recall_id"]]
    [(_, _, rewritten_at, _, _)] = await full_ledger(kind, backend)
    assert row["at"] < rewritten_at  # timed before the read, so before the rewrite stamp
    assert not names_key(row)  # and so scrubbed: the old life's name does not come back
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_ledger_clock_is_the_stores_and_an_explicit_purged_at_is_written_as_given(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    assert abs(await backend.trace_clock() - time.time()) < 5
    assert await backend.mark_trace_purged(KEY, purged_at=1234.5) == 1234.5
    assert (await full_ledger(kind, backend))[0][1] == 1234.5
    await close_backend(kind, backend)


@pytest.mark.asyncio
@needs_postgres
async def test_postgres_ledger_times_come_from_the_database_clock_not_the_workers(tmp_path):
    import bilinc.storage.postgres as postgres_module

    backend = await open_backend("postgres", tmp_path)
    wrong = types.SimpleNamespace(time=lambda: 5.0)  # a worker whose clock is decades behind
    real_time = postgres_module.time
    postgres_module.time = wrong
    try:
        purged_at = await backend.mark_trace_purged(KEY)
        assert await backend.mark_trace_rewritten(KEY) == 1
    finally:
        postgres_module.time = real_time
    [(_, ledger_purged_at, rewritten_at, _, _)] = await full_ledger("postgres", backend)
    assert ledger_purged_at == purged_at and abs(purged_at - time.time()) < 5  # not 5.0
    assert abs(rewritten_at - time.time()) < 5 and rewritten_at >= purged_at + 0.001
    await close_backend("postgres", backend)


# --- 4: the ledger failure counter is in /health ---


def test_health_exports_the_ledger_failure_counter(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import create_app

    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    app = create_app(runtime_dir=tmp_path, sidecar_token="secret")
    with TestClient(app) as client:
        assert client.get("/health", headers=headers).json()["trace_ledger_failure_total"] == 0
        app.state.runtime_manager.trace_recorder.ledger_failure_total += 2
        assert client.get("/health", headers=headers).json()["trace_ledger_failure_total"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_write_served_without_a_usable_salt_goes_ahead_and_is_counted(kind, tmp_path, monkeypatch):
    from bilinc.core.trace import PEPPER_ENV

    first = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await first.commit(project_id, key=KEY, value="private note")
    await first.trace_recorder.drain()
    await first.close()
    monkeypatch.setenv(PEPPER_ENV, "cd" * 32)  # another pepper: the store is found mismatched when it opens

    manager = manager_for(kind, tmp_path, monkeypatch)
    for write in (
        manager.commit(project_id, key=KEY, value="a new note"),
        manager.revise(project_id, key=KEY, value="a newer note", trace=TRACE),
        manager.confirm(project_id, key=KEY, trace=TRACE),
    ):
        assert (await write)["success"] is True  # no salt: the stamp cannot be computed, the write is not refused
    assert manager.trace_recorder.ledger_failure_total == 3
    await manager.close()


# --- 5: a plane open is bounded and never holds the project's lock ---


@pytest.mark.asyncio
async def test_a_plane_open_that_fails_caches_nothing_and_leaks_nothing(tmp_path, monkeypatch):
    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    real_init = runtime_module.StatePlane.init
    state = {"fail": True}

    async def failing_init(self):
        await real_init(self)
        if state["fail"]:
            raise RuntimeError("open failed")

    created = []
    monkeypatch.setattr(runtime_module.StatePlane, "init", failing_init)
    real_attach = manager.trace_recorder.attach

    async def recording_attach(backend, **kwargs):
        created.append(backend)
        await real_attach(backend, **kwargs)
        raise RuntimeError("open failed")  # after `attach` registered the store's exclusion

    state["fail"] = False
    monkeypatch.setattr(manager.trace_recorder, "attach", recording_attach)
    with pytest.raises(RuntimeError, match="open failed"):
        await manager.get_plane(project_id)
    assert manager._planes == {}
    assert created[0]._conn is None  # the file backend's connection was closed, not leaked
    assert manager.trace_recorder._exclusions == {}  # and the recorder forgot the store

    monkeypatch.setattr(manager.trace_recorder, "attach", real_attach)
    state["fail"] = True
    with pytest.raises(RuntimeError, match="open failed"):
        await manager.get_plane(project_id)
    assert manager._planes == {}

    state["fail"] = False
    assert (await manager.commit(project_id, key="k", value="v"))["success"]  # the next call opens afresh
    await manager.close()


async def drop_schemas(manager):
    for plane in list(manager._planes.values()):
        async with plane.backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{plane.backend.schema}" CASCADE')


@pytest.mark.asyncio
@needs_postgres
async def test_a_slow_open_of_another_project_fails_a_mutation_within_the_bound_without_holding_its_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "PLANE_OPEN_WAIT", 0.5)
    manager = manager_for("postgres", tmp_path, monkeypatch)
    a, b = str(uuid4()), str(uuid4())
    b_schema = runtime_module.project_schema(manager.normalize_project_id(b))
    entered, release = asyncio.Event(), asyncio.Event()
    real_init = runtime_module.StatePlane.init

    async def slow_init(self):
        if getattr(self.backend, "schema", None) == b_schema:
            entered.set()
            await release.wait()
        return await real_init(self)

    monkeypatch.setattr(runtime_module.StatePlane, "init", slow_init)
    opening = asyncio.create_task(manager.get_plane(b))  # B's open holds the manager-wide lock
    await asyncio.wait_for(entered.wait(), 5)
    lock = await manager._project_mutation_lock(a)
    started = time.monotonic()
    attempt = asyncio.create_task(manager.commit(a, key="k", value="v"))
    await asyncio.sleep(0.2)
    assert not lock.busy()  # A's project lock is not held while its plane open waits
    try:
        with pytest.raises(ValueError, match="audit_store_unavailable"):
            await asyncio.wait_for(attempt, 3)
        assert time.monotonic() - started < 3
        assert manager.normalize_project_id(a) not in manager._planes  # nothing half open is cached
        assert not lock.busy()
    finally:
        release.set()
        await opening
    monkeypatch.setattr(runtime_module.StatePlane, "init", real_init)
    assert (await manager.commit(a, key="k", value="v"))["success"]  # a retry opens afresh and writes
    await drop_schemas(manager)
    await manager.close()


@pytest.mark.asyncio
@needs_postgres
async def test_a_held_migration_lock_fails_the_open_retryably_within_its_own_bound_and_leaves_no_plane(tmp_path, monkeypatch):
    asyncpg = pytest.importorskip("asyncpg")
    monkeypatch.setattr(postgres_chain_lock, "SCHEMA_MIGRATION_LOCK_TIMEOUT", "300ms")
    manager = manager_for("postgres", tmp_path, monkeypatch)
    project_id = str(uuid4())
    normalized = manager.normalize_project_id(project_id)
    lock_name = "bilinc_schema_migration:" + runtime_module.project_schema(normalized)
    holder = await asyncpg.connect(dsn=DSN)  # another process migrating this schema
    await holder.execute("SELECT pg_advisory_lock(hashtext($1))", lock_name)
    lock = await manager._project_mutation_lock(project_id)
    try:
        started = time.monotonic()
        attempt = asyncio.create_task(manager.commit(project_id, key="k", value="v"))
        await asyncio.sleep(0.1)
        assert not lock.busy()  # the open waits outside the project's lock
        with pytest.raises(ValueError, match="audit_store_unavailable"):
            await asyncio.wait_for(attempt, 5)
        assert time.monotonic() - started < 5  # its own 300 ms bound, not the 30 s plane-open bound
        assert normalized not in manager._planes
    finally:
        await holder.execute("SELECT pg_advisory_unlock(hashtext($1))", lock_name)
        await holder.close()
    assert (await manager.commit(project_id, key="k", value="v"))["success"]  # the lock is free: the open now succeeds
    await drop_schemas(manager)
    await manager.close()


@pytest.mark.asyncio
@needs_postgres
async def test_a_backend_open_that_times_out_on_the_migration_lock_leaves_no_pool(monkeypatch):
    asyncpg = pytest.importorskip("asyncpg")
    from bilinc.storage.postgres import PostgresBackend

    monkeypatch.setattr(postgres_chain_lock, "SCHEMA_MIGRATION_LOCK_TIMEOUT", "300ms")
    schema = f"bilinc_p_{uuid4().hex}"
    holder = await asyncpg.connect(dsn=DSN)
    await holder.execute("SELECT pg_advisory_lock(hashtext($1))", "bilinc_schema_migration:" + schema)
    backend = PostgresBackend(dsn=DSN, schema=schema)
    try:
        with pytest.raises(ValueError, match="audit_store_unavailable"):
            await backend.init()
        assert backend.pool is None and backend._initialized is False
    finally:
        await holder.execute("SELECT pg_advisory_unlock(hashtext($1))", "bilinc_schema_migration:" + schema)
        await holder.close()
    await backend.init()  # nothing was left behind: the same backend opens now
    await close_backend("postgres", backend)


@pytest.mark.asyncio
@needs_postgres
async def test_a_mutation_queued_behind_a_project_purge_opens_the_project_afresh(tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    manager = manager_for("postgres", tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")  # the plane is cached
    lock = await manager._project_mutation_lock(project_id)
    await lock.acquire()
    purge = asyncio.create_task(manager.purge_project(project_id))  # queues first ...
    await asyncio.sleep(0.1)
    commit = asyncio.create_task(manager.commit(project_id, key="k", value="v"))  # ... and this one resolves the cached plane
    await asyncio.sleep(0.1)
    lock.release()

    assert (await purge)["purged"] is True  # the purge closed and dropped that plane
    assert (await commit)["success"] is True  # the commit did not use the closed backend: it opened the project again
    await drop_schemas(manager)
    await manager.close()
