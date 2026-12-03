"""The trace key salt comes from a server pepper (env BILINC_TRACE_PEPPER), never from the data store."""

import hashlib
import hmac
import os
import uuid
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.core.trace import PEPPER_ENV, derive_trace_salt, pepper_fingerprint, trace_pepper
from bilinc.storage.sqlite import SQLiteBackend

PEPPER_HEX = "ab" * 32
DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-1"}


def test_the_pepper_is_hex_and_at_least_32_bytes(monkeypatch):
    assert PEPPER_ENV == "BILINC_TRACE_PEPPER"
    monkeypatch.setenv(PEPPER_ENV, PEPPER_HEX)
    assert trace_pepper() == bytes.fromhex(PEPPER_HEX)
    monkeypatch.setenv(PEPPER_ENV, "  " + PEPPER_HEX.upper() + "\n")
    assert trace_pepper() == bytes.fromhex(PEPPER_HEX)
    monkeypatch.setenv(PEPPER_ENV, "ab" * 31)  # 31 bytes
    assert trace_pepper() is None
    monkeypatch.setenv(PEPPER_ENV, "zz" * 32)  # not hex
    assert trace_pepper() is None
    monkeypatch.setenv(PEPPER_ENV, "abc")
    assert trace_pepper() is None
    monkeypatch.delenv(PEPPER_ENV)
    assert trace_pepper() is None


def test_the_fingerprint_is_an_hmac_of_the_derived_salt_over_a_fixed_label():
    pepper = bytes.fromhex(PEPPER_HEX)
    salt = derive_trace_salt(pepper, "bilinc_p_1")
    assert pepper_fingerprint(salt) == hmac.new(salt, b"bilinc-trace-pepper-check:v1", hashlib.sha256).hexdigest()
    assert pepper_fingerprint(derive_trace_salt(b"\x01" * 32, "bilinc_p_1")) != pepper_fingerprint(salt)  # another pepper
    assert pepper_fingerprint(derive_trace_salt(pepper, "bilinc_p_2")) != pepper_fingerprint(salt)  # another scope
    assert PEPPER_HEX not in pepper_fingerprint(salt) and salt.hex() not in pepper_fingerprint(salt)


def test_the_verdict_table():
    from bilinc.core.trace import pepper_verdict

    same, other = "a" * 64, "b" * 64
    assert pepper_verdict(stored=same, current=same, row_matches=None, has_rows=True) == (True, False)
    assert pepper_verdict(stored=same, current=same, row_matches=True, has_rows=True) == (True, False)
    assert pepper_verdict(stored=same, current=other, row_matches=None, has_rows=False) == (False, False)
    # an equal fingerprint is not enough while a stored digest row contradicts the salt
    assert pepper_verdict(stored=same, current=same, row_matches=False, has_rows=True) == (False, False)
    # no fingerprint: rows cannot be verified, an empty store is fresh
    assert pepper_verdict(stored=None, current=same, row_matches=None, has_rows=True) == (False, False)
    assert pepper_verdict(stored=None, current=same, row_matches=None, has_rows=False) == (True, True)


def test_the_salt_is_an_hmac_of_the_pepper_over_the_project_scope():
    pepper = bytes.fromhex(PEPPER_HEX)
    salt = derive_trace_salt(pepper, "bilinc_p_1")
    assert salt == hmac.new(pepper, b"bilinc-trace-salt:bilinc_p_1", hashlib.sha256).digest()
    assert derive_trace_salt(pepper, "bilinc_p_1") == salt
    assert derive_trace_salt(pepper, "bilinc_p_2") != salt
    assert derive_trace_salt(b"\x01" * 32, "bilinc_p_1") != salt


@pytest.mark.asyncio
async def test_the_backend_derives_its_salt_and_stores_none(tmp_path):
    pepper = bytes.fromhex(PEPPER_HEX)
    first = SQLiteBackend(str(tmp_path / "a.db"), trace_scope="bilinc_p_a")
    await first.init()
    assert first.trace_salt == derive_trace_salt(pepper, "bilinc_p_a")
    conn = first._get_conn()
    # the only thing kept about the pepper is a one-way fingerprint of it
    meta = conn.execute("SELECT name, value FROM trace_meta").fetchall()
    assert [tuple(row) for row in meta] == [("pepper_check", pepper_fingerprint(first.trace_salt))]
    assert pepper_fingerprint(first.trace_salt) != first.trace_salt.hex() and pepper.hex() not in meta[0][1]
    await first.close()
    blob = (tmp_path / "a.db").read_bytes()
    assert first.trace_salt not in blob and first.trace_salt.hex().encode() not in blob
    assert PEPPER_HEX.encode() not in blob

    again = SQLiteBackend(str(tmp_path / "a.db"), trace_scope="bilinc_p_a")
    await again.init()
    other = SQLiteBackend(str(tmp_path / "b.db"), trace_scope="bilinc_p_b")
    await other.init()
    assert again.trace_salt == first.trace_salt
    assert other.trace_salt != first.trace_salt
    await again.close()
    await other.close()


