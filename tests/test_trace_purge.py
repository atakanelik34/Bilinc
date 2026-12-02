"""Purge tombstones the key in trace rows (spec section 12): recall results and write events.

SQLite always; the Postgres variant runs only when BILINC_TEST_POSTGRES_DSN is set.
"""

import os
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import verify_trace_seal
from bilinc.core.trace import tombstone_marker

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}


def manager_for(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    return ProjectRuntimeManager(tmp_path)


async def raw_rows(backend, kind):
    """The stored text of every trace row: (id, kind, ref_id, payload as stored)."""
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT id, kind, ref_id, payload::text AS payload FROM trace_events ORDER BY at, id")
        return [(r["id"], r["kind"], r["ref_id"], r["payload"]) for r in records]
    rows = backend._get_conn().execute("SELECT id, kind, ref_id, payload FROM trace_events ORDER BY at, id").fetchall()
    return [tuple(row) for row in rows]


def mentions(rows, text):
    return [row for row in rows if text in (row[2] or "") or text in row[3]]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_purge_tombstones_recall_and_write_rows_and_seals_still_verify(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    key = "customer.ssn.note"
    await manager.commit(project_id, key=key, value="private note about the customer")
    await manager.commit(project_id, key="refund.limit", value="$25 per customer")
    await manager.revise(project_id, key=key, value="private note, revised", trace=TRACE)
    await manager.confirm(project_id, key=key, trace=TRACE)
    await manager.revise(project_id, key="refund.limit", value="$30 per customer", trace=TRACE)
    await manager.recall(project_id, query="customer ssn note", profile="balanced", trace=TRACE)
    await manager.recall(project_id, query="refund limit", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    first_seal = await manager.trace_recorder.seal(backend)
    before = await raw_rows(backend, kind)
    named = mentions(before, key)
    assert {row[1] for row in named} == {"recall", "write"}  # the test really starts with both kinds holding K
    other_before = [row for row in before if row not in named]
    assert other_before and mentions(other_before, "refund.limit")

    result = await manager.forget(project_id, key=key, reason="erasure request", purge=True, trace=TRACE)

    # revise + confirm + the purge's own write event, plus the recalls that returned the key
    assert result["purged"]["trace_events"] == len(named) + 1
    after = await raw_rows(backend, kind)
    assert mentions(after, key) == []
    marker = tombstone_marker(backend.trace_salt, key)
    tombstoned = mentions(after, marker)
    assert len(tombstoned) == result["purged"]["trace_events"]
    # rows that never named the key are byte-identical
    assert [row for row in after if row[0] in {r[0] for r in other_before}] == other_before
    # the write rows keep their kind and op but carry the marker in payload.key and ref_id
    writes = [row for row in tombstoned if row[1] == "write"]
    assert writes and all(row[2] == marker and '"purged": true' in row[3] for row in writes)

    # sealed rows verify with their tombstones counted; the purge's own (unsealed) event seals later
    check = await verify_trace_seal(backend, first_seal)
    assert check["ok"] is True and check["tombstoned"] == len(named)
    second_seal = await manager.trace_recorder.seal(backend)
    check = await verify_trace_seal(backend, second_seal)
    assert check["ok"] is True and check["tombstoned"] == 1
    assert not [row for row in await backend.list_trace_events(unsealed_only=True)]
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_purge_matches_the_key_exactly_not_by_prefix_or_at_sign(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await manager.commit(project_id, key="deal", value="short key value")
    await manager.commit(project_id, key="deal@acme", value="key with an at sign")
    await manager.revise(project_id, key="deal", value="short key value 2", trace=TRACE)
    await manager.revise(project_id, key="deal@acme", value="key with an at sign 2", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    backend = plane.backend

    result = await manager.forget(project_id, key="deal", reason="erasure request", purge=True, trace=TRACE)

    assert result["purged"]["trace_events"] == 2  # the revise and the purge event of "deal" only
    rows = await raw_rows(backend, kind)
    still_named = [row for row in rows if row[1] == "write" and "deal@acme" in row[3]]
    assert len(still_named) == 1 and still_named[0][2].startswith("deal@acme@")
    assert not [row for row in rows if (row[2] or "").startswith("deal@") and not row[2].startswith("deal@acme@")]
    await manager.close()


@pytest.mark.asyncio
async def test_purge_with_only_its_own_write_event_counts_one(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="lonely", value="v")
    result = await manager.forget(project_id, key="lonely", reason="erasure request", purge=True)
    # the purge's own write event is tombstoned too
    assert result["purged"]["trace_events"] == 1
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_purge_retry_after_a_failed_trace_tombstone_still_clears_the_key(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    key = "customer.ssn.note"
    await manager.commit(project_id, key=key, value="private note about the customer")
    await manager.revise(project_id, key=key, value="private note, revised", trace=TRACE)
    await manager.recall(project_id, query="customer ssn note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    backend = plane.backend
    real = backend.tombstone_trace_digest
    calls = []

    async def failing_once(digest, before=None):
        calls.append(digest)
        if len(calls) == 1:
            raise RuntimeError("store hiccup")
        return await real(digest, before=before)

    monkeypatch.setattr(backend, "tombstone_trace_digest", failing_once)

    with pytest.raises(ValueError, match="trace_cleanup_incomplete"):
        await manager.forget(project_id, key=key, reason="erasure request", purge=True, trace=TRACE)
    assert mentions(await raw_rows(backend, kind), key)  # the failed tombstone left key names behind ...
    assert await backend.load(key) is None  # ... after the data was removed (the ledger scrubs what is left)

    retry = await manager.forget(project_id, key=key, reason="erasure request", purge=True, trace=TRACE)

    assert retry["success"] is True and retry["removed"] is False
    assert retry["purged"]["trace_events"] >= 3  # revise, the recall, and the first purge's own write event
    assert mentions(await raw_rows(backend, kind), key) == []

    # Fully purged now: a third purge is an idempotent success (the ledger row is the evidence), a never-seen key is not.
    third = await manager.forget(project_id, key=key, reason="erasure request", purge=True, trace=TRACE)
    assert third["success"] is True and third["removed"] is False and mentions(await raw_rows(backend, kind), key) == []
    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.forget(project_id, key="never-existed", reason="erasure request", purge=True, trace=TRACE)
    await manager.close()
