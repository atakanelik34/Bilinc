import asyncio
import hashlib
import json
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import TraceRecorder, seal_pending, verify_trace_seal
from bilinc.core.trace import batch_hash, build_recall_event
from bilinc.storage.sqlite import SQLiteBackend


SALT = b"t" * 32  # pinned on every test backend, so rows built here hash the way the backend verifies them


async def backend_at(tmp_path, name="seal.db"):
    backend = SQLiteBackend(str(tmp_path / name))
    await backend.init()
    backend.trace_salt = SALT
    return backend


def row(at, key="k", salt=SALT):
    return build_recall_event(
        query="q", profile="balanced", results=[{"key": key}], at=at, attribution=None, salt=salt
    )


def payload_of(event):
    return event.payload_json if isinstance(event.payload_json, dict) else json.loads(event.payload_json)


async def seals_of(backend):
    return await backend.list_memory_events(operation="trace_seal")


class ManualSleep:
    """Stands in for asyncio.sleep: a timer fires only when the test says so."""

    def __init__(self):
        self.gate = asyncio.Event()
        self.calls = 0

    async def __call__(self, seconds):
        self.calls += 1
        await self.gate.wait()

    def fire(self):
        """Release the timers waiting now; timers started later wait for the next fire()."""
        gate, self.gate = self.gate, asyncio.Event()
        gate.set()


@pytest.mark.asyncio
async def test_seal_appends_a_trace_seal_event_over_the_batch(tmp_path):
    backend = await backend_at(tmp_path)
    rows = [row(1.0), row(2.0), row(3.0)]
    for item in rows:
        await backend.append_trace_event(item)

    seal_id = await seal_pending(backend)

    [event] = await backend.list_memory_events(ids=[seal_id])
    assert event.operation == "trace_seal"
    assert payload_of(event) == {
        "from_id": rows[0]["id"],
        "to_id": rows[-1]["id"],
        "from_at": 1.0,
        "to_at": 3.0,
        "count": 3,
        "batch_hash": batch_hash([item["event_hash"] for item in rows]),
    }
    assert await backend.list_trace_events(unsealed_only=True) == []
    assert await seal_pending(backend) is None  # nothing left: no empty seal
    assert len(await seals_of(backend)) == 1
    assert await verify_trace_seal(backend, seal_id) == {"checked": 3, "ok": True, "tombstoned": 0}


@pytest.mark.asyncio
async def test_a_verifier_recomputes_the_seal_hash_from_stored_event_hashes(tmp_path):
    """Everything below uses only stored columns and hashlib, the way an outside verifier would."""
    backend = await backend_at(tmp_path)
    for at in (1.0, 2.0, 3.0):
        await backend.append_trace_event(row(at, key=f"key-{at}"))
    seal_id = await seal_pending(backend)

    [seal] = await backend.list_memory_events(ids=[seal_id])
    sealed = await backend.list_trace_events(sealed_by=seal_id)
    recomputed = hashlib.sha256("".join(item["event_hash"] for item in sealed).encode()).hexdigest()
    assert recomputed == payload_of(seal)["batch_hash"]
    assert len(sealed) == payload_of(seal)["count"]

    # A purge rewrites a payload but leaves event_hash alone, so the seal still checks out.
    await backend.tombstone_trace_key("key-2.0")
    sealed = await backend.list_trace_events(sealed_by=seal_id)
    assert any(item["payload"]["results"][0].get("purged") for item in sealed)
    assert hashlib.sha256("".join(item["event_hash"] for item in sealed).encode()).hexdigest() == recomputed
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True


@pytest.mark.asyncio
async def test_seal_joins_the_memory_events_hash_chain(tmp_path):
    backend = await backend_at(tmp_path)
    await backend.append_trace_event(row(1.0))
    seal_id = await seal_pending(backend)
    events = await backend.list_memory_events()
    [seal] = [event for event in events if event.id == seal_id]
    index = events.index(seal)
    if index:
        assert seal.prev_event_hash == events[index - 1].event_hash
    assert seal.event_hash


