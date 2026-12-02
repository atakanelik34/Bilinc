"""Digest columns of older rows are backfilled when a store opens, and a pepper that no longer matches turns trace off.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import json
import logging
import os
import time
import uuid
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.core.trace import PEPPER_ENV, build_recall_event, build_write_event, key_digest
from bilinc.storage.postgres_tenancy import project_schema
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-guard"}
KEY = "customer:jane@acme.com:note"
OTHER_PEPPER = "cd" * 32


def new_backend(kind, tmp_path, name="guard.db", schema=None):
    if kind == "postgres":
        pytest.importorskip("asyncpg")
        pytest.importorskip("pgvector")
        from bilinc.storage.postgres import PostgresBackend

        return PostgresBackend(dsn=DSN, schema=schema or f"bilinc_p_{uuid.uuid4().hex}")
    return SQLiteBackend(str(tmp_path / name), trace_scope=schema or "bilinc_p_guard")


async def close_backend(kind, backend, *, drop=True):
    if kind == "postgres" and drop:
        async with backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{backend.schema}" CASCADE')
    await backend.close()


async def insert_legacy(kind, backend, rows):
    """Rows as an older version stored them: no digest columns."""
    columns = backend._TRACE_COLUMNS
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            for row in rows:
                values = [row.get(c) for c in columns]
                values[columns.index("payload")] = json.dumps(row["payload"], sort_keys=True)
                placeholders = ", ".join(f"${i}::jsonb" if c == "payload" else f"${i}" for i, c in enumerate(columns, 1))
                await conn.execute(f"INSERT INTO trace_events ({', '.join(columns)}) VALUES ({placeholders})", *values)
        return
    conn = backend._get_conn()
    for row in rows:
        values = [row.get(c) for c in columns]
        values[columns.index("payload")] = json.dumps(row["payload"], sort_keys=True)
        conn.execute(f"INSERT INTO trace_events ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})", values)
    conn.commit()


async def digests_of(kind, backend):
    """`{id: (key_digest, result_key_digests as text)}` for every trace row."""
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            records = await conn.fetch("SELECT id, key_digest, result_key_digests::text AS r FROM trace_events")
        return {r["id"]: (r["key_digest"], r["r"]) for r in records}
    rows = backend._get_conn().execute("SELECT id, key_digest, result_key_digests FROM trace_events").fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def write(salt, key, at):
    return build_write_event(op="revise", key=key, entry_version="v1", at=at, attribution=TRACE, salt=salt)


def recall(salt, keys, at):
    return build_recall_event(
        query="q", profile="p", results=[{"key": k, "entry_version": "v1", "score": 0.9} for k in keys], at=at, attribution=None, salt=salt
    )


# --- backfill of rows stored before the digest columns existed ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_opening_a_store_backfills_the_digests_of_older_rows_in_batches(kind, tmp_path):
    first = new_backend(kind, tmp_path)
    await first.init()
    salt = first.trace_salt
    now = time.time()
    legacy = [write(salt, f"key-{i}", now + i) for i in range(1100)]  # more than one batch
    legacy.append(recall(salt, [KEY, "keep"], now + 2000))
    tombstoned = recall(salt, ["gone"], now + 2001)
    tombstoned["payload"]["results"][0] = {"key": "purged:" + "f" * 64, "purged": True}  # no name left: nothing to derive
    mixed = recall(salt, ["alive", "x"], now + 2002)
    mixed["payload"]["results"][1] = {"key": "purged:" + "e" * 64, "purged": True, "rank": 2}  # one purged, one still named
    legacy += [tombstoned, mixed]
    await insert_legacy(kind, first, legacy)
    assert all(value == (None, None) for value in (await digests_of(kind, first)).values())

    second = new_backend(kind, tmp_path, schema=first.schema if kind == "postgres" else None)
    await second.init()  # the store is opened again by a newer version

    got = await digests_of(kind, second)
    assert got[legacy[0]["id"]][0] == key_digest(salt, "key-0") and got[legacy[1099]["id"]][0] == key_digest(salt, "key-1099")
    assert key_digest(salt, KEY) in got[legacy[1100]["id"]][1] and key_digest(salt, "keep") in got[legacy[1100]["id"]][1]
    assert got[tombstoned["id"]] == (None, None)  # nothing to find in it
    assert key_digest(salt, "alive") in got[mixed["id"]][1] and "e" * 64 not in got[mixed["id"]][1]
    assert await second.has_trace_key("key-1099") is True and await second.has_trace_key(KEY) is True
    assert await second.tombstone_trace_key(KEY) == 1  # a purge now finds the legacy recall row by digest
    assert await second.has_trace_key(KEY) is False
    await second.close()
    await close_backend(kind, first)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_backfill_is_idempotent_and_leaves_filled_rows_alone(kind, tmp_path):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    salt = backend.trace_salt
    await backend.append_trace_events([write(salt, KEY, 1.0)])  # stored by the current code: digests already there
    await insert_legacy(kind, backend, [write(salt, "old-key", 2.0)])
    before = await digests_of(kind, backend)

    again = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    await again.init()
    after_once = await digests_of(kind, again)
    third = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    await third.init()  # opened a second time: nothing left to fill, nothing changes
    after_twice = await digests_of(kind, third)
    await third.close()

    assert after_once == after_twice
    assert all(after_once[row_id] == before[row_id] for row_id, value in before.items() if value != (None, None))
    assert all(value != (None, None) for value in after_once.values())
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_without_a_pepper_the_backfill_is_skipped_with_a_warning(kind, tmp_path, monkeypatch, caplog):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await insert_legacy(kind, backend, [write(backend.trace_salt, KEY, 1.0)])
    monkeypatch.delenv(PEPPER_ENV)

    again = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    with caplog.at_level(logging.WARNING):
        await again.init()

    assert [v for v in (await digests_of(kind, again)).values()] == [(None, None)]
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "backfill" in messages and KEY not in messages
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
async def test_postgres_drops_the_name_based_trace_indexes_when_it_opens(tmp_path):
    pytest.importorskip("asyncpg")
    backend = new_backend("postgres", tmp_path)
    await backend.init()
    async with backend.pool.acquire() as conn:  # as an older version created them (an index over the key name!)
        await conn.execute("CREATE INDEX idx_trace_events_write_key ON trace_events ((payload->>'key')) WHERE kind = 'write'")
        await conn.execute(
            "CREATE INDEX idx_trace_events_recall_results ON trace_events USING GIN (payload jsonb_path_ops) WHERE kind = 'recall'"
        )
        await conn.execute("DELETE FROM schema_version WHERE version >= 4")  # a schema from before the v4 migration

    again = new_backend("postgres", tmp_path, schema=backend.schema)
    await again.init()

    async with again.pool.acquire() as conn:
        names = {r["indexname"] for r in await conn.fetch("SELECT indexname FROM pg_indexes WHERE tablename = 'trace_events'")}
    assert "idx_trace_events_write_key" not in names and "idx_trace_events_recall_results" not in names
    assert {"idx_trace_events_key_digest", "idx_trace_events_result_key_digests"} <= names
    await again.close()
    await close_backend("postgres", backend)


# --- a pepper that no longer matches the stored digests ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_changed_pepper_turns_the_store_trace_unready(kind, tmp_path, monkeypatch, caplog):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0), recall(backend.trace_salt, ["keep"], 2.0)])
    assert backend.trace_pepper_mismatch is False
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)  # the pepper was rotated

    rotated = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    with caplog.at_level(logging.WARNING):
        await rotated.init()

    assert rotated.trace_pepper_mismatch is True and rotated.trace_salt is None
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "pepper" in messages.lower() and KEY not in messages and key_digest(backend.trace_salt, KEY) not in messages
    await rotated.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_changed_pepper_is_found_from_recall_rows_alone(kind, tmp_path, monkeypatch):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([recall(backend.trace_salt, ["keep"], 2.0)])
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    rotated = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    await rotated.init()

    assert rotated.trace_pepper_mismatch is True
    await rotated.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_same_pepper_an_empty_log_and_tombstoned_rows_are_never_a_mismatch(kind, tmp_path):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    assert backend.trace_pepper_mismatch is False  # no rows yet
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    await backend.tombstone_trace_key(KEY)  # a log where every key was purged: nothing left to compare

    again = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    await again.init()

    assert again.trace_pepper_mismatch is False and again.trace_salt == backend.trace_salt
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_mismatched_pepper_does_not_backfill_digests_under_the_wrong_salt(kind, tmp_path, monkeypatch):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    await insert_legacy(kind, backend, [write(backend.trace_salt, "old-key", 2.0)])
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    rotated = new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)
    await rotated.init()

    legacy_values = [v for row_id, v in (await digests_of(kind, rotated)).items() if v[0] != key_digest(backend.trace_salt, KEY)]
    assert legacy_values == [(None, None)]  # the legacy row was not stamped with a digest from the wrong salt
    await rotated.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_mismatched_store_writes_no_trace_rows_and_a_purge_answers_trace_pepper_mismatch(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    project_id = str(uuid4())
    first = ProjectRuntimeManager(tmp_path)
    await first.commit(project_id, key=KEY, value="private note")
    await first.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await first.trace_recorder.drain()
    rows_before = len(await (await first.get_plane(project_id)).backend.list_trace_events())
    assert rows_before >= 1
    await first.close()
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    manager = ProjectRuntimeManager(tmp_path)
    await manager.commit(project_id, key="after", value="v")
    await manager.revise(project_id, key=KEY, value="private note 3", trace=TRACE)
    await manager.recall(project_id, query="note", profile="balanced", trace=TRACE)
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    assert plane.backend.trace_pepper_mismatch is True and manager.trace_pepper_mismatch is True
    assert len(await plane.backend.list_trace_events()) == rows_before  # nothing was written under the wrong salt
    with pytest.raises(ValueError, match="trace_pepper_mismatch"):
        await manager.forget(project_id, key=KEY, reason="erasure", purge=True, trace=TRACE)
    assert await plane.backend.load(KEY) is not None  # nothing removed
    out = await manager.forget(project_id, key=KEY, reason="stale", purge=False, trace=TRACE)  # a plain forget works
    assert out["removed"] is True
    await manager.close()
    if kind == "postgres":
        monkeypatch.setenv(PEPPER_ENV, "ab" * 32)
        from bilinc.storage.postgres import PostgresBackend

        dropper = PostgresBackend(dsn=DSN, schema=project_schema(project_id))
        await dropper.init()
        async with dropper.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{dropper.schema}" CASCADE')
        await dropper.close()


@pytest.mark.asyncio
async def test_a_mismatched_store_does_not_sweep_or_count_failures(tmp_path, monkeypatch):
    project_id = str(uuid4())
    first = ProjectRuntimeManager(tmp_path)
    await first.commit(project_id, key=KEY, value="private note")
    await first.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await first.trace_recorder.drain()
    await first.close()
    offline = SQLiteBackend(str(first.db_path(project_id)), trace_scope=project_schema(project_id))
    await offline.init()
    await offline.mark_trace_purged(KEY)  # a pending purge in the ledger
    await offline.close()
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    manager = ProjectRuntimeManager(tmp_path)
    plane = await manager.get_plane(project_id)
    await manager.trace_recorder.seal(plane.backend)

    assert manager.trace_recorder.purge_sweep_failure_total == 0  # nothing can be tombstoned under a wrong salt; no noise
    assert [r["cleaned_at"] for r in await plane.backend.trace_purge_rows()] == [None]  # and it is not stamped as done
    assert manager.trace_recorder._seals.get(id(plane.backend)) is None or manager.trace_recorder._seals[id(plane.backend)].timer is None
    await manager.close()


def test_the_new_error_is_public_with_a_503():
    from bilinc.cloud.service import _ERROR_STATUS, _PUBLIC_RUNTIME_ERRORS

    assert "trace_pepper_mismatch" in _PUBLIC_RUNTIME_ERRORS
    assert _ERROR_STATUS["trace_pepper_mismatch"] == 503


def test_one_mismatched_project_fails_closed_alone_and_health_counts_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import create_app

    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    old_project, new_project = str(uuid4()), str(uuid4())
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{old_project}/commit", headers=headers, json={"key": KEY, "value": "private note"})
        client.post(f"/v1/projects/{old_project}/revise", headers=headers, json={"key": KEY, "value": "private note 2"})
        health = client.get("/health", headers=headers).json()
        assert health["trace_ready"] is True and health["trace_pepper_mismatch_projects"] == 0
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{old_project}/commit", headers=headers, json={"key": "after", "value": "v"})  # opens the plane
        client.post(f"/v1/projects/{new_project}/commit", headers=headers, json={"key": KEY, "value": "fresh note"})
        health = client.get("/health", headers=headers).json()
        purge = client.post(f"/v1/projects/{old_project}/forget", headers=headers, json={"key": KEY, "reason": "erasure", "purge": True})
        log = client.post(f"/v1/projects/{old_project}/trace/recalls", headers=headers, json={})
        other_log = client.post(f"/v1/projects/{new_project}/trace/recalls", headers=headers, json={})
        other_purge = client.post(f"/v1/projects/{new_project}/forget", headers=headers, json={"key": KEY, "reason": "erasure", "purge": True})

    assert health["trace_ready"] is True and health["trace_pepper_mismatch_projects"] == 1  # the one project, counted
    assert {"recall_trace", "trace_recall_log", "trace_seal_verify", "trace_prune"} <= set(health["capabilities"])
    assert purge.status_code == 503 and purge.json()["detail"] == "trace_pepper_mismatch"
    assert log.status_code == 503 and log.json()["detail"] == "trace_pepper_mismatch"
    assert other_log.status_code == 200 and other_purge.status_code == 200  # the matching project is unaffected
    assert OTHER_PEPPER not in str(health) and "ab" * 32 not in str(health)


# --- a read route that scrubs must never fall back to raw rows ---


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_recall_log_refuses_instead_of_listing_unscrubbed_rows_when_the_salt_is_missing(kind, tmp_path, monkeypatch):
    if kind == "postgres":
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN)
    project_id = str(uuid4())
    first = ProjectRuntimeManager(tmp_path)
    await first.commit(project_id, key=KEY, value="private note")
    await first.revise(project_id, key=KEY, value="private note 2", trace=TRACE)
    await first.recall(project_id, query="note", profile="balanced", trace=TRACE)
    await first.trace_recorder.drain()
    assert (await first.recall_log(project_id))["recalls"]  # readable with the right pepper
    await first.close()

    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)  # a rotated pepper: the stored digests no longer match
    mismatched = ProjectRuntimeManager(tmp_path)
    with pytest.raises(ValueError, match="trace_pepper_mismatch"):
        await mismatched.recall_log(project_id)
    await mismatched.close()

    monkeypatch.delenv(PEPPER_ENV)  # no pepper at all
    unset = ProjectRuntimeManager(tmp_path)
    with pytest.raises(ValueError, match="trace_pepper_unavailable"):
        await unset.recall_log(project_id)
    await unset.close()

    if kind == "postgres":
        monkeypatch.setenv(PEPPER_ENV, "ab" * 32)
        from bilinc.storage.postgres import PostgresBackend

        dropper = PostgresBackend(dsn=DSN, schema=project_schema(project_id))
        await dropper.init()
        async with dropper.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{dropper.schema}" CASCADE')
        await dropper.close()


# --- the pepper fingerprint: a store that holds no digest row to compare must not pass a wrong pepper ---


async def meta_values(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            return [tuple(r) for r in await conn.fetch("SELECT name, value FROM trace_meta")]
    return [tuple(r) for r in backend._get_conn().execute("SELECT name, value FROM trace_meta").fetchall()]


async def drop_fingerprint(kind, backend):
    """A store as an earlier version left it: no fingerprint row."""
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute("DELETE FROM trace_meta")
        return
    backend._get_conn().execute("DELETE FROM trace_meta")
    backend._get_conn().commit()


def reopened(kind, tmp_path, backend):
    return new_backend(kind, tmp_path, schema=backend.schema if kind == "postgres" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_new_store_keeps_a_fingerprint_of_the_pepper_and_never_the_pepper(kind, tmp_path):
    from bilinc.core.trace import pepper_fingerprint, trace_pepper

    backend = new_backend(kind, tmp_path)
    await backend.init()

    [(name, value)] = await meta_values(kind, backend)
    assert (name, value) == ("pepper_check", pepper_fingerprint(trace_pepper()))
    assert trace_pepper().hex() not in value and backend.trace_salt.hex() not in value
    again = reopened(kind, tmp_path, backend)
    await again.init()
    assert again.trace_pepper_mismatch is False and await meta_values(kind, again) == [(name, value)]
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_store_with_only_tombstoned_rows_still_notices_a_rotated_pepper_and_is_not_backfilled(kind, tmp_path, monkeypatch):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    await backend.tombstone_trace_key(KEY)  # no digest-bearing row is left to compare
    await insert_legacy(kind, backend, [write(backend.trace_salt, "old-key", 2.0)])
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    rotated = reopened(kind, tmp_path, backend)
    await rotated.init()

    assert rotated.trace_pepper_mismatch is True and rotated.trace_salt is None
    assert [v for v in (await digests_of(kind, rotated)).values() if v != (None, None)] == []  # nothing stamped under the wrong salt
    await rotated.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_store_without_a_fingerprint_but_with_a_digest_row_is_verified_and_gets_one(kind, tmp_path, monkeypatch):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    await drop_fingerprint(kind, backend)

    again = reopened(kind, tmp_path, backend)
    await again.init()
    assert again.trace_pepper_mismatch is False and len(await meta_values(kind, again)) == 1  # verified, fingerprint written

    await drop_fingerprint(kind, backend)
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)
    wrong = reopened(kind, tmp_path, backend)
    await wrong.init()
    assert wrong.trace_pepper_mismatch is True
    assert await meta_values(kind, wrong) == []  # a wrong pepper never becomes the store's fingerprint
    await wrong.close()
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_store_without_a_fingerprint_a_digest_row_or_a_ledger_fails_closed_when_the_ledger_has_rows(kind, tmp_path):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.mark_trace_purged(KEY)  # the ledger has a row, but no stored digest can show the pepper is right
    await insert_legacy(kind, backend, [write(backend.trace_salt, "old-key", 2.0)])
    await drop_fingerprint(kind, backend)

    again = reopened(kind, tmp_path, backend)
    await again.init()

    assert again.trace_pepper_mismatch is True and again.trace_salt is None
    assert await meta_values(kind, again) == []
    assert [v for v in (await digests_of(kind, again)).values()] == [(None, None)]  # and no backfill
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_legacy_only_store_with_an_empty_ledger_gets_a_fingerprint_and_its_backfill(kind, tmp_path):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await insert_legacy(kind, backend, [write(backend.trace_salt, "old-key", 2.0)])
    await drop_fingerprint(kind, backend)

    again = reopened(kind, tmp_path, backend)
    await again.init()

    assert again.trace_pepper_mismatch is False and again.trace_salt is not None
    assert len(await meta_values(kind, again)) == 1
    assert [v[0] for v in (await digests_of(kind, again)).values()] == [key_digest(again.trace_salt, "old-key")]
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_stored_fingerprint_decides_before_any_row_is_looked_at(kind, tmp_path, monkeypatch):
    backend = new_backend(kind, tmp_path)
    await backend.init()  # an empty store: nothing to compare but the fingerprint
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    rotated = reopened(kind, tmp_path, backend)
    await rotated.init()

    assert rotated.trace_pepper_mismatch is True and rotated.trace_salt is None
    await rotated.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
async def test_the_sqlite_backfill_runs_off_the_event_loop_thread_and_still_fills_every_row(tmp_path, monkeypatch):
    import threading

    first = new_backend("sqlite", tmp_path)
    await first.init()
    now = time.time()
    await insert_legacy("sqlite", first, [write(first.trace_salt, f"key-{i}", now + i) for i in range(1200)])  # three batches
    await first.close()

    seen = []
    real = SQLiteBackend._backfill_trace_digests

    def spy(self, conn):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(self, conn)

    monkeypatch.setattr(SQLiteBackend, "_backfill_trace_digests", spy)
    second = new_backend("sqlite", tmp_path)
    ticks = []

    async def heartbeat():  # the loop keeps turning while the backfill runs
        while True:
            ticks.append(1)
            await asyncio.sleep(0)

    beat = asyncio.create_task(heartbeat())
    await second.init()
    beat.cancel()

    assert seen == [False]  # ran in a worker thread, not the loop's
    assert ticks  # the loop was free to run something else meanwhile
    assert all(v[0] is not None for v in (await digests_of("sqlite", second)).values())
    await second.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
async def test_postgres_makes_the_trace_indexes_once_per_schema_version_not_on_every_open(tmp_path):
    pytest.importorskip("asyncpg")
    backend = new_backend("postgres", tmp_path)
    await backend.init()

    async def index_names(b):
        async with b.pool.acquire() as conn:
            return {r["indexname"] for r in await conn.fetch("SELECT indexname FROM pg_indexes WHERE tablename = 'trace_events' AND schemaname = current_schema()")}

    assert "idx_trace_events_digest_backfill" in await index_names(backend)  # made by the migration of a new schema
    async with backend.pool.acquire() as conn:
        assert await conn.fetchval("SELECT MAX(version) FROM schema_version") == backend.SCHEMA_VERSION
        await conn.execute("DROP INDEX idx_trace_events_digest_backfill")

    second = new_backend("postgres", tmp_path, schema=backend.schema)
    await second.init()  # an ordinary open of a schema that is up to date: nothing is created or dropped
    assert "idx_trace_events_digest_backfill" not in await index_names(second)

    async with second.pool.acquire() as conn:
        await conn.execute("DELETE FROM schema_version WHERE version >= 4")  # an older schema
    third = new_backend("postgres", tmp_path, schema=backend.schema)
    await third.init()
    assert "idx_trace_events_digest_backfill" in await index_names(third)  # migrated once, and recorded
    async with third.pool.acquire() as conn:
        assert await conn.fetchval("SELECT MAX(version) FROM schema_version") == backend.SCHEMA_VERSION
    await third.close()
    await second.close()
    await close_backend("postgres", backend)
