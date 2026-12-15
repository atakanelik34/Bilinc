"""Local reliability: batched decay writes, cross-process job claims, a scheduler that survives errors."""

import asyncio
import json
import time

import pytest

from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core.stateplane import StatePlane
from bilinc.scheduler import BackgroundScheduler
from bilinc.storage.sqlite import JOURNAL_SIZE_LIMIT_BYTES, SQLiteBackend


class PerRowSQLiteBackend(SQLiteBackend):
    """The pre-batch write path: decay rewrites each row through restore()."""

    apply_strength_updates = None


async def _plane(path, backend_cls=SQLiteBackend):
    backend = backend_cls(str(path))
    plane = StatePlane(backend=backend, enable_verification=False, enable_audit=False)
    await plane.init()
    return plane, backend


def _seed_entries(now):
    entries = []
    kinds = [MemoryType.SEMANTIC, MemoryType.EPISODIC, MemoryType.PROCEDURAL, MemoryType.WORKING]
    for i in range(40):
        age = 86400 * (1 + i % 9)
        entry = MemoryEntry(
            key=f"note:{i}",
            value=f"note number {i}",
            memory_type=kinds[i % len(kinds)],
            importance=(i % 5) / 5,
            created_at=now - age,
            updated_at=now - age,
            last_accessed=0.0,
            access_count=i % 7,
        )
        entry.current_strength = 1.0 - (i % 3) * 0.1
        entries.append(entry)
    return entries


@pytest.mark.asyncio
async def test_batched_decay_matches_the_per_row_path(tmp_path):
    now = time.time()
    batched, batched_backend = await _plane(tmp_path / "batched.sqlite")
    per_row, per_row_backend = await _plane(tmp_path / "per-row.sqlite", PerRowSQLiteBackend)
    for backend in (batched_backend, per_row_backend):
        for entry in _seed_entries(now):
            await backend.restore(entry)

    for step in range(3):
        at = now + step * 1800
        a = await batched.apply_decay_pass(now=at, prune=False)
        b = await per_row.apply_decay_pass(now=at, prune=False)
        assert a == b

    left = {e.key: e for e in await batched_backend.list_all()}
    right = {e.key: e for e in await per_row_backend.list_all()}
    assert left.keys() == right.keys()
    for key in left:
        assert left[key].current_strength == pytest.approx(right[key].current_strength, abs=1e-12)
        assert left[key].metadata["decay"] == right[key].metadata["decay"]
        assert left[key].value == right[key].value
        assert left[key].updated_at == right[key].updated_at


@pytest.mark.asyncio
async def test_decay_never_overwrites_a_concurrent_revise(tmp_path):
    plane, backend = await _plane(tmp_path / "race.sqlite")
    now = time.time()
    entry = MemoryEntry(key="fact", value="old value", memory_type=MemoryType.SEMANTIC,
                        created_at=now - 86400 * 5, updated_at=now - 86400 * 5, last_accessed=0.0)
    await backend.restore(entry)

    stale = (await backend.list_all())[0]
    other = SQLiteBackend(str(tmp_path / "race.sqlite"))
    await other.init()
    revised = await other.load("fact")
    revised.value = "new value"
    await other.save(revised)

    written = await backend.apply_strength_updates([{
        "key": "fact",
        "updated_at": stale.updated_at,
        "access_count": stale.access_count,
        "current_strength": 0.5,
        "decay": {"last_run": now},
    }])

    assert written == 0
    fresh = await backend.load("fact")
    assert fresh.value == "new value"
    assert fresh.current_strength == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [None, "", "[]", "\"text\"", "{not json"])
async def test_strength_update_repairs_non_object_metadata(tmp_path, raw):
    plane, backend = await _plane(tmp_path / "meta.sqlite")
    entry = MemoryEntry(key="odd", value="v", memory_type=MemoryType.SEMANTIC)
    await backend.restore(entry)
    conn = backend._get_conn()
    conn.execute("UPDATE memories SET metadata = ? WHERE key = 'odd'", (raw,))
    conn.commit()
    loaded = conn.execute("SELECT updated_at, access_count FROM memories WHERE key='odd'").fetchone()

    written = await backend.apply_strength_updates([{
        "key": "odd",
        "updated_at": backend._epoch(loaded["updated_at"]) or 0.0,
        "access_count": loaded["access_count"],
        "current_strength": 0.42,
        "decay": {"last_run": 123.0, "factor": 0.42},
    }])

    assert written == 1
    row = conn.execute("SELECT metadata, current_strength FROM memories WHERE key='odd'").fetchone()
    assert json.loads(row["metadata"]) == {"decay": {"last_run": 123.0, "factor": 0.42}}
    assert row["current_strength"] == 0.42


@pytest.mark.asyncio
async def test_maintenance_claim_has_one_winner_per_interval(tmp_path):
    path = str(tmp_path / "claim.sqlite")
    first, second = SQLiteBackend(path), SQLiteBackend(path)
    await first.init()
    await second.init()

    assert await first.claim_maintenance("scheduler:decay_pass", 1800, now=1000.0) is True
    assert await second.claim_maintenance("scheduler:decay_pass", 1800, now=1001.0) is False
    assert await second.claim_maintenance("scheduler:decay_pass", 1800, now=2800.0) is True
    assert await first.claim_maintenance("scheduler:decay_pass", 1800, now=2801.0) is False


