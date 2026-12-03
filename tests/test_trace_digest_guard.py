"""A pepper that no longer matches the store (rotated, wrong, or a store moved to another scope) turns trace off, for the whole worker.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set.
"""

import asyncio
import logging
import os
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
    purged_at = await offline.mark_trace_purged(KEY)  # a committed purge the sweep would finish
    await offline.commit_trace_purge(key_digest(offline.trace_salt, KEY), purged_at)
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


def test_one_mismatched_project_turns_trace_off_for_the_worker_and_fails_that_project_closed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import create_app

    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    old_project, new_project = str(uuid4()), str(uuid4())
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{old_project}/commit", headers=headers, json={"key": KEY, "value": "private note"})
        client.post(f"/v1/projects/{old_project}/revise", headers=headers, json={"key": KEY, "value": "private note 2"})
        health = client.get("/health", headers=headers).json()
        assert health["trace_ready"] is True and health["trace_pepper_mismatch_projects"] == 0
        assert {"recall_trace", "trace_recall_log", "trace_seal_verify", "trace_prune"} <= set(health["capabilities"])
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        before = client.get("/health", headers=headers).json()
        client.post(f"/v1/projects/{new_project}/commit", headers=headers, json={"key": KEY, "value": "fresh note"})
        still_ready = client.get("/health", headers=headers).json()  # a matching project alone does not turn trace off
        client.post(f"/v1/projects/{old_project}/commit", headers=headers, json={"key": "after", "value": "v"})  # opens the plane
        health = client.get("/health", headers=headers).json()
        purge = client.post(f"/v1/projects/{old_project}/forget", headers=headers, json={"key": KEY, "reason": "erasure", "purge": True})
        log = client.post(f"/v1/projects/{old_project}/trace/recalls", headers=headers, json={})

    assert before["trace_ready"] is True and still_ready["trace_ready"] is True
    # One pepper for the whole fleet: one mismatched project is an ops incident and trace goes off for the worker.
    assert health["trace_ready"] is False and health["trace_pepper_mismatch_projects"] == 1
    assert not ({"recall_trace", "trace_recall_log", "trace_seal_verify", "trace_prune", "trace_purge"} & set(health["capabilities"]))
    assert purge.status_code == 503 and purge.json()["detail"] == "trace_pepper_mismatch"  # and the project itself still answers 503
    assert log.status_code == 503 and log.json()["detail"] == "trace_pepper_mismatch"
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


# --- the pepper fingerprint: binds pepper and scope; a store with rows and no fingerprint cannot be verified ---


async def meta_values(kind, backend):
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            return [tuple(r) for r in await conn.fetch("SELECT name, value FROM trace_meta")]
    return [tuple(r) for r in backend._get_conn().execute("SELECT name, value FROM trace_meta").fetchall()]


