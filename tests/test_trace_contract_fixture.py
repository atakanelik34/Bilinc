"""The shared site <-> sidecar trace contract fixture (tests/contract/trace-contract.json) against the sidecar.

The same file lives in the site repo. Only keys and JSON types are contract; values are examples.
"""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.runtime import ProjectRuntimeManager  # noqa: E402
from bilinc.cloud.service import (  # noqa: E402
    SIDECAR_CAPABILITIES,
    TRACE_CAPABILITIES,
    CommitRequest,
    ConfirmRequest,
    ForgetRequest,
    RecallLogRequest,
    RecallRequest,
    ReviseRequest,
    TraceAttribution,
    create_app,
)

CONTRACT = json.loads((Path(__file__).parent / "contract" / "trace-contract.json").read_text())
HEADERS = {"X-Bilinc-Sidecar-Token": "secret"}
VERIFY_RESPONSE = CONTRACT["seal_verify"]["response"]
VERIFY_PRUNED_RESPONSE = {**VERIFY_RESPONSE, "checked": 0, **CONTRACT["seal_verify"]["optional_response_keys"]}
PRUNE_REQUEST = CONTRACT["prune"]["request"]
PRUNE_RESPONSE = CONTRACT["prune"]["response"]


def json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__  # str, list, dict


def assert_same_shape(expected, actual, path="$"):
    """Every key of `expected` is in `actual` with the same JSON type. A null on either side matches anything.

    Lists compare their first expected element against every actual element; an empty expected list says nothing.
    """
    if expected is None or actual is None:
        return
    assert json_type(expected) == json_type(actual), f"{path}: {json_type(expected)} != {json_type(actual)}"
    if isinstance(expected, dict):
        for key, value in expected.items():
            assert key in actual, f"{path}.{key} missing from the sidecar response"
            assert_same_shape(value, actual[key], f"{path}.{key}")
    elif isinstance(expected, list) and expected:
        for index, item in enumerate(actual):
            assert_same_shape(expected[0], item, f"{path}[{index}]")


def with_request_id(route, body):
    """The fixture gives every write body the same request id; one id per route keeps the writes from replaying each other."""
    return {**body, "idempotency": {**body["idempotency"], "request_id": f"{route}:1"}}


def test_the_fixture_is_version_2():
    assert CONTRACT["version"] == 2
    assert CONTRACT["health"]["contract_version"] == 2


def test_capabilities_in_the_fixture_are_all_advertised_by_the_sidecar():
    assert set(CONTRACT["capabilities"]) <= set(SIDECAR_CAPABILITIES)
    assert set(CONTRACT["sidecar_only_capabilities"]) <= set(SIDECAR_CAPABILITIES)
    assert set(CONTRACT["v2_capability_gated"]) <= set(SIDECAR_CAPABILITIES)


def test_v2_capabilities_are_split_between_pepper_gated_and_not():
    assert {"trace_recall_viewer_match", "trace_recall_cursor_v2"} <= TRACE_CAPABILITIES
    assert not {"write_trace_commit", "write_idempotent"} & TRACE_CAPABILITIES


def test_health_reports_the_contract_version_and_drops_pepper_gated_v2_capabilities(tmp_path, monkeypatch):
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        health = client.get("/health", headers=HEADERS).json()
        assert health["contract_version"] == CONTRACT["health"]["contract_version"]
        assert set(CONTRACT["capabilities"]) <= set(health["capabilities"])
        monkeypatch.delenv("BILINC_TRACE_PEPPER")
        health = client.get("/health", headers=HEADERS).json()
        assert health["contract_version"] == 2
        assert {"write_trace_commit", "write_idempotent"} <= set(health["capabilities"])
        assert not {"trace_recall_viewer_match", "trace_recall_cursor_v2"} & set(health["capabilities"])


@pytest.mark.parametrize(
    "model, body",
    [
        (RecallRequest, CONTRACT["recall"]["request"]),
        (CommitRequest, CONTRACT["write"]["commit"]["request"]),
        (ReviseRequest, CONTRACT["write"]["revise"]["request"]),
        (ForgetRequest, CONTRACT["write"]["forget"]["request"]),
        (ForgetRequest, CONTRACT["forget_purge"]["request"]),
        (ConfirmRequest, CONTRACT["write"]["confirm"]["request"]),
        (RecallLogRequest, CONTRACT["recall_log"]["request"]),
    ],
    ids=["recall", "commit", "revise", "forget", "forget_purge", "confirm", "recall_log"],
)
def test_request_bodies_parse_and_no_key_is_silently_ignored(model, body):
    parsed = model.model_validate(body)
    assert set(body) <= set(model.model_fields), "a key the sidecar model does not know would be dropped silently"
    for key, value in body.items():
        if key == "trace":
            assert set(value) <= set(TraceAttribution.model_fields)
            assert parsed.trace.model_dump(exclude_none=True) == value
        elif key in ("idempotency", "viewer"):
            nested = getattr(parsed, key)
            assert set(value) <= set(type(nested).model_fields), "a nested key the sidecar does not know would be dropped"
            assert nested.model_dump() == value
        else:
            assert getattr(parsed, key) == value


