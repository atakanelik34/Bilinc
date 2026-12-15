"""The `statements` part of the shared site <-> sidecar contract file, against the real sidecar."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app  # noqa: E402
from tests.test_trace_contract_fixture import assert_same_shape  # noqa: E402

FIXTURE = json.loads((Path(__file__).parent / "contract" / "trace-contract.json").read_text())["statements"]


def test_the_sidecar_speaks_the_statements_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("BILINC_TRACE_PEPPER", "ab" * 32)
    assert FIXTURE["capability"] in SIDECAR_CAPABILITIES
    base, headers = f"/v1/projects/{uuid4()}", {"X-Bilinc-Sidecar-Token": "secret"}
    [claim] = FIXTURE["write_claims"]
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:

        def post(route, body):
            response = client.post(f"{base}/{route}", json=body, headers=headers)
            assert response.status_code == 200, response.text
            return response.json()

        def write(route, value, observed_at):
            post(route, {"key": "rule", "value": f"limit {value}", "claims": [{**claim, "value": value, "observed_at": observed_at}]})

        def decide(report, about):
            post_body = {**FIXTURE["decide_request"], "statement_id": report[about]["id"], "seen_current": report["current"]["id"]}
            return post("statements/decide", {**post_body, "seen_pending": (report["pending"] or {}).get("id")})

        write("commit", "$50", claim["observed_at"] - 200)
        write("revise", "$40", claim["observed_at"] - 100)
        decide(post("statements", FIXTURE["read_request"])["statements"][0], "current")
        write("revise", "$25", claim["observed_at"])
        waiting = post("statements", {})
        assert_same_shape(FIXTURE["read_response"], waiting)
        recalled = post("recall", {"query": "limit", **FIXTURE["recall_request_flag"]})["results"][0]["statements"]
        assert_same_shape(FIXTURE["recall_result_statements"], recalled)
        answered = decide(waiting["statements"][0], "pending")
        assert_same_shape({**FIXTURE["decide_response"], "statement": {**FIXTURE["decide_response"]["statement"], "pending": None}}, answered)
