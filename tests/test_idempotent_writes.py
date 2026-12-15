"""Contract v2: idempotent writes by a claim row (draft 3.4, with the retry itself atomic: no lookup route).

commit, revise, forget (not purge) and confirm accept `idempotency {request_id, issued_at, retry}`. Right before the
write's first store write the runtime inserts a claim row for the request id into the project's `write_requests` table and
stores the route's response on it last:

    row for the id      answer (first attempt or retry alike)
    none                apply
    result set          200, the stored result, `replayed: true`, the current state_version
    result NULL         409 write_outcome_unknown, nothing written

The fault-injection test at the end fails every store, audit, ledger and trace call of every route, one at a time, and
checks that the same id is never applied twice.
"""

import asyncio
import contextlib
import inspect
import json
import time
from dataclasses import dataclass
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.runtime import ProjectRuntimeManager, state_version  # noqa: E402
from bilinc.cloud.service import create_app  # noqa: E402
from bilinc.core.statements import entry_statements  # noqa: E402
from tests.contract_v2_support import KINDS, close_manager, open_manager  # noqa: E402

TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}
HEADERS = {"X-Bilinc-Sidecar-Token": "secret"}


def idem(request_id, *, retry=False, issued_at=None):
    return {"request_id": request_id, "issued_at": time.time() if issued_at is None else issued_at, "retry": retry}


async def requests_table(manager, project_id):
    """Every write_requests row as stored (raw), by request id."""
    plane = await manager.get_plane(project_id)
    columns = "request_id, route, memory_key, result, claimed_at, completed_at"
    if hasattr(plane.backend, "pool"):
        async with plane.backend.pool.acquire() as conn:
            rows = [dict(row) for row in await conn.fetch(f"SELECT {columns} FROM write_requests")]
    else:
        cursor = plane.backend._get_conn().execute(f"SELECT {columns} FROM write_requests")
        rows = [dict(zip([c[0] for c in cursor.description], row)) for row in cursor.fetchall()]
    return {row["request_id"]: row for row in rows}


async def ledger(manager, project_id, key=None):
    plane = await manager.get_plane(project_id)
    return await plane.backend.list_memory_events(memory_key=key)


async def history_len(manager, project_id, key):
    plane = await manager.get_plane(project_id)
    return len(plane.audit.get_history(key=key, limit=500))


async def write_events(manager, project_id):
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    return await plane.backend.list_trace_events(kind="write")


def same_but_for(replay, original):
    """A replay equals the original except for `replayed` and `state_version` (the current state)."""
    replay, original = dict(replay), dict(original)
    assert replay.pop("replayed") is True
    assert "replayed" not in original
    replay.pop("state_version"), original.pop("state_version")
    assert replay == original


async def seeded(kind, tmp_path, monkeypatch, key="plan", value="ship friday"):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    first = await manager.commit(project_id, key=key, value=value)
    return manager, project_id, first


# --- replay: every route returns what the first call returned, and writes nothing --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_commit_claims_then_replays_its_stored_result_and_writes_nothing(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    original = await manager.commit(project_id, key="plan", value="ship friday", idempotency=idem("mut_1:1"), trace=TRACE)
    assert original["success"] is True and "replayed" not in original
    [row] = (await requests_table(manager, project_id)).values()
    assert (row["route"], row["memory_key"]) == ("commit", "plan") and row["completed_at"] is not None
    assert "state_version" not in (row["result"] if isinstance(row["result"], dict) else json.loads(row["result"]))
    rows, history, traces = len(await ledger(manager, project_id)), await history_len(manager, project_id, "plan"), len(
        await write_events(manager, project_id)
    )
    plane = await manager.get_plane(project_id)
    stored = (await plane.backend.load("plan")).to_dict()

    replay = await manager.commit(project_id, key="plan", value="a different value", idempotency=idem("mut_1:1"), trace=TRACE)

    assert replay["state_version"] == state_version(plane)
    same_but_for(replay, original)
    assert len(await ledger(manager, project_id)) == rows, "no new ledger row"
    assert await history_len(manager, project_id, "plan") == history, "no new audit row"
    assert len(await write_events(manager, project_id)) == traces, "no new trace event"
    assert (await plane.backend.load("plan")).to_dict() == stored, "nothing was saved"
    assert len(await requests_table(manager, project_id)) == 1
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_revise_replays_even_though_expected_version_is_stale_by_then(kind, tmp_path, monkeypatch):
    manager, project_id, first = await seeded(kind, tmp_path, monkeypatch)
    body = dict(key="plan", value="ship monday", expected_version=first["entry_version"], idempotency=idem("mut_2:1"), trace=TRACE)
    original = await manager.revise(project_id, **body)
    assert original["success"] and original["entry_version"] != first["entry_version"]
    history, traces = await history_len(manager, project_id, "plan"), len(await write_events(manager, project_id))

    replay = await manager.revise(project_id, **body)  # a second run would be a version_conflict

    same_but_for(replay, original)
    assert await history_len(manager, project_id, "plan") == history
    assert len(await write_events(manager, project_id)) == traces
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_confirm_replays_and_writes_no_ledger_row_of_its_own(kind, tmp_path, monkeypatch):
    manager, project_id, first = await seeded(kind, tmp_path, monkeypatch)
    rows = len(await ledger(manager, project_id))
    body = dict(key="plan", expected_version=first["entry_version"], idempotency=idem("mut_3:1"), trace=TRACE)
    original = await manager.confirm(project_id, **body)
    assert original["confirmed"] is True
    assert len(await ledger(manager, project_id)) == rows, "a confirm writes no ledger row, with or without an id"
    history = await history_len(manager, project_id, "plan")

    replay = await manager.confirm(project_id, **body)  # a second run would be a version_conflict

    same_but_for(replay, original)
    assert await history_len(manager, project_id, "plan") == history
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_forget_replays_instead_of_memory_not_found(kind, tmp_path, monkeypatch):
    manager, project_id, first = await seeded(kind, tmp_path, monkeypatch)
    body = dict(key="plan", reason="done", expected_version=first["entry_version"], idempotency=idem("mut_4:1"), trace=TRACE)
    original = await manager.forget(project_id, **body)
    assert original["removed"] is True
    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.forget(project_id, key="plan", reason="done")  # without an id the second call is an error
    traces = len(await write_events(manager, project_id))

    replay = await manager.forget(project_id, **body)

    same_but_for(replay, original)
    assert len(await write_events(manager, project_id)) == traces
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_commit_if_absent_replays_instead_of_memory_exists(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    original = await manager.commit(project_id, key="plan", value="v", if_absent=True, idempotency=idem("mut_5:1"))
    replay = await manager.commit(project_id, key="plan", value="v", if_absent=True, idempotency=idem("mut_5:1"))
    same_but_for(replay, original)
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
async def test_warnings_are_part_of_the_stored_result(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="plan", value="x")
    body = dict(key="plan", reason="done", idempotency=idem("mut_6:1"), trace={**TRACE, "source": "ghp_" + "a1B2c3D4e5" * 4})
    original = await manager.forget(project_id, **body)
    assert original["warnings"], "a secret-shaped label is dropped with a warning"
    same_but_for(await manager.forget(project_id, **body), original)

    await manager.commit(project_id, key="note", value="v")
    body = dict(key="note", value="v2", reason="password=hunter2hunter2", idempotency=idem("mut_7:1"))
    original = await manager.revise(project_id, **body)
    assert original["warnings"], "a credential in the reason is redacted with a warning"
    same_but_for(await manager.revise(project_id, **body), original)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["auth: use Bearer tokens", "tp-link-router", "secret-token rotation", "üñí/ключ"])
