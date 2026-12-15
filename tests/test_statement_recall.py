"""Statements end to end in the hosted runtime: written with a value, shown by a recall that asks, gone with the value."""

import asyncio
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import create_app  # noqa: E402
from tests.contract_v2_support import KINDS, close_manager, open_manager  # noqa: E402

TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code"}


def limit(value, **extra):
    return [{"subject": "refund-agent", "attribute": "auto_approve_limit", "value": value, **extra}]


def on_runtime(kind, tmp_path, monkeypatch, body):
    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)

    async def run():
        project, manager = str(uuid4()), await open_manager(kind, tmp_path, monkeypatch)
        try:
            await body(manager, project)
        finally:
            await close_manager(kind, manager, project)

    asyncio.run(run())


async def told(manager, project, key="rule", query="refund limit", **kwargs):
    found = await manager.recall(project, query=query, profile="balanced", statements=True, **kwargs)
    return next(item for item in found["results"] if item["key"] == key).get("statements")


@pytest.mark.parametrize("kind", KINDS)
def test_a_recall_that_asks_says_what_is_current_and_what_was_before(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"), trace=TRACE)
        await manager.revise(project, key="rule", value="refund limit is $25", claims=limit("$25"), trace=TRACE)
        [report] = await told(manager, project)
        assert (report["status"], report["current"]["value"], report["before"]["value"]) == ("current", "$25", "$40")
        assert report["line"].startswith('Current: "$25" since ') and "(mcp:Claude Code). Before: \"$40\" until " in report["line"]
        plain = await manager.recall(project, query="refund limit", profile="balanced")
        assert all("statements" not in item for item in plain["results"])

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_changed_value_without_claims_states_nothing_any_more(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await manager.revise(project, key="rule", value="refund limit is $40", importance=0.9)
        assert (await told(manager, project))[0]["current"]["value"] == "$40"
        await manager.revise(project, key="rule", value="refund limit is $25")
        assert await told(manager, project) is None

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_an_approved_value_is_still_told_when_the_memory_changes_without_it(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        [report] = await told(manager, project)
        backend = (await manager.get_plane(project)).backend
        await backend.add_statement_decision(report["current"]["id"], "approve", "a" * 64, report["since"] + 1)
        await manager.revise(project, key="rule", value="refund limit is something else")
        [report] = await told(manager, project)
        assert report["approved"] and report["current"]["value"] == "$40"

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_an_older_memory_is_marked_by_a_newer_one_and_the_reads_log_keeps_it(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40", observed_at=1_700_000_000.0))
        await manager.commit(project, key="call", value="the team moved it to $25", claims=limit("$25"))
        [report] = await told(manager, project)
        assert report["status"] == "superseded" and report["current"]["value"] == "$25"
        await manager.trace_recorder.drain()
        [event] = await (await manager.get_plane(project)).backend.list_trace_events(kind="recall")
        assert {r["key"]: r["claim_status"] for r in event["payload"]["results"]}["rule"] == "superseded"

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_no_line_shows_a_value_from_a_forgotten_memory(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40", observed_at=1_700_000_000.0))
        await manager.commit(project, key="call", value="refund limit moved to $25", claims=limit("$25"))
        assert "$40" in (await told(manager, project, "call"))[0]["line"]
        await manager.forget(project, key="rule", reason="test")
        assert "$40" not in str(await told(manager, project, "call"))

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_rollback_brings_back_what_the_old_version_said(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        snapshot = await manager.create_snapshot(project, label="before", metadata={})
        await manager.revise(project, key="rule", value="refund limit is $25", claims=limit("$25"))
        preview = await manager.rollback_preview(project, snapshot_id=snapshot.id)
        await manager.rollback_execute(
            project, snapshot_id=snapshot.id, reason="test", expected_current_root=preview["current_root_hash"]
        )
        [report] = await told(manager, project)
        assert report["status"] == "current" and report["current"]["value"] == "$40" and report["before"] is None

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_rows_that_could_not_be_written_silence_the_line_until_they_are(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        plane = await manager.get_plane(project)
        real = plane.backend.replace_statements

        async def broken(*_args):
            raise RuntimeError("down")

        plane.backend.replace_statements = broken
        done = await manager.revise(project, key="rule", value="refund limit is $25", claims=limit("$25"))
        assert done["success"] and await told(manager, project) is None and plane.statement_failure_total == 1
        plane.backend.replace_statements = real
        await manager.commit(project, key="other", value="an unrelated note")
        assert (await told(manager, project))[0]["current"]["value"] == "$25"

    on_runtime(kind, tmp_path, monkeypatch, body)


def test_a_project_without_statements_is_asked_once(tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40")
        backend = (await manager.get_plane(project)).backend
        calls = []
        for name in ("live_statement_ids", "load_statement_slots"):
            real = getattr(backend, name)

            def spy(*args, _real=real, _name=name):
                calls.append(_name)
                return _real(*args)

            monkeypatch.setattr(backend, name, spy)
        assert await told(manager, project) is None and await told(manager, project) is None
        assert calls == ["live_statement_ids"]

    on_runtime("sqlite", tmp_path, monkeypatch, body)


def test_an_as_of_recall_does_not_say_what_is_current_today(tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        assert await told(manager, project, query_timestamp="2099-01-01T00:00:00Z") is None

    on_runtime("sqlite", tmp_path, monkeypatch, body)


def test_the_routes_check_claims_and_metadata_cannot_pose_as_them(tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)
    headers, base = {"X-Bilinc-Sidecar-Token": "secret"}, f"/v1/projects/{uuid4()}"
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        def post(route, **body):
            return client.post(f"{base}/{route}", json=body, headers=headers)

        assert post("commit", key="rule", value="limit $40", claims=limit("$40")).status_code == 200
        for bad in (limit(""), limit("x" * 501), limit(" ​ "), limit("$1") + limit("$2"), [{"subject": "a", "value": "b"}]):
            assert post("revise", key="rule", value="limit", claims=bad).status_code in (400, 422), bad
        secret = post("commit", key="leak", value="x", claims=limit("ghp_" + "a1B2" * 9))
        assert secret.status_code == 422 and secret.json()["detail"] == "secret_detected"
        posed = {"statements": {"of": "x", "items": limit("$999")}}
        assert post("commit", key="posed", value="limit note", metadata=posed).status_code == 200
        results = post("recall", query="limit", statements=True).json()["results"]
        said = {item["key"]: item.get("statements") for item in results}
        assert said["rule"][0]["current"]["value"] == "$40" and said["posed"] is None


@pytest.mark.parametrize("kind", KINDS)
def test_a_save_that_landed_and_then_failed_silences_other_memories_too(kind, tmp_path, monkeypatch):
    """The entry moved on and its rows did not: no other memory may present the old value as current meanwhile."""

    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await manager.commit(project, key="call", value="refund limit note", claims=limit("$40"))
        backend = (await manager.get_plane(project)).backend
        real = backend.save

        async def lands_then_fails(entry):
            await real(entry)
            raise RuntimeError("down")

        backend.save = lands_then_fails
        with pytest.raises(Exception):
            await manager.revise(project, key="rule", value="refund limit is $25", claims=limit("$25"))
        backend.save = real
        assert await told(manager, project, "call") is None
        await manager.commit(project, key="other", value="an unrelated note")
        assert (await told(manager, project, "call"))[0]["current"]["value"] == "$25"

    on_runtime(kind, tmp_path, monkeypatch, body)
