"""The trace writer is bounded and never starves recall: one writer per store, a capped queue, a bounded drain.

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
from bilinc.cloud.trace_log import TraceRecorder
from bilinc.core.trace import build_recall_event
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
needs_pg = pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}


class NeverSleep:
    async def __call__(self, seconds):
        await asyncio.Event().wait()


def row(backend, at, key="k"):
    return build_recall_event(
        query="q", profile="balanced", results=[{"key": key}], at=at, attribution=None, salt=backend.trace_salt
    )


def instrument(backend, gate=None):
    """Count concurrent inserts and statements; optionally hold every insert until `gate` is set."""
    stats = {"running": 0, "max_running": 0, "statements": 0}
    real_one, real_many = backend.append_trace_event, getattr(backend, "append_trace_events", None)

    async def tracked(call, *args):
        stats["running"] += 1
        stats["max_running"] = max(stats["max_running"], stats["running"])
        stats["statements"] += 1
        try:
            if gate is not None:
                await gate.wait()
            return await call(*args)
        finally:
            stats["running"] -= 1

    async def one(item):
        return await tracked(real_one, item)

    backend.append_trace_event = one
    if real_many is not None:

        async def many(items):
            return await tracked(real_many, items)

        backend.append_trace_events = many
    return stats


async def sqlite_backend(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "writer.db"))
    await backend.init()
    return backend


@pytest.mark.asyncio
async def test_one_writer_batches_many_rows_instead_of_a_task_per_row(tmp_path):
    backend = await sqlite_backend(tmp_path)
    stats = instrument(backend)
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    for index in range(250):
        recorder.record(backend, row(backend, 1.0 + index, key=f"key-{index}"))
    assert len(recorder._seals) == 1 and recorder._seals[id(backend)].writer is not None  # one writer, not 250 tasks

    assert await recorder.drain(backend) is True

    assert len(await backend.list_trace_events()) == 250
    assert stats["max_running"] == 1
    assert stats["statements"] <= 5  # batches of up to 100 rows
    assert recorder.drop_total == 0
    await recorder.close()


@pytest.mark.asyncio
async def test_a_full_queue_drops_and_counts_the_overflow(tmp_path):
    backend = await sqlite_backend(tmp_path)
    gate = asyncio.Event()
    instrument(backend, gate)
    recorder = TraceRecorder(seal_interval=3600, max_queue=5, sleep=NeverSleep())

    for index in range(20):
        recorder.record(backend, row(backend, 1.0 + index, key=f"key-{index}"))

    assert recorder.drop_total == 15  # five fit, the rest were dropped and counted
    gate.set()
    assert await recorder.drain(backend) is True
    assert len(await backend.list_trace_events()) == 5
    await recorder.close()


@pytest.mark.asyncio
async def test_drain_honours_its_timeout_and_cancels_nothing(tmp_path):
    backend = await sqlite_backend(tmp_path)
    gate = asyncio.Event()
    instrument(backend, gate)
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    recorder.record(backend, row(backend, 1.0))

    started = time.monotonic()
    assert await recorder.drain(backend, timeout=0.05) is False
    assert time.monotonic() - started < 1.0

    gate.set()  # the write was never cancelled by the timeout
    assert await recorder.drain(backend, timeout=2) is True
    assert len(await backend.list_trace_events()) == 1
    await recorder.close()


@pytest.mark.asyncio
async def test_drain_waits_only_for_rows_present_when_it_was_called(tmp_path):
    backend = await sqlite_backend(tmp_path)
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    stop = False

    async def steady_traffic():
        index = 0
        while not stop:
            recorder.record(backend, row(backend, 1.0 + index, key=f"key-{index}"))
            index += 1
            await asyncio.sleep(0)

    producer = asyncio.create_task(steady_traffic())
    await asyncio.sleep(0.01)
    started = time.monotonic()
    assert await recorder.drain(backend, timeout=3) is True
    assert time.monotonic() - started < 2.0
    assert not producer.done()  # traffic was still flowing when drain returned
    stop = True
    await producer
    await recorder.close()


@pytest.mark.asyncio
async def test_a_bad_row_in_a_batch_costs_only_itself(tmp_path):
    backend = await sqlite_backend(tmp_path)
    real = backend.append_trace_events

    async def refuse_batches(items):
        raise RuntimeError("one row is bad")

    real_one = backend.append_trace_event

    async def refuse_bad(item):
        if item["payload"]["results"][0]["key"] == "bad":
            raise RuntimeError("DETAIL: Key (payload)=(bad) is not valid")
        return await real_one(item)

    backend.append_trace_events = refuse_batches
    backend.append_trace_event = refuse_bad
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    for index, key in enumerate(["a", "bad", "b"]):
        recorder.record(backend, row(backend, 1.0 + index, key=key))
    await recorder.drain(backend)

    assert recorder.drop_total == 1
    assert [r["payload"]["results"][0]["key"] for r in await backend.list_trace_events()] == ["a", "b"]
    del real
    await recorder.close()


@pytest.mark.asyncio
async def test_the_failure_log_names_the_error_type_never_its_message(tmp_path, caplog):
    backend = await sqlite_backend(tmp_path)

    async def leaky(item):
        raise RuntimeError("DETAIL: JSON data, line 1: customer:jane@acme.com:note")

    backend.append_trace_event = leaky
    backend.append_trace_events = None
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    with caplog.at_level("WARNING"):
        recorder.record(backend, row(backend, 1.0))
        await recorder.drain(backend)
    assert recorder.drop_total == 1
    assert "RuntimeError" in caplog.text and "jane@acme.com" not in caplog.text
    await recorder.close()


@pytest.mark.asyncio
async def test_a_non_finite_score_does_not_cost_the_row(tmp_path):
    backend = await sqlite_backend(tmp_path)
    item = build_recall_event(
        query="q", profile="p", results=[{"key": "k", "score": float("nan")}, {"key": "j", "score": float("inf")}],
        at=1.0, attribution=None, salt=backend.trace_salt,
    )
    assert [r["score"] for r in item["payload"]["results"]] == [None, None]


@pytest.mark.asyncio
async def test_recall_log_does_not_wait_out_a_stuck_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "TRACE_DRAIN_TIMEOUT", 0.05)
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    backend = (await manager.get_plane(project_id)).backend
    gate = asyncio.Event()
    instrument(backend, gate)
    await manager.recall(project_id, query="refund", profile="balanced", trace=TRACE)

    started = time.monotonic()
    page = await manager.recall_log(project_id)
    assert time.monotonic() - started < 2.0
    assert page["recalls"] == []  # the row is still queued behind the stuck write
    gate.set()
    await manager.close()


async def pg_manager(tmp_path, monkeypatch):
    pytest.importorskip("asyncpg")
    pytest.importorskip("pgvector")
    monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    return ProjectRuntimeManager(tmp_path)


@pytest.mark.asyncio
@needs_pg
async def test_postgres_recalls_never_wait_on_a_busy_trace_lane(tmp_path, monkeypatch):
    """A seal holds the trace lane (semaphore + a pool connection); 100 concurrent recalls still complete."""
    manager = await pg_manager(tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25 per customer")
    backend = (await manager.get_plane(project_id)).backend
    stats = instrument(backend)
    state = manager.trace_recorder._state(backend)

    async with state.sem:  # what a running seal holds
        async with backend.trace_seal_guard() as acquired:  # ... plus its pool connection
            assert acquired
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(manager.recall(project_id, query=f"refund {i}", profile="balanced", trace=TRACE) for i in range(100))
                ),
                timeout=30,
            )
            assert all(item["recall_id"].startswith("rcl_") for item in results)
            assert stats["statements"] == 0  # nothing was inserted while the lane was busy: recalls did not wait for it
            assert len(state.queue) == 100

    assert await manager.trace_recorder.drain(backend, timeout=30) is True
    assert len(await backend.list_trace_events(kind="recall")) == 100
    assert stats["max_running"] == 1  # trace inserts used one connection at a time
    assert manager.trace_recorder.drop_total == 0
    await manager.close()


@pytest.mark.asyncio
@needs_pg
async def test_postgres_batch_insert_counts_stored_rows_and_skips_duplicates():
    pytest.importorskip("asyncpg")
    pytest.importorskip("pgvector")
    from bilinc.storage.postgres import PostgresBackend

    backend = PostgresBackend(dsn=DSN, schema=f"bilinc_p_{uuid.uuid4().hex}")
    await backend.init()
    try:
        rows = [row(backend, 1.0 + i, key=f"k{i}") for i in range(30)]
        assert await backend.append_trace_events(rows) == 30
        assert await backend.append_trace_events(rows[:5] + [row(backend, 99.0)]) == 1  # five duplicates skipped
        assert await backend.append_trace_events([]) == 0
    finally:
        async with backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{backend.schema}" CASCADE')
        await backend.close()


@pytest.mark.asyncio
async def test_close_is_bounded_and_counts_what_it_could_not_store(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "hang.db"))
    await backend.init()
    gate = asyncio.Event()  # never set: every insert hangs
    instrument(backend, gate)
    recorder = TraceRecorder(max_queue=1000, seal_interval=3600)
    for index in range(250):  # 100 in the hung insert, 150 still queued
        recorder.record(backend, row(backend, 1.0 + index, key=f"k-{index}"))
    await asyncio.sleep(0.05)

    await asyncio.wait_for(recorder.close(timeout=0.2), 3)

    assert recorder.drop_total == 250, "every row that never reached the store is counted"
    assert not recorder._seals, "nothing is left registered"
    await asyncio.sleep(0)
    assert await backend.list_trace_events() == []
    await backend.close()


@pytest.mark.asyncio
async def test_close_with_nothing_pending_drops_nothing(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "ok.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600)
    for index in range(5):
        recorder.record(backend, row(backend, 1.0 + index, key=f"k-{index}"))
    await recorder.close()
    assert recorder.drop_total == 0
    assert len(await backend.list_trace_events()) == 5
    await backend.close()


@pytest.mark.asyncio
async def test_close_plane_does_not_write_to_a_closed_store_when_the_drain_times_out(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    manager._close_timeout = 0.2
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    gate = asyncio.Event()
    stats = instrument(backend, gate)
    for index in range(150):
        manager.trace_recorder.record(backend, row(backend, 1.0 + index, key=f"k-{index}"))
    await asyncio.sleep(0.05)

    await manager._close_plane(plane)
    calls_after_close = stats["statements"]
    gate.set()  # the hung insert would now go through, onto a closed store, if the writer were still alive
    await asyncio.sleep(0.1)

    assert manager.trace_recorder.drop_total == 150
    assert stats["statements"] == calls_after_close, "no trace write after the plane closed"
    assert id(backend) not in manager.trace_recorder._seals
    await manager.close()


@pytest.mark.asyncio
async def test_a_global_queue_cap_spans_every_store(tmp_path):
    first, second = SQLiteBackend(str(tmp_path / "a.db")), SQLiteBackend(str(tmp_path / "b.db"))
    await first.init()
    await second.init()
    recorder = TraceRecorder(max_queue=10, max_total=15, seal_interval=3600)
    for index in range(10):
        recorder.record(first, row(first, 1.0 + index, key=f"a-{index}"))
    for index in range(10):
        recorder.record(second, row(second, 1.0 + index, key=f"b-{index}"))
    assert recorder.drop_total == 5, "the second store only got what the global cap had left"
    await recorder.drain()
    assert len(await first.list_trace_events()) == 10 and len(await second.list_trace_events()) == 5
    # the room comes back once rows are stored
    for index in range(10):
        recorder.record(second, row(second, 50.0 + index, key=f"c-{index}"))
    assert recorder.drop_total == 5
    await recorder.close()
    await first.close()
    await second.close()


@pytest.mark.asyncio
async def test_trace_failure_logs_carry_the_exception_type_only(tmp_path, caplog, monkeypatch):
    import logging

    leak = "DETAIL customer.jane@acme.com.note"

    def boom(**kwargs):
        raise RuntimeError(leak)

    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    monkeypatch.setattr(runtime_module, "build_recall_event", boom)
    monkeypatch.setattr(runtime_module, "build_write_event", boom)
    plane = await manager.get_plane(project_id)

    async def broken_seal(backend):
        raise RuntimeError(leak)

    with caplog.at_level(logging.DEBUG, logger="bilinc.cloud.runtime"):
        await manager.recall(project_id, query="refund", profile="balanced", trace=TRACE)
        await manager.revise(project_id, key="refund.limit", value="$30", trace=TRACE)
        monkeypatch.setattr(manager.trace_recorder, "seal_and_release", broken_seal)
        await manager._close_plane(plane)

    records = [r for r in caplog.records if r.name == "bilinc.cloud.runtime"]
    assert len(records) >= 3
    for record in records:
        assert record.exc_info is None, record.getMessage()
        assert "customer.jane" not in record.getMessage() and "DETAIL" not in record.getMessage()
    assert any("RuntimeError" in r.getMessage() for r in records)
    await manager.close()


@pytest.mark.asyncio
async def test_a_row_recorded_after_abandon_is_dropped_and_counted_without_starting_a_writer(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "gap.db"))
    await backend.init()
    gate = asyncio.Event()
    instrument(backend, gate)
    recorder = TraceRecorder(max_queue=1000, seal_interval=3600, sleep=NeverSleep())
    recorder.record(backend, row(backend, 1.0, key="first"))
    await asyncio.sleep(0.05)  # in the hung insert

    assert recorder.abandon(backend) == 1
    state = recorder._state(backend)
    assert state.closing is True
    assert recorder.record(backend, row(backend, 2.0, key="gap")) is False  # the store is closing
    assert state.writer is None, "no new writer for a closing store"
    await asyncio.sleep(0.05)  # the cancelled writer exits
    gate.set()
    await recorder.seal_and_release(backend)  # what a plane close does after an abandoned drain

    assert recorder._queued == 0, "the process-wide queue count does not leak"
    assert recorder.drop_total == 2 and await backend.list_trace_events() == []
    await backend.close()


@pytest.mark.asyncio
async def test_releasing_a_store_cancels_a_writer_that_is_still_alive(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "alive.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    recorder.record(backend, row(backend, 1.0, key="late"))  # a row that arrives while the final seal runs
    writer = recorder._state(backend).writer
    assert writer is not None

    await recorder.seal_and_release(backend)
    await asyncio.sleep(0)

    assert writer.done(), "no writer outlives the store it writes to"
    assert recorder.drop_total == 1 and await backend.list_trace_events() == []
    assert id(backend) not in recorder._seals
    await backend.close()


@pytest.mark.asyncio
async def test_releasing_a_store_counts_rows_still_queued_without_a_writer(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "orphan.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    state = recorder._state(backend)
    state.queue.append(row(backend, 1.0))  # queued, and no writer to land it
    state.enqueued += 1
    recorder._queued += 1

    await recorder.seal_and_release(backend)

    assert recorder._queued == 0 and recorder.drop_total == 1
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["drain", "seal"])
async def test_a_cancel_inside_the_trace_phases_of_a_plane_close_still_terminates_the_pool_and_closes_audit(tmp_path, monkeypatch, phase):
    from types import SimpleNamespace

    manager = ProjectRuntimeManager(tmp_path)  # the default 10 s close timeout: the trace phases must not eat it
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    terminated, audit_closed = [], []
    backend.pool = SimpleNamespace(terminate=lambda: terminated.append(True))
    monkeypatch.setattr(ProjectRuntimeManager, "_close_audit", staticmethod(lambda _plane: _record(audit_closed)))
    if phase == "drain":
        instrument(backend, asyncio.Event())  # every insert hangs
        manager.trace_recorder.record(backend, row(backend, 1.0))
        await asyncio.sleep(0.05)
    else:
        hung = asyncio.Event()

        async def stuck_seal(_backend):
            await hung.wait()

        monkeypatch.setattr(manager.trace_recorder, "seal_and_release", stuck_seal)

    task = asyncio.get_running_loop().create_task(manager._close_plane(plane))
    await asyncio.sleep(0.1)
    task.cancel()  # what _await_closing does at twice the close timeout
    with pytest.raises(asyncio.CancelledError):
        await task

    assert terminated == [True], "the pool is terminated even though the cancel landed inside a trace phase"
    assert audit_closed == [True]
    backend.pool = None
    if phase == "seal":
        hung.set()  # the left-running seal finishes
        await manager.trace_recorder.drain()


@pytest.mark.asyncio
async def test_the_final_seal_of_a_plane_close_is_waited_for_before_the_pool_closes(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    manager._close_timeout = 1.2  # the drain/seal phase budget is 0.4 s; the storage-close budget (1.2 s) takes a 0.45 s seal
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    manager.trace_recorder.record(backend, row(backend, 1.0))
    await manager.trace_recorder.drain(backend)
    events = []
    real_append, real_close = backend.append_memory_event, backend.close

    async def slow_append(**kwargs):
        await asyncio.sleep(0.45)
        events.append("seal appended")
        return await real_append(**kwargs)

    async def recording_close():
        events.append("pool closed")
        return await real_close()

    backend.append_memory_event = slow_append
    backend.close = recording_close

    await manager._close_plane(plane)

    assert events == ["seal appended", "pool closed"], "the pool is closed only after the final seal finished"


@pytest.mark.asyncio
async def test_a_final_seal_that_outlasts_the_close_budget_is_not_cancelled_by_the_wait_and_the_close_says_so(tmp_path, caplog):
    manager = ProjectRuntimeManager(tmp_path)
    manager._close_timeout = 0.3
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    manager.trace_recorder.record(backend, row(backend, 1.0))
    await manager.trace_recorder.drain(backend)
    gate, events = asyncio.Event(), []
    real = backend.append_memory_event

    async def slow_append(**kwargs):
        try:
            await gate.wait()  # the seal is between deciding to seal and writing the ledger event
        except asyncio.CancelledError:
            events.append("cancelled")
            raise
        events.append("resumed")
        return await real(**kwargs)

    backend.append_memory_event = slow_append

    started = asyncio.get_running_loop().time()
    with caplog.at_level(logging.WARNING, logger="bilinc.cloud.runtime"):
        await manager._close_plane(plane)
    assert asyncio.get_running_loop().time() - started < 2, "the close stopped waiting inside its budget"
    assert any("still running when the plane's pool closed" in r.getMessage() for r in caplog.records)
    gate.set()
    await manager.trace_recorder.drain()

    assert events == ["resumed"], "waiting ran out; the seal itself was not cancelled by it"


async def _record(sink):
    sink.append(True)


@pytest.mark.asyncio
async def test_arming_twice_keeps_one_timer(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "arm.db"))
    await backend.init()
    recorder = TraceRecorder(seal_interval=3600, sleep=NeverSleep())
    state = recorder._state(backend)
    recorder._arm(state)
    first = state.timer
    recorder._arm(state)  # a second arm must not orphan the running timer
    assert state.timer is first
    await asyncio.sleep(0)
    assert sum(1 for task in asyncio.all_tasks() if "_seal_later" in repr(task)) == 1
    await recorder.close()
    await backend.close()