async def drop_fingerprint(kind, backend):
    """A store with no fingerprint row (a development store from before fingerprints)."""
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
async def test_a_new_store_keeps_a_fingerprint_of_pepper_and_scope_and_never_the_pepper(kind, tmp_path):
    from bilinc.core.trace import pepper_fingerprint, trace_pepper

    backend = new_backend(kind, tmp_path)
    await backend.init()

    [(name, value)] = await meta_values(kind, backend)
    assert (name, value) == ("pepper_check", pepper_fingerprint(backend.trace_salt))  # a fresh store: written
    assert trace_pepper().hex() not in value and backend.trace_salt.hex() not in value
    again = reopened(kind, tmp_path, backend)
    await again.init()
    assert again.trace_pepper_mismatch is False and await meta_values(kind, again) == [(name, value)]  # a match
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
@pytest.mark.parametrize("kind", KINDS)
async def test_a_store_with_only_tombstoned_rows_still_notices_a_rotated_pepper(kind, tmp_path, monkeypatch):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    await backend.tombstone_trace_key(KEY)  # no digest-bearing row is left to compare
    monkeypatch.setenv(PEPPER_ENV, OTHER_PEPPER)

    rotated = reopened(kind, tmp_path, backend)
    await rotated.init()

    assert rotated.trace_pepper_mismatch is True and rotated.trace_salt is None
    await rotated.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_same_pepper_in_another_scope_is_a_mismatch(kind, tmp_path):
    """The fingerprint commits to the salt, so a store moved to another schema or path fails closed with the right pepper."""
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    if kind == "postgres":
        moved_to = f"bilinc_p_{uuid.uuid4().hex}"
        async with backend.pool.acquire() as conn:
            await conn.execute(f'ALTER SCHEMA "{backend.schema}" RENAME TO "{moved_to}"')
        await backend.close()
        moved = new_backend(kind, tmp_path, schema=moved_to)
    else:
        await backend.close()
        moved = SQLiteBackend(str(tmp_path / "guard.db"), trace_scope="bilinc_p_elsewhere")
    await moved.init()

    assert moved.trace_pepper_mismatch is True and moved.trace_salt is None
    if kind == "postgres":
        async with moved.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{moved.schema}" CASCADE')
    await moved.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_digest_row_that_contradicts_the_salt_is_a_mismatch_even_with_an_equal_fingerprint(kind, tmp_path):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])
    wrong = write(b"\x07" * 32, "someone-else", 2.0)  # a digest made under another salt, with an equal fingerprint stored
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute("DELETE FROM trace_events")
    else:
        backend._get_conn().execute("DELETE FROM trace_events")
        backend._get_conn().commit()
    backend.trace_salt, real = b"\x07" * 32, backend.trace_salt  # insert it as a worker with another salt would
    await backend.append_trace_events([wrong])
    backend.trace_salt = real

    again = reopened(kind, tmp_path, backend)
    await again.init()

    assert again.trace_pepper_mismatch is True and again.trace_salt is None
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("what", ["event", "ledger"])
async def test_a_store_with_trace_rows_and_no_fingerprint_fails_closed(kind, what, tmp_path):
    backend = new_backend(kind, tmp_path)
    await backend.init()
    if what == "event":
        await backend.append_trace_events([write(backend.trace_salt, KEY, 1.0)])  # even a verifiable digest row
    else:
        await backend.mark_trace_purged(KEY)
    await drop_fingerprint(kind, backend)

    again = reopened(kind, tmp_path, backend)
    await again.init()

    assert again.trace_pepper_mismatch is True and again.trace_salt is None
    assert await meta_values(kind, again) == []  # and nothing is written over what cannot be verified
    await again.close()
    await close_backend(kind, backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_concurrent_first_openers_agree_on_one_fingerprint(kind, tmp_path):
    first = new_backend(kind, tmp_path)
    await first.init()  # creates the tables (concurrent CREATE TABLE is not what is under test)
    await drop_fingerprint(kind, first)  # ... and now four workers open a store that has no fingerprint yet
    openers = [reopened(kind, tmp_path, first) for _ in range(4)]

    await asyncio.gather(*(b.init() for b in openers))

    assert all(b.trace_pepper_mismatch is False and b.trace_salt is not None for b in openers)
    assert len(await meta_values(kind, first)) == 1
    for opener in openers:
        await opener.close()
    await close_backend(kind, first)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_first_opener_that_loses_the_insert_race_reads_the_winner_back_and_mismatches(kind, tmp_path, monkeypatch):
    """Insert-if-absent, then compare the stored value: a worker with another pepper that lost the race fails closed."""
    import bilinc.storage.postgres as postgres_module
    import bilinc.storage.sqlite as sqlite_module

    backend = new_backend(kind, tmp_path)
    await backend.init()
    await drop_fingerprint(kind, backend)
    winner = "f" * 64  # what the other worker's insert wrote first
    if kind == "postgres":
        async with backend.pool.acquire() as conn:
            await conn.execute("INSERT INTO trace_meta (name, value) VALUES ('pepper_check', $1)", winner)
        monkeypatch.setattr(postgres_module, "pepper_verdict", lambda **_: (True, True))  # this one saw "absent" earlier
    else:
        backend._get_conn().execute("INSERT INTO trace_meta (name, value) VALUES ('pepper_check', ?)", (winner,))
        backend._get_conn().commit()
        monkeypatch.setattr(sqlite_module, "pepper_verdict", lambda **_: (True, True))

    loser = reopened(kind, tmp_path, backend)
    await loser.init()

    assert loser.trace_pepper_mismatch is True and loser.trace_salt is None
    assert await meta_values(kind, loser) == [("pepper_check", winner)]  # the winner's value stands
    await loser.close()
    await close_backend(kind, backend)
