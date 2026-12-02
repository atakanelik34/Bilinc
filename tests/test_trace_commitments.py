"""Key commitments (spec section 5.1 / 12): trace hashes commit to HMAC(project salt, key), never the key name.

A purge swaps the key name for that same digest, so a tombstoned row re-hashes to the hash it was stored with
and seal verification needs no exemption for purged rows. SQLite always; Postgres when BILINC_TEST_POSTGRES_DSN is set.
"""

import copy
import hashlib
import hmac
import json
import os
import uuid
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import verify_trace_seal
from bilinc.core.trace import canonical_event_hash, key_digest, tombstone_marker
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}
KEY = "customer.jane@acme.com.note"


def manager_for(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    return ProjectRuntimeManager(tmp_path)


async def forge_payload(backend, kind, row_id, payload):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute("UPDATE trace_events SET payload = $2::jsonb WHERE id = $1", row_id, json.dumps(payload))
        return
    conn = backend._get_conn()
    conn.execute("UPDATE trace_events SET payload = ? WHERE id = ?", (json.dumps(payload), row_id))
    conn.commit()


async def forge_column(backend, kind, row_id, column, value):
    assert column in {"ref_id", "source"}
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute(f"UPDATE trace_events SET {column} = $2 WHERE id = $1", row_id, value)
        return
    conn = backend._get_conn()
    conn.execute(f"UPDATE trace_events SET {column} = ? WHERE id = ?", (value, row_id))
    conn.commit()


async def seeded(manager, project_id):
    await manager.commit(project_id, key=KEY, value="private note")
    await manager.commit(project_id, key="refund.limit", value="$25")
    await manager.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await manager.recall(project_id, query="jane note", profile="balanced", trace=TRACE)
    await manager.recall(project_id, query="refund", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    return plane.backend


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_after_a_purge_every_row_re_hashes_to_its_stored_hash(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend = await seeded(manager, project_id)
    before = {row["id"]: row["event_hash"] for row in await backend.list_trace_events()}
    seal_id = await manager.trace_recorder.seal(backend)

    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert result["purged"]["trace_events"] >= 3  # revise, the recall, the purge's own event

    rows = await backend.list_trace_events()
    assert KEY not in repr(rows)
    tombstoned = [row for row in rows if "purged:" in json.dumps(row["payload"])]
    assert tombstoned
    for row in rows:
        # no exemption: tombstoned rows hash to exactly what they were stored with
        assert canonical_event_hash(row, backend.trace_salt) == row["event_hash"]
        if row["id"] in before:
            assert row["event_hash"] == before[row["id"]]
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    later = await manager.trace_recorder.seal(backend)
    assert (await verify_trace_seal(backend, later))["ok"] is True
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_row_forged_into_a_tombstone_or_edited_after_a_purge_fails_verify(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend = await seeded(manager, project_id)
    seal_id = await manager.trace_recorder.seal(backend)
    rows = await backend.list_trace_events(sealed_by=seal_id)
    recall = next(r for r in rows if r["kind"] == "recall" and r["payload"]["results"][0]["key"] == "refund.limit")
    write = next(r for r in rows if r["kind"] == "write")
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True

    # 1. flag a live row as purged without changing anything else (the old exemption would have skipped it)
    forged = copy.deepcopy(recall["payload"])
    forged["results"][0]["purged"] = True
    await forge_payload(backend, kind, recall["id"], forged)
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_payload(backend, kind, recall["id"], recall["payload"])
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True

    # 2. a write row with a top-level purged flag and a different version
    forged = {**write["payload"], "purged": True, "entry_version": "v9_forged"}
    await forge_payload(backend, kind, write["id"], forged)
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_payload(backend, kind, write["id"], write["payload"])

    # 3. after a real purge, edit a tombstoned row's other fields, swap its marker, or change its source
    await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    purged = next(r for r in await backend.list_trace_events(sealed_by=seal_id) if r["kind"] == "write")
    assert purged["payload"]["purged"] is True

    await forge_payload(backend, kind, purged["id"], {**purged["payload"], "entry_version": "v9_forged"})
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_payload(backend, kind, purged["id"], {**purged["payload"], "key": tombstone_marker(backend.trace_salt, "other")})
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_payload(backend, kind, purged["id"], {**purged["payload"], "key": KEY})  # flag says purged, key is raw
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_payload(backend, kind, purged["id"], purged["payload"])
    await forge_column(backend, kind, purged["id"], "source", "forged")
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_column(backend, kind, purged["id"], "source", purged["source"])
    await forge_column(backend, kind, purged["id"], "ref_id", "purged:" + "0" * 64)
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False
    await forge_column(backend, kind, purged["id"], "ref_id", purged["ref_id"])
    assert (await verify_trace_seal(backend, seal_id))["ok"] is True
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_marker_is_a_salted_digest_that_the_salt_alone_can_recompute(kind, tmp_path, monkeypatch):
    manager = manager_for(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    backend = await seeded(manager, project_id)
    result = await manager.forget(project_id, key=KEY, reason="erasure request", purge=True, trace=TRACE)

    marker = tombstone_marker(backend.trace_salt, KEY)
    assert marker == "purged:" + hmac.new(backend.trace_salt, KEY.encode(), hashlib.sha256).hexdigest()
    assert marker != "purged:" + hashlib.sha256(KEY.encode()).hexdigest()[:12]
    assert not marker.startswith("purged:" + hashlib.sha256(KEY.encode()).hexdigest()[:12])
    assert key_digest(b"another salt" * 3, KEY) != key_digest(backend.trace_salt, KEY)
    stored = json.dumps(await backend.list_trace_events())
    assert marker in stored and hashlib.sha256(KEY.encode()).hexdigest()[:12] not in stored

    # the salt is never part of an API result
    page = await manager.recall_log(project_id, limit=10)
    for blob in (json.dumps(result, default=str), json.dumps(page, default=str)):
        assert backend.trace_salt.hex() not in blob and marker not in blob
    await manager.close()


@pytest.mark.asyncio
async def test_the_salt_is_stable_across_restarts_and_differs_between_projects(tmp_path):
    first = SQLiteBackend(str(tmp_path / "a.db"))
    await first.init()
    salt = first.trace_salt
    assert isinstance(salt, bytes) and len(salt) == 32
    await first.close()
    again = SQLiteBackend(str(tmp_path / "a.db"))
    await again.init()
    assert again.trace_salt == salt
    other = SQLiteBackend(str(tmp_path / "b.db"))
    await other.init()
    assert other.trace_salt != salt
    await again.close()
    await other.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
async def test_postgres_salt_is_per_schema_stable_and_shared_by_two_workers():
    pytest.importorskip("asyncpg")
    pytest.importorskip("pgvector")
    from bilinc.storage.postgres import PostgresBackend

    schema = f"bilinc_p_{uuid.uuid4().hex}"
    other_schema = f"bilinc_p_{uuid.uuid4().hex}"
    first = PostgresBackend(dsn=DSN, schema=schema)
    second = PostgresBackend(dsn=DSN, schema=schema)
    other = PostgresBackend(dsn=DSN, schema=other_schema)
    try:
        await first.init()
        await second.init()
        await other.init()
        assert len(first.trace_salt) == 32
        assert second.trace_salt == first.trace_salt
        assert other.trace_salt != first.trace_salt
        await first.close()
        restarted = PostgresBackend(dsn=DSN, schema=schema)
        await restarted.init()
        assert restarted.trace_salt == second.trace_salt
        await restarted.close()
    finally:
        async with second.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await conn.execute(f'DROP SCHEMA "{other_schema}" CASCADE')
        await second.close()
        await other.close()
