"""POST /v1/projects/{id}/trace/seals/{seal_id}/verify (capability trace_seal_verify)."""

import json
import os
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app  # noqa: E402

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
HEADERS = {"X-Bilinc-Sidecar-Token": "secret"}
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}


def client_for(tmp_path):
    return TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret"))


def url(project_id, seal_id):
    return f"/v1/projects/{project_id}/trace/seals/{seal_id}/verify"


async def sealed_project(tmp_path, *, keys=("refund.limit", "other.note")):
    """A project with recalls and a revise, sealed; returns (project id, seal id)."""
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    for key in keys:
        await manager.commit(project_id, key=key, value=f"value of {key}")
    await manager.revise(project_id, key=keys[0], value="changed", trace=TRACE)
    await manager.recall(project_id, query="refund", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    backend = (await manager.get_plane(project_id)).backend
    seal_id = await manager.trace_recorder.seal(backend)
    await manager.close()
    return project_id, seal_id


def test_the_route_is_advertised_and_needs_the_sidecar_token(tmp_path):
    assert "trace_seal_verify" in SIDECAR_CAPABILITIES
    with client_for(tmp_path) as client:
        project_id = str(uuid4())
        assert client.post(url(project_id, "evt_x")).status_code == 401
        assert client.post(url(project_id, "evt_x"), headers={"X-Bilinc-Sidecar-Token": "nope"}).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_good_seal_verifies_and_a_purge_shows_as_tombstoned(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    project_id, seal_id = await sealed_project(tmp_path)
    with client_for(tmp_path) as client:
        response = client.post(url(project_id, seal_id), headers=HEADERS)
        assert response.status_code == 200
        body = response.json()
        assert body == {"seal_id": seal_id, "checked": 2, "ok": True, "tombstoned": 0}  # revise write + recall

        purged = client.post(
            f"/v1/projects/{project_id}/forget",
            json={"key": "refund.limit", "reason": "erasure request", "purge": True, "trace": TRACE},
            headers=HEADERS,
        )
        assert purged.status_code == 200
        again = client.post(url(project_id, seal_id), headers=HEADERS).json()
        assert again == {"seal_id": seal_id, "checked": 2, "ok": True, "tombstoned": 2}
        assert "refund.limit" not in json.dumps(again)


@pytest.mark.asyncio
async def test_a_tampered_row_makes_the_seal_fail(tmp_path):
    project_id, seal_id = await sealed_project(tmp_path)
    manager = ProjectRuntimeManager(tmp_path)
    backend = (await manager.get_plane(project_id)).backend
    conn = backend._get_conn()
    conn.execute("UPDATE trace_events SET source = 'forged' WHERE kind = 'write'")
    conn.commit()
    await manager.close()
    with client_for(tmp_path) as client:
        response = client.post(url(project_id, seal_id), headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"seal_id": seal_id, "checked": 2, "ok": False, "tombstoned": 0}


@pytest.mark.asyncio
async def test_a_deleted_row_makes_the_seal_fail(tmp_path):
    project_id, seal_id = await sealed_project(tmp_path)
    manager = ProjectRuntimeManager(tmp_path)
    backend = (await manager.get_plane(project_id)).backend
    conn = backend._get_conn()
    conn.execute("DELETE FROM trace_events WHERE kind = 'recall'")
    conn.commit()
    await manager.close()
    with client_for(tmp_path) as client:
        body = client.post(url(project_id, seal_id), headers=HEADERS).json()
    assert body["ok"] is False and body["checked"] == 1


@pytest.mark.asyncio
async def test_unknown_seals_and_other_projects_seals_are_404(tmp_path):
    project_id, seal_id = await sealed_project(tmp_path)
    other_project, _ = await sealed_project(tmp_path)
    with client_for(tmp_path) as client:
        unknown = client.post(url(project_id, "evt_does_not_exist"), headers=HEADERS)
        assert unknown.status_code == 404 and unknown.json()["detail"] == "seal_not_found"
        # project B knows nothing about project A's seal, even with a valid token
        cross = client.post(url(other_project, seal_id), headers=HEADERS)
        assert cross.status_code == 404 and cross.json()["detail"] == "seal_not_found"
        bad_project = client.post(url("not-a-uuid", seal_id), headers=HEADERS)
        assert bad_project.status_code == 400
        too_long = client.post(url(project_id, "x" * 300), headers=HEADERS)
        assert too_long.status_code == 400


@pytest.mark.asyncio
async def test_an_event_id_that_is_not_a_seal_is_404(tmp_path):
    project_id, _ = await sealed_project(tmp_path)
    manager = ProjectRuntimeManager(tmp_path)
    backend = (await manager.get_plane(project_id)).backend
    events = [event for event in await backend.list_memory_events() if event.operation != "trace_seal"]
    assert events
    await manager.close()
    with client_for(tmp_path) as client:
        response = client.post(url(project_id, events[0].id), headers=HEADERS)
    assert response.status_code == 404 and response.json()["detail"] == "seal_not_found"