@pytest.mark.asyncio
async def test_only_one_scheduler_runs_the_shared_decay_job(tmp_path):
    path = tmp_path / "two.sqlite"
    plane_a, _ = await _plane(path)
    plane_b, _ = await _plane(path)
    calls = []

    def scheduler_for(plane, label):
        scheduler = BackgroundScheduler(plane)

        async def decay():
            calls.append(label)
            return {}

        scheduler.register_job("decay_pass", 1800, decay, shared=True)
        return scheduler

    a, b = scheduler_for(plane_a, "a"), scheduler_for(plane_b, "b")
    out_a = await a.run_due_jobs()
    out_b = await b.run_due_jobs()

    assert calls == ["a"]
    assert out_b["decay_pass"] == {"skipped": "claimed by another process"}
    assert out_a["decay_pass"] == {}
    # The loser waits a full interval too, instead of retrying on every tick.
    assert (await b.run_due_jobs()) == {}


@pytest.mark.asyncio
async def test_a_failing_job_does_not_stop_the_others_or_the_loop(tmp_path):
    plane, _ = await _plane(tmp_path / "fail.sqlite")
    scheduler = BackgroundScheduler(plane)
    ran = []

    async def broken():
        raise RuntimeError("database is locked")

    async def healthy():
        ran.append(time.time())
        return {"ok": True}

    scheduler.register_job("broken", 3600, broken)
    scheduler.register_job("healthy", 3600, healthy)
    out = await scheduler.run_due_jobs()
    assert out["broken"]["error"].startswith("RuntimeError")
    assert out["healthy"] == {"ok": True}

    scheduler.register_job("broken_every_tick", 1, broken)
    await scheduler.start(tick_seconds=0.5)
    await asyncio.sleep(1.3)
    assert scheduler._task is not None and not scheduler._task.done()
    await scheduler.stop()
    assert scheduler._task is None


@pytest.mark.asyncio
async def test_loop_runs_one_job_per_tick_after_the_initial_delay(tmp_path):
    plane, _ = await _plane(tmp_path / "tick.sqlite")
    scheduler = BackgroundScheduler(plane)
    order = []
    for name in ("one", "two", "three"):
        async def job(name=name):
            order.append(name)
            return {}
        scheduler.register_job(name, 3600, job)

    assert (await scheduler.run_due_jobs(max_jobs=1)).keys() == {"one"}
    order.clear()
    for job in scheduler._jobs.values():
        job.last_run_at = 0.0

    await scheduler.start(tick_seconds=0.5, initial_delay=0.6)
    await asyncio.sleep(0.4)
    assert order == []
    await asyncio.sleep(0.5)
    assert order == ["one"]
    await asyncio.sleep(1.1)
    await scheduler.stop()
    assert order == ["one", "two", "three"]


@pytest.mark.asyncio
async def test_writer_connection_caps_the_wal_file(tmp_path):
    _, backend = await _plane(tmp_path / "jsl.sqlite")
    limit = backend._get_conn().execute("PRAGMA journal_size_limit").fetchone()[0]
    assert limit == JOURNAL_SIZE_LIMIT_BYTES


@pytest.mark.asyncio
async def test_session_summary_has_one_key_per_session(tmp_path):
    plane, backend = await _plane(tmp_path / "summary.sqlite")
    for i in range(plane.SESSION_SUMMARY_MIN_EPISODES):
        entry = MemoryEntry(key=f"ep:{i}", value=f"episode {i} " * 5, memory_type=MemoryType.EPISODIC,
                            session_id="s1")
        await backend.restore(entry)

    first = await plane.summarize_episodic_sessions()
    assert [e.key for e in first] == ["session_summary:s1"]
    # A second process that read the store before the first summary landed must not add a twin.
    stale_list = await backend.list_all()
    stale_list = [e for e in stale_list if not e.key.startswith("session_summary:")]

    async def stale_list_all():
        return stale_list

    backend.list_all = stale_list_all
    assert await plane.summarize_episodic_sessions() == []
    keys = [r[0] for r in backend._get_conn().execute(
        "SELECT key FROM memories WHERE key LIKE 'session_summary:%'").fetchall()]
    assert keys == ["session_summary:s1"]


def test_initial_delay_reads_env_and_adds_bounded_jitter(monkeypatch):
    from bilinc.scheduler import initial_delay_from_env

    monkeypatch.setenv("BILINC_SCHEDULER_INITIAL_DELAY", "0")
    assert initial_delay_from_env() == 0.0
    monkeypatch.setenv("BILINC_SCHEDULER_INITIAL_DELAY", "120")
    assert all(120.0 <= initial_delay_from_env() <= 180.0 for _ in range(50))
    monkeypatch.delenv("BILINC_SCHEDULER_INITIAL_DELAY")
    assert initial_delay_from_env() >= 120.0
