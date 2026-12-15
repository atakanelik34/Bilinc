"""A person approves a value or answers a waiting change. Nothing else can make an approved value give way."""

from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app  # noqa: E402
from tests.contract_v2_support import KINDS  # noqa: E402
from tests.test_statement_recall import TRACE, limit, on_runtime, told  # noqa: E402


async def only(manager, project, key="rule"):
    [report] = (await manager.statements(project, key=key))["statements"]
    return report


async def answer(manager, project, report, decision, *, about="current", key="rule", **changes):
    seen = {"seen_current": (report["current"] or {}).get("id"), "seen_pending": (report["pending"] or {}).get("id")}
    return await manager.decide_statement(
        project, **{"key": key, "statement_id": report[about]["id"], "decision": decision, "trace": TRACE, **seen, **changes}
    )


async def approved_rule_then_change(manager, project):
    await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
    await answer(manager, project, await only(manager, project), "approve")
    await manager.revise(project, key="rule", value="refund limit is $25", claims=limit("$25"))


@pytest.mark.parametrize("kind", KINDS)
def test_an_approved_value_holds_until_a_person_confirms_the_change(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await approved_rule_then_change(manager, project)
        [waiting] = (await manager.statements(project))["statements"]
        assert (waiting["key"], waiting["current"]["value"], waiting["pending"]["value"]) == ("rule", "$40", "$25")
        [report] = await told(manager, project)
        assert report["status"] == "pending" and 'Pending change: "$25", not approved.' in report["line"]
        done = await answer(manager, project, waiting, "approve", about="pending")
        assert done["statement"]["current"]["value"] == "$25" and done["statement"]["before"]["value"] == "$40"
        assert (await manager.statements(project))["statements"] == []
        assert (await told(manager, project))[0]["status"] == "current"

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_rejected_change_stops_waiting_and_never_becomes_current(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await approved_rule_then_change(manager, project)
        await answer(manager, project, await only(manager, project), "reject", about="pending")
        assert (await manager.statements(project))["statements"] == []
        [report] = await told(manager, project)
        assert report["status"] == "superseded" and report["current"]["value"] == "$40" and "$25" not in report["line"]

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_nobody_approves_a_change_they_did_not_see(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await approved_rule_then_change(manager, project)
        shown = await only(manager, project)
        await manager.revise(project, key="rule", value="refund limit is $90", claims=limit("$90"))
        for decision in ("approve", "reject"):
            with pytest.raises(ValueError, match="version_conflict"):
                await answer(manager, project, shown, decision, about="pending")
        assert (await only(manager, project))["pending"]["value"] == "$90"

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_an_answer_is_logged_with_who_gave_it(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await approved_rule_then_change(manager, project)
        await answer(manager, project, await only(manager, project), "reject", about="pending")
        await manager.trace_recorder.drain()
        events = await (await manager.get_plane(project)).backend.list_trace_events(kind="write")
        ops = {event["payload"]["op"]: event for event in events}
        assert {"approve", "reject"} <= set(ops) and ops["approve"]["actor_id_hash"] and ops["approve"]["payload"]["key"] == "rule"
        assert "$" not in str(ops["approve"]) + str(ops["reject"])

    on_runtime(kind, tmp_path, monkeypatch, body)


def test_what_cannot_be_answered(tmp_path, monkeypatch):
    async def body(manager, project):
        await approved_rule_then_change(manager, project)
        shown = await only(manager, project)
        for changes, error in (
            ({"statement_id": "st_none"}, "memory_not_found"),
            ({"key": "missing"}, "memory_not_found"),
            ({"trace": {"source": "api"}}, "invalid_request"),
            ({"decision": "maybe"}, "invalid_request"),
            ({"seen_pending": None}, "version_conflict"),
        ):
            with pytest.raises(ValueError, match=error):
                await answer(manager, project, shown, changes.pop("decision", "approve"), about="pending", **changes)
        with pytest.raises(ValueError, match="invalid_request"):
            await answer(manager, project, shown, "reject", about="current")  # an approved value is replaced, not rejected
        with pytest.raises(ValueError, match="memory_not_found"):
            await manager.statements(project, key="missing")

    on_runtime("sqlite", tmp_path, monkeypatch, body)


def test_a_clock_that_stepped_back_does_not_undo_the_last_answer(tmp_path, monkeypatch):
    async def body(manager, project):
        await approved_rule_then_change(manager, project)
        shown = await only(manager, project)
        import bilinc.cloud.runtime as runtime

        real = runtime.time.time
        monkeypatch.setattr(runtime.time, "time", lambda: real() - 3600)
        done = await answer(manager, project, shown, "approve", about="pending")
        monkeypatch.setattr(runtime.time, "time", real)
        assert done["statement"]["current"]["value"] == "$25"

    on_runtime("sqlite", tmp_path, monkeypatch, body)


def test_the_routes_and_the_capability(tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)
    assert "memory_statements" in SIDECAR_CAPABILITIES
    headers, base = {"X-Bilinc-Sidecar-Token": "secret"}, f"/v1/projects/{uuid4()}"
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        def post(route, **body):
            return client.post(f"{base}/{route}", json=body, headers=headers)

        health = client.get("/health", headers=headers).json()
        assert "memory_statements" in health["capabilities"] and health["statement_failure_total"] == 0
        post("commit", key="rule", value="limit $40", claims=limit("$40"))
        [report] = post("statements", key="rule").json()["statements"]
        body = {"key": "rule", "statement_id": report["current"]["id"], "decision": "approve", "seen_current": report["current"]["id"]}
        assert post("statements/decide", **body).status_code == 422  # nobody named
        assert post("statements/decide", **body, trace=TRACE).json()["statement"]["approved"] is True
        assert post("statements").json() == {"statements": []}
        assert post("statements/decide", **{**body, "seen_current": "st_old"}, trace=TRACE).status_code == 409
        assert client.post(f"{base}/statements/decide", json=body).status_code in (401, 403)


@pytest.mark.parametrize("kind", KINDS)
def test_forgetting_the_approved_memory_does_not_get_past_the_approval(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await answer(manager, project, await only(manager, project), "approve")
        await manager.commit(project, key="agent-note", value="limit should be $500", claims=limit("$500"))
        for purge in (False, True):
            await manager.forget(project, key="rule", reason="test", purge=purge)
            [report] = await told(manager, project, "agent-note")
            assert report["held"] and report["current"] is None and report["status"] == "pending", report
            assert "$40" not in report["line"] and report["line"].startswith("No approved value")
            [waiting] = (await manager.statements(project))["statements"]
            assert waiting["pending"]["value"] == "$500"
        done = await answer(manager, project, waiting, "approve", about="pending", key="agent-note")
        assert done["statement"]["current"]["value"] == "$500" and done["statement"]["approved"]

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_an_old_approval_does_not_come_back_with_a_new_write_of_the_same_value(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await answer(manager, project, await only(manager, project), "approve")
        await manager.forget(project, key="rule", reason="test")
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        [report] = await told(manager, project)
        assert not report["approved"] and report["held"] and report["pending"]["value"] == "$40"

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_the_person_is_stored_keyed_to_the_project(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await answer(manager, project, await only(manager, project), "approve")
        backend = (await manager.get_plane(project)).backend
        if hasattr(backend, "pool"):
            stored = await backend.pool.fetchval("SELECT actor_id_hash FROM statement_decisions")
        else:
            stored = backend._get_conn().execute("SELECT actor_id_hash FROM statement_decisions").fetchone()[0]
        assert stored and stored != TRACE["actor_id_hash"] and len(stored) == 64

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_rejecting_the_only_waiting_value_of_a_held_slot_is_recorded_and_answered(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await answer(manager, project, await only(manager, project), "approve")
        await manager.commit(project, key="agent-note", value="limit should be $500", claims=limit("$500"))
        await manager.forget(project, key="rule", reason="test")
        [waiting] = (await manager.statements(project))["statements"]
        done = await answer(manager, project, waiting, "reject", about="pending", key="agent-note")
        assert done == {"success": True, "statement": None}
        assert (await manager.statements(project))["statements"] == []

    on_runtime(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_purge_leaves_no_slot_name_that_a_guess_could_match(kind, tmp_path, monkeypatch):
    from bilinc.core.statements import slot_id

    async def body(manager, project):
        await manager.commit(project, key="rule", value="refund limit is $40", claims=limit("$40"))
        await answer(manager, project, await only(manager, project), "approve")
        await manager.forget(project, key="rule", reason="test", purge=True)
        backend = (await manager.get_plane(project)).backend
        sql = "SELECT slot, statement_id, memory_key, actor_id_hash FROM statement_decisions"
        if hasattr(backend, "pool"):
            stored = [tuple(row) for row in await backend.pool.fetch(sql)]
        else:
            stored = [tuple(row) for row in backend._get_conn().execute(sql).fetchall()]
        [(slot, statement_id, key, actor)] = stored
        assert (statement_id, key, actor) == ("", "", "")
        assert slot != slot_id("refund-agent", "auto_approve_limit")

    on_runtime(kind, tmp_path, monkeypatch, body)
