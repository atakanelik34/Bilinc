"""Contract v2: a commit that changed the entry logs a `server_observed` write trace event (draft 3.2)."""

from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager, entry_version
from bilinc.core.trace import WRITE_OPS, keyed
from tests.contract_v2_support import KINDS, close_manager, open_manager

TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}


async def write_events(manager, project_id):
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    return await plane.backend.list_trace_events(kind="write")


async def current_version(manager, project_id, key):
    plane = await manager.get_plane(project_id)
    return entry_version((await plane.backend.load(key)).to_dict())


def test_commit_is_a_write_op():
    assert "commit" in WRITE_OPS


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_new_key_logs_a_commit_event_and_an_existing_key_a_revise_event(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())

    first = await manager.commit(project_id, key="refund.limit", value="$40", trace=TRACE)
    second = await manager.commit(project_id, key="refund.limit", value="$25", trace=TRACE)
    assert first["success"] and second["success"]

    commit_event, revise_event = await write_events(manager, project_id)
    assert commit_event["payload"]["op"] == "commit" and revise_event["payload"]["op"] == "revise"
    assert commit_event["ref_id"] == f"refund.limit@{first['entry_version']}"
    assert revise_event["ref_id"] == f"refund.limit@{second['entry_version']}"
    assert commit_event["trust"] == "server_observed"
    assert commit_event["source"] == "mcp:Claude Code" and commit_event["session_id"] == "s-trace"
    plane = await manager.get_plane(project_id)
    salt = plane.backend.trace_salt
    assert commit_event["actor_id_hash"] == keyed(salt, "a" * 64)
    assert commit_event["connection"] == keyed(salt, "c" * 64)
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
async def test_a_commit_without_trace_logs_nothing_as_before(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v", source="api", session_id="s-1")
    assert await write_events(manager, project_id) == []
    await manager.close()


@pytest.mark.asyncio
async def test_an_unchanged_version_logs_nothing(tmp_path, monkeypatch):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v", trace=TRACE)
    plane = await manager.get_plane(project_id)
    stored = await current_version(manager, project_id, "k")

    async def same_version(plane_arg, key):  # the write left the entry as it was
        return stored

    monkeypatch.setattr(manager, "_entry_version", same_version)
    result = await manager.commit(project_id, key="k", value="v2", trace=TRACE)
    assert result["success"] and result["entry_version"] == stored
    assert [e["payload"]["op"] for e in await write_events(manager, project_id)] == ["commit"]
    assert plane is await manager.get_plane(project_id)
    await manager.close()


@pytest.mark.asyncio
async def test_an_agm_refusal_logs_nothing(tmp_path, monkeypatch):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")
    plane = await manager.get_plane(project_id)

    class Refused:
        success = False
        operation = None
        affected_keys: list = []
        removed_keys: list = []

    async def refuse(**kwargs):
        return Refused()

    monkeypatch.setattr(plane, "commit_with_agm_async", refuse)
    result = await manager.commit(project_id, key="k", value="other", trace=TRACE)
    assert result["success"] is False and result["entry_version"] is None
    assert await write_events(manager, project_id) == []
    await manager.close()


@pytest.mark.asyncio
async def test_if_absent_conflict_logs_nothing(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v", trace=TRACE)
    with pytest.raises(ValueError, match="memory_exists"):
        await manager.commit(project_id, key="k", value="v2", if_absent=True, trace=TRACE)
    assert len(await write_events(manager, project_id)) == 1
    await manager.close()


@pytest.mark.asyncio
async def test_without_a_pepper_the_event_is_dropped_and_counted_and_the_write_succeeds(tmp_path, monkeypatch):
    monkeypatch.delenv("BILINC_TRACE_PEPPER")
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    drops = manager.trace_recorder.drop_total
    result = await manager.commit(project_id, key="k", value="v", trace=TRACE)
    assert result["success"] and result["entry_version"]
    assert manager.trace_recorder.drop_total == drops + 1
    plane = await manager.get_plane(project_id)
    assert (await plane.backend.load("k")).value == "v"
    await manager.close()


@pytest.mark.asyncio
async def test_a_secret_shaped_trace_label_is_rejected_like_on_revise(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    with pytest.raises(ValueError, match="secret_detected"):
        await manager.commit(project_id, key="k", value="v", trace={**TRACE, "session_id": "ghp_" + "a1B2c3D4e5" * 4})
    plane = await manager.get_plane(project_id)
    assert await plane.backend.load("k") is None
    await manager.close()
