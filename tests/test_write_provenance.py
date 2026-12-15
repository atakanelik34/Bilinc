import asyncio
import json
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.core.trace import build_write_event, canonical_event_hash, keyed

SALT = b"w" * 32
TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-trace"}


async def audit_metadata(manager, project_id, key):
    plane = await manager.get_plane(project_id)
    rows = []
    for record in plane.audit.get_history(key=key, limit=20):
        if record.metadata:
            rows.append(json.loads(record.metadata))
    return rows


async def write_events(manager, project_id):
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    return await plane.backend.list_trace_events(kind="write")


@pytest.mark.asyncio
async def test_source_on_the_write_body_is_a_claim_but_the_session_id_is_kept(tmp_path):
    """No connection attribution here: a client `source` is only a claim, a `session_id` is an identifier and is kept."""
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$40")

    await manager.revise(project_id, key="refund.limit", value="$25", reason="team call", source="api", session_id="s-1")
    await manager.confirm(project_id, key="refund.limit", source="mcp:Claude Code", session_id="s-2")
    await manager.forget(project_id, key="refund.limit", reason="obsolete", source="api", session_id="s-3")

    rows = await audit_metadata(manager, project_id, "refund.limit")
    seen = {(row.get("claimed_source"), row.get("session_id")) for row in rows}
    assert ("api", "s-1") in seen
    assert ("mcp:Claude Code", "s-2") in seen
    assert ("api", "s-3") in seen
    assert all("source" not in row and "claimed_session_id" not in row for row in rows)

    events = await write_events(manager, project_id)
    assert all(event["source"] is None for event in events)
    assert [event["session_id"] for event in events] == ["s-1", "s-2", "s-3"]
    assert [event["payload"]["session_id"] for event in events] == ["s-1", "s-2", "s-3"]
    assert [event["payload"]["claimed_source"] for event in events] == ["api", "mcp:Claude Code", "api"]
    assert all("claimed_session_id" not in event["payload"] for event in events)
    # an id taken from the request body is the client's word, not an observation
    assert all(event["payload"]["session_trust"] == "client_reported" for event in events)
    await manager.close()


