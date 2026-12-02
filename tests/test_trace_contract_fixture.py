"""The shared site <-> sidecar trace contract fixture (tests/contract/trace-contract.json) against the sidecar.

The same file lives in the site repo. Only keys and JSON types are contract; values are examples.
"""

import json
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import (  # noqa: E402
    SIDECAR_CAPABILITIES,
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
#: Routes and capabilities the sidecar has that the shared fixture does not cover yet (the site copy needs them).
EXTRA_CAPABILITIES = {"trace_prune"}
VERIFY_RESPONSE = {"seal_id": "evt_x", "checked": 2, "ok": True, "tombstoned": 0}
VERIFY_PRUNED_RESPONSE = {**VERIFY_RESPONSE, "checked": 0, "pruned": True}
PRUNE_REQUEST = {"older_than_days": 90}
PRUNE_RESPONSE = {"seals_pruned": 1, "rows_pruned": 3, "older_than": 1791460000.5}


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


def test_capabilities_in_the_fixture_are_all_advertised_by_the_sidecar():
    assert set(CONTRACT["capabilities"]) <= set(SIDECAR_CAPABILITIES)
    assert "trace_seal_verify" in SIDECAR_CAPABILITIES
    assert EXTRA_CAPABILITIES <= set(SIDECAR_CAPABILITIES)


@pytest.mark.parametrize(
    "model, body",
    [
        (RecallRequest, CONTRACT["recall"]["request"]),
        (ReviseRequest, CONTRACT["write"]["revise"]["request"]),
        (ForgetRequest, CONTRACT["write"]["forget"]["request"]),
        (ForgetRequest, CONTRACT["forget_purge"]["request"]),
        (ConfirmRequest, CONTRACT["write"]["confirm"]["request"]),
        (RecallLogRequest, CONTRACT["recall_log"]["request"]),
    ],
    ids=["recall", "revise", "forget", "forget_purge", "confirm", "recall_log"],
)
def test_request_bodies_parse_and_no_key_is_silently_ignored(model, body):
    parsed = model.model_validate(body)
    assert set(body) <= set(model.model_fields), "a key the sidecar model does not know would be dropped silently"
    for key, value in body.items():
        if key == "trace":
            assert set(value) <= set(TraceAttribution.model_fields)
            assert parsed.trace.model_dump(exclude_none=True) == value
        else:
            assert getattr(parsed, key) == value


def test_actual_sidecar_responses_have_the_fixtures_keys_and_types(tmp_path):
    key = CONTRACT["forget_purge"]["request"]["key"]
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        project = f"/v1/projects/{uuid4()}"
        post = lambda route, body: client.post(f"{project}/{route}", json=body, headers=HEADERS)  # noqa: E731
        assert post("commit", {"key": key, "value": "ship friday"}).status_code == 200
        assert post("commit", {"key": "refund.limit", "value": "refund limit is $25"}).status_code == 200

        recall = post("recall", CONTRACT["recall"]["request"])
        assert recall.status_code == 200
        assert_same_shape(CONTRACT["recall"]["response"], recall.json())
        assert recall.json()["recall_id"].startswith("rcl_")
        assert post("recall", {**CONTRACT["recall"]["request"], "query": "plan ship friday"}).status_code == 200

        for route in ("revise", "confirm"):
            assert post(route, CONTRACT["write"][route]["request"]).status_code == 200

        purge = post("forget", CONTRACT["forget_purge"]["request"])
        assert purge.status_code == 200
        assert_same_shape(CONTRACT["forget_purge"]["response"], purge.json())

        log = post("trace/recalls", CONTRACT["recall_log"]["request"] | {"before": None})
        assert log.status_code == 200
        body = log.json()
        assert_same_shape(CONTRACT["recall_log"]["response"], body)
        results = [r for call in body["recalls"] for r in call["results"]]
        fixture_kept, fixture_purged = CONTRACT["recall_log"]["response"]["recalls"][0]["results"]
        assert any(r["purged"] for r in results), "the purged key shows up as a purged result"
        for item in results:
            assert_same_shape(fixture_purged if item["purged"] else fixture_kept, item)


def test_verify_and_prune_shapes_are_pinned_here_until_the_fixture_has_them(tmp_path):
    """The fixture has no verify or prune routes yet: these expectations are test-local (the site copy needs them)."""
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
