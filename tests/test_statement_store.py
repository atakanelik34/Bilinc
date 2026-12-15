"""Statements and people's decisions in the store. SQLite always; Postgres when BILINC_TEST_POSTGRES_DSN is set."""

import asyncio
import contextlib

import pytest

from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core.statements import Statement, currency, slot_id
from bilinc.storage.postgres_tenancy import TENANT_TABLES
from tests.contract_v2_support import KINDS
from tests.test_trace_digest_guard import close_backend, new_backend

SLOT = slot_id("refund-agent", "auto_approve_limit")


def st(value, at, key="rule", attribute="auto_approve_limit", **extra):
    return Statement.build(memory_key=key, subject="refund-agent", attribute=attribute, value=value, written_at=at, **extra)


def on_backend(kind, tmp_path, body):
    async def run():
        backend = new_backend(kind, tmp_path)
        await backend.init()
        try:
            await body(backend)
        finally:
            await close_backend(kind, backend)

    asyncio.run(run())


async def view(backend, key="rule", slot=SLOT):
    rows, decisions = await backend.load_statement_slots([key])
    return currency([r for r in rows if r.slot == slot], [d for d in decisions if d.statement_id in {r.id for r in rows}])


def test_the_tables_are_tenant_tables():
    assert {"statements", "statement_decisions"} <= set(TENANT_TABLES)


@pytest.mark.parametrize("kind", KINDS)
def test_a_row_comes_back_as_it_was_saved(kind, tmp_path):
    async def body(backend):
        row = st("$25", 100.0, observed_at=90.0, source="team call", source_ref="transcript:ab#t14", evidence="drops to $25")
        await backend.replace_statements("rule", [row])
        assert await backend.load_statement_slots(["rule"]) == ([row], [])
        assert await backend.load_statement_slots(["other"]) == ([], [])
        assert await backend.load_statement_slots([]) == ([], [])

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_new_value_retires_the_old_row_and_keeps_it_as_before(kind, tmp_path):
    async def body(backend):
        await backend.replace_statements("rule", [st("$40", 100.0)])
        await backend.replace_statements("rule", [st("$25", 200.0)])
        seen = await view(backend)
        assert (seen.current.value, seen.before.value, seen.before.live) == ("$25", "$40", False)

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_the_same_value_keeps_its_date_unless_it_had_left(kind, tmp_path):
    async def body(backend):
        await backend.replace_statements("rule", [st("$40", 100.0)])
        await backend.replace_statements("rule", [st(" $40", 200.0)])
        assert (await view(backend)).since == 100.0
        await backend.replace_statements("rule", [])
        assert await view(backend) is None
        await backend.replace_statements("rule", [st("$40", 300.0)])
        assert (await view(backend)).since == 300.0

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_one_memory_finds_what_the_others_say_about_its_slots_only(kind, tmp_path):
    async def body(backend):
        await backend.replace_statements("rule", [st("$40", 100.0)])
        await backend.replace_statements("call", [st("$25", 200.0, key="call"), st("Rina", 200.0, key="call", attribute="owner")])
        rows, _ = await backend.load_statement_slots(["rule"])
        assert {(r.memory_key, r.value) for r in rows} == {("rule", "$40"), ("call", "$25")}
        assert (await view(backend)).current.value == "$25"

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_an_approval_is_stored_for_a_row_that_exists_and_survives_rewrites(kind, tmp_path):
    async def body(backend):
        rule = st("$40", 100.0)
        assert not await backend.add_statement_decision(rule.id, "approve", "a" * 64, 110.0)
        await backend.replace_statements("rule", [rule])
        assert await backend.add_statement_decision(rule.id, "approve", "a" * 64, 110.0)
        await backend.replace_statements("rule", [st("$25", 200.0)])
        seen = await view(backend)
        assert seen.approved and seen.current.value == "$40" and seen.pending.value == "$25"

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_forget_removes_the_values_and_keeps_the_decision_for_a_rollback(kind, tmp_path):
    async def body(backend):
        rule = st("$40", 100.0)
        await backend.save(MemoryEntry(key="rule", value="limit is $40", memory_type=MemoryType.SEMANTIC))
        await backend.replace_statements("rule", [rule])
        await backend.add_statement_decision(rule.id, "approve", "a" * 64, 110.0)
        await backend.replace_statements("call", [st("$25", 200.0, key="call")])
        assert await backend.delete("rule")
        seen = await view(backend, "call")
        assert seen.current.value == "$25" and not seen.approved and seen.before is None and seen.pending is None
        await backend.replace_statements("rule", [rule])
        assert (await view(backend)).approved

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_purge_removes_decisions_too_and_can_be_finished_later(kind, tmp_path):
    async def body(backend):
        rule = st("$40", 100.0)
        await backend.save(MemoryEntry(key="rule", value="limit is $40", memory_type=MemoryType.SEMANTIC))
        await backend.replace_statements("rule", [rule])
        await backend.add_statement_decision(rule.id, "approve", "a" * 64, 110.0)
        await backend.delete("rule")
        assert await backend.has_unpurged_memory_events("rule")  # the decision still names the key
        assert await backend.purge_statements("rule") == 1
        assert not await backend.has_unpurged_memory_events("rule")
        await backend.replace_statements("rule", [rule])
        assert not (await view(backend)).approved

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_failed_replace_changes_nothing(kind, tmp_path):
    async def body(backend):
        await backend.replace_statements("rule", [st("$40", 100.0)])
        broken = st("$25", 200.0, source_ref=object())
        with pytest.raises(Exception):
            await backend.replace_statements("rule", [broken])
        with contextlib.suppress(Exception):
            await backend.replace_statements("unrelated", [])  # a commit on the shared connection
        seen = await view(backend)
        assert seen is not None and seen.current.value == "$40"

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_whether_a_project_has_statements_at_all(kind, tmp_path):
    async def body(backend):
        assert not await backend.has_statements()
        await backend.replace_statements("rule", [st("$40", 100.0)])
        assert await backend.has_statements()

    on_backend(kind, tmp_path, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_hosted_forget_and_purge_clear_the_key(kind, tmp_path, monkeypatch):
    from uuid import uuid4

    from tests.contract_v2_support import close_manager, open_manager

    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)

    async def run():
        project = str(uuid4())
        manager = await open_manager(kind, tmp_path, monkeypatch)
        try:
            await manager.commit(project, key="rule", value="limit is $40")
            backend = (await manager.get_plane(project)).backend
            rule = st("$40", 100.0)
            await backend.replace_statements("rule", [rule])
            await backend.add_statement_decision(rule.id, "approve", "a" * 64, 110.0)
            await manager.forget(project, key="rule", reason="test")
            assert await backend.load_statement_slots(["rule"]) == ([], [])
            await manager.forget(project, key="rule", reason="test", purge=True)
            assert not await backend.has_unpurged_memory_events("rule")
        finally:
            await close_manager(kind, manager, project)

    asyncio.run(run())
