"""Purge tombstoning at scale (set-based, indexed) and the purge-vs-recall race.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import os
import time
import uuid
from uuid import uuid4

import pytest

from bilinc.cloud import runtime as runtime_module
from bilinc.cloud import trace_log
from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import TraceRecorder, seal_pending, verify_trace_seal
from bilinc.core.trace import (
    build_recall_event,
    build_write_event,
    canonical_event_hash,
    tombstone_marker,
    tombstone_payload,
)
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}
KEY = "customer:jane@acme.com:note"


class NeverSleep:
    async def __call__(self, seconds):
        await asyncio.Event().wait()


async def open_backend(kind, tmp_path):
    if kind == "postgres":
        pytest.importorskip("asyncpg")
        pytest.importorskip("pgvector")
        from bilinc.storage.postgres import PostgresBackend

        backend = PostgresBackend(dsn=DSN, schema=f"bilinc_p_{uuid.uuid4().hex}")
    else:
        backend = SQLiteBackend(str(tmp_path / "scale.db"))
    await backend.init()
    return backend


async def close_backend(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{backend.schema}" CASCADE')
    await backend.close()


async def stored_text(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT ref_id, payload::text AS payload FROM trace_events")
        return " ".join(f"{r['ref_id']} {r['payload']}" for r in records)
    rows = backend._get_conn().execute("SELECT ref_id, payload FROM trace_events").fetchall()
    return " ".join(f"{r[0]} {r[1]}" for r in rows)


class CountingPool:
    """Wraps a pool and counts the statements run on its connections."""

    def __init__(self, pool):
        self.pool = pool
        self.statements: list[str] = []

    def acquire(self):
        outer = self
        inner = self.pool.acquire()

        class Conn:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            async def execute(self, sql, *args):
                outer.statements.append(sql)
                return await self._conn.execute(sql, *args)

            async def fetch(self, sql, *args):
                outer.statements.append(sql)
                return await self._conn.fetch(sql, *args)

        class Manager:
            async def __aenter__(self):
                return Conn(await inner.__aenter__())

            async def __aexit__(self, *exc):
                return await inner.__aexit__(*exc)

        return Manager()

    def __getattr__(self, name):
        return getattr(self.pool, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_two_thousand_row_history_is_tombstoned_in_one_pass(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    salt = backend.trace_salt
    rows = []
    for index in range(2000):
        results = [{"key": f"other-{index % 7}", "entry_version": "v1", "score": 0.5}, {"key": KEY, "entry_version": "v2", "score": 0.9}]
        if index % 5 == 0:
            results.reverse()  # the key is not always in the same position
        rows.append(
            build_recall_event(query=f"q{index}", profile="balanced", results=results, at=1.0 + index, attribution=TRACE, salt=salt)
        )
    for index in range(30):
        rows.append(
            build_write_event(op="revise", key=KEY, entry_version=f"v{index}", at=5000.0 + index, attribution=TRACE, salt=salt)
        )
    for index in range(1000):
        rows.append(
            build_recall_event(query="x", profile="balanced", results=[{"key": f"unrelated-{index}"}], at=9000.0 + index, attribution=None, salt=salt)
        )
    for start in range(0, len(rows), 100):
        await backend.append_trace_events(rows[start : start + 100])
    seal_id = await seal_pending(backend)
    expected = tombstone_payload(rows[0]["payload"], KEY, salt)[0]  # what the Python rule produces
    unrelated_before = [r for r in await backend.list_trace_events() if KEY not in repr(r["payload"])]

    counter = None
    if kind == "postgres":
        counter = backend.pool = CountingPool(backend.pool)
    started = time.monotonic()
    changed = await backend.tombstone_trace_key(KEY)
    elapsed = time.monotonic() - started

    assert changed == 2030
    assert elapsed < 10
    if counter is not None:
        updates = [s for s in counter.statements if s.lstrip().upper().startswith("UPDATE")]
        assert len(updates) == 2, "one set-based UPDATE per row kind, not one per row"
        backend.pool = counter.pool
    assert KEY not in await stored_text(kind, backend) and "jane@acme.com" not in await stored_text(kind, backend)
    after = {r["id"]: r for r in await backend.list_trace_events()}
    assert after[rows[0]["id"]]["payload"] == expected
    marker = tombstone_marker(salt, KEY)
    assert all(after[r["id"]]["ref_id"] == marker for r in rows if r["kind"] == "write")
    # rows that never named the key are untouched, and every row still re-hashes to its stored hash
    assert [r for r in after.values() if r["id"] in {u["id"] for u in unrelated_before}] == unrelated_before
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in after.values())
    assert await backend.tombstone_trace_key(KEY) == 0  # idempotent
    check = await verify_trace_seal(backend, seal_id)
    assert check["ok"] is True and check["tombstoned"] == 2030
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
async def test_postgres_finds_the_rows_through_the_two_indexes(tmp_path):
    backend = await open_backend("postgres", tmp_path)
    salt = backend.trace_salt
    rows = [
        build_recall_event(query="q", profile="p", results=[{"key": f"k{i}"}], at=1.0 + i, attribution=None, salt=salt)
        for i in range(200)
    ] + [build_write_event(op="revise", key=f"k{i}", entry_version="v1", at=500.0 + i, attribution=TRACE, salt=salt) for i in range(200)]
    await backend.append_trace_events(rows)
    async with backend.pool.acquire() as conn:
        await conn.execute("ANALYZE trace_events")
        async with conn.transaction():
            await conn.execute("SET LOCAL enable_seqscan = off")
            writes = await conn.fetch(
                "EXPLAIN SELECT id FROM trace_events WHERE kind = 'write' AND payload->>'key' = $1::text", "k1"
            )
            recalls = await conn.fetch(
                "EXPLAIN SELECT id FROM trace_events WHERE kind = 'recall' AND payload @> "
                "jsonb_build_object('results', jsonb_build_array(jsonb_build_object('key', $1::text)))",
                "k1",
            )
    assert "idx_trace_events_write_key" in "\n".join(r[0] for r in writes)
    assert "idx_trace_events_recall_results" in "\n".join(r[0] for r in recalls)
    await close_backend("postgres", backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_recall_computed_before_the_purge_and_recorded_after_is_stored_tombstoned(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note")
    backend = (await manager.get_plane(project_id)).backend
    salt = backend.trace_salt
    late_recall = build_recall_event(
        query="note", profile="balanced", results=[{"key": KEY, "entry_version": "v1", "score": 1.0}, {"key": "keep"}],
        at=time.time(), attribution=TRACE, salt=salt,
    )
    late_write = build_write_event(op="revise", key=KEY, entry_version="v1", at=time.time(), attribution=TRACE, salt=salt)

    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    manager.trace_recorder.record(backend, late_recall)  # the straggler: results computed before the purge
    manager.trace_recorder.record(backend, late_write)
    await manager.trace_recorder.drain(backend)

    stored = {r["id"]: r for r in await backend.list_trace_events()}
    marker = tombstone_marker(salt, KEY)
    recall = stored[late_recall["id"]]
    assert [item["key"] for item in recall["payload"]["results"]] == [marker, "keep"]
    assert recall["payload"]["results"][0]["purged"] is True
    assert stored[late_write["id"]]["ref_id"] == marker and stored[late_write["id"]]["payload"]["purged"] is True
    assert "jane@acme.com" not in await stored_text(kind, backend)
    assert all(canonical_event_hash(r, salt) == r["event_hash"] for r in stored.values())
    await manager.close()


@pytest.mark.asyncio
async def test_a_queued_row_is_scrubbed_even_when_the_purge_cannot_wait_for_it(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "race.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    salt = backend.trace_salt
    queued = build_recall_event(query="q", profile="p", results=[{"key": KEY}, {"key": "keep"}], at=1.0, attribution=None, salt=salt)

    async with recorder._state(backend).sem:  # a long seal holds the trace lane
        recorder.record(backend, queued)
        # neither the drain nor the lane frees up within the timeout: the purge goes ahead and remembers the key
        assert await recorder.tombstone_key(backend, KEY, timeout=0.05) == (0, True)
    assert await recorder.drain(backend) is True

    [row] = await backend.list_trace_events()
    assert row["id"] == queued["id"]
    assert row["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)
    assert row["payload"]["results"][0]["purged"] is True and row["payload"]["results"][1]["key"] == "keep"
    assert canonical_event_hash(row, salt) == row["event_hash"]
    await recorder.close()


@pytest.mark.asyncio
async def test_the_purged_key_memory_is_bounded(tmp_path, monkeypatch):
    backend = SQLiteBackend(str(tmp_path / "bound.db"))
    await backend.init()
    monkeypatch.setattr(trace_log, "PURGED_MAX", 3)
    recorder = TraceRecorder(sleep=NeverSleep())
    for index in range(10):
        recorder.note_purged(backend, f"key-{index}")
    assert len(recorder._state(backend).purged) == 3


@pytest.mark.asyncio
async def test_a_batch_already_in_flight_when_the_lane_times_out_is_tombstoned_once_it_lands(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "inflight.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    salt = backend.trace_salt
    gate = asyncio.Event()
    real = backend.append_trace_events

    async def held(items):
        await gate.wait()  # the writer is stuck in its insert, holding the lane, with an already scrubbed batch
        return await real(items)

    backend.append_trace_events = held
    queued = build_recall_event(query="q", profile="p", results=[{"key": KEY}, {"key": "keep"}], at=1.0, attribution=None, salt=salt)
    recorder.record(backend, queued)
    await asyncio.sleep(0.05)  # the writer has taken the row and is inside the hung insert

    rows, pending = await recorder.tombstone_key(backend, KEY, timeout=0.05)

    assert pending is True, "the purge could not finish synchronously and says so"
    gate.set()
    assert await recorder.drain(backend) is True  # the writer lands, then the follow-up tombstone runs
    [row] = await backend.list_trace_events()
    assert row["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)
    assert row["payload"]["results"][0]["purged"] is True
    assert KEY not in await stored_text("sqlite", backend)
    assert canonical_event_hash(row, salt) == row["event_hash"]
    await recorder.close()


@pytest.mark.asyncio
async def test_a_purge_that_gets_the_lane_reports_no_pending_trace_work(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "free.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    assert await recorder.tombstone_key(backend, KEY) == (0, False)
    await recorder.close()


@pytest.mark.asyncio
async def test_a_purge_whose_trace_part_is_still_pending_says_so_and_finishes_later(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "TRACE_DRAIN_TIMEOUT", 0.05)
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note")
    await manager.trace_recorder.drain()
    backend = (await manager.get_plane(project_id)).backend
    gate = asyncio.Event()
    real = backend.append_trace_events

    async def held(items):
        await gate.wait()
        return await real(items)

    backend.append_trace_events = held
    manager.trace_recorder.record(
        backend, build_recall_event(query="q", profile="p", results=[{"key": KEY}], at=time.time(), attribution=None, salt=backend.trace_salt)
    )
    await asyncio.sleep(0.05)

    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    assert result["purged"]["trace_pending"] is True
    gate.set()
    await manager.trace_recorder.drain(backend)
    assert KEY not in await stored_text("sqlite", backend)
    await manager.close()


@pytest.mark.asyncio
async def test_a_key_written_again_after_its_purge_is_not_scrubbed_in_new_rows(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key=KEY, value="private note")
    await manager.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    backend = (await manager.get_plane(project_id)).backend
    salt = backend.trace_salt
    # a straggler built before the key came back is still scrubbed
    straggler = build_recall_event(query="q", profile="p", results=[{"key": KEY}], at=time.time(), attribution=None, salt=salt)

    await manager.commit(project_id, key=KEY, value="a brand new note")  # the same name, new data
    manager.trace_recorder.record(backend, straggler)
    await manager.recall(project_id, query="brand new note", profile="balanced", trace=TRACE)
    await manager.revise(project_id, key=KEY, value="a brand new note, revised", trace=TRACE)
    await manager.confirm(project_id, key=KEY, trace=TRACE)
    await manager.trace_recorder.drain(backend)

    rows = await backend.list_trace_events()
    new_recalls = [r for r in rows if r["kind"] == "recall" and r["id"] != straggler["id"] and r["at"] > straggler["at"]]
    assert new_recalls and all(
        [item["key"] for item in r["payload"]["results"]] == [KEY] and not r["payload"]["results"][0].get("purged")
        for r in new_recalls
    ), "recalls after the re-commit show the key"
    new_writes = [r for r in rows if r["kind"] == "write" and r["payload"].get("key") == KEY]
    assert {r["payload"]["op"] for r in new_writes} == {"revise", "confirm"} and not any(r["payload"].get("purged") for r in new_writes)
    stored_straggler = next(r for r in rows if r["id"] == straggler["id"])
    assert stored_straggler["payload"]["results"][0]["key"] == tombstone_marker(salt, KEY)
    old = [r for r in rows if r["kind"] == "write" and r["payload"].get("purged") and r["payload"]["key"] == tombstone_marker(salt, KEY)]
    assert len(old) == 2  # the first revise and the purge event stay tombstoned
    await manager.close()