@pytest.mark.asyncio
async def test_verify_detects_an_edited_row_and_tolerates_a_tombstone(tmp_path):
    backend = await backend_at(tmp_path)
    await backend.append_trace_event(row(1.0, key="secret.plan"))
    await backend.append_trace_event(row(2.0, key="kept"))
    seal_id = await seal_pending(backend)

    await backend.tombstone_trace_key("secret.plan")
    assert await verify_trace_seal(backend, seal_id) == {"checked": 2, "ok": True, "tombstoned": 1}

    conn = backend._get_conn()
    conn.execute("UPDATE trace_events SET source = 'forged' WHERE payload LIKE '%kept%'")
    conn.commit()
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False


@pytest.mark.asyncio
async def test_verify_detects_a_removed_row(tmp_path):
    backend = await backend_at(tmp_path)
    for at in (1.0, 2.0):
        await backend.append_trace_event(row(at))
    seal_id = await seal_pending(backend)
    conn = backend._get_conn()
    conn.execute("DELETE FROM trace_events WHERE at = 1.0")
    conn.commit()
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False


@pytest.mark.asyncio
async def test_verify_rejects_an_id_that_is_not_a_seal(tmp_path):
    backend = await backend_at(tmp_path)
    assert (await verify_trace_seal(backend, "nope"))["ok"] is False


@pytest.mark.asyncio
async def test_recorder_seals_after_the_batch_size(tmp_path):
    backend = await backend_at(tmp_path)
    recorder = TraceRecorder(seal_interval=3600, seal_batch=3, sleep=ManualSleep())
    for at in (1.0, 2.0):
        recorder.record(backend, row(at))
    await recorder.drain()
    assert len(await backend.list_trace_events(unsealed_only=True)) == 2  # below the batch: not sealed yet
    assert await seals_of(backend) == []

    recorder.record(backend, row(3.0))
    await recorder.drain()
    assert await backend.list_trace_events(unsealed_only=True) == []
    [seal] = await seals_of(backend)
    assert payload_of(seal)["count"] == 3
    await recorder.close()
    assert len(await seals_of(backend)) == 1  # close does not add an empty seal


@pytest.mark.asyncio
async def test_recorder_seals_when_the_interval_timer_fires(tmp_path):
    backend = await backend_at(tmp_path)
    sleep = ManualSleep()
    recorder = TraceRecorder(seal_interval=60, seal_batch=500, sleep=sleep)
    recorder.record(backend, row(1.0))
    recorder.record(backend, row(2.0))
    await recorder.drain()
    await asyncio.sleep(0)
    assert sleep.calls == 1  # one timer per store, started by the first unsealed write
    assert await seals_of(backend) == []

    sleep.fire()  # the 60 s are up
    await asyncio.sleep(0)
    await recorder.drain()

    assert await backend.list_trace_events(unsealed_only=True) == []
    [seal] = await seals_of(backend)
    assert payload_of(seal)["count"] == 2
    await recorder.close()


@pytest.mark.asyncio
async def test_close_seals_what_is_left_and_cancels_the_timer(tmp_path):
    backend = await backend_at(tmp_path)
    recorder = TraceRecorder(seal_interval=3600, seal_batch=500, sleep=ManualSleep())
    recorder.record(backend, row(1.0))
    await recorder.drain()
    timer = next(iter(recorder._seals.values())).timer
    assert timer is not None and not timer.done()

    await recorder.close()

    assert await backend.list_trace_events(unsealed_only=True) == []
    assert len(await seals_of(backend)) == 1
    assert timer.cancelled() or timer.done()
    assert recorder._seals == {}


@pytest.mark.asyncio
async def test_concurrent_seal_triggers_seal_each_row_once(tmp_path):
    backend = await backend_at(tmp_path)
    recorder = TraceRecorder(sleep=ManualSleep())
    for at in (1.0, 2.0, 3.0):
        await backend.append_trace_event(row(at))

    results = await asyncio.gather(*(recorder.seal(backend) for _ in range(5)))

    assert len([r for r in results if r]) == 1
    [seal] = await seals_of(backend)
    assert payload_of(seal)["count"] == 3
    await recorder.close()


