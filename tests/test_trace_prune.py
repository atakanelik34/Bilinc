"""Retention: prune whole sealed batches, log a `trace_prune` ledger event, verify reports `pruned`.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import json
import os
import time
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import prune_trace, seal_pending, verify_trace_seal
from bilinc.core.event_ledger import EventOperation
from bilinc.core.trace import build_recall_event

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app  # noqa: E402

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
HEADERS = {"X-Bilinc-Sidecar-Token": "secret"}
DAY = 86400.0


def manager_for(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    return ProjectRuntimeManager(tmp_path)


def row(backend, at, key="k"):
    return build_recall_event(
        query="q", profile="balanced", results=[{"key": key}], at=at, attribution=None, salt=backend.trace_salt
    )


async def history(manager, project_id):
    """Three seals and an unsealed row: old (200 d), mixed (one row 200 d, one 1 d), recent (1 d); unsealed 300 d."""
    await manager.commit(project_id, key="seed", value="v")
    backend = (await manager.get_plane(project_id)).backend
    now = time.time()
    await backend.append_trace_events([row(backend, now - 200 * DAY + i, key=f"old-{i}") for i in range(3)])
    old = await seal_pending(backend)
    await backend.append_trace_events([row(backend, now - 200 * DAY, key="mixed-old"), row(backend, now - 1 * DAY, key="mixed-new")])
    mixed = await seal_pending(backend)
    await backend.append_trace_events([row(backend, now - 1 * DAY + i, key=f"new-{i}") for i in range(2)])
    recent = await seal_pending(backend)
    unsealed = row(backend, now - 300 * DAY, key="unsealed-old")  # older than any cutoff, but never sealed
    await backend.append_trace_events([unsealed])
    return backend, {"old": old, "mixed": mixed, "recent": recent, "unsealed": unsealed["id"]}, now


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_prune_removes_only_whole_sealed_batches_older_than_the_cutoff(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)

    result = await prune_trace(backend, now - 90 * DAY)

    assert result == {"seals_pruned": 1, "rows_pruned": 3}
    remaining = await backend.list_trace_events()
    assert len(remaining) == 5  # mixed (2) + recent (2) + the unsealed row (1); the old batch (3) is gone
    assert not [r for r in remaining if r["sealed_by"] == seals["old"]]
    assert len([r for r in remaining if r["sealed_by"] == seals["mixed"]]) == 2, "a partial batch stays whole"
    assert [r["id"] for r in remaining if r["id"] == seals["unsealed"]] == [seals["unsealed"]], "unsealed rows are never pruned"
    assert (await verify_trace_seal(backend, seals["mixed"]))["ok"] is True
    assert (await verify_trace_seal(backend, seals["recent"]))["ok"] is True
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_prune_writes_a_trace_prune_ledger_event_that_lists_the_seals(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)
    before = len(await backend.list_memory_events())

    await prune_trace(backend, now - 90 * DAY)

    events = await backend.list_memory_events(operation=EventOperation.TRACE_PRUNE.value)
    assert len(events) == 1 and len(await backend.list_memory_events()) == before + 1
    body = events[0].payload_json
    body = json.loads(body) if isinstance(body, str) else body
    assert body["seals"] == [{"seal_id": seals["old"], "count": 3}]
    assert body["seals_pruned"] == 1 and body["rows_pruned"] == 3
    assert body["older_than"] == pytest.approx(now - 90 * DAY)
    assert EventOperation.TRACE_PRUNE.value == "trace_prune"
    assert list(EventOperation)[-1] is EventOperation.TRACE_PRUNE  # appended last: existing values keep their place

    again = await prune_trace(backend, now - 90 * DAY)  # nothing left to prune: no second event
    assert again == {"seals_pruned": 0, "rows_pruned": 0}
    assert len(await backend.list_memory_events(operation=EventOperation.TRACE_PRUNE.value)) == 1
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_verify_of_a_pruned_seal_says_pruned_not_failed(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)
    assert (await verify_trace_seal(backend, seals["old"]))["ok"] is True

    await prune_trace(backend, now - 90 * DAY)

    assert await verify_trace_seal(backend, seals["old"]) == {"checked": 0, "ok": True, "tombstoned": 0, "pruned": True}
    assert "pruned" not in await verify_trace_seal(backend, seals["recent"])
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_rows_deleted_without_a_prune_event_still_fail_verification(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)
    # an outsider removes the whole old batch by hand: no ledger event explains it
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute("DELETE FROM trace_events WHERE sealed_by = $1", seals["old"])
    else:
        backend._get_conn().execute("DELETE FROM trace_events WHERE sealed_by = ?", (seals["old"],))
        backend._get_conn().commit()
    assert await verify_trace_seal(backend, seals["old"]) == {"checked": 0, "ok": False, "tombstoned": 0}
    await manager.close()


@pytest.mark.asyncio
async def test_a_batch_that_is_not_exactly_its_seal_is_left_alone(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)
    backend._get_conn().execute("DELETE FROM trace_events WHERE id IN (SELECT id FROM trace_events WHERE sealed_by = ? LIMIT 1)", (seals["old"],))
    backend._get_conn().commit()

    assert await prune_trace(backend, now - 90 * DAY) == {"seals_pruned": 0, "rows_pruned": 0}
    assert len(await backend.list_trace_events(sealed_by=seals["old"])) == 2  # kept as evidence of the loss
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_route_prunes_by_days_and_is_advertised(kind, tmp_path, monkeypatch):
    assert "trace_prune" in SIDECAR_CAPABILITIES
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)
    await manager.close()
    url = f"/v1/projects/{project_id}/trace/prune"
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        assert client.post(url, json={"older_than_days": 90}).status_code == 401
        for bad in ({}, {"older_than_days": 0}, {"older_than_days": "90"}, {"older_than_days": True}, {"older_than_days": 99999}):
            assert client.post(url, json=bad, headers=HEADERS).status_code == 422, bad
        assert client.post("/v1/projects/not-a-uuid/trace/prune", json={"older_than_days": 90}, headers=HEADERS).status_code == 400

        response = client.post(url, json={"older_than_days": 90}, headers=HEADERS)
        assert response.status_code == 200
        body = response.json()
        assert body["seals_pruned"] == 1 and body["rows_pruned"] == 3
        assert body["older_than"] == pytest.approx(time.time() - 90 * DAY, abs=60)
        verified = client.post(f"/v1/projects/{project_id}/trace/seals/{seals['old']}/verify", headers=HEADERS).json()
        assert verified == {"seal_id": seals["old"], "checked": 0, "ok": True, "tombstoned": 0, "pruned": True}
        again = client.post(url, json={"older_than_days": 90}, headers=HEADERS).json()
        assert again["seals_pruned"] == 0 and again["rows_pruned"] == 0


async def many_old_seals(backend, count, *, rows_each=2):
    """`count` sealed batches, all 200 days old, `rows_each` rows apiece."""
    now = time.time()
    seals = []
    for index in range(count):
        await backend.append_trace_events(
            [row(backend, now - 200 * DAY + index * 10 + n, key=f"old-{index}-{n}") for n in range(rows_each)]
        )
        seals.append(await seal_pending(backend))
    return seals, now


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_prune_takes_the_trace_lane_per_chunk_so_writes_interleave_without_drops(kind, tmp_path, monkeypatch):
    """A big prune used to hold the lane for every chunk, so the bounded write queue overflowed and rows were dropped.

    Deterministic on purpose: the rows are fed from inside each chunk instead of by a wall-clock feeder, which on
    Postgres overflowed the 4-row queue whenever a chunk's DELETE ran longer than about four feeder periods.
    """
    import asyncio

    from bilinc.cloud import trace_log
    from bilinc.cloud.trace_log import TraceRecorder

    monkeypatch.setattr(trace_log, "PRUNE_EVENT_SEALS", 2)
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    backend = (await manager.get_plane(project_id)).backend
    seals, now = await many_old_seals(backend, 12)

    recorder = TraceRecorder(max_queue=4, seal_interval=3600)
    real_delete = backend.delete_trace_batches
    per_chunk, fed = 3, {"n": 0}  # fewer rows per chunk than the queue holds

    async def feeding_delete(ids, older_than):
        # The live writes that arrive while a chunk holds the lane, no timing involved: three per chunk. If the
        # lane were held across chunks they would pile up (6 chunks x 3 rows against a queue of 4) and overflow;
        # released between chunks, the writer lands each chunk's rows before the next chunk starts.
        for _ in range(per_chunk):
            recorder.record(backend, row(backend, time.time(), key=f"live-{fed['n']}"))
            fed["n"] += 1
        await asyncio.sleep(0)  # the chunk "takes a moment": the writer gets to run (and queue for the lane)
        return await real_delete(ids, older_than)

    backend.delete_trace_batches = feeding_delete
    result = await recorder.prune(backend, now - 90 * DAY)
    await recorder.drain()

    assert result["seals_pruned"] == 12 and result["rows_pruned"] == 24
    assert fed["n"] == 6 * per_chunk, "live writes arrived during every chunk"
    assert recorder.drop_total == 0, "writes were never starved into an overflow"
    live = [r for r in await backend.list_trace_events() if r["sealed_by"] is None]
    assert len([r for r in live if "live-" in repr(r["payload"])]) == fed["n"]
    await recorder.close()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_prune_caps_rows_per_call_and_says_there_is_more(kind, tmp_path, monkeypatch):
    from bilinc.cloud import trace_log
    from bilinc.cloud.trace_log import TraceRecorder

    monkeypatch.setattr(trace_log, "PRUNE_MAX_ROWS", 5)
    monkeypatch.setattr(trace_log, "PRUNE_EVENT_SEALS", 2)
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="seed", value="v")
    backend = (await manager.get_plane(project_id)).backend
    seals, now = await many_old_seals(backend, 5)  # 10 rows
    recorder = TraceRecorder()

    first = await recorder.prune(backend, now - 90 * DAY)
    assert first["more"] is True and first["rows_pruned"] >= 5 and first["seals_pruned"] < 5
    second = await recorder.prune(backend, now - 90 * DAY)
    assert second["seals_pruned"] == 5 - first["seals_pruned"]
    assert "more" not in second
    assert await recorder.prune(backend, now - 90 * DAY) == {"seals_pruned": 0, "rows_pruned": 0}
    await recorder.close()
    await manager.close()


@pytest.mark.asyncio
async def test_the_retention_floor_is_30_days(tmp_path):
    from bilinc.cloud.trace_log import PRUNE_MIN_DAYS

    assert PRUNE_MIN_DAYS == 30
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    with pytest.raises(ValueError, match="invalid_request"):
        await manager.prune_trace(project_id, older_than_days=29)
    assert (await manager.prune_trace(project_id, older_than_days=30))["seals_pruned"] == 0
    await manager.close()
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        url = f"/v1/projects/{project_id}/trace/prune"
        assert client.post(url, json={"older_than_days": 29}, headers=HEADERS).status_code == 422
        assert client.post(url, json={"older_than_days": 30}, headers=HEADERS).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_verify_only_trusts_prune_events_that_prune_wrote(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend, seals, now = await history(manager, project_id)
    # the old batch vanishes without prune
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute("DELETE FROM trace_events WHERE sealed_by = $1", seals["old"])
    else:
        backend._get_conn().execute("DELETE FROM trace_events WHERE sealed_by = ?", (seals["old"],))
        backend._get_conn().commit()
    listed = {"older_than": 1.0, "seals": [{"seal_id": seals["old"], "count": 3}], "seals_pruned": 1, "rows_pruned": 3}
    expected = {"checked": 0, "ok": False, "tombstoned": 0}

    # an event that lists the seal but was not written by prune (wrong source)
    await backend.append_memory_event(
        operation=EventOperation.TRACE_PRUNE.value,
        subject=f"trace-prune:{seals['old']}..{seals['old']}",
        source="someone.else",
        payload_json=listed,
    )
    assert await verify_trace_seal(backend, seals["old"]) == expected
    # right source, but its subject does not match the seals it lists
    await backend.append_memory_event(
        operation=EventOperation.TRACE_PRUNE.value,
        subject="trace-prune:evt_a..evt_b",
        source="bilinc.cloud.trace",
        payload_json=listed,
    )
    assert await verify_trace_seal(backend, seals["old"]) == expected
    # right source and subject, but its totals do not add up
    await backend.append_memory_event(
        operation=EventOperation.TRACE_PRUNE.value,
        subject=f"trace-prune:{seals['old']}..{seals['old']}",
        source="bilinc.cloud.trace",
        payload_json={**listed, "rows_pruned": 99},
    )
    assert await verify_trace_seal(backend, seals["old"]) == expected
    # one that has the shape prune writes is trusted
    await backend.append_memory_event(
        operation=EventOperation.TRACE_PRUNE.value,
        subject=f"trace-prune:{seals['old']}..{seals['old']}",
        source="bilinc.cloud.trace",
        payload_json=listed,
    )
    assert (await verify_trace_seal(backend, seals["old"]))["pruned"] is True
    await manager.close()
