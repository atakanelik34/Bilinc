"""Contract v2 read side: the (at, id) cursor and the viewer match on POST /v1/projects/{id}/trace/recalls."""

from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import RecallLogRequest, create_app  # noqa: E402
from bilinc.core.trace import build_recall_event, keyed  # noqa: E402
from tests.contract_v2_support import KINDS, close_manager, open_manager  # noqa: E402

ACTOR = "a" * 64
OTHER_ACTOR = "b" * 64
CONN = "c" * 64
OTHER_CONN = "d" * 64
THIRD_CONN = "e" * 64
ATTRIBUTION = {"actor_id_hash": ACTOR, "connection": CONN, "source": "mcp:Claude Code", "session_id": "s-1"}


async def seed(manager, project_id, at, *, attribution=ATTRIBUTION, key="refund.limit"):
    plane = await manager.get_plane(project_id)
    row = build_recall_event(
        query="refund",
        profile="balanced",
        results=[{"key": key, "entry_version": "v1", "score": 0.5}],
        at=at,
        attribution=attribution,
        salt=plane.backend.trace_salt,
    )
    await plane.backend.append_trace_event(row)
    return row["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_three_recalls_with_the_same_at_are_all_listed_once_across_two_pages(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    ids = [await seed(manager, project_id, 1000.0) for _ in range(3)]

    first = await manager.recall_log(project_id, limit=2)
    assert first["next_before"] == 1000.0 and first["next_before_id"] is not None
    second = await manager.recall_log(
        project_id, limit=2, before=first["next_before"], before_id=first["next_before_id"]
    )
    seen = [item["id"] for item in first["recalls"] + second["recalls"]]
    assert sorted(seen) == sorted(ids), "all three, none twice"
    assert seen == sorted(ids, reverse=True), "ordered by (at, id) descending"
    assert second["next_before"] is None and second["next_before_id"] is None
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_pages_walk_ties_and_older_rows_in_order(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    ids = [await seed(manager, project_id, at) for at in (1000.0, 1000.0, 1000.0, 999.0, 999.0, 998.0, 1001.0)]
    at_of = dict(zip(ids, (1000.0, 1000.0, 1000.0, 999.0, 999.0, 998.0, 1001.0)))
    expected = sorted(ids, key=lambda i: (at_of[i], i), reverse=True)

    seen, cursor, pages = [], {}, 0
    while True:
        page = await manager.recall_log(project_id, limit=2, **cursor)
        seen += [item["id"] for item in page["recalls"]]
        pages += 1
        if page["next_before"] is None:
            assert page["next_before_id"] is None
            break
        cursor = {"before": page["next_before"], "before_id": page["next_before_id"]}
    assert seen == expected and pages == 4
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
async def test_without_before_id_the_cursor_is_the_v1_one(tmp_path):
    from bilinc.cloud.runtime import ProjectRuntimeManager

    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    for _ in range(3):
        await seed(manager, project_id, 1000.0)
    first = await manager.recall_log(project_id, limit=2)
    rest = await manager.recall_log(project_id, limit=2, before=first["next_before"])
    assert rest["recalls"] == [] and rest["next_before"] is None  # v1: `at < before`, the tie is skipped
    await manager.close()


@pytest.mark.asyncio
async def test_a_bad_cursor_is_invalid_request(tmp_path):
    from bilinc.cloud.runtime import ProjectRuntimeManager

    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    for kwargs in ({"before_id": "rcl_x"}, {"before": 1.0, "before_id": 7}, {"before": 1.0, "before_id": "x" * 129}):
        with pytest.raises(ValueError, match="invalid_request"):
            await manager.recall_log(project_id, **kwargs)
    await manager.close()


def test_the_request_model_defaults_and_rejects_long_cursors():
    assert RecallLogRequest().before_id is None and RecallLogRequest().viewer is None
    with pytest.raises(ValueError):
        RecallLogRequest(before=1.0, before_id="x" * 129)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_match_gives_list_positions_and_nothing_else(kind, tmp_path, monkeypatch):
    manager = await open_manager(kind, tmp_path, monkeypatch)
    project_id = str(uuid4())
    await seed(manager, project_id, 1000.0)  # actor A on connection C
    await seed(manager, project_id, 999.0, attribution={"actor_id_hash": OTHER_ACTOR, "connection": OTHER_CONN})

    viewer = {"actors": ["f" * 64, ACTOR], "connections": [THIRD_CONN, OTHER_CONN, CONN]}
    page = await manager.recall_log(project_id, viewer=viewer)
    mine, theirs = page["recalls"]
    assert mine["match"] == {"actor": 1, "connection": 2}
    assert theirs["match"] == {"actor": None, "connection": 1}

    only_actor = await manager.recall_log(project_id, viewer={"actors": [ACTOR], "connections": []})
    assert only_actor["recalls"][0]["match"] == {"actor": 0, "connection": None}
    assert only_actor["recalls"][1]["match"] == {"actor": None, "connection": None}

    plane = await manager.get_plane(project_id)
    salt = plane.backend.trace_salt
    text = repr(page)
    for value in (ACTOR, OTHER_ACTOR, CONN, OTHER_CONN, THIRD_CONN):
        assert value not in text and keyed(salt, value) not in text, "no hash, plain or stored, leaves the runtime"
    await close_manager(kind, manager, project_id)


@pytest.mark.asyncio
async def test_there_is_no_match_key_without_a_viewer_and_the_existing_item_shape_holds(tmp_path):
    from bilinc.cloud.runtime import ProjectRuntimeManager

    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    await manager.recall(project_id, query="refund", profile="balanced", trace=ATTRIBUTION)

    [plain] = (await manager.recall_log(project_id))["recalls"]
    assert "match" not in plain
    [empty] = (await manager.recall_log(project_id, viewer={"actors": [], "connections": []}))["recalls"]
    assert empty["match"] == {"actor": None, "connection": None}
    [hit] = (await manager.recall_log(project_id, viewer={"actors": [ACTOR], "connections": [CONN]}))["recalls"]
    assert hit["match"] == {"actor": 0, "connection": 0}
    for item in (plain, empty, hit):
        assert "actor_id_hash" not in item and "connection" not in item
    await manager.close()


@pytest.mark.asyncio
async def test_a_row_with_no_stored_actor_or_connection_never_matches(tmp_path):
    from bilinc.cloud.runtime import ProjectRuntimeManager

    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await seed(manager, project_id, 1000.0, attribution={"source": "api"})  # nothing to hash
    [item] = (await manager.recall_log(project_id, viewer={"actors": ["", ACTOR, "None"], "connections": ["", CONN]}))["recalls"]
    assert item["match"] == {"actor": None, "connection": None}
    await manager.close()


@pytest.mark.asyncio
async def test_the_first_matching_entry_wins_and_the_lists_are_bounded(tmp_path):
    from bilinc.cloud.runtime import ProjectRuntimeManager

    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await seed(manager, project_id, 1000.0)
    [item] = (await manager.recall_log(project_id, viewer={"actors": [ACTOR, ACTOR], "connections": [CONN] * 32}))["recalls"]
    assert item["match"] == {"actor": 0, "connection": 0}
    for viewer in (
        {"actors": [ACTOR] * 33, "connections": []},
        {"actors": [], "connections": [CONN] * 33},
        {"actors": ["x" * 129], "connections": []},
        {"actors": [7], "connections": []},
    ):
        with pytest.raises(ValueError, match="invalid_request"):
            await manager.recall_log(project_id, viewer=viewer)
    await manager.close()


def test_over_the_http_surface_33_entries_are_a_422_and_a_match_is_returned(tmp_path):
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        project = f"/v1/projects/{uuid4()}"
        post = lambda body: client.post(f"{project}/trace/recalls", json=body, headers=headers)  # noqa: E731
        assert client.post(f"{project}/commit", json={"key": "refund.limit", "value": "$25"}, headers=headers).status_code == 200
        assert (
            client.post(
                f"{project}/recall",
                json={"query": "refund", "trace": ATTRIBUTION},
                headers=headers,
            ).status_code
            == 200
        )
        ok = post({"viewer": {"actors": [ACTOR], "connections": [CONN]}})
        assert ok.status_code == 200 and ok.json()["recalls"][0]["match"] == {"actor": 0, "connection": 0}
        assert ACTOR not in ok.text and CONN not in ok.text
        assert post({"viewer": {"actors": [ACTOR] * 32, "connections": [CONN] * 32}}).status_code == 200
        assert post({"viewer": {"actors": [ACTOR] * 33, "connections": []}}).status_code == 422
        assert post({"viewer": {"actors": [], "connections": [CONN] * 33}}).status_code == 422
        assert post({"viewer": {"actors": ["x" * 129], "connections": []}}).status_code == 422
        assert "next_before_id" in post({}).json()