@pytest.mark.asyncio
async def test_a_failed_seal_is_counted_retried_and_leaves_rows_unsealed(tmp_path):
    backend = await backend_at(tmp_path)
    sleep = ManualSleep()
    recorder = TraceRecorder(seal_interval=60, seal_batch=2, sleep=sleep)
    original = backend.append_memory_event
    state = {"fail": True}

    async def flaky(**kwargs):
        if state["fail"]:
            raise RuntimeError("ledger busy")
        return await original(**kwargs)

    backend.append_memory_event = flaky
    recorder.record(backend, row(1.0))
    recorder.record(backend, row(2.0))
    await recorder.drain()  # batch reached: the seal raises, the write path does not

    assert recorder.seal_failure_total == 1
    assert recorder.drop_total == 0
    assert len(await backend.list_trace_events(unsealed_only=True)) == 2
    assert await seals_of(backend) == []

    state["fail"] = False
    recorder.record(backend, row(3.0))  # the next trigger takes every unsealed row
    recorder.record(backend, row(4.0))
    await recorder.drain()

    assert await backend.list_trace_events(unsealed_only=True) == []
    [seal] = await seals_of(backend)
    assert payload_of(seal)["count"] == 4
    await recorder.close()


@pytest.mark.asyncio
async def test_a_failed_seal_re_arms_the_timer(tmp_path):
    backend = await backend_at(tmp_path)
    sleep = ManualSleep()
    recorder = TraceRecorder(seal_interval=60, seal_batch=500, sleep=sleep)
    original = backend.append_memory_event
    state = {"fail": True}

    async def flaky(**kwargs):
        if state["fail"]:
            raise RuntimeError("ledger busy")
        return await original(**kwargs)

    backend.append_memory_event = flaky
    recorder.record(backend, row(1.0))
    await recorder.drain()
    sleep.fire()
    await asyncio.sleep(0)
    await recorder.drain()
    assert recorder.seal_failure_total == 1
    assert len(await backend.list_trace_events(unsealed_only=True)) == 1

    state["fail"] = False
    sleep.fire()  # the re-armed timer fires and seals
    await asyncio.sleep(0)
    await recorder.drain()
    assert await backend.list_trace_events(unsealed_only=True) == []
    assert len(await seals_of(backend)) == 1
    await recorder.close()


@pytest.mark.asyncio
async def test_a_failed_final_seal_does_not_raise_on_close(tmp_path):
    backend = await backend_at(tmp_path)
    recorder = TraceRecorder(seal_interval=3600, sleep=ManualSleep())
    recorder.record(backend, row(1.0))
    await recorder.drain()

    async def broken(**kwargs):
        raise RuntimeError("down")

    backend.append_memory_event = broken
    await recorder.close()
    assert recorder.seal_failure_total == 1
    assert len(await backend.list_trace_events(unsealed_only=True)) == 1  # sealed by the next process
    assert recorder._seals == {}


@pytest.mark.asyncio
async def test_recall_does_not_wait_for_a_slow_seal(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    manager.trace_recorder.seal_batch = 1
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="Refunds auto-approve up to $25")
    plane = await manager.get_plane(project_id)
    gate = asyncio.Event()
    original = plane.backend.append_memory_event

    async def slow(**kwargs):
        if kwargs.get("operation") == "trace_seal":
            await gate.wait()
        return await original(**kwargs)

    plane.backend.append_memory_event = slow
    try:
        result = await asyncio.wait_for(
            manager.recall(project_id, query="refund limit", profile="balanced"), timeout=2
        )
        assert result["recall_id"].startswith("rcl_")
        await asyncio.wait_for(manager.recall(project_id, query="refund limit", profile="balanced"), timeout=2)
    finally:
        gate.set()
    await manager.trace_recorder.drain()
    assert await plane.backend.list_trace_events(unsealed_only=True) == []
    await manager.close()


@pytest.mark.asyncio
async def test_closing_a_plane_seals_its_store(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="deploy.note", value="deployed")
    await manager.recall(project_id, query="deploy", profile="balanced")
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    assert len(await backend.list_trace_events(unsealed_only=True)) == 1

    await manager._close_plane(plane)  # what eviction does

    # Reopen the store file to read it back: the eviction seal reached disk.
    reopened = SQLiteBackend(backend.db_path)
    await reopened.init()
    assert await reopened.list_trace_events(unsealed_only=True) == []
    [seal] = await reopened.list_memory_events(operation="trace_seal")
    assert payload_of(seal)["count"] == 1
    manager._planes.clear()
    await manager.close()


# ---- one seal at a time per project across workers (Postgres advisory lock) ----------------------