async def test_any_key_name_replays_unchanged(tmp_path, key):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    created = await manager.commit(project_id, key=key, value="v1", idempotency=idem("mut_r1:1"))
    assert created["affected_keys"] == [key]
    same_but_for(await manager.commit(project_id, key=key, value="v1", idempotency=idem("mut_r1:1")), created)
    revised = await manager.revise(project_id, key=key, value="v2", idempotency=idem("mut_r2:1"))
    same_but_for(await manager.revise(project_id, key=key, value="v2", idempotency=idem("mut_r2:1")), revised)
    confirmed = await manager.confirm(project_id, key=key, idempotency=idem("mut_r3:1"))
    same_but_for(await manager.confirm(project_id, key=key, idempotency=idem("mut_r3:1")), confirmed)
    forgotten = await manager.forget(project_id, key=key, reason="done", idempotency=idem("mut_r4:1"))
    replay = await manager.forget(project_id, key=key, reason="done", idempotency=idem("mut_r4:1"))
    assert replay["key"] == key
    same_but_for(replay, forgotten)
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_without_idempotency_nothing_changes(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="plan", value="v")
    await manager.confirm(project_id, key="plan")
    await manager.revise(project_id, key="plan", value="w")
    await manager.forget(project_id, key="plan", reason="r")
    assert await requests_table(manager, project_id) == {}, "no claim rows"
    assert "confirm" not in {event.operation for event in await ledger(manager, project_id)}
    await close_manager(kind, manager, project_id)


