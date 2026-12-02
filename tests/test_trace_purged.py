"""The durable purge ledger (`trace_purged`): one table, shared by every worker of a project.

A purge records the key's digest first, removes the data, then tombstones what is stored. Writers check the table
before they insert and seals check it before they hash. Rows are permanent: a key written again stamps
`rewritten_at`, and from then on only rows older than that stamp are scrubbed, so no in-process memory is needed.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import logging
import os
import time
import uuid
from uuid import uuid4

import pytest

from bilinc.cloud import runtime as runtime_module
from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import TraceRecorder, seal_pending, verify_trace_seal
from bilinc.core.trace import build_recall_event, build_write_event, canonical_event_hash, key_digest, tombstone_marker
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}
KEY = "customer:jane@acme.com:note"


async def open_backend(kind, tmp_path, name="purged.db"):
    if kind == "postgres":
        pytest.importorskip("asyncpg")
        pytest.importorskip("pgvector")
        from bilinc.storage.postgres import PostgresBackend

        backend = PostgresBackend(dsn=DSN, schema=f"bilinc_p_{uuid.uuid4().hex}")
    else:
        backend = SQLiteBackend(str(tmp_path / name))
    await backend.init()
    return backend


async def second_instance(kind, backend):
    """Another worker's backend on the same project store (same schema or file, same salt)."""
    if kind == "postgres":
        from bilinc.storage.postgres import PostgresBackend

        other = PostgresBackend(dsn=DSN, schema=backend.schema)
    else:
        other = SQLiteBackend(str(backend.db_path), trace_scope=backend.trace_scope)
    await other.init()
    assert other.trace_salt == backend.trace_salt
    return other


async def close_backend(kind, backend, *, drop=True):
    if kind == "postgres" and drop:
        async with backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{backend.schema}" CASCADE')
    await backend.close()


async def purged_rows(kind, backend):
    """Everything the ledger holds, as text: every column of every row."""
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT digest, purged_at, rewritten_at FROM trace_purged")
        return [tuple(r) for r in records]
    return [tuple(r) for r in backend._get_conn().execute("SELECT digest, purged_at, rewritten_at FROM trace_purged").fetchall()]