class LockedElsewhere:
    """A store whose seal lock is held by another worker."""

    def __init__(self):
        self.touched = []

    def trace_seal_guard(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def guard():
            yield False

        return guard()

    async def list_trace_events(self, **kwargs):
        self.touched.append("list")
        return []

    async def append_memory_event(self, **kwargs):
        self.touched.append("append")


@pytest.mark.asyncio
async def test_a_seal_round_is_skipped_when_another_worker_holds_the_lock():
    backend = LockedElsewhere()
    assert await seal_pending(backend) is None
    assert backend.touched == []  # nothing read, nothing appended

    recorder = TraceRecorder()
    assert await recorder.seal(backend) is None
    assert recorder.seal_failure_total == 0  # a skipped round is not a failure
    await recorder.close()


@pytest.mark.asyncio
async def test_a_held_lock_skips_one_round_and_the_next_seal_takes_the_rows(tmp_path):
    backend = await backend_at(tmp_path)
    await backend.append_trace_event(row(1.0))
    holder = {"locked": True}
    real = backend

    class Guarded:
        def __getattr__(self, name):
            return getattr(real, name)

        def trace_seal_guard(self):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def guard():
                yield not holder["locked"]

            return guard()

    guarded = Guarded()
    assert await seal_pending(guarded) is None
    assert len(await backend.list_trace_events(unsealed_only=True)) == 1
    holder["locked"] = False
    seal_id = await seal_pending(guarded)
    assert seal_id and not await backend.list_trace_events(unsealed_only=True)


@pytest.mark.asyncio
async def test_postgres_two_workers_sealing_at_once_write_one_seal():
    import os
    import uuid

    dsn = os.getenv("BILINC_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("BILINC_TEST_POSTGRES_DSN not set")
    pytest.importorskip("asyncpg")
    pytest.importorskip("pgvector")
    from bilinc.storage.postgres import PostgresBackend

    schema = f"bilinc_p_{uuid.uuid4().hex}"
    first = PostgresBackend(dsn=dsn, schema=schema)
    second = PostgresBackend(dsn=dsn, schema=schema)
    await first.init()
    await second.init()
    try:
        for at in (1.0, 2.0, 3.0):
            await first.append_trace_event(row(at, salt=first.trace_salt))

        # Keep the first worker inside its seal (lock held) long enough for the second to try.
        real_append = first.append_memory_event

        async def slow_append(**kwargs):
            await asyncio.sleep(0.5)
            return await real_append(**kwargs)

        first.append_memory_event = slow_append

        a, b = await asyncio.gather(seal_pending(first), seal_pending(second))

        assert sorted(item is not None for item in (a, b)) == [False, True]
        seals = await first.list_memory_events(operation="trace_seal")
        assert len(seals) == 1
        rows = await first.list_trace_events()
        assert {item["sealed_by"] for item in rows} == {seals[0].id}
        assert (await verify_trace_seal(first, seals[0].id))["ok"] is True

        # The lock is released with the transaction: the next seal goes through from either worker.
        await second.append_trace_event(row(4.0, salt=first.trace_salt))
        again = await seal_pending(second)
        assert again and again != seals[0].id
    finally:
        async with first.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await first.close()
        await second.close()


@pytest.mark.asyncio
async def test_a_skipped_seal_round_re_arms_the_timer_and_the_next_round_seals(tmp_path):
    from contextlib import asynccontextmanager

    real = await backend_at(tmp_path)
    holder = {"locked": True}

    class Guarded:
        def __getattr__(self, name):
            return getattr(real, name)

        def trace_seal_guard(self):
            @asynccontextmanager
            async def guard():
                yield not holder["locked"]

            return guard()

    guarded = Guarded()
    sleep = ManualSleep()
    recorder = TraceRecorder(seal_interval=60, seal_batch=500, sleep=sleep)
    recorder.record(guarded, row(1.0))
    await recorder.drain()
    await asyncio.sleep(0)
    assert sleep.calls == 1

    sleep.fire()  # 60 s up: the lock is held elsewhere, so the round is skipped
    await asyncio.sleep(0)
    await recorder.drain()
    await asyncio.sleep(0)
    assert len(await real.list_trace_events(unsealed_only=True)) == 1
    assert recorder.seal_failure_total == 0
    assert sleep.calls == 2  # the timer was re-armed, not dropped

    holder["locked"] = False
    sleep.fire()  # the next 60 s: the lock is free
    await asyncio.sleep(0)
    await recorder.drain()
    assert await real.list_trace_events(unsealed_only=True) == []
    assert len(await seals_of(real)) == 1
    await recorder.close()
