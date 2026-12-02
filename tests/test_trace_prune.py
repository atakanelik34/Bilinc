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