async def stored_text(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT ref_id, payload::text AS payload FROM trace_events")
        return " ".join(f"{r['ref_id']} {r['payload']}" for r in records)
    rows = backend._get_conn().execute("SELECT ref_id, payload FROM trace_events").fetchall()
    return " ".join(f"{r[0]} {r[1]}" for r in rows)


def recall_row(backend, key=KEY, *, at=None, extra="keep"):
    return build_recall_event(
        query="q",
        profile="p",
        results=[{"key": key, "entry_version": "v1", "score": 0.9}, {"key": extra}],
        at=at if at is not None else time.time(),
        attribution=None,
        salt=backend.trace_salt,
    )


def manager_for(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    return ProjectRuntimeManager(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_ledger_stores_digests_only_is_permanent_and_answers_a_batch_in_one_lookup(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    await backend.mark_trace_purged(KEY)
    await backend.mark_trace_purged(KEY)  # idempotent: a repeated purge refreshes the row

    rows = await purged_rows(kind, backend)
    assert [row[0] for row in rows] == [key_digest(salt, KEY)]
    assert KEY not in repr(rows) and "jane" not in repr(rows)
    assert rows[0][2] is None  # the purge is the last word
    wanted = [key_digest(salt, KEY), key_digest(salt, "other")]
    assert await backend.trace_purged_digests(wanted) == {key_digest(salt, KEY): None}
    assert await backend.trace_purged_digests([]) == {}
    assert await backend.trace_purged_digests([key_digest(salt, f"k{i}") for i in range(1500)]) == {}

    before = time.time()
    await backend.mark_trace_rewritten(KEY)  # the key was written again: stamped, never deleted
    [(digest, purged_at, rewritten_at)] = await purged_rows(kind, backend)
    assert digest == key_digest(salt, KEY) and rewritten_at >= before
    assert (await backend.trace_purged_digests(wanted))[key_digest(salt, KEY)] == rewritten_at
    await backend.mark_trace_rewritten(KEY)  # a later write must not move the stamp forward
    assert (await purged_rows(kind, backend))[0][2] == rewritten_at
    await backend.mark_trace_rewritten("never-purged")  # nothing to stamp, and no row is created
    assert len(await purged_rows(kind, backend)) == 1

    await backend.mark_trace_purged(KEY)  # a new purge of the same key is the last word again
    [(_, newer_purged_at, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is None and newer_purged_at >= purged_at
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_trace_lookup_by_name_is_read_only_and_ignores_tombstoned_rows(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    assert await backend.has_trace_key(KEY) is False
    await backend.append_trace_event(recall_row(backend, at=1.0))
    await backend.append_trace_event(
        build_write_event(op="revise", key="customer:jane@acme.com:note:2", entry_version="v1", at=2.0, attribution=TRACE, salt=backend.trace_salt)
    )
    assert await backend.has_trace_key(KEY) is True
    assert await backend.has_trace_key("customer:jane") is False  # exact names only
    assert await backend.has_trace_key(KEY) is True  # looking changed nothing
    await backend.tombstone_trace_key(KEY)
    assert await backend.has_trace_key(KEY) is False
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_writer_scrubs_only_rows_older_than_the_rewrite(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    recorder = TraceRecorder(seal_interval=3600)
    await backend.mark_trace_purged(KEY)
    await backend.mark_trace_rewritten(KEY)
    now = time.time()
    older, newer = recall_row(backend, at=now - 60), recall_row(backend, at=now + 60)

    recorder.record(backend, older)
    recorder.record(backend, newer)
    assert await recorder.drain(backend) is True

    stored = {r["id"]: r for r in await backend.list_trace_events()}
    assert stored[older["id"]]["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)  # a straggler built before
    assert stored[newer["id"]]["payload"]["results"][0]["key"] == KEY  # built after the key came back
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in stored.values())
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_seal_scrubs_only_rows_older_than_the_rewrite_and_still_verifies(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    await backend.mark_trace_purged(KEY)
    await backend.mark_trace_rewritten(KEY)
    now = time.time()
    older, newer = recall_row(backend, at=now - 60), recall_row(backend, at=now + 60)
    await backend.append_trace_events([older, newer])  # stored without any check

    seal_id = await seal_pending(backend)

    stored = {r["id"]: r for r in await backend.list_trace_events()}
    assert stored[older["id"]]["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)
    assert stored[newer["id"]]["payload"]["results"][0]["key"] == KEY
    assert await verify_trace_seal(backend, seal_id) == {"checked": 2, "ok": True, "tombstoned": 1}
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_row_in_flight_in_another_worker_is_tombstoned_before_it_is_inserted(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    other = await second_instance(kind, backend)
    salt = backend.trace_salt
    here, there = TraceRecorder(seal_interval=3600), TraceRecorder(seal_interval=3600)
    straggler = recall_row(backend)  # built before the purge, by the other worker

    assert await here.purge_key(backend, KEY) == 0
    there.record(other, straggler)  # this worker never heard of the purge: only the table tells it
    assert await there.drain(other) is True

    [stored] = await backend.list_trace_events()
    assert [item["key"] for item in stored["payload"]["results"]] == [tombstone_marker(salt, KEY), "keep"]
    assert stored["payload"]["results"][0]["purged"] is True
    assert KEY not in await stored_text(kind, backend)
    assert canonical_event_hash(stored, salt) == stored["event_hash"]
    await here.close()
    await there.close()
    await close_backend(kind, other, drop=False)
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_write_event_for_a_purged_key_is_stored_tombstoned_with_its_ref_id(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    recorder = TraceRecorder(seal_interval=3600)
    await recorder.purge_key(backend, KEY)
    late = build_write_event(op="revise", key=KEY, entry_version="v9", at=time.time(), attribution=TRACE, salt=salt)

    recorder.record(backend, late)
    await recorder.drain(backend)

    [stored] = await backend.list_trace_events()
    assert stored["payload"]["key"] == tombstone_marker(salt, KEY) and stored["payload"]["purged"] is True
    assert stored["ref_id"] == tombstone_marker(salt, KEY)
    assert canonical_event_hash(stored, salt) == stored["event_hash"]
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_ledger_lookup_drops_the_batch_instead_of_storing_names(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)

    async def broken(digests):
        raise RuntimeError("store hiccup")

    backend.trace_purged_digests = broken
    recorder = TraceRecorder(seal_interval=3600)
    recorder.record(backend, recall_row(backend))
    assert await recorder.drain(backend) is True

    assert await backend.list_trace_events() == []  # privacy first: no check, no row
    assert recorder.drop_total == 1
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_seal_tombstones_unsealed_rows_that_name_a_purged_key_before_hashing(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    clean = recall_row(backend, "fine", at=1.0)
    leaked = recall_row(backend, KEY, at=2.0)
    written = build_write_event(op="revise", key=KEY, entry_version="v1", at=3.0, attribution=TRACE, salt=salt)
    await backend.append_trace_events([clean, leaked, written])  # another worker's rows, stored without the check
    await backend.mark_trace_purged(KEY)

    seal_id = await seal_pending(backend)

    assert KEY not in await stored_text(kind, backend)
    stored = {r["id"]: r for r in await backend.list_trace_events()}
    assert stored[clean["id"]]["payload"] == clean["payload"]  # rows that never named it are untouched
    assert stored[leaked["id"]]["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)
    assert stored[written["id"]]["ref_id"] == tombstone_marker(salt, KEY)
    check = await verify_trace_seal(backend, seal_id)
    assert check == {"checked": 3, "ok": True, "tombstoned": 2}
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_ledger_lookup_fails_the_seal_and_leaves_the_rows_unsealed(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    await backend.append_trace_event(recall_row(backend))

    async def broken(digests):
        raise RuntimeError("store hiccup")

    backend.trace_purged_digests = broken
    recorder = TraceRecorder(seal_interval=3600)
    assert await recorder.seal(backend) is None
    assert recorder.seal_failure_total == 1
    assert len(await backend.list_trace_events(unsealed_only=True)) == 1
    await recorder.close()
    await close_backend(kind, backend)


async def seeded(kind, tmp_path, monkeypatch):
    """A project whose KEY has a commit, a revise (write event) and a recall (recall row) behind it, all stored, none sealed."""
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note about the customer")
    await manager.revise(project_id, key=KEY, value="private note, revised", trace=TRACE)
    await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    return manager, project_id, plane, plane.backend


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_purge_of_an_unknown_key_leaves_no_ledger_row(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    backend = (await manager.get_plane(project_id)).backend

    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.forget(project_id, key="no-such-key", reason="erasure request", purge=True, trace=TRACE)

    assert await purged_rows(kind, backend) == []  # a rejected request must not grow the permanent ledger
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_tombstone_leaves_the_data_removed_and_a_retry_finishes_it(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt
    real = backend.tombstone_trace_digest
    calls = []

    async def failing_once(digest, before=None):
        calls.append(digest)
        if len(calls) == 1:
            raise RuntimeError("store hiccup")
        return await real(digest, before=before)

    monkeypatch.setattr(backend, "tombstone_trace_digest", failing_once)

    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    # the data is already gone; the ledger guarantees writers and seals scrub whatever is left
    assert await backend.load(KEY) is None
    assert [row[0] for row in await purged_rows(kind, backend)] == [key_digest(salt, KEY)]
    assert (await purged_rows(kind, backend))[0][2] is None

    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert retry["success"] is True and retry["removed"] is False
    assert retry["purged"]["trace_events"] >= 3  # revise, the recall and the first purge's own event
    assert "trace_pending" not in retry["purged"]
    assert KEY not in await stored_text(kind, backend)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_busy_trace_lane_answers_trace_cleanup_incomplete_and_the_retry_finishes(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    monkeypatch.setattr(runtime_module, "TRACE_DRAIN_TIMEOUT", 0.05)
    lane = manager.trace_recorder._state(backend).sem
    await lane.acquire()  # a long seal holds the trace lane

    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert await backend.load(KEY) is None  # removed already, and the answer says the cleanup is unfinished
    assert (await purged_rows(kind, backend))[0][2] is None  # the purge stays the last word
    lane.release()
    assert await manager.trace_recorder.drain(backend) is True

    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert retry["success"] is True
    assert KEY not in await stored_text(kind, backend)
    assert not lane.locked()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_removal_that_fails_on_a_live_key_leaves_no_ledger_row_and_every_row_keeps_its_name(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt

    async def broken(name):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "forget", broken)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert await backend.load(KEY) is not None  # nothing was removed
    assert await purged_rows(kind, backend) == []  # the key lives on: the purge never happened

    await manager.revise(project_id, key=KEY, value="still here", trace=TRACE)
    await manager.recall(project_id, query="still here", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)
    seal_id = await manager.trace_recorder.seal(backend)

    rows = await backend.list_trace_events()
    named = [r for r in rows if r["kind"] == "write" and r["payload"].get("key") == KEY]
    assert len(named) == 2 and not any(r["payload"].get("purged") for r in named)  # the seeded revise and the new one
    assert all(any(item["key"] == KEY for item in r["payload"]["results"]) for r in rows if r["kind"] == "recall")
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in rows)
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_removal_that_fails_after_the_key_is_gone_keeps_the_purge_in_force(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)

    async def broken(name):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(backend, "purge_memory_event_payloads", broken)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await backend.load(KEY) is None
    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is None  # the key is gone: its stragglers are still scrubbed
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_straggler_built_before_the_key_came_back_is_still_scrubbed(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    straggler = recall_row(backend, at=time.time())  # a recall that read the key before the purge, still in flight

    await manager.commit(project_id, key=KEY, value="a brand new note")  # the same name, new data
    manager.trace_recorder.record(backend, straggler)
    await manager.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)

    stored = {r["id"]: r for r in await backend.list_trace_events()}
    assert stored[straggler["id"]]["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)
    fresh = [r for r in stored.values() if r["kind"] == "recall" and r["at"] > stored[straggler["id"]]["at"] and r["id"] != straggler["id"]]
    assert any(item["key"] == KEY for r in fresh for item in r["payload"]["results"])  # new rows keep the name
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_purge_event_still_queued_when_the_purge_gives_up_is_scrubbed_after_an_immediate_recommit(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt
    monkeypatch.setattr(runtime_module, "TRACE_DRAIN_TIMEOUT", 0.05)
    lane = manager.trace_recorder._state(backend).sem
    await lane.acquire()
    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)  # its own event is queued

    await manager.commit(project_id, key=KEY, value="a brand new note")  # the key is back before the event lands
    await manager.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
    lane.release()
    assert await manager.trace_recorder.drain(backend) is True

    marker = tombstone_marker(salt, KEY)
    writes = [r for r in await backend.list_trace_events() if r["kind"] == "write"]
    assert "purge" in [r["payload"]["op"] for r in writes if r["payload"].get("key") == marker]  # the straggler: scrubbed
    assert not any(r["payload"]["op"] == "purge" and r["payload"].get("key") == KEY for r in writes)

    seal_id = await manager.trace_recorder.seal(backend)  # the unfinished cleanup is finished by the next seal
    writes = [r for r in await backend.list_trace_events() if r["kind"] == "write"]
    assert [r["payload"]["op"] for r in writes if r["payload"].get("key") == KEY] == ["revise"]  # only the new life's
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_key_written_again_stamps_the_ledger_and_keeps_its_name_in_new_rows(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is None

    await manager.commit(project_id, key=KEY, value="a brand new note")  # the same name, new data
    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is not None  # stamped, the row stays
    await manager.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)
    await manager.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
    await manager.confirm(project_id, key=KEY, trace=TRACE)
    await manager.trace_recorder.drain(backend)

    rows = await backend.list_trace_events()
    marker = tombstone_marker(salt, KEY)
    new_writes = [r for r in rows if r["kind"] == "write" and r["payload"].get("key") == KEY]
    assert {r["payload"]["op"] for r in new_writes} == {"revise", "confirm"}
    assert not any(r["payload"].get("purged") for r in new_writes)
    old = [r for r in rows if r["kind"] == "write" and r["payload"].get("key") == marker]
    assert len(old) == 2  # the first revise and the purge's own event stay tombstoned
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in rows)

    await manager.forget(project_id, key=KEY, reason="again", purge=True, trace=TRACE)  # a second purge scrubs it all
    assert (await purged_rows(kind, backend))[0][2] is None
    assert KEY not in await stored_text(kind, backend)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_confirm_and_revise_stamp_the_ledger_after_they_write(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note")
    backend = (await manager.get_plane(project_id)).backend
    await backend.mark_trace_purged(KEY)  # as if a purge on another worker had just been recorded

    await manager.confirm(project_id, key=KEY, trace=TRACE)
    [(_, _, stamped)] = await purged_rows(kind, backend)
    assert stamped is not None

    await backend.mark_trace_purged(KEY)
    await manager.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    [(_, _, stamped)] = await purged_rows(kind, backend)
    assert stamped is not None
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_write_that_fails_leaves_the_ledger_alone(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    await backend.mark_trace_purged(KEY)

    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.revise(project_id, key=KEY, value="x", trace=TRACE)
    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.confirm(project_id, key=KEY, trace=TRACE)

    async def failing(**kwargs):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "commit_with_agm_async", failing)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.commit(project_id, key=KEY, value="x")

    [(_, _, stamped)] = await purged_rows(kind, backend)
    assert stamped is None  # nothing was written, so the protection stays whole
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_ledger_error_after_a_successful_write_is_counted_and_never_fails_the_write(kind, tmp_path, monkeypatch, caplog):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend = (await manager.get_plane(project_id)).backend

    async def broken(key):
        raise RuntimeError("DETAIL " + key)

    monkeypatch.setattr(backend, "mark_trace_rewritten", broken)
    with caplog.at_level(logging.DEBUG, logger="bilinc.cloud.runtime"):
        committed = await manager.commit(project_id, key=KEY, value="private note")
        revised = await manager.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
        confirmed = await manager.confirm(project_id, key=KEY, trace=TRACE)

    assert committed["success"] and revised["success"] and confirmed["success"]
    assert manager.trace_recorder.ledger_failure_total == 3
    messages = " ".join(r.getMessage() for r in caplog.records if r.name == "bilinc.cloud.runtime")
    assert "RuntimeError" in messages and "DETAIL" not in messages and "jane" not in messages
    assert all(r.exc_info is None for r in caplog.records if r.name == "bilinc.cloud.runtime")
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_purged_trace_events_counts_the_tombstoned_rows_plus_the_purge_event(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)  # revise + recall name the key

    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert result["purged"]["trace_events"] == 3  # the revise row, the recall row, and the purge's own stored event
    assert not any(row["payload"].get("key") == KEY for row in await backend.list_trace_events() if row["kind"] == "write")
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_backend_without_the_ledger_refuses_the_purge_before_removing_anything(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    monkeypatch.setattr(type(backend), "mark_trace_rewritten", None)

    with pytest.raises(ValueError, match="purge_unsupported"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert await backend.load(KEY) is not None
    assert await purged_rows(kind, backend) == []
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_after_a_purge_the_ledger_holds_no_key_names_and_every_seal_verifies(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note about the customer")
    await manager.commit(project_id, key="refund.limit", value="$25 per customer")
    await manager.revise(project_id, key=KEY, value="private note, revised", trace=TRACE)
    await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    backend = (await manager.get_plane(project_id)).backend
    first_seal = await manager.trace_recorder.seal(backend)

    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    await manager.recall(project_id, query="refund limit", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)
    second_seal = await manager.trace_recorder.seal(backend)

    assert KEY not in repr(await purged_rows(kind, backend)) and "jane" not in repr(await purged_rows(kind, backend))
    assert KEY not in await stored_text(kind, backend)
    for seal_id in (first_seal, second_seal):
        assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    assert await backend.list_trace_events(unsealed_only=True) == []
    await manager.close()


def test_the_purge_errors_are_public_with_a_status():
    from bilinc.cloud.service import _ERROR_STATUS, _PUBLIC_RUNTIME_ERRORS

    assert {"trace_cleanup_incomplete", "purge_unsupported"} <= _PUBLIC_RUNTIME_ERRORS
    assert _ERROR_STATUS["trace_cleanup_incomplete"] == 503  # retryable: the data is gone, a repeat finishes the tombstone
    assert _ERROR_STATUS["purge_unsupported"] == 501


# --- the purge sweep: a durable completion flag (`cleaned_at`) and a background sweep that finishes what a 503 left ---


async def cleaned_at_of(kind, backend):
    """`{digest: cleaned_at}` for every ledger row."""
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT digest, cleaned_at FROM trace_purged")
        return {r["digest"]: r["cleaned_at"] for r in records}
    return {r[0]: r[1] for r in backend._get_conn().execute("SELECT digest, cleaned_at FROM trace_purged").fetchall()}


async def digest_columns(kind, backend):
    """Every value of the two derived digest columns of every trace row, as text."""
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT key_digest, result_key_digests::text AS result_key_digests FROM trace_events")
        return " ".join(f"{r['key_digest']} {r['result_key_digests']}" for r in records)
    rows = backend._get_conn().execute("SELECT key_digest, result_key_digests FROM trace_events").fetchall()
    return " ".join(f"{r[0]} {r[1]}" for r in rows)


def names_key(row, key=KEY):
    return key in repr(row["payload"]) or key in str(row["ref_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_cleaned_at_is_null_until_the_tombstone_finished_and_a_new_purge_clears_it(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    digest = key_digest(backend.trace_salt, KEY)

    await backend.mark_trace_purged(KEY)
    assert await cleaned_at_of(kind, backend) == {digest: None}  # marked, not finished

    before = time.time()
    await recorder.finish_purge(backend, KEY)
    cleaned = (await cleaned_at_of(kind, backend))[digest]
    assert cleaned is not None and cleaned >= before

    await backend.mark_trace_purged(KEY)  # a new purge is unfinished again
    assert await cleaned_at_of(kind, backend) == {digest: None}
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_digest_columns_hold_digests_only_and_a_tombstone_clears_them(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    await backend.append_trace_events(
        [
            recall_row(backend, at=1.0),
            build_write_event(op="revise", key=KEY, entry_version="v1", at=2.0, attribution=TRACE, salt=salt),
        ]
    )

    text = await digest_columns(kind, backend)
    assert key_digest(salt, KEY) in text and key_digest(salt, "keep") in text
    assert KEY not in text and "jane" not in text and "keep" not in text.replace(key_digest(salt, "keep"), "")

    await backend.tombstone_trace_digest(key_digest(salt, KEY))

    text = await digest_columns(kind, backend)
    assert key_digest(salt, KEY) not in text  # nothing names it any more
    assert key_digest(salt, "keep") in text  # the other result keeps its digest, in its position
    assert await backend.has_trace_key(KEY) is False
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_503_purge_then_an_immediate_recommit_is_finished_by_the_next_seal_round(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt
    recorder = manager.trace_recorder
    recorder.purge_sweep_grace = 0.0  # this test is about the sweep itself, not its grace window
    pre_seal = await recorder.seal(backend)  # the pre-purge rows are SEALED and still name the key
    assert any(names_key(r) for r in await backend.list_trace_events(sealed_by=pre_seal))
    real = backend.tombstone_trace_digest
    calls = []

    async def failing_once(digest, before=None):
        calls.append(digest)
        if len(calls) == 1:
            raise RuntimeError("store hiccup")
        return await real(digest, before=before)

    monkeypatch.setattr(backend, "tombstone_trace_digest", failing_once)

    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is None
    await manager.commit(project_id, key=KEY, value="a new, unrelated note")  # re-created at once
    await manager.revise(project_id, key=KEY, value="a new, unrelated note v2", trace=TRACE)
    await manager.recall(project_id, query="unrelated note", profile="balanced", trace=TRACE)
    await recorder.drain(backend)
    [(_, _, rewritten_at, _)] = [tuple(r) for r in await ledger_full(kind, backend)]
    assert rewritten_at is not None

    post_seal = await recorder.seal(backend)  # the next seal round runs the sweep first

    rows = await backend.list_trace_events()
    old, new = [r for r in rows if r["at"] < rewritten_at], [r for r in rows if r["at"] > rewritten_at]
    assert old and not any(names_key(r) for r in old), "no pre-purge row, sealed or not, names the key"
    assert any(names_key(r) for r in new), "rows built after the re-commit keep the name"
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in rows)
    for seal_id in (pre_seal, post_seal):
        assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    assert (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is not None
    assert recorder.purge_sweep_failure_total == 0
    assert await backend.load(KEY) is not None  # the re-created key itself is untouched
    await manager.close()


async def ledger_full(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            return await conn.fetch("SELECT digest, purged_at, rewritten_at, cleaned_at FROM trace_purged")
    return backend._get_conn().execute("SELECT digest, purged_at, rewritten_at, cleaned_at FROM trace_purged").fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_new_process_finishes_an_unfinished_purge_in_its_first_seal_round(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    sealer = TraceRecorder(seal_interval=3600, purge_sweep_grace=0.0)
    await backend.append_trace_events(
        [
            recall_row(backend, at=1.0),
            build_write_event(op="revise", key=KEY, entry_version="v1", at=2.0, attribution=TRACE, salt=salt),
        ]
    )
    seal_id = await sealer.seal(backend)
    await backend.mark_trace_purged(KEY)  # the process died here: marked, never tombstoned
    assert KEY in await stored_text(kind, backend)

    other = await second_instance(kind, backend)  # the restarted process
    fresh = TraceRecorder(seal_interval=3600, purge_sweep_grace=0.0)
    await fresh.seal(other)

    assert KEY not in await stored_text(kind, backend)
    assert (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is not None
    assert (await verify_trace_seal(backend, seal_id)) == {"checked": 2, "ok": True, "tombstoned": 2}
    assert fresh.purge_sweep_failure_total == 0
    await sealer.close()
    await fresh.close()
    await close_backend(kind, other, drop=False)
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_sweep_item_is_counted_and_retried_in_the_next_round(kind, tmp_path, monkeypatch):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    recorder = TraceRecorder(seal_interval=3600, purge_sweep_grace=0.0)
    await backend.append_trace_event(recall_row(backend, at=1.0))
    await backend.mark_trace_purged(KEY)
    real = backend.tombstone_trace_digest
    calls = []

    async def failing_once(digest, before=None):
        calls.append(digest)
        if len(calls) == 1:
            raise RuntimeError("store hiccup")
        return await real(digest, before=before)

    monkeypatch.setattr(backend, "tombstone_trace_digest", failing_once)

    await recorder.seal(backend)
    assert recorder.purge_sweep_failure_total == 1 and recorder.seal_failure_total == 0
    assert (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is None

    await recorder.seal(backend)
    assert recorder.purge_sweep_failure_total == 1
    assert (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is not None
    assert KEY not in await stored_text(kind, backend)
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_one_sweep_round_takes_at_most_a_bounded_number_of_ledger_rows(kind, tmp_path):
    from bilinc.cloud import trace_log

    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600, purge_sweep_grace=0.0)
    count = trace_log.PURGE_SWEEP_LIMIT + 5
    for index in range(count):
        await backend.mark_trace_purged(f"key-{index}")

    await recorder.seal(backend)
    pending = [d for d, c in (await cleaned_at_of(kind, backend)).items() if c is None]
    assert len(pending) == 5  # the rest wait for the next round

    await recorder.seal(backend)
    assert all(c is not None for c in (await cleaned_at_of(kind, backend)).values())
    await recorder.close()
    await close_backend(kind, backend)


# --- review round: one deadline, a scrubbed recall log, a sweep that starts on its own ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_finish_purge_spends_one_deadline_on_the_drain_and_the_lane(kind, tmp_path, monkeypatch):
    from bilinc.cloud import trace_log

    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    lane = recorder._state(backend).sem
    await lane.acquire()
    recorder.record(backend, recall_row(backend, "fine"))  # queued: the writer waits for the held lane
    waited = []
    real = trace_log._acquire

    async def spy(sem, timeout):
        waited.append(timeout)
        return await real(sem, timeout)

    monkeypatch.setattr(trace_log, "_acquire", spy)
    monkeypatch.setattr(trace_log, "FINISH_PURGE_LANE_MIN_WAIT", 0.05)
    started = time.monotonic()

    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await recorder.finish_purge(backend, KEY, timeout=0.3)

    assert time.monotonic() - started < 0.5  # one budget plus the small guaranteed lane wait, not two budgets
    assert waited and waited[0] == pytest.approx(0.05)  # the drain spent the budget: only the guaranteed minimum is left
    lane.release()
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_recall_log_hides_the_name_of_a_key_whose_purge_is_pending(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)

    async def failing(digest, before=None):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(backend, "tombstone_trace_digest", failing)
    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert any(names_key(r) for r in await backend.list_trace_events())  # still stored: the cleanup is pending

    log = await manager.recall_log(project_id)

    assert KEY not in repr(log) and "jane" not in repr(log)
    items = [item for entry in log["recalls"] for item in entry["results"]]
    assert any(item["purged"] is True and item["key"] is None for item in items)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_recall_log_still_shows_a_key_written_again_after_its_purge(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    await manager.commit(project_id, key=KEY, value="a brand new note")
    await manager.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)

    log = await manager.recall_log(project_id)

    names = [item["key"] for entry in log["recalls"] for item in entry["results"] if not item["purged"]]
    assert KEY in names  # the newest recall came after the stamp and keeps the name
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_opening_a_store_with_a_pending_purge_starts_the_sweep_without_any_write(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    await backend.append_trace_events(
        [
            recall_row(backend, at=1.0),
            build_write_event(op="revise", key=KEY, entry_version="v1", at=2.0, attribution=TRACE, salt=salt),
        ]
    )
    await backend.mark_trace_purged(KEY)  # the process died here: marked, never tombstoned

    async def at_once(_seconds):
        await asyncio.sleep(0)

    restarted = TraceRecorder(seal_interval=3600, purge_sweep_grace=0.0, sleep=at_once)
    await restarted.attach(backend)  # the store is opened; nothing is ever written to it
    for _ in range(200):
        if (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is not None:
            break
        await asyncio.sleep(0.01)

    assert (await cleaned_at_of(kind, backend))[key_digest(salt, KEY)] is not None
    assert KEY not in await stored_text(kind, backend)
    await restarted.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_sweep_carries_on_until_more_than_one_rounds_worth_of_pending_purges_are_done(kind, tmp_path):
    from bilinc.cloud import trace_log

    backend = await open_backend(kind, tmp_path)
    count = trace_log.PURGE_SWEEP_LIMIT + 5
    for index in range(count):
        await backend.mark_trace_purged(f"key-{index}")

    async def at_once(_seconds):
        await asyncio.sleep(0)

    restarted = TraceRecorder(seal_interval=3600, purge_sweep_grace=0.0, sleep=at_once)
    await restarted.attach(backend)
    for _ in range(300):
        if not await backend.trace_purge_rows(pending_only=True, limit=1):
            break
        await asyncio.sleep(0.01)

    assert await backend.trace_purge_rows(pending_only=True) == []  # no write ever arrived, and the backlog still cleared
    await restarted.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_opening_a_clean_store_starts_nothing(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    await backend.mark_trace_purged(KEY)
    recorder = TraceRecorder(seal_interval=3600)
    await recorder.finish_purge(backend, KEY)  # done: nothing pending
    recorder2 = TraceRecorder(seal_interval=3600)

    await recorder2.attach(backend)

    assert recorder2._seals == {}  # no seal state, no timer for a store with nothing to sweep
    await recorder.close()
    await recorder2.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failing_ledger_read_never_fails_opening_a_store(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)

    async def broken(**kwargs):
        raise RuntimeError("store hiccup")

    backend.trace_purge_rows = broken
    recorder = TraceRecorder(seal_interval=3600)

    await recorder.attach(backend)  # logs, never raises

    assert recorder._seals == {}
    await recorder.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
async def test_the_manager_arms_the_sweep_when_it_opens_a_project_with_a_pending_purge(tmp_path):
    project_id = str(uuid4())
    first = ProjectRuntimeManager(tmp_path)
    await first.commit(project_id, key=KEY, value="private note")
    await first.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await first.trace_recorder.drain()
    await first.close()
    from bilinc.storage.postgres_tenancy import project_schema

    offline = SQLiteBackend(str(first.db_path(project_id)), trace_scope=project_schema(project_id))
    await offline.init()
    await offline.mark_trace_purged(KEY)  # the process died after marking a purge: never tombstoned
    await offline.close()

    second = ProjectRuntimeManager(tmp_path)  # a restart
    plane = await second.get_plane(project_id)

    state = second.trace_recorder._seals.get(id(plane.backend))
    assert state is not None and state.timer is not None  # armed on open, with no write
    await second.close()


# --- review round: the forget flow (race with a commit, retry after the evidence is gone, failed removal, counts) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_commit_on_another_worker_during_the_removal_does_not_leave_the_purge_events_name(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = await second_instance(kind, backend)
    real = plane.forget

    async def racing(name):
        await other.mark_trace_rewritten(name)  # another worker committed the key right after the purge was marked
        return await real(name)

    monkeypatch.setattr(plane, "forget", racing)

    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert KEY not in await stored_text(kind, backend)  # including the purge's own event, built after that commit
    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is None  # the purge is the last word again
    assert result["purged"]["trace_events"] == 3
    assert (await cleaned_at_of(kind, backend))[key_digest(backend.trace_salt, KEY)] is not None
    await close_backend(kind, other, drop=False)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_reassert_after_the_removal_answers_cleanup_incomplete_and_the_retry_finishes(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real = backend.mark_trace_purged
    calls = []

    async def second_call_fails(key):
        calls.append(key)
        if len(calls) == 2:
            raise RuntimeError("store hiccup")
        return await real(key)

    monkeypatch.setattr(backend, "mark_trace_purged", second_call_fails)
    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert await backend.load(KEY) is None

    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert retry["success"] is True
    assert KEY not in await stored_text(kind, backend)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_retry_after_a_503_succeeds_once_no_stored_row_names_the_key_any_more(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real = backend.tombstone_trace_digest
    failing = {"on": True}

    async def hiccup(digest, before=None):
        if failing["on"]:
            raise RuntimeError("store hiccup")
        return await real(digest, before=before)

    monkeypatch.setattr(backend, "tombstone_trace_digest", hiccup)
    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    failing["on"] = False
    await manager.trace_recorder.seal(backend)  # the background sweep finishes the tombstone on its own
    assert not any(names_key(r) for r in await backend.list_trace_events())
    assert await backend.has_trace_key(KEY) is False and await backend.load(KEY) is None

    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert retry["success"] is True and retry["removed"] is False  # not memory_not_found: its ledger row is evidence
    assert KEY not in await stored_text(kind, backend)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_key_the_ledger_never_saw_is_still_unknown(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.forget(project_id, key="some-other-key", reason="erasure request", purge=True, trace=TRACE)

    assert len(await purged_rows(kind, backend)) == 1
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_purge_of_a_live_key_leaves_its_rows_alone_after_a_seal_round(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    salt = backend.trace_salt
    live = [
        build_write_event(op="revise", key=KEY, entry_version=f"v{i}", at=time.time() + i / 1000, attribution=TRACE, salt=salt)
        for i in range(100)
    ]
    await backend.append_trace_events(live)

    async def broken(name):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "forget", broken)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    await manager.trace_recorder.seal(backend)  # its sweep must find nothing to tombstone

    stored = {r["id"]: r for r in await backend.list_trace_events()}
    assert all(stored[row["id"]]["payload"]["key"] == KEY and not stored[row["id"]]["payload"].get("purged") for row in live)
    assert any(names_key(r) for r in stored.values() if r["kind"] == "recall")
    assert await purged_rows(kind, backend) == []
    assert await backend.load(KEY) is not None
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_purge_of_a_live_key_restores_the_ledger_row_that_was_there_before(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    await manager.forget(project_id, key=KEY, reason="first purge", purge=True, trace=TRACE)
    await manager.commit(project_id, key=KEY, value="a brand new note")  # the key came back: stamped
    before = [tuple(r) for r in await ledger_full(kind, backend)]
    assert before[0][2] is not None and before[0][3] is not None

    async def broken(name):
        raise RuntimeError("store hiccup")

    monkeypatch.setattr(plane, "forget", broken)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="second purge", purge=True, trace=TRACE)

    assert [tuple(r) for r in await ledger_full(kind, backend)] == before  # exactly as it was
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_restore_never_undoes_a_newer_purge(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    digest = key_digest(backend.trace_salt, KEY)
    ours = await backend.mark_trace_purged(KEY)
    await backend.mark_trace_purged(KEY)  # another worker purged it again meanwhile

    assert await backend.restore_trace_purged(digest, None, ours) is False

    assert [row[0] for row in await purged_rows(kind, backend)] == [digest]
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_purged_trace_events_does_not_count_a_purge_event_the_store_refused(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real_one, real_many = backend.append_trace_event, backend.append_trace_events

    def is_purge(row):
        return row["kind"] == "write" and row["payload"].get("op") == "purge"

    async def one(row):
        if is_purge(row):
            raise RuntimeError("store hiccup")
        return await real_one(row)

    async def many(rows):
        if any(is_purge(row) for row in rows):
            raise RuntimeError("store hiccup")
        return await real_many(rows)

    monkeypatch.setattr(backend, "append_trace_event", one)
    monkeypatch.setattr(backend, "append_trace_events", many)

    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert manager.trace_recorder.drop_total >= 1
    assert result["purged"]["trace_events"] == 2  # the revise row and the recall row; the purge event never landed
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_row_naming_the_key_in_both_slots_is_counted_once(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    both = recall_row(backend, at=1.0)
    both["payload"]["key"] = KEY  # one row that names the key twice: as its own key and as a result
    await backend.append_trace_events([both])

    assert await backend.tombstone_trace_digest(key_digest(salt, KEY)) == 1
    assert KEY not in await stored_text(kind, backend)
    await close_backend(kind, backend)


# --- review round 3: a key created again during the purge, failed-purge settling, the sweep's grace window ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_key_created_again_after_the_removal_keeps_its_name_and_only_old_rows_are_tombstoned(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = manager_for(kind, tmp_path, monkeypatch)  # another worker on the same project store
    real = manager._purge_key

    async def reborn(plane_, key, reason, files):
        out = await real(plane_, key, reason, files)
        # the other worker creates the key between the removal and the purge's ledger re-assert
        await other.commit(project_id, key=KEY, value="a brand new note")
        await other.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
        await other.trace_recorder.drain()
        return out

    monkeypatch.setattr(manager, "_purge_key", reborn)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    await manager.trace_recorder.drain(backend)

    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is not None  # the re-assert did not clear the stamp: the new life is not purged
    rows = await backend.list_trace_events()
    named = [r for r in rows if names_key(r)]
    assert [(r["kind"], r["payload"].get("op")) for r in named] == [("write", "revise")]  # only the new life's row
    assert not any(r["payload"].get("purged") for r in named)
    assert (await cleaned_at_of(kind, backend))[key_digest(backend.trace_salt, KEY)] is not None
    await other.close()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_key_created_again_without_a_stamp_gets_one_from_the_purge(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    other = manager_for(kind, tmp_path, monkeypatch)
    real = manager._purge_key

    async def reborn(plane_, key, reason, files):
        out = await real(plane_, key, reason, files)

        async def lost_stamp(name):
            return 0  # the other worker's best-effort ledger stamp is lost

        other_backend = (await other.get_plane(project_id)).backend
        monkeypatch.setattr(other_backend, "mark_trace_rewritten", lost_stamp)
        await other.commit(project_id, key=KEY, value="a brand new note")
        return out

    monkeypatch.setattr(manager, "_purge_key", reborn)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is not None  # stamped by the purge itself, so rows built from now on keep the name
    await manager.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
    await manager.trace_recorder.drain(backend)
    assert [r["payload"].get("op") for r in await backend.list_trace_events() if names_key(r)] == ["revise"]
    await other.close()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_purge_whose_key_was_created_again_keeps_the_ledger_and_the_sweep_spares_the_new_life(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    manager.trace_recorder.purge_sweep_grace = 0.0
    other = manager_for(kind, tmp_path, monkeypatch)
    real = manager._purge_key

    async def reborn_then_fail(plane_, key, reason, files):
        await real(plane_, key, reason, files)  # the removal happened ...
        await other.commit(project_id, key=KEY, value="a brand new note")  # ... the key came back (another worker) ...
        await other.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
        await other.trace_recorder.drain()
        raise RuntimeError("store hiccup")  # ... and the purge call failed afterwards

    monkeypatch.setattr(manager, "_purge_key", reborn_then_fail)
    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert await backend.load(KEY) is not None
    [(_, _, rewritten_at, cleaned_at)] = [tuple(r) for r in await ledger_full(kind, backend)]
    assert rewritten_at is not None and cleaned_at is None  # the purge stays in force, stamped, still to be finished

    await manager.trace_recorder.drain(backend)
    await manager.trace_recorder.seal(backend)  # the sweep finishes the pre-purge rows

    named = [r for r in await backend.list_trace_events() if names_key(r)]
    assert [(r["kind"], r["payload"].get("op")) for r in named] == [("write", "revise")]
    assert (await cleaned_at_of(kind, backend))[key_digest(backend.trace_salt, KEY)] is not None
    await other.close()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_settling_a_failed_purge_restores_only_when_nothing_was_removed(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    mark = await manager.trace_recorder.mark_purge(backend, KEY)

    await manager._settle_failed_purge(plane, KEY, mark, removal_done=True)  # removed, key alive again: the row stays
    [(_, _, rewritten_at)] = await purged_rows(kind, backend)
    assert rewritten_at is not None

    mark = await manager.trace_recorder.mark_purge(backend, KEY)
    await manager._settle_failed_purge(plane, KEY, mark, removal_done=False)  # nothing removed, key alive: undone
    assert [tuple(r) for r in await ledger_full(kind, backend)][0][2] is not None  # back to the stamped row it was

    await manager.forget(project_id, key=KEY, reason="gone", purge=False, trace=TRACE)
    mark = await manager.trace_recorder.mark_purge(backend, KEY)
    await manager._settle_failed_purge(plane, KEY, mark, removal_done=False)  # key gone (the removal raised late): kept
    [(_, purged_at, rewritten_at)] = await purged_rows(kind, backend)
    assert purged_at == mark.purged_at and rewritten_at is None
    await manager.close()


class FakeClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


async def only_row(backend):
    [row] = await backend.list_trace_events()
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_sweep_leaves_a_ledger_row_alone_until_its_purge_cannot_be_in_flight_any_more(kind, tmp_path):
    from bilinc.cloud.trace_log import TRACE_PURGE_SWEEP_GRACE

    backend = await open_backend(kind, tmp_path)
    clock = FakeClock(time.time())
    recorder = TraceRecorder(seal_interval=3600, clock=clock)
    row = recall_row(backend)
    await backend.append_trace_events([row])
    await recorder.seal(backend)  # sealed already: only the sweep can touch it from here
    mark = await recorder.mark_purge(backend, KEY)  # a purge whose request is in flight

    clock.now = mark.purged_at + 1
    assert await recorder._sweep_purges(backend) is True  # still pending, and says so (the next round looks again)
    assert names_key(await only_row(backend))  # a seal round in that window did not tombstone the live key's row

    await recorder.restore_purge(backend, mark)  # the purge failed with the key alive: undone
    clock.now = mark.purged_at + TRACE_PURGE_SWEEP_GRACE + 1
    assert await recorder._sweep_purges(backend) is False
    assert names_key(await only_row(backend))  # nothing left in the ledger: the key's history stays

    mark = await recorder.mark_purge(backend, KEY)  # a purge that really happened
    clock.now = mark.purged_at + TRACE_PURGE_SWEEP_GRACE + 1
    await recorder._sweep_purges(backend)
    assert not names_key(await only_row(backend))
    assert (await cleaned_at_of(kind, backend))[mark.digest] is not None
    await recorder.close()
    await close_backend(kind, backend)


def test_the_sweep_grace_is_longer_than_the_purge_request_deadline():
    from bilinc.cloud import trace_log

    assert trace_log.TRACE_PURGE_SWEEP_GRACE > 2 * trace_log.PURGE_REQUEST_DEADLINE
    assert trace_log.PURGE_REQUEST_DEADLINE > trace_log.DRAIN_TIMEOUT
    assert trace_log.TraceRecorder().purge_sweep_grace == trace_log.TRACE_PURGE_SWEEP_GRACE


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_drain_that_used_the_whole_budget_still_gets_a_tombstone_attempt_on_a_free_lane(kind, tmp_path, monkeypatch):
    backend = await open_backend(kind, tmp_path)
    recorder = TraceRecorder(seal_interval=3600)
    await backend.append_trace_events([recall_row(backend)])
    await recorder.mark_purge(backend, KEY)

    async def slow_drain(*args, timeout=None, **kwargs):
        await asyncio.sleep(timeout or 0)  # spends the whole budget and gives up
        return False

    real_drain = recorder.drain
    monkeypatch.setattr(recorder, "drain", slow_drain)
    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await recorder.finish_purge(backend, KEY, timeout=0.05)
    monkeypatch.setattr(recorder, "drain", real_drain)  # the real one again for close()

    assert not names_key(await only_row(backend))  # the lane was free: the rows were tombstoned in this very call
    assert (await cleaned_at_of(kind, backend))[key_digest(backend.trace_salt, KEY)] is not None
    await recorder.close()
    await close_backend(kind, backend)
