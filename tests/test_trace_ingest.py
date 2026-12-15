"""Trace M3: what a client reports about its session (binds and tool events), stored as client_reported rows."""

import asyncio
import hashlib
import time
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import create_app  # noqa: E402
from tests.contract_v2_support import KINDS, close_manager, open_manager  # noqa: E402

TRACE = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}
DIGEST = hashlib.sha256(b"ls -la").hexdigest()


def tool(n=1, **extra):
    return {"kind": "tool_event", "session_id": "sess-1", "prompt_id": "p-1", "tool_use_id": f"tu-{n}", "at": time.time(),
            "tool_name": "Bash", "input_digest": DIGEST, "outcome": "ok", "duration_ms": 12, **extra}


def run(kind, tmp_path, monkeypatch, body):
    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)

    async def go():
        project, manager = str(uuid4()), await open_manager(kind, tmp_path, monkeypatch)
        try:
            await body(manager, project)
        finally:
            await close_manager(kind, manager, project)

    asyncio.run(go())


@pytest.mark.parametrize("kind", KINDS)
def test_events_are_stored_once_and_keyed(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        recall = await manager.recall(project, query="x", profile="balanced", trace=TRACE)
        bind = {"kind": "bind", "session_id": "sess-1", "prompt_id": "p-1", "tool_use_id": "tu-0", "at": time.time(),
                "ref": {"kind": "recall", "recall_id": recall["recall_id"]}}
        first = await manager.ingest_trace_events(project, events=[bind, tool()], trace=TRACE)
        assert [r["status"] for r in first["results"]] == ["stored", "stored"]
        again = await manager.ingest_trace_events(project, events=[bind, tool()], trace=TRACE)
        assert [r["status"] for r in again["results"]] == ["duplicate", "duplicate"]
        await manager.trace_recorder.drain()
        backend = (await manager.get_plane(project)).backend
        rows = {row["kind"]: row for row in await backend.list_trace_events()}
        assert rows["bind"]["trust"] == rows["tool_event"]["trust"] == "client_reported"
        assert rows["bind"]["ref_id"] == recall["recall_id"] and rows["tool_event"]["prompt_id"] == "p-1"
        assert rows["tool_event"]["actor_id_hash"] not in (None, TRACE["actor_id_hash"])
        assert "ls -la" not in str(rows["tool_event"])

    run(kind, tmp_path, monkeypatch, body)


@pytest.mark.parametrize("kind", KINDS)
def test_a_purge_tombstones_a_bind_to_its_write(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        done = await manager.commit(project, key="secret-plan", value="v")
        bind = {"kind": "bind", "session_id": "s", "prompt_id": "p", "tool_use_id": "t", "at": time.time(),
                "ref": {"kind": "write", "key": "secret-plan", "entry_version": done["entry_version"]}}
        assert (await manager.ingest_trace_events(project, events=[bind], trace=TRACE))["results"][0]["status"] == "stored"
        await manager.forget(project, key="secret-plan", reason="r", purge=True)
        rows = await (await manager.get_plane(project)).backend.list_trace_events(kind="bind")
        assert "secret-plan" not in str(rows[0])

    run(kind, tmp_path, monkeypatch, body)


def test_each_bad_event_is_answered_without_its_value(tmp_path, monkeypatch):
    async def body(manager, project):
        now = time.time()
        bad = [
            ("kind", tool(kind="exec")), ("session_id", tool(session_id="a b")), ("prompt_id", tool(prompt_id=None)),
            ("tool_use_id", tool(tool_use_id="x" * 129)), ("at", tool(at=now - 3 * 86_400)), ("at", tool(at=now + 3600)),
            ("at", tool(at=True)), ("tool_name", tool(tool_name="")), ("input_digest", tool(input_digest="ls -la")),
            ("outcome", tool(outcome="maybe")), ("duration_ms", tool(duration_ms=-1)), ("too_large", tool(pad="x" * 9000)),
            ("ref", {"kind": "bind", "session_id": "s", "prompt_id": "p", "tool_use_id": "t", "at": now, "ref": {"kind": "recall", "recall_id": "nope"}}),
            ("not_an_object", "x"),
        ]
        answers = (await manager.ingest_trace_events(project, events=[event for _, event in bad], trace=TRACE))["results"]
        assert [a.get("reason") for a in answers] == [reason for reason, _ in bad]
        assert "ls -la" not in str(answers)

    run("sqlite", tmp_path, monkeypatch, body)


def test_the_caps(tmp_path, monkeypatch):
    async def body(manager, project):
        manager.CLIENT_EVENTS_PER_MINUTE = 3
        answers = (await manager.ingest_trace_events(project, events=[tool(n) for n in range(5)], trace=TRACE))["results"]
        assert [a["status"] for a in answers] == ["stored"] * 3 + ["rejected"] * 2 and answers[-1]["reason"] == "cap_reached"
        other = {**TRACE, "connection": "d" * 64}
        assert (await manager.ingest_trace_events(project, events=[tool(9)], trace=other))["results"][0]["status"] == "stored"

    run("sqlite", tmp_path, monkeypatch, body)


def test_the_route(tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)
    headers, base = {"X-Bilinc-Sidecar-Token": "secret"}, f"/v1/projects/{uuid4()}"
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        assert "trace_ingest" in client.get("/health", headers=headers).json()["capabilities"]
        ok = client.post(f"{base}/trace/events", json={"events": [tool()], "trace": TRACE}, headers=headers)
        assert ok.status_code == 200 and ok.json()["results"][0]["status"] == "stored"
        for body in ({"events": [], "trace": TRACE}, {"events": [tool()] * 101, "trace": TRACE}, {"events": [tool()]}):
            assert client.post(f"{base}/trace/events", json=body, headers=headers).status_code == 422
        no_connection = client.post(f"{base}/trace/events", json={"events": [tool()], "trace": {"source": "api"}}, headers=headers)
        assert no_connection.status_code == 400
        assert client.post(f"{base}/trace/events", json={"events": [tool()], "trace": TRACE}).status_code in (401, 403)


@pytest.mark.parametrize("kind", KINDS)
def test_a_bind_that_arrives_after_its_key_was_purged_is_stored_without_the_name(kind, tmp_path, monkeypatch):
    async def body(manager, project):
        done = await manager.commit(project, key="secret-plan", value="v")
        await manager.forget(project, key="secret-plan", reason="r", purge=True)
        late = {"kind": "bind", "session_id": "s", "prompt_id": "p", "tool_use_id": "t", "at": time.time(),
                "ref": {"kind": "write", "key": "secret-plan", "entry_version": done["entry_version"]}}
        assert (await manager.ingest_trace_events(project, events=[late], trace=TRACE))["results"][0]["status"] == "stored"
        rows = await (await manager.get_plane(project)).backend.list_trace_events(kind="bind")
        assert "secret-plan" not in str(rows)

    run(kind, tmp_path, monkeypatch, body)


def test_another_connection_cannot_take_an_event_id_quietly(tmp_path, monkeypatch):
    async def body(manager, project):
        first = await manager.ingest_trace_events(project, events=[tool(7)], trace={**TRACE, "connection": "x" * 64})
        assert first["results"][0]["status"] == "stored"
        mine = await manager.ingest_trace_events(project, events=[tool(7)], trace=TRACE)
        assert mine["results"][0] == {"status": "rejected", "reason": "taken_by_another_connection"}

    run("sqlite", tmp_path, monkeypatch, body)


def test_the_session_cap_is_the_connections_own_and_the_map_stays_bounded(tmp_path, monkeypatch):
    async def body(manager, project):
        manager.CLIENT_EVENTS_PER_SESSION_DAY = 2
        other = {**TRACE, "connection": "d" * 64}
        await manager.ingest_trace_events(project, events=[tool(n) for n in range(2)], trace=other)
        assert (await manager.ingest_trace_events(project, events=[tool(9)], trace=TRACE))["results"][0]["status"] == "stored"
        windows = manager._client_event_windows
        for n in range(10_001):
            windows[("s", "p", "c", f"old-{n}")] = [1.0]
        await manager.ingest_trace_events(project, events=[tool(10)], trace=TRACE)
        assert len(windows) < 100

    run("sqlite", tmp_path, monkeypatch, body)


def test_a_client_cannot_file_events_under_another_attested_session(tmp_path, monkeypatch):
    async def body(manager, project):
        answer = await manager.ingest_trace_events(project, events=[tool()], trace={**TRACE, "session_id": "attested"})
        assert answer["results"][0] == {"status": "rejected", "reason": "session_id"}

    run("sqlite", tmp_path, monkeypatch, body)


def test_ingested_rows_get_sealed(tmp_path, monkeypatch):
    async def body(manager, project):
        manager.trace_recorder.seal_batch = 2
        await manager.ingest_trace_events(project, events=[tool(1), tool(2)], trace=TRACE)
        await manager.trace_recorder.drain()
        for _ in range(50):
            rows = await (await manager.get_plane(project)).backend.list_trace_events(kind="tool_event")
            if all(row.get("sealed_by") for row in rows):
                break
            await asyncio.sleep(0.05)
        assert rows and all(row.get("sealed_by") for row in rows)

    run("sqlite", tmp_path, monkeypatch, body)