@pytest.mark.asyncio
async def test_without_a_pepper_the_backend_has_no_salt(tmp_path, monkeypatch):
    monkeypatch.delenv(PEPPER_ENV)
    backend = SQLiteBackend(str(tmp_path / "n.db"))
    await backend.init()
    assert backend.trace_salt is None
    with pytest.raises(ValueError, match="trace_pepper_unavailable"):
        await backend.tombstone_trace_key("k")
    await backend.close()


@pytest.mark.asyncio
async def test_the_missing_pepper_warning_is_for_hosted_stores_not_local_ones(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv(PEPPER_ENV)
    local = SQLiteBackend(str(tmp_path / "local.db"))  # local MCP / CLI: no trace_scope, nobody asked for trace
    with caplog.at_level("WARNING", logger="bilinc.storage.sqlite"):
        await local.init()
    assert not [r for r in caplog.records if PEPPER_ENV in r.getMessage()]
    await local.close()
    hosted = SQLiteBackend(str(tmp_path / "hosted.db"), trace_scope="bilinc_p_a")
    with caplog.at_level("WARNING", logger="bilinc.storage.sqlite"):
        await hosted.init()
    assert [r for r in caplog.records if PEPPER_ENV in r.getMessage()]
    await hosted.close()


@pytest.mark.asyncio
async def test_without_a_pepper_each_recall_and_write_counts_a_drop_without_a_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv(PEPPER_ENV)
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    with caplog.at_level("WARNING", logger="bilinc.cloud.runtime"):
        await manager.revise(project_id, key="refund.limit", value="$30", trace=TRACE)
        await manager.recall(project_id, query="refund", profile="balanced", trace=TRACE)
    assert manager.trace_recorder.drop_total == 2
    assert not [r for r in caplog.records if "could not be built" in r.getMessage()]
    await manager.close()


@pytest.mark.asyncio
async def test_without_a_pepper_writes_and_recall_work_but_no_trace_rows_are_stored(tmp_path, monkeypatch):
    monkeypatch.delenv(PEPPER_ENV)
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    await manager.revise(project_id, key="refund.limit", value="$30", trace=TRACE)
    result = await manager.recall(project_id, query="refund", profile="balanced", trace=TRACE)
    assert result["recall_id"] and result["results"]
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    assert await plane.backend.list_trace_events() == []
    assert manager.trace_recorder.drop_total >= 2  # the write event and the recall row
    await manager.close()


@pytest.mark.asyncio
async def test_without_a_pepper_a_purge_refuses_before_changing_anything(tmp_path, monkeypatch):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="customer.jane", value="private")
    monkeypatch.delenv(PEPPER_ENV)
    # a plane created after the pepper went missing has no salt
    await manager.close()
    manager = ProjectRuntimeManager(tmp_path)
    with pytest.raises(ValueError, match="trace_pepper_unavailable"):
        await manager.forget(project_id, key="customer.jane", reason="erasure", purge=True, trace=TRACE)
    plane = await manager.get_plane(project_id)
    assert await plane.backend.load("customer.jane") is not None, "nothing was removed"
    # a plain forget is not a purge and still works
    out = await manager.forget(project_id, key="customer.jane", reason="stale", purge=False, trace=TRACE)
    assert out["removed"] is True
    await manager.close()


def test_the_error_code_is_public_with_a_status():
    from bilinc.cloud.service import _ERROR_STATUS, _PUBLIC_RUNTIME_ERRORS

    assert "trace_pepper_unavailable" in _PUBLIC_RUNTIME_ERRORS
    assert _ERROR_STATUS["trace_pepper_unavailable"] == 503


@pytest.mark.asyncio
@pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")
async def test_postgres_salt_is_derived_per_schema_and_not_stored():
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
        pepper = bytes.fromhex(PEPPER_HEX)
        assert first.trace_salt == derive_trace_salt(pepper, schema) == second.trace_salt
        assert other.trace_salt != first.trace_salt
        async with first.pool.acquire() as conn:
            meta = [tuple(r) for r in await conn.fetch("SELECT name, value FROM trace_meta")]
        assert meta == [("pepper_check", pepper_fingerprint(first.trace_salt))]  # a one-way fingerprint, not the pepper or a salt
    finally:
        async with second.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await conn.execute(f'DROP SCHEMA "{other_schema}" CASCADE')
        await first.close()
        await second.close()
        await other.close()