# --- claim rows -----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_claim_without_a_result_answers_unknown_for_a_first_attempt_and_a_retry_alike(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    assert await plane.backend.claim_write_request("mut_c1:1", "commit", "plan") is True
    assert await plane.backend.claim_write_request("mut_c1:1", "commit", "plan") is False, "the second insert finds the row"
    for retry in (False, True):
        with pytest.raises(ValueError, match="write_outcome_unknown"):
            await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c1:1", retry=retry))
    assert await plane.backend.load("plan") is None, "nothing was written"
    row = (await requests_table(manager, project_id))["mut_c1:1"]
    assert row["result"] is None, "a claim is never completed by someone else, nor reset"
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_store_methods_raise_their_errors(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    assert await plane.backend.get_write_request("nope") is None
    assert await plane.backend.store_write_result("nope", {"a": 1}) is False, "no row, nothing to complete"
    assert await plane.backend.claim_write_request("mut_c2:1", "commit", "plan") is True
    assert await plane.backend.store_write_result("mut_c2:1", {"success": True}) is True
    assert await plane.backend.store_write_result("mut_c2:1", {"success": False}) is False, "a result is stored once"
    assert (await plane.backend.get_write_request("mut_c2:1"))["result"] == {"success": True}
    if kind == "postgres":
        async with plane.backend.pool.acquire() as conn:
            await conn.execute("DROP TABLE write_requests")
    else:
        plane.backend._get_conn().execute("DROP TABLE write_requests")
    for call in (
        plane.backend.claim_write_request("mut_c2:2", "commit", "plan"),
        plane.backend.get_write_request("mut_c2:1"),
        plane.backend.store_write_result("mut_c2:1", {}),
        plane.backend.purge_write_requests("plan"),
    ):
        with pytest.raises(Exception):  # the driver's own error: never swallowed into False or None
            await call
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failing_claim_insert_is_an_error_before_the_save(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)

    async def broken(*args):
        raise RuntimeError("store down")

    real = plane.backend.claim_write_request
    monkeypatch.setattr(plane.backend, "claim_write_request", broken)
    with pytest.raises(RuntimeError, match="store down"):
        await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c3:1"))
    assert await plane.backend.load("plan") is None, "nothing was saved"
    monkeypatch.setattr(plane.backend, "claim_write_request", real)
    result = await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c3:1"))
    assert result["success"] and "replayed" not in result, "no claim was made, so the same id applies"
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_result_that_cannot_be_stored_leaves_the_write_landed_and_a_repeat_unknown(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    real = plane.backend.store_write_result

    async def broken(*args):
        raise RuntimeError("store down")

    monkeypatch.setattr(plane.backend, "store_write_result", broken)
    first = await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c4:1"))
    assert first["success"], "the caller gets its normal answer"
    monkeypatch.setattr(plane.backend, "store_write_result", real)
    history = await history_len(manager, project_id, "plan")
    with pytest.raises(ValueError, match="write_outcome_unknown"):
        await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c4:1"))
    assert await history_len(manager, project_id, "plan") == history
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_refusal_by_the_routes_own_checks_makes_no_claim_so_a_repeat_evaluates_again(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="plan", value="v")
    with pytest.raises(ValueError, match="memory_exists"):
        await manager.commit(project_id, key="plan", value="w", if_absent=True, idempotency=idem("mut_c5:1"))
    with pytest.raises(ValueError, match="version_conflict"):
        await manager.revise(project_id, key="plan", value="w", expected_version="v1_nope", idempotency=idem("mut_c5:2"))
    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.confirm(project_id, key="missing", idempotency=idem("mut_c5:3"))
    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.forget(project_id, key="missing", reason="r", idempotency=idem("mut_c5:4"))
    with pytest.raises(ValueError):
        await manager.commit(project_id, key="plan", value="v", memory_type="bogus", idempotency=idem("mut_c5:5"))
    assert await requests_table(manager, project_id) == {}
    # the same ids then apply once the refusing condition is gone
    assert (await manager.commit(project_id, key="fresh", value="v", if_absent=True, idempotency=idem("mut_c5:1")))["success"]
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_claim_leaves_the_belief_state_as_it_was(kind, tmp_path, monkeypatch):
    """The claim comes before AGM touches the in-memory beliefs: no phantom belief may refuse a later, weaker write."""
    manager, project_id, _ = await seeded(kind, tmp_path, monkeypatch, key="old", value="stored")
    plane = await manager.get_plane(project_id)
    before = plane.agm_engine.belief_state.get_belief("old").to_dict()

    async def fails(*_args):
        raise RuntimeError("store unavailable")

    with monkeypatch.context() as patched:
        patched.setattr(plane.backend, "claim_write_request", fails)
        with pytest.raises(RuntimeError, match="store unavailable"):
            await manager.commit(project_id, key="new", value="lost", importance=1.0, idempotency=idem("mut_c7:1"))
        with pytest.raises(RuntimeError, match="store unavailable"):
            await manager.revise(project_id, key="old", value="lost", importance=1.0, idempotency=idem("mut_c7:2"))
    assert plane.agm_engine.belief_state.get_belief("new") is None
    assert plane.agm_engine.belief_state.get_belief("old").to_dict() == before
    assert (await manager.commit(project_id, key="new", value="kept", importance=0.5))["success"] is True
    assert (await plane.backend.load("new")).value == "kept"
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_commit_the_agm_engine_refuses_is_stored_and_replayed_as_refused(kind, tmp_path, monkeypatch):
    """The claim precedes the AGM decision, so a refusal completes its claim like any other answer."""
    manager, project_id, _ = await seeded(kind, tmp_path, monkeypatch)
    weak = {"key": "plan", "value": "a weaker claim", "importance": 0.1}
    refused = await manager.commit(project_id, **weak, idempotency=idem("mut_c8:1"))
    assert refused["success"] is False
    same_but_for(await manager.commit(project_id, **weak, idempotency=idem("mut_c8:1", retry=True)), refused)
    plane = await manager.get_plane(project_id)
    assert (await plane.backend.load("plan")).value == "ship friday"
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
async def test_a_save_that_returns_false_keeps_its_claim_so_a_repeat_is_unknown(tmp_path, monkeypatch):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    real_save = plane.backend.save

    async def refuses(entry):
        return False

    monkeypatch.setattr(plane.backend, "save", refuses)
    with pytest.raises(Exception, match="persistence_write_failed"):
        await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c6:1"))
    monkeypatch.setattr(plane.backend, "save", real_save)
    with pytest.raises(ValueError, match="write_outcome_unknown"):
        await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_c6:1"))
    assert await plane.backend.load("plan") is None
    await manager.close()


@pytest.mark.asyncio
async def test_a_claim_survives_plane_eviction(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    original = await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_e1:1"))
    plane = await manager.get_plane(project_id)
    assert await plane.backend.claim_write_request("mut_e1:2", "commit", "plan2")
    await manager._evict_plane(manager.normalize_project_id(project_id))  # a reopened plane has no memory of anything
    same_but_for(await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_e1:1")), original)
    with pytest.raises(ValueError, match="write_outcome_unknown"):
        await manager.commit(project_id, key="plan2", value="v", idempotency=idem("mut_e1:2"))
    await manager.close()


# --- exactly once under concurrency ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_two_concurrent_commits_with_one_id_apply_once_and_replay_once(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    results = await asyncio.gather(
        *(manager.commit(project_id, key="plan", value="ship friday", idempotency=idem("mut_8:1")) for _ in range(2))
    )
    replayed = [bool(result.get("replayed")) for result in results]
    assert sorted(replayed) == [False, True], "exactly one applied, one replayed"
    assert await history_len(manager, project_id, "plan") == 1
    assert len(await requests_table(manager, project_id)) == 1
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
async def test_a_slow_original_and_its_retry_are_serialized_by_the_project_lock(tmp_path, monkeypatch):
    """The site timed out while the sidecar was still writing; the retry carries the same id and waits for the lock."""
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    real = plane.commit_with_agm_async
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(**kwargs):
        started.set()
        await release.wait()
        return await real(**kwargs)

    monkeypatch.setattr(plane, "commit_with_agm_async", slow)
    original = asyncio.create_task(manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_9:1")))
    await asyncio.wait_for(started.wait(), 10)
    retry = asyncio.create_task(manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_9:1", retry=True)))
    await asyncio.sleep(0.05)
    assert not retry.done(), "the retry waits for the original under the lock"
    release.set()
    first, second = await asyncio.gather(original, retry)
    assert "replayed" not in first and second["replayed"] is True
    assert await history_len(manager, project_id, "plan") == 1
    await manager.close()


#: commit and revise also state something, so the statement rows (Trace M2) are written under the same faults.
CLAIMS = [{"subject": "plan", "attribute": "version", "value": "v1"}]
ROUTES = {
    "commit": lambda m, p, k, rid: m.commit(p, key=k, value="v1", idempotency=idem(rid), trace=TRACE, claims=CLAIMS),
    "revise": lambda m, p, k, rid: m.revise(p, key=k, value="v1", idempotency=idem(rid), trace=TRACE, claims=CLAIMS),
    "confirm": lambda m, p, k, rid: m.confirm(p, key=k, idempotency=idem(rid), trace=TRACE),
    "forget": lambda m, p, k, rid: m.forget(p, key=k, reason="done", idempotency=idem(rid), trace=TRACE),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize("kind", KINDS)
async def test_two_managers_on_one_store_apply_one_id_once(kind, route, tmp_path, monkeypatch):
    """Two sidecar processes on one store: the claim row, not any in-process state, decides who writes.

    Both reach their claim at the same moment (a rendezvous right before it; on Postgres the cross-process project lock
    serializes them instead, and the second one finds the stored result)."""
    first = await open_manager(kind, tmp_path, monkeypatch)
    second = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await first.commit(project_id, key="plan", value="v0")
    plane = await first.get_plane(project_id)
    await second.get_plane(project_id)
    seed_rows = await history_len(first, project_id, "plan")
    arrived = []

    def rendezvous(manager):
        real = manager._claim_write

        async def claim(*args):
            arrived.append(manager)
            for _ in range(100):
                if len(arrived) >= 2:
                    break
                await asyncio.sleep(0.005)
            return await real(*args)

        monkeypatch.setattr(manager, "_claim_write", claim)

    rendezvous(first), rendezvous(second)
    outcomes = await asyncio.gather(
        ROUTES[route](first, project_id, "plan", "mut_m1:1"),
        ROUTES[route](second, project_id, "plan", "mut_m1:1"),
        return_exceptions=True,
    )
    applied = [o for o in outcomes if isinstance(o, dict) and "replayed" not in o]
    replayed = [o for o in outcomes if isinstance(o, dict) and o.get("replayed")]
    unknown = [o for o in outcomes if isinstance(o, ValueError) and str(o) == "write_outcome_unknown"]
    assert len(applied) == 1 and len(applied) + len(replayed) + len(unknown) == 2, outcomes
    assert len(await requests_table(first, project_id)) == 1
    expected_rows = 2 if route == "forget" else 1
    assert await history_len(first, project_id, "plan") - seed_rows == expected_rows, "applied once"
    await second.trace_recorder.drain()
    assert len(await write_events(first, project_id)) == 1, "one write event for the one application"
    del plane
    await second.close()
    await close_manager(kind, first, project_id)


# --- other key or route is a client bug ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_id_reused_by_another_route_is_invalid_request_not_a_result_of_the_wrong_shape(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_30:commit"))
    await manager.revise(project_id, key="plan", value="w", idempotency=idem("mut_30:revise"))
    await manager.confirm(project_id, key="plan", idempotency=idem("mut_30:confirm"))
    await manager.forget(project_id, key="plan", reason="r", idempotency=idem("mut_30:forget"))
    routes = {
        "commit": lambda i: manager.commit(project_id, key="plan", value="v", idempotency=idem(i)),
        "revise": lambda i: manager.revise(project_id, key="plan", value="v", idempotency=idem(i)),
        "confirm": lambda i: manager.confirm(project_id, key="plan", idempotency=idem(i)),
        "forget": lambda i: manager.forget(project_id, key="plan", reason="r", idempotency=idem(i)),
    }
    for owner in routes:
        for other, call in routes.items():
            if other == owner:
                assert (await call(f"mut_30:{owner}"))["replayed"] is True
            else:
                with pytest.raises(ValueError, match="invalid_request"):
                    await call(f"mut_30:{owner}")
    assert "route" not in await routes["commit"]("mut_30:commit")
    await manager.close()


@pytest.mark.asyncio
async def test_an_id_that_belongs_to_another_key_is_invalid_request(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_19:1"))
    for call in (
        manager.commit(project_id, key="other", value="v", idempotency=idem("mut_19:1")),
        manager.revise(project_id, key="other", value="v", idempotency=idem("mut_19:1")),
        manager.confirm(project_id, key="other", idempotency=idem("mut_19:1")),
        manager.forget(project_id, key="other", reason="r", idempotency=idem("mut_19:1")),
    ):
        with pytest.raises(ValueError, match="invalid_request"):
            await call
    await manager.close()


# --- purge ----------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_purge_with_idempotency_is_a_400_and_changes_nothing(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="plan", value="v")
    with pytest.raises(ValueError, match="invalid_request"):
        await manager.forget(project_id, key="plan", reason="erasure", purge=True, idempotency=idem("mut_17:1"))
    plane = await manager.get_plane(project_id)
    assert await plane.backend.load("plan") is not None
    assert await requests_table(manager, project_id) == {}
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_key_purge_clears_the_key_and_the_results_from_its_claim_rows_and_only_its_own(kind, tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    secret_key, other_key = "erasure.subject", "kept.key"
    created = await manager.commit(project_id, key=secret_key, value="v", idempotency=idem("mut_g1:1"))
    await manager.revise(project_id, key=secret_key, value="w", idempotency=idem("mut_g1:2"))
    await manager.commit(project_id, key=other_key, value="v", idempotency=idem("mut_g1:3"))
    plane = await manager.get_plane(project_id)
    assert await plane.backend.has_unpurged_memory_events(secret_key) is True

    await manager.forget(project_id, key=secret_key, reason="erasure request", purge=True)

    table = await requests_table(manager, project_id)
    for request_id in ("mut_g1:1", "mut_g1:2"):
        assert table[request_id]["memory_key"] is None and table[request_id]["result"] is None
    assert table["mut_g1:3"]["memory_key"] == other_key and table["mut_g1:3"]["result"] is not None
    assert secret_key not in repr(table), "no copy of the purged key's name is left"
    assert await plane.backend.has_unpurged_memory_events(secret_key) is False
    with pytest.raises(ValueError, match="write_outcome_unknown"):
        await manager.commit(project_id, key=secret_key, value="v", idempotency=idem("mut_g1:1"))
    assert await plane.backend.load(secret_key) is None, "a repeat after a purge writes nothing"
    assert (await manager.commit(project_id, key=other_key, value="v", idempotency=idem("mut_g1:3")))["replayed"] is True
    assert created["success"]
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_contracted_keys_name_is_not_in_the_stored_result_so_a_purge_of_it_leaves_no_copy(kind, tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    other = "contracted.beta"
    await manager.commit(project_id, key=other, value="b")
    plane = await manager.get_plane(project_id)
    real = plane.commit_with_agm_async

    class Contracting:  # what the AGM engine reports when this write contracted another belief
        success = True
        operation = None
        affected_keys = ["plan", other]
        removed_keys = [other]

    async def contracting(**kwargs):
        await real(**kwargs)
        return Contracting()

    monkeypatch.setattr(plane, "commit_with_agm_async", contracting)
    original = await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_p1:1"))
    monkeypatch.setattr(plane, "commit_with_agm_async", real)
    assert original["affected_keys"] == ["plan", other], "the original response lists what the engine contracted"

    replay = await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_p1:1"))
    assert replay["replayed"] is True and replay["affected_keys"] == ["plan"] and replay["removed_keys"] == []
    assert other not in repr(await requests_table(manager, project_id))

    await manager.forget(project_id, key=other, reason="erasure request", purge=True)

    assert other not in repr(await requests_table(manager, project_id)), "no copy of the purged key's name is left"
    assert (await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_p1:1")))["affected_keys"] == ["plan"]
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_purge_cut_short_after_the_audit_step_can_be_finished_and_still_scrubs_the_claim_rows(
    kind, tmp_path, monkeypatch
):
    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    # No trace event names the key (no `trace`, and the forget goes to the plane directly), so only the claim row is
    # evidence that there is still something to purge.
    await manager.commit(project_id, key="halfway", value="v", idempotency=idem("mut_h1:1"))
    plane = await manager.get_plane(project_id)
    await plane.forget("halfway")
    # What a crash after the audit step of a purge leaves behind: the key is gone, its audit rows and ledger payloads are
    # scrubbed, its claim row is not.
    plane.audit.purge_key("halfway", metadata={"reason": "r", "origin": "bilinc_cloud"})
    await plane.backend.purge_memory_event_payloads("halfway")
    await plane.backend.purge_eval_candidates("halfway")
    assert plane.audit.has_purgeable_rows("halfway") is False
    assert await plane.backend.has_unpurged_memory_events("halfway") is True
    assert await manager._trace_knows_key(plane, "halfway") is False

    async def nothing_unpurged(*args):
        return False

    with monkeypatch.context() as patched:  # without the gate line the purge is refused
        patched.setattr(manager, "_has_unpurged_events", nothing_unpurged)
        with pytest.raises(ValueError, match="memory_not_found"):
            await manager.forget(project_id, key="halfway", reason="finish", purge=True)

    result = await manager.forget(project_id, key="halfway", reason="finish", purge=True)

    assert result["success"] is True, "not memory_not_found: there was still something to purge"
    row = (await requests_table(manager, project_id))["mut_h1:1"]
    assert row["memory_key"] is None and row["result"] is None
    assert await plane.backend.has_unpurged_memory_events("halfway") is False
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_stdio_purge_step_also_scrubs_the_claim_rows(kind, tmp_path, monkeypatch):
    from bilinc.mcp_server.server_v2 import _purge_key_history

    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="stdio.key", value="v", idempotency=idem("mut_h2:1"))
    plane = await manager.get_plane(project_id)
    await plane.forget("stdio.key")
    await _purge_key_history(plane, plane.audit, "stdio.key", "erasure")
    row = (await requests_table(manager, project_id))["mut_h2:1"]
    assert row["memory_key"] is None and row["result"] is None
    assert await plane.backend.has_unpurged_memory_events("stdio.key") is False
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_table_is_created_on_a_store_that_predates_it(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    if kind == "postgres":
        async with plane.backend.pool.acquire() as conn:
            await conn.execute("DROP TABLE write_requests")
    else:
        plane.backend._get_conn().execute("DROP TABLE write_requests")
        plane.backend._get_conn().commit()
    await manager._evict_plane(manager.normalize_project_id(project_id))  # the next open is a start on the old store
    original = await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_t1:1"))
    assert original["success"]
    same_but_for(await manager.commit(project_id, key="plan", value="v", idempotency=idem("mut_t1:1")), original)
    await close_manager(kind, manager, project_id)


# --- http -----------------------------------------------------------------------------------------------------------


def test_http_surface_422_for_a_bad_idempotency_and_the_409_and_400_bodies(tmp_path):
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        project = f"/v1/projects/{uuid4()}"
        post = lambda route, body: client.post(f"{project}/{route}", json=body, headers=HEADERS)  # noqa: E731
        good = {"request_id": "mut_20:1", "issued_at": time.time(), "retry": False}
        for bad in (
            {**good, "request_id": ""},
            {**good, "request_id": "x" * 129},
            {**good, "issued_at": "nan"},
            {"request_id": "a"},
            {**good, "retry": "maybe"},
        ):
            assert post("commit", {"key": "plan", "value": "v", "idempotency": bad}).status_code == 422
        first = post("commit", {"key": "plan", "value": "v", "idempotency": good})
        assert first.status_code == 200
        replay = post("commit", {"key": "plan", "value": "other", "idempotency": {**good, "retry": True}})
        assert replay.status_code == 200 and replay.json()["replayed"] is True

        purge = post("forget", {"key": "plan", "reason": "r", "purge": True, "idempotency": good})
        assert purge.status_code == 400 and purge.json() == {"detail": "invalid_request"}
        other_key = post("commit", {"key": "p2", "value": "v", "idempotency": good})
        assert other_key.status_code == 400 and other_key.json() == {"detail": "invalid_request"}
        assert post("revise", {"key": "p2", "value": "v"}).status_code == 404, "the refused request wrote nothing"


def test_http_a_claim_without_a_result_is_a_409_for_a_first_attempt_and_a_retry_and_issued_at_is_ignored(tmp_path):
    project_id = str(uuid4())

    async def stray_claim():
        stray = ProjectRuntimeManager(tmp_path)  # another process on the same store
        try:
            plane = await stray.get_plane(project_id)
            assert await plane.backend.claim_write_request("ms:1", "commit", "plan") is True
        finally:
            await stray.close()

    asyncio.run(stray_claim())
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        project = f"/v1/projects/{project_id}"
        for retry, issued_at in ((False, time.time()), (True, time.time() * 1000), (True, 1.0)):
            body = {"key": "plan", "value": "v", "idempotency": {"request_id": "ms:1", "issued_at": issued_at, "retry": retry}}
            response = client.post(f"{project}/commit", json=body, headers=HEADERS)
            assert response.status_code == 409 and response.json() == {"detail": "write_outcome_unknown"}
        fresh = {"key": "plan", "value": "v", "idempotency": {"request_id": "ms:2", "issued_at": time.time() * 1000, "retry": True}}
        assert client.post(f"{project}/commit", json=fresh, headers=HEADERS).status_code == 200, "no claim: it applies"


def test_http_health_always_lists_write_idempotent_at_contract_version_2(tmp_path):
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        health = client.get("/health", headers=HEADERS).json()
    assert health["contract_version"] == 2 and "write_idempotent" in health["capabilities"]
    assert not [name for name in health["capabilities"] if "sole" in name]


@pytest.mark.parametrize(
    "bad",
    [{"request_id": ""}, {"request_id": "x" * 129}, {"request_id": 7}, "not a dict"],
)
@pytest.mark.asyncio
async def test_the_runtime_validates_the_request_id_itself(tmp_path, bad):
    manager = ProjectRuntimeManager(tmp_path)
    with pytest.raises(ValueError, match="invalid_request"):
        await manager.commit(str(uuid4()), key="plan", value="v", idempotency=bad)
    await manager.close()


# --- fault injection ------------------------------------------------------------------------------------------------
#
# For each route, every store, audit, ledger and trace call the route makes is wrapped. A clean run records the calls; then
# the Nth call fails, for every N until the route succeeds untouched, in two modes (the error raised before the call, and
# after the call had its effect), with a plain exception and with asyncio.CancelledError (at least for the claim, the save
# and the result write), and with a save that returns False after it really stored the entry. After each failure the same id
# is sent again without faults. The store must show at most one application of the write, and the retry may apply only if
# the first attempt never claimed and never saved. The variant "stale" changes the key with another write in between, so a
# retry that re-applied old state would overwrite it.

#: Backend methods that are not store calls of a route (lifecycle, lock factories).
_NOT_CALLS = {"init", "close", "project_mutation_guard"}
#: Calls that get CancelledError as well as a plain exception.
_CANCELLABLE = {"backend.claim_write_request", "backend.save", "backend.delete", "backend.store_write_result"}
#: Calls that also get "stored for real, then answered False".
_FALSE_AFTER_STORE = {"backend.save", "backend.delete"}
_PLAIN = RuntimeError("injected fault")


@dataclass
class Fault:
    at: int
    when: str  # "before" | "after" | "false"
    cancel: bool


class Injector:
    def __init__(self, kind):
        # The call in which a write really lands: SQLite's `save` is `restore` underneath, Postgres has its own `save`.
        self.write_labels = {"backend.restore" if kind == "sqlite" else "backend.save", "backend.delete"}
        self.counting = False
        self.count = 0
        self.labels = []
        self.fault = None
        self.fired = None
        self.phase = "setup"
        self.writes = []  # (phase, key) of every save / delete that really ran
        self.task = None

    def _enter(self, label):
        if not self.counting or asyncio.current_task() is not self.task:
            return None
        self.count += 1
        self.labels.append(label)
        if self.fault is not None and self.fault.at == self.count:
            self.fired = label
            return self.fault
        return None

    @staticmethod
    def _raise(fault):
        raise asyncio.CancelledError() if fault.cancel else RuntimeError("injected fault")

    def _ran(self, label, args):
        if label in self.write_labels:
            self.writes.append((self.phase, args[0] if label == "backend.delete" else args[0].key))

    def _after(self, fault, result):
        if fault is not None and fault.when == "after":
            self._raise(fault)
        if fault is not None and fault.when == "false":
            return False
        return result

    def install(self, owner, name, label):
        original = getattr(owner, name)
        injector = self

        if inspect.iscoroutinefunction(original):

            async def wrapper(*args, **kwargs):
                fault = injector._enter(label)
                if fault is not None and fault.when == "before":
                    injector._raise(fault)
                result = await original(*args, **kwargs)
                injector._ran(label, args)
                return injector._after(fault, result)

        else:

            def wrapper(*args, **kwargs):
                fault = injector._enter(label)
                if fault is not None and fault.when == "before":
                    injector._raise(fault)
                result = original(*args, **kwargs)
                injector._ran(label, args)
                return injector._after(fault, result)

        setattr(owner, name, wrapper)

    def wrap_everything(self, manager, plane):
        for owner, prefix in ((plane.backend, "backend"), (plane.audit, "audit")):
            for name in dir(owner):
                if name.startswith("_") or name in _NOT_CALLS:
                    continue
                try:
                    member = getattr(owner, name)
                except Exception:  # a property that needs state
                    continue
                if inspect.isroutine(member):
                    self.install(owner, name, f"{prefix}.{name}")
        for name in (
            "_append_memory_event",
            "_project_claims_for_entry",
            "_project_entities_for_entry",
            "_record_revision",
            "forget",
            "commit_with_agm_async",
        ):
            self.install(plane, name, f"plane.{name}")
        for name in ("_record_write_event", "_stamp_trace_before_write", "_entry_version"):
            self.install(manager, name, f"manager.{name}")
        self.install(manager.trace_recorder, "record", "trace.record")


async def _entry_state(plane, key):
    entry = await plane.backend.load(key)
    return None if entry is None else (entry.value, entry.to_dict().get("updated_at"))


async def _version(manager, plane, key):
    return await manager._entry_version(plane, key)


@dataclass
class Observed:
    first_error: object
    first_response: object
    claim_after_first: object
    kind: str  # applied | refused | replayed | write_outcome_unknown
    retry_response: object
    first_writes: int
    retry_writes: int


async def _run_case(manager, plane, injector, route, seq, fault, stale):
    key, request_id = f"{route}.{seq}", f"mut_f:{route}:{seq}"
    await manager.commit(plane_id(plane), key=key, value="v0")
    project_id = plane_id(plane)
    seed_version = await _version(manager, plane, key)
    seed_ledger, seed_audit = len(await plane.backend.list_memory_events(memory_key=key)), len(
        plane.audit.get_history(key=key, limit=500)
    )
    injector.writes.clear()
    injector.count, injector.labels, injector.fault, injector.fired = 0, [], fault, None
    injector.phase, injector.task, injector.counting = "first", asyncio.current_task(), True
    first_error = first_response = None
    try:
        first_response = await ROUTES[route](manager, project_id, key, request_id)
    except BaseException as error:  # noqa: BLE001 - CancelledError is the point
        first_error = error
    injector.counting = False
    fired, labels = injector.fired, list(injector.labels)
    claim = await plane.backend.get_write_request(request_id)
    if stale:
        injector.phase = "other"
        other = await manager.commit(project_id, key=key, value="other-value", importance=1.0)
        assert other["success"], "the other write must land for the stale variant to mean anything"
    injector.phase = "retry"
    kind, retry_response = None, None
    try:
        retry_response = await ROUTES[route](manager, project_id, key, request_id)
        if retry_response.get("replayed"):
            kind = "replayed"
        else:
            kind = "applied" if retry_response.get("success") else "refused"
    except ValueError as error:
        assert str(error) == "write_outcome_unknown", f"the retry may only answer 409, not {error!r}"
        kind = "write_outcome_unknown"
    first_writes = sum(1 for phase, k in injector.writes if phase == "first" and k == key)
    retry_writes = sum(1 for phase, k in injector.writes if phase == "retry" and k == key)

    # --- what the store shows ---
    state = await _entry_state(plane, key)
    ledger_rows = len(await plane.backend.list_memory_events(memory_key=key)) - seed_ledger - (1 if stale else 0)
    audit_rows = len(plane.audit.get_history(key=key, limit=500)) - seed_audit - (1 if stale else 0)
    total = first_writes + retry_writes
    assert total <= 1, f"{route}: the write was applied {total} times ({fired=} {fault=} {stale=} {kind=})"
    if kind == "applied":
        assert claim is None and first_writes == 0, "a retry applied although the first attempt claimed or saved"
        assert retry_writes == 1
    if claim is not None:
        assert kind != "applied" and retry_writes == 0, "a claim is never answered by a second write"
    if kind == "replayed":
        assert claim is not None and claim["result"] is not None
        if first_response is not None:
            same_but_for(retry_response, first_response)
    if kind == "write_outcome_unknown":
        assert claim is not None and claim["result"] is None, "409 only for a claim without a result"
    if kind == "refused":
        assert claim is None and total == 0
    assert 0 <= ledger_rows <= 1 and 0 <= audit_rows <= (2 if route == "forget" else 1), (route, ledger_rows, audit_rows)
    assert first_error is None or isinstance(first_error, (RuntimeError, asyncio.CancelledError, ValueError)), first_error
    # the entry: untouched when nothing was written, exactly the route's effect when one write ran
    version = await _version(manager, plane, key)
    if stale:
        if kind == "applied":
            pass  # the first attempt never claimed or saved: applying is the route's normal behaviour
        else:
            assert state is not None and state[0] == "other-value", "a retry overwrote another write with old state"
    elif total == 0:
        assert version == seed_version and (state is not None and state[0] == "v0"), "no write ran, the entry is as seeded"
    else:
        if route == "forget":
            assert state is None
        elif route == "confirm":
            assert state[0] == "v0" and version != seed_version
        else:
            assert state[0] == "v1" and version != seed_version
    entry = await plane.backend.load(key)
    if entry is not None:
        # Rows that do not match the entry are either known to be behind (and then nothing is said) or cannot happen.
        rows, decisions = await plane.backend.load_statement_slots([key])
        assert plane.statement_retry or entry_statements(entry, rows, decisions, plane.statement_salt) is not None, f"{route}: {fault=} {fired=}"
    return Observed(first_error, first_response, claim, kind, retry_response, first_writes, retry_writes), fired, labels


def plane_id(plane):
    return plane._test_project_id


def _faults_for(labels):
    """Every fault to try, given the labels of a clean run (one entry per call)."""
    for index, label in enumerate(labels, start=1):
        for when in ("before", "after"):
            yield Fault(index, when, False)
            if label in _CANCELLABLE:
                yield Fault(index, when, True)
        if label in _FALSE_AFTER_STORE:
            yield Fault(index, "false", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", list(ROUTES))
@pytest.mark.parametrize("kind", KINDS)
async def test_fault_injection_never_applies_one_id_twice(kind, route, tmp_path, monkeypatch, capsys):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    plane = await manager.get_plane(project_id)
    plane._test_project_id = project_id
    injector = Injector(kind)
    injector.wrap_everything(manager, plane)
    try:
        # A clean run discovers the calls (and shows the harness works: one application, then a replay).
        observed, fired, labels = await _run_case(manager, plane, injector, route, "clean", None, False)
        assert observed.first_error is None and fired is None and observed.kind == "replayed"
        assert labels, "the route made calls"
        for required in ("backend.claim_write_request", "backend.store_write_result"):
            assert required in labels
        effect = "backend.delete" if route == "forget" else sorted(injector.write_labels - {"backend.delete"})[0]
        assert effect in labels
        assert labels.index("backend.claim_write_request") < labels.index(effect), "the claim comes before the write"
        assert labels[-1] == "backend.store_write_result", "the result is stored last"
        applications = {"unknown": set(), "applied": 0, "replayed": 0, "refused": 0}
        cases = 0
        for stale in (False, True):
            for fault in _faults_for(labels):
                cases += 1
                observed, fired, _ = await _run_case(manager, plane, injector, route, f"{cases}", fault, stale)
                assert fired == labels[fault.at - 1], "the run made the same calls up to the fault"
                if observed.kind == "write_outcome_unknown":
                    applications["unknown"].add((fault.at, labels[fault.at - 1], fault.when, fault.cancel))
                else:
                    applications[observed.kind] += 1
            # past the last call the route succeeds untouched
            cases += 1
            observed, fired, extra = await _run_case(
                manager, plane, injector, route, f"{cases}", Fault(len(labels) + 1, "before", False), stale
            )
            assert fired is None and observed.first_error is None and observed.kind in ("replayed", "applied")
            assert len(extra) == len(labels), "the call list is stable"
        # the injected faults reached all three outcomes: never-claimed retries applied, claims answered 409, results replayed
        assert applications["applied"] and applications["replayed"] and applications["unknown"], applications
        grouped = {}
        for at, label, when, cancel in sorted(applications["unknown"]):
            grouped.setdefault(f"{label}@{at}", set()).add(f"{when}{'/cancel' if cancel else ''}")
        with capsys.disabled():
            print(
                f"\nfault injection {kind}/{route}: {len(labels)} fault points, {cases} runs, "
                f"{len(applications['unknown'])} distinct faults ended in 409:",
                flush=True,
            )
            for call, modes in grouped.items():
                print(f"    {call}: {', '.join(sorted(modes))}", flush=True)
    finally:
        with contextlib.suppress(Exception):
            await close_manager(kind, manager, project_id)