def test_actual_sidecar_responses_have_the_fixtures_keys_and_types(tmp_path):
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        project = f"/v1/projects/{uuid4()}"
        post = lambda route, body: client.post(f"{project}/{route}", json=body, headers=HEADERS)  # noqa: E731
        assert post("commit", {"key": "refund.limit", "value": "refund limit is $25"}).status_code == 200
        commit_body = CONTRACT["write"]["commit"]["request"]
        commit = post("commit", with_request_id("commit", commit_body))
        assert commit.status_code == 200
        assert_same_shape(CONTRACT["write"]["commit"]["response"], commit.json())
        assert "replayed" not in commit.json()
        replay = post("commit", with_request_id("commit", commit_body))
        assert replay.status_code == 200
        assert_same_shape(CONTRACT["write"]["commit"]["replayed_response"], replay.json())
        assert replay.json()["replayed"] is True

        recall = post("recall", CONTRACT["recall"]["request"])
        assert recall.status_code == 200
        assert_same_shape(CONTRACT["recall"]["response"], recall.json())
        assert recall.json()["recall_id"].startswith("rcl_")
        assert post("recall", {**CONTRACT["recall"]["request"], "query": "plan ship friday"}).status_code == 200

        for route in ("revise", "confirm"):
            assert post(route, with_request_id(route, CONTRACT["write"][route]["request"])).status_code == 200

        purge = post("forget", CONTRACT["forget_purge"]["request"])
        assert purge.status_code == 200
        assert_same_shape(CONTRACT["forget_purge"]["response"], purge.json())

        log = post("trace/recalls", CONTRACT["recall_log"]["request"] | {"before": None, "before_id": None})
        assert log.status_code == 200
        body = log.json()
        assert_same_shape(CONTRACT["recall_log"]["response"], body)
        results = [r for call in body["recalls"] for r in call["results"]]
        fixture_kept, fixture_purged = CONTRACT["recall_log"]["response"]["recalls"][0]["results"]
        assert any(r["purged"] for r in results), "the purged key shows up as a purged result"
        for item in results:
            assert_same_shape(fixture_purged if item["purged"] else fixture_kept, item)


def test_verify_and_prune_shapes_match_the_fixture(tmp_path):
    """The sidecar-only routes the site does not call yet; their shapes come from the fixture."""
    from bilinc.cloud.runtime import ProjectRuntimeManager
    import asyncio

    async def seed():
        manager = ProjectRuntimeManager(tmp_path)
        project_id = str(uuid4())
        await manager.commit(project_id, key="k", value="v")
        await manager.recall(project_id, query="k", profile="balanced")
        await manager.trace_recorder.drain()
        backend = (await manager.get_plane(project_id)).backend
        seal_id = await manager.trace_recorder.seal(backend)
        await manager.close()
        return project_id, seal_id

    project_id, seal_id = asyncio.run(seed())
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        verify = client.post(f"/v1/projects/{project_id}/trace/seals/{seal_id}/verify", headers=HEADERS)
        assert verify.status_code == 200
        assert_same_shape(VERIFY_RESPONSE, verify.json())
        prune = client.post(f"/v1/projects/{project_id}/trace/prune", json=PRUNE_REQUEST, headers=HEADERS)
        assert prune.status_code == 200
        assert_same_shape(PRUNE_RESPONSE, prune.json())
    assert set(VERIFY_PRUNED_RESPONSE) == set(VERIFY_RESPONSE) | {"pruned"}


def test_forget_with_idempotency_and_the_409_body_match_the_fixture(tmp_path):
    forget = CONTRACT["write"]["forget"]["request"]
    unknown = CONTRACT["write_outcome_unknown"]
    project_id = str(uuid4())

    async def started_write():  # a claim without a stored result, as a write that died leaves it
        stray = ProjectRuntimeManager(tmp_path)
        try:
            backend = (await stray.get_plane(project_id)).backend
            assert await backend.claim_write_request("other:1", "commit", "k2") is True
        finally:
            await stray.close()

    asyncio.run(started_write())
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        project = f"/v1/projects/{project_id}"
        post = lambda route, body: client.post(f"{project}/{route}", json=body, headers=HEADERS)  # noqa: E731
        assert post("commit", {"key": forget["key"], "value": "x"}).status_code == 200
        assert post("forget", with_request_id("forget", forget)).status_code == 200
        replay = post("forget", with_request_id("forget", forget))
        assert replay.status_code == 200 and replay.json()["replayed"] is True
        retry = {**forget, "idempotency": {**forget["idempotency"], "request_id": "other:1", "retry": True, "issued_at": 1.0}}
        refused = post("commit", {"key": "k2", "value": "v", "idempotency": retry["idempotency"]})
        assert refused.status_code == unknown["status"]
        assert refused.json() == unknown["response"]
