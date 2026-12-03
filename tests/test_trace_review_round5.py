"""Fixes from the whole-module review of Trace M1 (round 5): one test per finding.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import time

import pytest

from tests.test_trace_purged import KINDS, TRACE, seeded
from tests.test_trace_review_round4 import purged_pair


# --- 1: a recall that overlaps a workspace purge writes nothing into a re-created project ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_recall_overlapping_a_workspace_purge_logs_nothing_and_recreates_nothing(kind, tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_PURGE_ENABLED", "1")
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real = manager._recall_payload

    async def read_then_workspace_purge(*args, **kwargs):
        payload = await real(*args, **kwargs)  # the read returned KEY
        await manager.purge_project(project_id)  # meanwhile the whole project is deleted
        return payload

    monkeypatch.setattr(manager, "_recall_payload", read_then_workspace_purge)
    drops = manager.trace_recorder.drop_total
    result = await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)

    assert result["recall_id"].startswith("rcl_")
    assert manager.trace_recorder.drop_total == drops + 1  # counted, not written anywhere
    assert manager.normalize_project_id(project_id) not in manager._planes  # no plane was opened again
    if kind == "sqlite":
        assert not manager.project_dir(manager.normalize_project_id(project_id)).exists()
    await manager.close()


# --- 2: a rollback whose stamp is refused changes nothing, so the same preview can run again ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_rollback_whose_stamp_fails_deletes_nothing_and_can_run_again(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend, snapshot, (first, second) = await purged_pair(kind, tmp_path, monkeypatch)
    extra = "rb:c@acme.com"
    await manager.commit(project_id, key=extra, value="c")  # not in the snapshot: the rollback would delete it
    preview = await manager.rollback_preview(project_id, snapshot_id=snapshot.id)
    root = preview["current_root_hash"]
    real = backend.mark_trace_rewritten

    async def broken(key):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(backend, "mark_trace_rewritten", broken)
    with pytest.raises(ValueError, match="audit_store_unavailable"):
        await manager.rollback_execute(project_id, snapshot_id=snapshot.id, reason="restore", expected_current_root=root)
    assert await backend.load(extra) is not None  # nothing deleted
    assert await backend.load(first) is None and await backend.load(second) is None  # nothing restored

    monkeypatch.setattr(backend, "mark_trace_rewritten", real)
    result = await manager.rollback_execute(project_id, snapshot_id=snapshot.id, reason="restore", expected_current_root=root)
    assert result["counts"] == {"created": 2, "updated": 0, "deleted": 1}  # the same preview runs again
    await manager.close()


# --- 3: a recall's row is timed after the plane is open (a slow open does not push it back) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_recall_row_is_timed_after_a_slow_plane_open_and_before_the_read(kind, tmp_path, monkeypatch):
    manager, project_id, plane, backend = await seeded(kind, tmp_path, monkeypatch)
    real_get_plane, real_payload = manager.get_plane, manager._recall_payload
    marks = {}

    async def slow_get_plane(*args, **kwargs):
        await asyncio.sleep(0.2)  # a long wait for the plane (another project's open, a migration lock)
        opened = await real_get_plane(*args, **kwargs)
        marks.setdefault("opened", time.time())
        return opened

    async def timed_payload(*args, **kwargs):
        marks["read"] = time.time()
        return await real_payload(*args, **kwargs)

    monkeypatch.setattr(manager, "get_plane", slow_get_plane)
    monkeypatch.setattr(manager, "_recall_payload", timed_payload)
    result = await manager.recall(project_id, query="customer note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain(backend)

    [row] = [r for r in await backend.list_trace_events() if r["id"] == result["recall_id"]]
    assert marks["opened"] <= row["at"] <= marks["read"]
    await manager.close()