@pytest.mark.asyncio
async def test_writes_without_provenance_store_no_empty_fields(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    await manager.revise(project_id, key="k", value=2)

    rows = await audit_metadata(manager, project_id, "k")
    assert all("source" not in row and "session_id" not in row for row in rows if row.get("origin") == "bilinc_cloud")
    await manager.close()


@pytest.mark.asyncio
async def test_trace_labels_feed_audit_metadata_and_a_different_client_label_is_a_claim(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    await manager.revise(project_id, key="k", value=2, trace=TRACE)
    await manager.confirm(project_id, key="k", source="api", trace=TRACE)

    rows = await audit_metadata(manager, project_id, "k")
    assert all(row.get("source") == "mcp:Claude Code" and row.get("session_id") == "s-trace" for row in rows if "source" in row)
    claimed = [row for row in rows if "claimed_source" in row]
    assert [row["claimed_source"] for row in claimed] == ["api"]  # the server's source stays, the claim is beside it
    assert claimed[0]["source"] == "mcp:Claude Code"
    assert "claimed_session_id" not in claimed[0]  # no session claim, nothing to add
    await manager.close()


@pytest.mark.asyncio
async def test_secret_in_a_label_is_rejected_before_any_write(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    with pytest.raises(ValueError, match="secret_detected"):
        await manager.revise(project_id, key="k", value=2, source="ghp_" + "a1B2c3D4e5" * 4)
    with pytest.raises(ValueError, match="secret_detected"):
        await manager.revise(project_id, key="k", value=2, session_id="ghp_" + "a1B2c3D4e5" * 4)
    assert await write_events(manager, project_id) == []
    await manager.close()


SECRET = "ghp_" + "a1B2c3D4e5" * 4


@pytest.mark.asyncio
async def test_confirm_and_forget_drop_a_secret_shaped_label_instead_of_failing(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)

    confirmed = await manager.confirm(project_id, key="k", source=SECRET, session_id="s-ok")
    assert confirmed["success"] is True
    assert confirmed["warnings"] == [{"code": "label_dropped", "rule": confirmed["warnings"][0]["rule"], "field": "source"}]

    # the label can also arrive inside the trace attribution; the other label survives
    forgotten = await manager.forget(
        project_id, key="k", reason="obsolete", session_id=SECRET, trace={**TRACE, "source": SECRET}
    )
    assert forgotten["success"] is True and forgotten["removed"] is True
    assert {item["field"] for item in forgotten["warnings"]} == {"source", "session_id"}
    assert all(item["code"] == "label_dropped" for item in forgotten["warnings"])
    assert SECRET not in repr(forgotten)

    rows = await write_events(manager, project_id)
    assert [row["payload"]["op"] for row in rows] == ["confirm", "forget"]
    assert rows[0]["source"] is None and rows[0]["session_id"] == "s-ok"  # the caller's session id is kept
    assert "claimed_session_id" not in rows[0]["payload"] and "claimed_source" not in rows[0]["payload"]
    assert rows[1]["source"] is None and rows[1]["session_id"] == "s-trace"  # the trace default survives
    stored = repr(rows) + repr(await audit_metadata(manager, project_id, "k"))
    assert "ghp_" not in stored
    await manager.close()


@pytest.mark.asyncio
async def test_purge_with_a_secret_shaped_label_still_purges(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")
    result = await manager.forget(project_id, key="k", reason="erasure", purge=True, source=SECRET)
    assert result["success"] is True and result["purged"]["audit_rows"] > 0
    assert result["warnings"][0]["code"] == "label_dropped"
    await manager.close()


@pytest.mark.asyncio
async def test_revise_confirm_and_forget_log_server_observed_write_events(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$40")

    revised = await manager.revise(project_id, key="refund.limit", value="$25", reason="private reason", trace=TRACE)
    confirmed = await manager.confirm(project_id, key="refund.limit", reason="private reason", trace=TRACE)
    await manager.forget(project_id, key="refund.limit", reason="private reason", trace=TRACE)

    rows = await write_events(manager, project_id)
    backend = (await manager.get_plane(project_id)).backend
    assert [row["payload"]["op"] for row in rows] == ["revise", "confirm", "forget"]
    assert all(row["id"].startswith("wrt_") and row["trust"] == "server_observed" for row in rows)
    assert all(
        row["actor_id_hash"] == keyed(backend.trace_salt, "a" * 64) and row["connection"] == keyed(backend.trace_salt, "c" * 64)
        for row in rows
    )
    assert all(row["source"] == "mcp:Claude Code" and row["session_id"] == "s-trace" for row in rows)
    assert rows[0]["payload"] == {
        "op": "revise",
        "key": "refund.limit",
        "entry_version": revised["entry_version"],
        "source": "mcp:Claude Code",
        "session_id": "s-trace",
        "session_trust": "server_observed",
    }
    assert rows[0]["ref_id"] == f"refund.limit@{revised['entry_version']}"
    assert rows[1]["payload"]["entry_version"] == confirmed["entry_version"]
    # forget names the version that was removed
    assert rows[2]["payload"]["entry_version"] == confirmed["entry_version"]
    blob = repr(rows)
    assert "$25" not in blob and "$40" not in blob and "private reason" not in blob
    assert all(canonical_event_hash(row, backend.trace_salt) == row["event_hash"] for row in rows)
    assert manager.trace_recorder.drop_total == 0
    await manager.close()


@pytest.mark.asyncio
async def test_purge_logs_one_purge_event_and_unsuccessful_writes_log_none(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")

    with pytest.raises(ValueError, match="memory_not_found"):
        await manager.revise(project_id, key="missing", value=1, trace=TRACE)
    with pytest.raises(ValueError):
        await manager.revise(project_id, key="k", value=2, strategy="nope", trace=TRACE)
    with pytest.raises(ValueError):
        await manager.confirm(project_id, key="k", expected_version="v1_stale", trace=TRACE)
    with pytest.raises(ValueError):
        await manager.forget(project_id, key="k", reason="r", expected_version="v1_stale", trace=TRACE)
    assert await write_events(manager, project_id) == []

    await manager.forget(project_id, key="k", reason="erasure", purge=True, trace=TRACE)
    rows = await write_events(manager, project_id)
    assert [row["payload"]["op"] for row in rows] == ["purge"]
    # the purge's own event is tombstoned by the purge itself: marker instead of the key, version kept
    assert rows[0]["payload"]["key"].startswith("purged:") and rows[0]["payload"]["purged"] is True
    assert rows[0]["payload"]["entry_version"]
    await manager.close()


@pytest.mark.asyncio
async def test_a_failing_trace_store_never_fails_or_delays_the_write(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    plane = await manager.get_plane(project_id)
    gate = asyncio.Event()

    async def blocked(row):
        await gate.wait()
        raise RuntimeError("store down")

    plane.backend.append_trace_event = blocked
    plane.backend.append_trace_events = lambda rows: blocked(rows)
    result = await asyncio.wait_for(manager.revise(project_id, key="k", value=2, trace=TRACE), timeout=2)
    assert result["success"] is True
    gate.set()
    await manager.trace_recorder.drain()
    assert manager.trace_recorder.drop_total == 1
    assert (await audit_metadata(manager, project_id, "k"))  # the write itself landed
    await manager.close()


@pytest.mark.asyncio
async def test_unbuildable_write_event_counts_as_a_drop_and_the_write_succeeds(tmp_path, monkeypatch):
    import bilinc.cloud.runtime as runtime

    def boom(**kwargs):
        raise RuntimeError("cannot build")

    monkeypatch.setattr(runtime, "build_write_event", boom)
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    result = await manager.confirm(project_id, key="k", trace=TRACE)
    assert result["success"] is True
    assert manager.trace_recorder.drop_total == 1
    await manager.close()


@pytest.mark.asyncio
async def test_trace_is_not_part_of_the_mutation(tmp_path):
    """Two identical writes that differ only in `trace` are the same mutation.

    The sidecar has no idempotency layer of its own; that lives in the control plane (Idempotency-Key header
    and receipt). So what must hold here is that `trace` reaches neither the stored entry, the audit row nor
    the response, i.e. nothing a request hash or receipt could be built from.
    """
    other = {"actor_id_hash": "b" * 64, "connection": "d" * 64, "source": "dream", "session_id": None}
    outcomes = []
    for trace in (TRACE, other, None):
        manager = ProjectRuntimeManager(tmp_path / str(len(outcomes)))
        project_id = str(uuid4())
        await manager.commit(project_id, key="k", value=1)
        response = await manager.revise(project_id, key="k", value=2, reason="same", trace=trace)
        plane = await manager.get_plane(project_id)
        entry = (await plane.backend.load("k")).to_dict()
        outcomes.append((response, entry, await audit_metadata(manager, project_id, "k")))
        await manager.close()

    for response, entry, rows in outcomes:
        blob = json.dumps([response, entry, rows], default=str)
        for needle in ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "actor_id_hash", "connection"):
            assert needle not in blob
        assert entry["value"] == 2 and set(response) == set(outcomes[0][0])


def test_write_event_builder_rejects_unknown_ops_and_omits_empty_session():
    with pytest.raises(ValueError, match="invalid_trace_op"):
        build_write_event(op="rollback", key="k", entry_version="v1", at=1.0, attribution=None, salt=SALT)
    row = build_write_event(
        op="revise", key="k", entry_version=None, at=1.0, attribution={"source": "api"}, salt=SALT
    )
    assert row["payload"] == {"op": "revise", "key": "k", "entry_version": None, "source": "api"}
    assert row["ref_id"] == "k" and row["session_id"] is None


def test_sidecar_accepts_provenance_and_trace_on_the_three_routes(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app

    assert "write_provenance" in SIDECAR_CAPABILITIES
    project_id = str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    prov = {"source": "api", "session_id": "s-9", "trace": {"actor_id_hash": "a" * 64, "connection": "c" * 64}}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        base = f"/v1/projects/{project_id}"
        assert client.post(f"{base}/commit", json={"key": "k", "value": 1}, headers=headers).status_code == 200
        assert client.post(f"{base}/revise", json={"key": "k", "value": 2, **prov}, headers=headers).status_code == 200
        assert client.post(f"{base}/confirm", json={"key": "k", **prov}, headers=headers).status_code == 200
        assert client.post(f"{base}/forget", json={"key": "k", "reason": "done", **prov}, headers=headers).status_code == 200
        bad = {"key": "k", "trace": {"connection": "x" * 500}}
        assert client.post(f"{base}/confirm", json=bad, headers=headers).status_code == 422


@pytest.mark.asyncio
async def test_an_api_key_claiming_source_dashboard_is_stored_as_api_with_the_claim_beside_it(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    api_key = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}  # set by the control plane

    await manager.revise(project_id, key="k", value=2, source="dashboard", session_id="victim-session", trace=api_key)
    await manager.confirm(project_id, key="k", source="api", trace=api_key)  # same as the server's: no claim

    revise, confirm = await write_events(manager, project_id)
    assert revise["trust"] == "server_observed"
    assert revise["source"] == "api" and revise["session_id"] == "victim-session"  # an identifier, not an authority claim
    assert revise["payload"]["source"] == "api" and revise["payload"]["session_id"] == "victim-session"
    assert revise["payload"]["claimed_source"] == "dashboard"
    assert "claimed_session_id" not in revise["payload"]
    assert confirm["source"] == "api" and "claimed_source" not in confirm["payload"]

    audit = await audit_metadata(manager, project_id, "k")
    revised = next(row for row in audit if row.get("claimed_source") == "dashboard")
    assert revised["source"] == "api" and revised["session_id"] == "victim-session"
    assert "claimed_session_id" not in revised
    await manager.close()


@pytest.mark.asyncio
async def test_a_claimed_label_is_part_of_the_event_hash(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    await manager.revise(project_id, key="k", value=2, source="ci-bot", trace={"source": "api"})
    [row] = await write_events(manager, project_id)
    backend = (await manager.get_plane(project_id)).backend
    assert canonical_event_hash(row, backend.trace_salt) == row["event_hash"]
    forged = {**row, "payload": {**row["payload"], "claimed_source": "dashboard"}}
    assert canonical_event_hash(forged, backend.trace_salt) != row["event_hash"]
    await manager.close()


@pytest.mark.asyncio
async def test_a_secret_shaped_claim_is_still_refused_on_revise_and_dropped_on_forget(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    with pytest.raises(ValueError, match="secret_detected"):
        await manager.revise(project_id, key="k", value=2, source=SECRET, trace={"source": "api"})
    forgotten = await manager.forget(project_id, key="k", reason="r", source=SECRET, trace={"source": "api"})
    assert forgotten["warnings"][0]["code"] == "label_dropped"
    [row] = await write_events(manager, project_id)
    assert row["source"] == "api" and "claimed_source" not in row["payload"]
    assert "ghp_" not in repr(row)
    await manager.close()


@pytest.mark.asyncio
async def test_sidecar_route_keeps_the_connection_source_and_the_claim_apart(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import create_app

    project_id = str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        base = f"/v1/projects/{project_id}"
        client.post(f"{base}/commit", json={"key": "k", "value": 1}, headers=headers)
        body = {"key": "k", "value": 2, "source": "dashboard", "session_id": "s-9", "trace": {"source": "api"}}
        assert client.post(f"{base}/revise", json=body, headers=headers).status_code == 200
    # the app is closed (pending trace rows landed); read the rows with a fresh manager over the same files
    manager = ProjectRuntimeManager(tmp_path)
    [row] = await write_events(manager, project_id)
    assert row["source"] == "api" and row["payload"]["claimed_source"] == "dashboard"
    assert row["session_id"] == "s-9" and "claimed_session_id" not in row["payload"]
    await manager.close()


@pytest.mark.asyncio
async def test_a_trace_session_id_wins_and_a_different_client_session_id_is_a_claim(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    await manager.revise(project_id, key="k", value=2, session_id="s-other", trace=TRACE)
    await manager.confirm(project_id, key="k", session_id="s-trace", trace=TRACE)  # same value: no claim

    revise, confirm = await write_events(manager, project_id)
    assert revise["session_id"] == "s-trace"
    assert revise["payload"]["session_id"] == "s-trace" and revise["payload"]["claimed_session_id"] == "s-other"
    assert confirm["session_id"] == "s-trace" and "claimed_session_id" not in confirm["payload"]
    assert revise["payload"]["session_trust"] == confirm["payload"]["session_trust"] == "server_observed"

    audit = await audit_metadata(manager, project_id, "k")
    assert any(row.get("session_id") == "s-trace" and row.get("claimed_session_id") == "s-other" for row in audit)
    await manager.close()


def test_session_trust_follows_where_the_session_id_came_from():
    """`session_trust` is `server_observed` for an id from the connection's attribution, `client_reported` for the request body.

    M3 linking must not treat a `client_reported` session id as proof of anything.
    """
    kwargs = dict(op="revise", key="k", entry_version="v1", at=1.0, salt=SALT)
    from_trace = build_write_event(attribution={"session_id": "s-t"}, **kwargs)
    assert from_trace["payload"]["session_trust"] == "server_observed"
    from_body = build_write_event(attribution={"source": "api"}, session_id="s-body", **kwargs)
    assert from_body["session_id"] == "s-body" and from_body["payload"]["session_trust"] == "client_reported"
    overridden = build_write_event(attribution={"session_id": "s-t"}, session_id="s-body", **kwargs)
    assert overridden["payload"]["session_trust"] == "client_reported"
    same = build_write_event(attribution={"session_id": "s-t"}, session_id="s-t", **kwargs)
    assert same["payload"]["session_trust"] == "server_observed"
    none = build_write_event(attribution={"source": "api"}, **kwargs)
    assert "session_trust" not in none["payload"]
    assert from_body["event_hash"] == canonical_event_hash(from_body, SALT)
    # the mark is part of the hash: flipping it breaks the row
    flipped = {**from_body, "payload": {**from_body["payload"], "session_trust": "server_observed"}}
    assert canonical_event_hash(flipped, SALT) != from_body["event_hash"]


def test_a_recall_row_marks_its_session_id_as_server_observed():
    from bilinc.core.trace import build_recall_event

    with_session = build_recall_event(
        query="q", profile="fast", results=[], at=1.0, attribution={"session_id": "s-t"}, salt=SALT
    )
    assert with_session["payload"]["session_trust"] == "server_observed"
    without = build_recall_event(query="q", profile="fast", results=[], at=1.0, attribution=None, salt=SALT)
    assert "session_trust" not in without["payload"]
