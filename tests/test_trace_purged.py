"""The durable purge ledger (`trace_purged`): one table, shared by every worker of a project.

A purge records the key's digest first, then tombstones what is stored. Writers check the table before they insert,
seals check it before they hash, and a key written again clears its digest, so no in-process memory is needed.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import os
import time
import uuid
from uuid import uuid4

import pytest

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
            records = await conn.fetch("SELECT digest, purged_at FROM trace_purged")
        return [tuple(r) for r in records]
    return [tuple(r) for r in backend._get_conn().execute("SELECT digest, purged_at FROM trace_purged").fetchall()]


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
async def test_the_ledger_stores_digests_only_and_answers_a_batch_in_one_lookup(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    await backend.mark_trace_purged(KEY)
    await backend.mark_trace_purged(KEY)  # idempotent: a repeated purge refreshes the row

    rows = await purged_rows(kind, backend)
    assert [row[0] for row in rows] == [key_digest(salt, KEY)]
    assert KEY not in repr(rows) and "jane" not in repr(rows)
    wanted = [key_digest(salt, KEY), key_digest(salt, "other")]
    assert await backend.trace_purged_digests(wanted) == {key_digest(salt, KEY)}
    assert await backend.trace_purged_digests([]) == set()
    assert await backend.trace_purged_digests([key_digest(salt, f"k{i}") for i in range(1500)]) == set()

    await backend.unmark_trace_purged(KEY)
    assert await backend.trace_purged_digests(wanted) == set()
    await backend.unmark_trace_purged(KEY)  # nothing to clear is fine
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


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_purge_marks_the_digest_first_and_a_failed_tombstone_fails_it_before_any_removal(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note about the customer")
    await manager.revise(project_id, key=KEY, value="private note, revised", trace=TRACE)
    await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    salt = backend.trace_salt
    real = backend.tombstone_trace_key
    calls = []

    async def failing_once(name):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError("store hiccup")
        return await real(name)

    monkeypatch.setattr(backend, "tombstone_trace_key", failing_once)

    with pytest.raises(RuntimeError, match="store hiccup"):
        await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    # nothing was removed, so the same call can be sent again
    assert await backend.load(KEY) is not None
    assert [row[0] for row in await purged_rows(kind, backend)] == [key_digest(salt, KEY)]  # marked before the failure

    retry = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert retry["success"] is True and retry["removed"] is True
    assert retry["purged"]["trace_events"] >= 3  # revise, the recall and the purge's own event
    assert "trace_pending" not in retry["purged"]
    assert KEY not in await stored_text(kind, backend)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_key_written_again_clears_its_digest_and_keeps_its_name_in_new_rows(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note")
    await manager.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    backend = (await manager.get_plane(project_id)).backend
    salt = backend.trace_salt
    assert len(await purged_rows(kind, backend)) == 1

    await manager.commit(project_id, key=KEY, value="a brand new note")  # the same name, new data
    assert await purged_rows(kind, backend) == []
    await manager.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)
    await manager.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
    await manager.confirm(project_id, key=KEY, trace=TRACE)
    await manager.trace_recorder.drain(backend)

    rows = await backend.list_trace_events()
    marker = tombstone_marker(salt, KEY)
    new_writes = [r for r in rows if r["kind"] == "write" and r["payload"].get("key") == KEY]
    assert {r["payload"]["op"] for r in new_writes} == {"revise", "confirm"}
    assert not any(r["payload"].get("purged") for r in new_writes)
    recalls = [r for r in rows if r["kind"] == "recall" and r["at"] > new_writes[0]["at"] - 5]
    assert any(item["key"] == KEY for r in recalls for item in r["payload"]["results"])
    old = [r for r in rows if r["kind"] == "write" and r["payload"].get("key") == marker]
    assert len(old) == 2  # the first revise and the purge's own event stay tombstoned
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in rows)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_confirm_and_revise_clear_the_digest_before_they_write(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note")
    backend = (await manager.get_plane(project_id)).backend
    await backend.mark_trace_purged(KEY)  # as if a purge on another worker had just been recorded

    await manager.confirm(project_id, key=KEY, trace=TRACE)
    assert await purged_rows(kind, backend) == []

    await backend.mark_trace_purged(KEY)
    await manager.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    assert await purged_rows(kind, backend) == []
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_revise_of_a_missing_key_leaves_the_digest_alone(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    backend = (await manager.get_plane(project_id)).backend
    await backend.mark_trace_purged(KEY)

    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.revise(project_id, key=KEY, value="x", trace=TRACE)
    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.confirm(project_id, key=KEY, trace=TRACE)

    assert len(await purged_rows(kind, backend)) == 1  # nothing was written, so the protection stays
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
