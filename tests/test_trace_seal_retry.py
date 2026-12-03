"""Seal stamping: chunked `IN (...)` lists on SQLite, and a stamp retry that finishes the same seal.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import os
import sqlite3
import uuid

import pytest

from bilinc.cloud.trace_log import TraceRecorder, seal_pending, verify_trace_seal
from bilinc.core.trace import build_recall_event
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]


async def open_backend(kind, tmp_path):
    if kind == "postgres":
        pytest.importorskip("asyncpg")
        pytest.importorskip("pgvector")
        from bilinc.storage.postgres import PostgresBackend

        backend = PostgresBackend(dsn=DSN, schema=f"bilinc_p_{uuid.uuid4().hex}")
    else:
        backend = SQLiteBackend(str(tmp_path / "retry.db"))
    await backend.init()
    return backend


async def close_backend(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{backend.schema}" CASCADE')
    await backend.close()


def row(backend, at, key="k"):
    return build_recall_event(
        query="q", profile="balanced", results=[{"key": key}], at=at, attribution=None, salt=backend.trace_salt
    )


async def seeded(backend, count):
    for index in range(count):
        await backend.append_trace_event(row(backend, 1.0 + index, key=f"key-{index}"))


@pytest.mark.asyncio
async def test_sqlite_seals_more_rows_than_one_statement_may_bind(tmp_path):
    backend = await open_backend("sqlite", tmp_path)
    if not hasattr(backend._get_conn(), "setlimit"):  # Connection.setlimit is Python 3.11+
        await close_backend("sqlite", backend)
        pytest.skip("sqlite3.Connection.setlimit needs Python 3.11+")
    backend._get_conn().setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)  # the limit on old SQLite builds
    await seeded(backend, 1500)

    seal_id = await seal_pending(backend)

    assert seal_id
    assert await backend.list_trace_events(unsealed_only=True) == []
    assert await verify_trace_seal(backend, seal_id) == {"checked": 1500, "ok": True, "tombstoned": 0}
    await close_backend("sqlite", backend)


@pytest.mark.asyncio
async def test_a_failed_chunk_stamps_nothing_on_sqlite(tmp_path):
    backend = await open_backend("sqlite", tmp_path)
    await seeded(backend, 1200)
    ids = [item["id"] for item in await backend.list_trace_events()]
    real_conn = backend._get_conn()
    calls = {"n": 0}

    class FailingSecond:
        def __getattr__(self, name):
            return getattr(real_conn, name)

        def execute(self, sql, params=()):
            if sql.startswith("UPDATE trace_events SET sealed_by"):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise sqlite3.OperationalError("disk I/O error")
            return real_conn.execute(sql, params)

    backend._conn = FailingSecond()
    with pytest.raises(sqlite3.OperationalError):
        await backend.mark_trace_sealed(ids, "evt_x")
    backend._conn = real_conn
    assert len(await backend.list_trace_events(unsealed_only=True)) == 1200  # all or none
    assert await backend.mark_trace_sealed(ids, "evt_x") == 1200
    await close_backend("sqlite", backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_retry_after_a_failed_stamp_finishes_the_same_seal(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    await seeded(backend, 6)
    real = backend.mark_trace_sealed

    async def always_fails(ids, seal_id):
        raise RuntimeError("store hiccup")

    backend.mark_trace_sealed = always_fails
    with pytest.raises(RuntimeError, match="store hiccup"):
        await seal_pending(backend)
    [first] = await backend.list_memory_events(operation="trace_seal")
    assert len(await backend.list_trace_events(unsealed_only=True)) == 6  # the ledger has the seal, the rows do not
    assert (await verify_trace_seal(backend, first.id))["ok"] is False  # an unfinished seal checks nothing yet

    backend.mark_trace_sealed = real
    again = await seal_pending(backend)

    assert again == first.id
    assert len(await backend.list_memory_events(operation="trace_seal")) == 1  # no second seal over the same rows
    assert await backend.list_trace_events(unsealed_only=True) == []
    assert await verify_trace_seal(backend, first.id) == {"checked": 6, "ok": True, "tombstoned": 0}
    assert await seal_pending(backend) is None
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_retry_after_a_half_stamped_seal_stamps_only_the_rest(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    await seeded(backend, 6)
    real = backend.mark_trace_sealed

    async def half_then_fail(ids, seal_id):
        await real(ids[:3], seal_id)
        raise RuntimeError("store hiccup")

    backend.mark_trace_sealed = half_then_fail
    with pytest.raises(RuntimeError):
        await seal_pending(backend)
    [first] = await backend.list_memory_events(operation="trace_seal")
    assert len(await backend.list_trace_events(sealed_by=first.id)) == 3

    backend.mark_trace_sealed = real
    await backend.append_trace_event(row(backend, 50.0, key="late"))  # a newer row must not be swept into the old seal
    again = await seal_pending(backend)

    # one round: the old seal is completed over its own six rows, then the newer row gets its own seal
    assert again and again != first.id
    assert len(await backend.list_memory_events(operation="trace_seal")) == 2
    assert len(await backend.list_trace_events(sealed_by=first.id)) == 6
    assert (await verify_trace_seal(backend, first.id))["ok"] is True
    assert await backend.list_trace_events(unsealed_only=True) == []
    [late] = await backend.list_trace_events(sealed_by=again)
    assert late["payload"]["results"][0]["key"] == "late"
    assert (await verify_trace_seal(backend, again)) == {"checked": 1, "ok": True, "tombstoned": 0}
    assert await seal_pending(backend) is None
    await close_backend(kind, backend)


@pytest.mark.asyncio
async def test_an_idle_project_does_not_leave_newer_rows_unsealed_after_finishing_an_old_seal(tmp_path):
    backend = await open_backend("sqlite", tmp_path)
    await seeded(backend, 4)
    real = backend.mark_trace_sealed

    async def fails(ids, seal_id):
        raise RuntimeError("store hiccup")

    backend.mark_trace_sealed = fails
    with pytest.raises(RuntimeError):
        await seal_pending(backend)
    backend.mark_trace_sealed = real
    await backend.append_trace_event(row(backend, 50.0, key="late"))  # arrived while the seal was interrupted

    async def never(seconds):
        await asyncio.Event().wait()

    recorder = TraceRecorder(seal_interval=60, sleep=never)  # no write will come to re-arm anything
    await recorder.seal(backend)

    assert await backend.list_trace_events(unsealed_only=True) == []
    await recorder.close()
    await close_backend("sqlite", backend)


@pytest.mark.asyncio
async def test_the_recorder_retry_round_completes_the_first_seal_not_a_second(tmp_path):
    backend = await open_backend("sqlite", tmp_path)
    gate = asyncio.Event()

    async def fake_sleep(seconds):
        await gate.wait()

    recorder = TraceRecorder(seal_interval=60, seal_batch=500, sleep=fake_sleep)
    for index in range(4):
        recorder.record(backend, row(backend, 1.0 + index, key=f"key-{index}"))
    await recorder.drain()
    real = backend.mark_trace_sealed
    state = {"fail": True}

    async def flaky(ids, seal_id):
        if state["fail"]:
            raise RuntimeError("store hiccup")
        return await real(ids, seal_id)

    backend.mark_trace_sealed = flaky
    assert await recorder.seal(backend) is None  # the attempt failed: counted, re-armed, never raised
    assert recorder.seal_failure_total == 1
    [first] = await backend.list_memory_events(operation="trace_seal")

    state["fail"] = False
    assert await recorder.seal(backend) == first.id
    assert len(await backend.list_memory_events(operation="trace_seal")) == 1
    assert (await verify_trace_seal(backend, first.id))["ok"] is True
    await recorder.close()
    await close_backend("sqlite", backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_seal_records_its_time_range(kind, tmp_path):
    backend = await open_backend(kind, tmp_path)
    await seeded(backend, 4)
    seal_id = await seal_pending(backend)
    [event] = await backend.list_memory_events(ids=[seal_id])
    body = event.payload_json if isinstance(event.payload_json, dict) else __import__("json").loads(event.payload_json)
    rows = await backend.list_trace_events()
    assert (body["from_at"], body["to_at"]) == (rows[0]["at"], rows[-1]["at"])
    assert (body["from_id"], body["to_id"]) == (rows[0]["id"], rows[-1]["id"])
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_late_row_older_than_the_seal_cannot_shift_the_retry_window(kind, tmp_path):
    """A row built earlier, stuck behind a stalled lane, lands after the failed stamp and sorts first.

    Adopting the oldest `missing` unsealed rows took it and broke the hash check (seal 1 then verified
    `checked 0` forever). The retry adopts by the seal's own (at, id) range instead.
    """
    backend = await open_backend(kind, tmp_path)
    await seeded(backend, 6)  # at = 1.0 .. 6.0
    real = backend.mark_trace_sealed

    async def always_fails(ids, seal_id):
        raise RuntimeError("store hiccup")

    backend.mark_trace_sealed = always_fails
    with pytest.raises(RuntimeError):
        await seal_pending(backend)
    [first] = await backend.list_memory_events(operation="trace_seal")

    backend.mark_trace_sealed = real
    await backend.append_trace_event(row(backend, 0.5, key="late-older"))  # sorts before every sealed row
    await backend.append_trace_event(row(backend, 99.0, key="later-newer"))
    again = await seal_pending(backend)

    # the old seal is finished over exactly its own rows; the two newer-or-older strays get their own seal, same round
    assert again and again != first.id
    assert len(await backend.list_memory_events(operation="trace_seal")) == 2
    assert (await verify_trace_seal(backend, first.id)) == {"checked": 6, "ok": True, "tombstoned": 0}
    assert await backend.list_trace_events(unsealed_only=True) == []
    assert (await verify_trace_seal(backend, again)) == {"checked": 2, "ok": True, "tombstoned": 0}
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_stray_row_inside_the_range_is_not_guessed_at(kind, tmp_path):
    """If the range holds a row the seal never covered, nothing is adopted: the hash check refuses and a new seal follows."""
    backend = await open_backend(kind, tmp_path)
    await seeded(backend, 4)
    real = backend.mark_trace_sealed

    async def always_fails(ids, seal_id):
        raise RuntimeError("store hiccup")

    backend.mark_trace_sealed = always_fails
    with pytest.raises(RuntimeError):
        await seal_pending(backend)
    backend.mark_trace_sealed = real
    await backend.append_trace_event(row(backend, 2.5, key="stray"))
    again = await seal_pending(backend)
    [first] = await backend.list_memory_events(operation="trace_seal", newest_first=False, limit=1)
    assert again is not None
    assert len(await backend.list_trace_events(sealed_by=first.id)) == 0  # not adopted into the old seal
    await close_backend(kind, backend)
