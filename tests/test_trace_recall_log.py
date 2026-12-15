"""Recall log read path (plan Task 7): POST /v1/projects/{id}/trace/recalls."""

from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.core.trace import build_recall_event

ATTRIBUTION = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code", "session_id": "s-1"}


async def seed(manager, project_id, at, *, key="refund.limit", version="v1", attribution=ATTRIBUTION):
    plane = await manager.get_plane(project_id)
    row = build_recall_event(
        query="refund",
        profile="balanced",
        results=[{"key": key, "entry_version": version, "score": 0.5}],
        at=at,
        attribution=attribution,
        salt=plane.backend.trace_salt,
    )
    await plane.backend.append_trace_event(row)
    return row["id"]


@pytest.mark.asyncio
async def test_recall_log_lists_newest_first_with_paging(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    ids = []
    for _ in range(3):
        result = await manager.recall(project_id, query="refund", profile="balanced", trace={"source": "mcp:Claude Code"})
        ids.append(result["recall_id"])

    page = await manager.recall_log(project_id, limit=2)
    assert [item["id"] for item in page["recalls"]] == [ids[2], ids[1]]
    assert page["recalls"][0]["source"] == "mcp:Claude Code"
    assert page["recalls"][0]["results"][0]["key"] == "refund.limit"
    assert page["recalls"][0]["sealed"] is False
    assert "query_hash" not in page["recalls"][0]

    rest = await manager.recall_log(project_id, limit=2, before=page["next_before"])
    assert [item["id"] for item in rest["recalls"]] == [ids[0]]
    assert rest["next_before"] is None
    await manager.close()


@pytest.mark.asyncio
async def test_pages_walk_every_recall_once_in_order_and_the_last_page_has_no_cursor(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    ids = [await seed(manager, project_id, 1000.0 + n) for n in range(7)]

    seen, cursor, pages = [], None, 0
    while True:
        page = await manager.recall_log(project_id, limit=3, before=cursor)
        seen += [item["id"] for item in page["recalls"]]
        pages += 1
        cursor = page["next_before"]
        if cursor is None:
            break
    assert seen == list(reversed(ids))
    assert pages == 3
    # exactly full page: no phantom next page
    exact = await manager.recall_log(project_id, limit=7)
    assert len(exact["recalls"]) == 7 and exact["next_before"] is None
    await manager.close()


@pytest.mark.asyncio
async def test_limit_is_capped_and_validated(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    for n in range(105):
        await seed(manager, project_id, 2000.0 + n)

    page = await manager.recall_log(project_id, limit=100)
    assert len(page["recalls"]) == 100 and page["next_before"] is not None
    for bad in (0, -1, 101):
        with pytest.raises(ValueError, match="invalid_request"):
            await manager.recall_log(project_id, limit=bad)
    with pytest.raises(ValueError, match="invalid_request"):
        await manager.recall_log(project_id, before=float("nan"))
    await manager.close()


@pytest.mark.asyncio
async def test_entry_never_carries_the_actor_hash_query_hash_or_values(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="secret-value-123")
    await manager.recall(project_id, query="refund", profile="balanced", trace=ATTRIBUTION)

    [item] = (await manager.recall_log(project_id))["recalls"]
    text = repr(item)
    assert "a" * 64 not in text and "c" * 64 not in text
    assert "query_hash" not in item and "actor_id_hash" not in item and "connection" not in item
    assert "secret-value-123" not in text
    assert "query_text" not in item  # M1 never stores query text
    assert item["session_id"] == "s-1" and item["trust"] == "server_observed" and item["profile"] == "balanced"
    assert set(item["results"][0]) == {"key", "entry_version", "rank", "score", "claim_status", "purged"}
    assert item["results"][0]["purged"] is False and item["results"][0]["rank"] == 1
    await manager.close()


@pytest.mark.asyncio
async def test_purged_results_show_as_purged_without_the_key(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="customer.ssn.note", value="private")
    await manager.commit(project_id, key="refund.limit", value="$25")
    await manager.recall(project_id, query="customer ssn note refund limit", profile="balanced", trace=ATTRIBUTION)
    await manager.trace_recorder.drain()
    await manager.forget(project_id, key="customer.ssn.note", reason="erasure request", purge=True)

    [item] = (await manager.recall_log(project_id))["recalls"]
    purged = [r for r in item["results"] if r["purged"]]
    kept = [r for r in item["results"] if not r["purged"]]
    assert len(purged) == 1 and kept[0]["key"] == "refund.limit"
    assert purged[0]["key"] is None and purged[0]["entry_version"] is None
    assert purged[0]["rank"] is not None
    assert "customer.ssn.note" not in repr(item) and "purged:" not in repr(item)
    await manager.close()


@pytest.mark.asyncio
async def test_a_project_only_reads_its_own_recalls(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    first, second = str(uuid4()), str(uuid4())
    mine = await seed(manager, first, 3000.0, key="first.only")
    theirs = await seed(manager, second, 3001.0, key="second.only")

    log_first = await manager.recall_log(first)
    log_second = await manager.recall_log(second)
    assert [i["id"] for i in log_first["recalls"]] == [mine]
    assert [i["id"] for i in log_second["recalls"]] == [theirs]
    assert "second.only" not in repr(log_first) and "first.only" not in repr(log_second)
    await manager.close()


def test_sidecar_recall_log_route_auth_validation_and_isolation(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app

    assert "trace_recall_log" in SIDECAR_CAPABILITIES
    project_id, other = str(uuid4()), str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    url = f"/v1/projects/{project_id}/trace/recalls"
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{project_id}/commit", json={"key": "k", "value": "v"}, headers=headers)
        recalled = client.post(f"/v1/projects/{project_id}/recall", json={"query": "k"}, headers=headers).json()

        response = client.post(url, json={"limit": 10}, headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert [item["id"] for item in body["recalls"]] == [recalled["recall_id"]]
        assert body["next_before"] is None and body["next_before_id"] is None
        assert client.post(url, json={}, headers=headers).status_code == 200  # defaults

        assert client.post(url, json={"limit": 10}).status_code == 401
        assert client.post(url, json={"limit": 10}, headers={"X-Bilinc-Sidecar-Token": "nope"}).status_code == 401
        for bad in ({"limit": 0}, {"limit": 101}, {"before": "yesterday"}):
            assert client.post(url, json=bad, headers=headers).status_code == 422

        isolated = client.post(f"/v1/projects/{other}/trace/recalls", json={}, headers=headers)
        assert isolated.status_code == 200 and isolated.json() == {"recalls": [], "next_before": None, "next_before_id": None}
