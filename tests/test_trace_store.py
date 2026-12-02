import os
import uuid

import pytest

from bilinc.core.trace import build_recall_event, canonical_event_hash
from bilinc.storage.postgres_tenancy import TENANT_TABLES
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")


def recall_row(backend, at: float, key: str = "refund.limit"):
    return build_recall_event(
        query="refund",
        profile="balanced",
        results=[{"key": key, "entry_version": "v1"}],
        at=at,
        attribution=None,
        salt=backend.trace_salt,
    )


async def exercise(backend):
    first, second = recall_row(backend, 10.0), recall_row(backend, 20.0, key="other")
    assert await backend.append_trace_event(first) is True
    assert await backend.append_trace_event(second) is True

    rows = await backend.list_trace_events(kind="recall")
    assert [row["id"] for row in rows] == [first["id"], second["id"]]
    assert isinstance(rows[0]["payload"], dict)
    assert canonical_event_hash(rows[0], backend.trace_salt) == rows[0]["event_hash"], "the stored row re-hashes to its hash"
    assert rows[0]["payload"] == first["payload"]
    assert rows[0]["event_hash"] == first["event_hash"]
    assert rows[0]["at"] == 10.0 and isinstance(rows[0]["at"], float)
    assert set(rows[0]) == {
        "id", "kind", "trust", "at", "received_at", "actor_id_hash", "connection", "source", "session_id",
        "prompt_id", "tool_use_id", "ref_id", "payload", "sealed_by", "event_hash",
    }

    newest = await backend.list_trace_events(kind="recall", newest_first=True, limit=1)
    assert [row["id"] for row in newest] == [second["id"]]
    assert [row["id"] for row in await backend.list_trace_events(before=20.0)] == [first["id"]]

    assert await backend.mark_trace_sealed([first["id"]], "evt_seal") == 1
    assert await backend.mark_trace_sealed([first["id"]], "evt_other") == 0, "a sealed row is never resealed"
    assert [row["id"] for row in await backend.list_trace_events(unsealed_only=True)] == [second["id"]]
    assert [row["id"] for row in await backend.list_trace_events(sealed_by="evt_seal")] == [first["id"]]

    assert await backend.tombstone_trace_key("refund.limit") == 1
    odd = recall_row(backend, 25.0, key='müşteri "notu"_%')
    await backend.append_trace_event(odd)
    assert await backend.tombstone_trace_key('müşteri "notu"_%') == 1
    assert "müşteri" not in repr(await backend.list_trace_events(before=26.0))
    stored = (await backend.list_trace_events(sealed_by="evt_seal"))[0]
    assert stored["payload"]["results"][0]["purged"] is True
    assert stored["event_hash"] == first["event_hash"], "a tombstone keeps the stored hash"

    bound = {**recall_row(backend, 30.0), "kind": "bind", "id": "bnd_X", "session_id": "s1", "tool_use_id": "t1", "prompt_id": "p1"}
    assert await backend.append_trace_event(bound) is True
    assert await backend.append_trace_event({**bound, "id": "bnd_Y"}) is False
    # a different kind on the same tool_use_id is a different event
    assert await backend.append_trace_event({**bound, "id": "tev_Z", "kind": "tool_event"}) is True

    # every kind in the spec is accepted
    for index, kind in enumerate(("write", "bind", "tool_event")):
        assert await backend.append_trace_event({**recall_row(backend, 40.0 + index), "id": f"{kind}_{index}", "kind": kind}) is True


@pytest.mark.asyncio
async def test_sqlite_trace_events_round_trip(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "trace.db"))
    await backend.init()
    await exercise(backend)


@pytest.mark.asyncio
async def test_sqlite_trace_events_has_the_spec_indexes(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "trace.db"))
    await backend.init()
    conn = backend._get_conn()
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(trace_events)").fetchall()}
    assert {"idx_trace_events_prompt", "idx_trace_events_ref", "idx_trace_events_kind_at", "idx_trace_events_idem"} <= indexes
    columns = [row[1] for row in conn.execute("PRAGMA table_info(trace_events)").fetchall()]
    assert "prompt_id" in columns and "turn_seq" not in columns


def test_trace_events_is_a_tenant_table():
    assert "trace_events" in TENANT_TABLES


@pytest.mark.asyncio
async def test_postgres_trace_events_round_trip():
    if not DSN:
        pytest.skip("BILINC_TEST_POSTGRES_DSN not set")
    pytest.importorskip("asyncpg")
    pytest.importorskip("pgvector")
    from bilinc.storage.postgres import PostgresBackend

    backend = PostgresBackend(dsn=DSN, schema=f"bilinc_p_{uuid.uuid4().hex}")
    await backend.init()
    try:
        await exercise(backend)
    finally:
        async with backend.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{backend.schema}" CASCADE')
        await backend.close()


@pytest.mark.asyncio
async def test_postgres_existing_tenant_gets_trace_events_on_next_init():
    if not DSN:
        pytest.skip("BILINC_TEST_POSTGRES_DSN not set")
    pytest.importorskip("asyncpg")
    pytest.importorskip("pgvector")
    from bilinc.storage.postgres import PostgresBackend

    schema = f"bilinc_p_{uuid.uuid4().hex}"
    first = PostgresBackend(dsn=DSN, schema=schema)
    await first.init()
    async with first.pool.acquire() as conn:
        await conn.execute("DROP TABLE trace_events")
    await first.close()
    second = PostgresBackend(dsn=DSN, schema=schema)
    try:
        await second.init()  # must not raise tenant_schema_incomplete
        assert await second.append_trace_event(recall_row(second, 1.0)) is True
    finally:
        async with second.pool.acquire() as conn:
            await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await second.close()
