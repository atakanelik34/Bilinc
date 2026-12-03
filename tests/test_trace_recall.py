import asyncio
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.core.trace import keyed


@pytest.mark.asyncio
async def test_recall_returns_before_the_trace_write_finishes(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="Refunds auto-approve up to $25")
    plane = await manager.get_plane(project_id)
    gate = asyncio.Event()
    original = plane.backend.append_trace_event

    original_bulk = plane.backend.append_trace_events

    async def blocked(row):
        await gate.wait()
        return await original(row)

    async def blocked_bulk(rows):
        await gate.wait()
        return await original_bulk(rows)

    # The recorder writes a batch through append_trace_events and falls back to append_trace_event: block both.
    plane.backend.append_trace_event = blocked
    plane.backend.append_trace_events = blocked_bulk
    try:
        result = await asyncio.wait_for(
            manager.recall(
                project_id,
                query="refund limit",
                profile="balanced",
                trace={"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code"},
            ),
            timeout=2,
        )
        assert list(result)[0] == "recall_id"
        assert result["recall_id"].startswith("rcl_")
        assert await original.__self__.list_trace_events(kind="recall") == []
    finally:
        gate.set()
    await manager.trace_recorder.drain()

    rows = await plane.backend.list_trace_events(kind="recall")
    assert [row["id"] for row in rows] == [result["recall_id"]]
    assert rows[0]["source"] == "mcp:Claude Code"
    assert rows[0]["actor_id_hash"] == keyed(plane.backend.trace_salt, "a" * 64)
    assert rows[0]["payload"]["results"][0]["key"] == "refund.limit"
    assert "query" not in rows[0]["payload"]  # query text is never stored without trace detail
    assert manager.trace_recorder.drop_total == 0
    await manager.close()


@pytest.mark.asyncio
async def test_time_window_recall_is_logged_too(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="deploy.note", value="deployed")

    result = await manager.recall(project_id, query="what changed today", profile="balanced")
    await manager.trace_recorder.drain()

    assert result["recall_id"].startswith("rcl_")
    plane = await manager.get_plane(project_id)
    assert [row["id"] for row in await plane.backend.list_trace_events(kind="recall")] == [result["recall_id"]]
    await manager.close()


@pytest.mark.asyncio
async def test_a_failing_trace_write_never_fails_recall_and_is_counted(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")
    plane = await manager.get_plane(project_id)

    async def broken(row):
        raise RuntimeError("disk full")

    plane.backend.append_trace_event = broken
    plane.backend.append_trace_events = lambda rows: broken(rows)  # the batch path fails too; rows then go one by one
    result = await manager.recall(project_id, query="k", profile="balanced")
    await manager.trace_recorder.drain()
    assert result["recall_id"].startswith("rcl_")
    assert result["results"][0]["key"] == "k"
    assert manager.trace_recorder.drop_total == 1
    await manager.close()


@pytest.mark.asyncio
async def test_a_row_that_cannot_be_built_never_fails_recall_and_is_counted(tmp_path, monkeypatch):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")

    def explode(**_):
        raise ValueError("bad row")

    monkeypatch.setattr("bilinc.cloud.runtime.build_recall_event", explode)
    result = await manager.recall(project_id, query="k", profile="balanced")
    assert result["recall_id"].startswith("rcl_")
    assert result["results"][0]["key"] == "k"
    assert manager.trace_recorder.drop_total == 1
    await manager.close()


@pytest.mark.asyncio
async def test_closing_the_manager_flushes_pending_trace_writes(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")
    result = await manager.recall(project_id, query="k", profile="balanced")
    await manager.close()  # no explicit drain
    assert manager.trace_recorder.drop_total == 0
    reopened = ProjectRuntimeManager(tmp_path)
    plane = await reopened.get_plane(project_id)
    assert [row["id"] for row in await plane.backend.list_trace_events(kind="recall")] == [result["recall_id"]]
    await reopened.close()


def test_sidecar_recall_accepts_trace_and_advertises_the_capability(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app

    assert "recall_trace" in SIDECAR_CAPABILITIES
    project_id = str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{project_id}/commit", json={"key": "k", "value": "v"}, headers=headers)
        response = client.post(
            f"/v1/projects/{project_id}/recall",
            json={"query": "k", "trace": {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}},
            headers=headers,
        )
        health = client.get("/health", headers=headers).json()
    assert response.status_code == 200
    assert response.json()["recall_id"].startswith("rcl_")
    assert health["trace_drop_total"] == 0
    assert health["trace_purge_sweep_failure_total"] == 0
