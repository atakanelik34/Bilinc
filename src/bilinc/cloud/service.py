"""Internal FastAPI sidecar for project-isolated Bilinc Cloud memory runtime."""

from __future__ import annotations

import os
import time
import hmac
import logging
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from bilinc.cloud.runtime import MAX_VIEWER_ENTRIES, MAX_VIEWER_VALUE_LENGTH, ProjectRuntimeManager
from bilinc.cloud.trace_log import PRUNE_MIN_DAYS
from bilinc.core.statements import MAX_STATEMENTS
from bilinc.core.trace import trace_pepper
from bilinc.observability import stage_timing
from bilinc.core.postgres_audit_sync import describe_error, is_connection_failure

logger = logging.getLogger(__name__)

#: One canonical maximum shared with the public route and the SDK. The sidecar
#: previously capped recall at 50 while the public route accepted 100, so valid
#: requests turned into opaque 503s.
MAX_RECALL_LIMIT = 100
MAX_SNAPSHOT_LIST_LIMIT = 100
MAX_DIFF_LIMIT = 500
MAX_HISTORY_LIMIT = 100
MAX_LIST_LIMIT = 100
#: A cursor is the URL-safe Base64 of the last key: 512 characters of up to
#: 4 UTF-8 bytes each encode to at most 2,731 characters.
MAX_CURSOR_LENGTH = 4096

#: Feature flags the control plane checks before routing a request here. An
#: older sidecar without a route would 404, which must not read as "no memory".
SIDECAR_CAPABILITIES = [
    "commit_if_absent",
    "memory_history",
    "memory_list",
    "memory_confirm",
    # ListRequest.sources: an older sidecar would silently ignore the filter
    # and return every memory, so the control plane must check for this.
    "memory_list_source",
    # ListRequest.order ("newest"/"oldest"): an older sidecar would ignore it and page by key.
    "memory_list_order",
    # Commit and revise reject provider-shaped secrets with `secret_detected`
    # (422) and redact credential fields with a `warnings` entry.
    "secret_scan",
    # forget(purge=true) removes a key's values from the audit trail and
    # snapshots; DELETE /v1/projects/{id} removes a whole project.
    "memory_purge",
    "project_purge",
    # Recall returns `recall_id` and logs a `recall` trace event; `trace` carries who asked.
    "recall_trace",
    # Revise, forget and confirm accept `source`, `session_id` and `trace`: provenance lands in the audit
    # trail and a `server_observed` write trace event is logged.
    "write_provenance",
    # POST /v1/projects/{id}/trace/recalls lists logged recalls (newest first, `before` cursor) for the dashboard.
    "trace_recall_log",
    # POST /v1/projects/{id}/trace/seals/{seal_id}/verify re-checks one trace seal: {seal_id, checked, ok, tombstoned}.
    "trace_seal_verify",
    # POST /v1/projects/{id}/trace/prune {older_than_days} deletes whole sealed trace batches older than that
    # (retention, spec 17.1) and logs a `trace_prune` ledger event: {seals_pruned, rows_pruned, older_than}.
    "trace_prune",
    # Contract v2 (2026-12-15). The recall log request may carry `viewer {actors, connections}` (the site's plain
    # sha256 values, at most 32 each); each recall then carries `match {actor, connection}`: the position of the first
    # matching entry in those lists, or null. No stored value leaves the runtime.
    "trace_recall_viewer_match",
    # The recall log pages by (at, id): `before_id` with `before`, and `next_before_id` with `next_before`.
    "trace_recall_cursor_v2",
    # Commit accepts `trace`: a commit that changed the entry logs a `server_observed` write trace event.
    "write_trace_commit",
    # commit, revise, forget (not purge) and confirm accept `idempotency {request_id, issued_at, retry}`. Right before the
    # write's first store write the sidecar inserts a claim row for the request_id into the project's store; the route's
    # response is stored on it last. A request_id with a stored response is answered from it (`replayed: true`, the
    # current `state_version`) and writes nothing; a claim without a stored response means a write was started and its
    # outcome was not recorded: 409 `write_outcome_unknown`, nothing written, whether the request is a first attempt or a
    # retry. A request_id with no claim was never started, so it is applied. `retry` and `issued_at` are accepted and
    # decide nothing. A key purge clears the key and the stored responses from its claim rows (a later repeat answers 409).
    # No lease, clock or per-process state is involved: any number of sidecar processes on one store agree through the row.
    "write_idempotent",
    # Trace M2. commit and revise accept `claims [{subject, attribute, value, observed_at?, source_ref?, evidence?}]`; a
    # recall with `statements: true` says for each memory that states something which value is current now; POST
    # /v1/projects/{id}/statements reads them for one key, or the changes that wait for a person; POST
    # /v1/projects/{id}/statements/decide records a person's answer. Needs no pepper.
    "memory_statements",
    # Trace M3. POST /v1/projects/{id}/trace/events {events: [...], trace} stores what a client reports about its
    # session: `bind` (a recall or a write tied to the session's turn) and `tool_event` (one tool call, its input only as
    # a sha256). Rows are client_reported; one answer per event: stored, duplicate or rejected with a reason.
    "trace_ingest",
]

# Capabilities that need BILINC_TRACE_PEPPER (digests, seals, purge tombstones). Without a valid pepper they are
# not advertised, so the control plane shows "not available yet" instead of an empty log.
# `write_provenance` is not here: source/session land in the audit trail without the pepper.
# `write_trace_commit` is not here either (like `write_provenance`): the write works without the pepper and its event is
# dropped and counted. `write_idempotent` needs no pepper.
TRACE_CAPABILITIES = frozenset(
    {
        "recall_trace",
        "trace_recall_log",
        "trace_seal_verify",
        "trace_prune",
        "trace_ingest",
        "trace_recall_viewer_match",
        "trace_recall_cursor_v2",
    }
)

#: Informational (`/health.contract_version`): the control plane gates on capabilities, never on this number.
CONTRACT_VERSION = 2


def trace_ready() -> bool:
    """True when a valid trace pepper is configured. Reports presence only, never the value."""
    return trace_pepper() is not None


class TraceAttribution(BaseModel):
    """Who asked, as the control plane saw it. Ids arrive already hashed; raw user ids never reach the sidecar."""

    actor_id_hash: str | None = Field(default=None, max_length=128)
    connection: str | None = Field(default=None, max_length=128)
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)


class Idempotency(BaseModel):
    """Makes a write safe to repeat (contract v2). `request_id` is opaque to the sidecar (the site sends `<receiptId>:<attempt>`).

    The sidecar keeps one claim row per `request_id` (see the `write_idempotent` capability). `issued_at` (when the
    control plane first issued the request, epoch seconds) and `retry` are accepted and decide nothing: a first attempt
    and a retry get the same answer for the same row.
    """

    request_id: str = Field(min_length=1, max_length=128)
    issued_at: float = Field(allow_inf_nan=False)
    retry: bool = False


class StatementClaim(BaseModel):
    """One thing the value says: ``subject``'s ``attribute`` is ``value`` (core/statements.py has the limits)."""

    subject: str = Field(min_length=1, max_length=200)
    attribute: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=500)
    observed_at: float | None = Field(default=None, allow_inf_nan=False)
    source_ref: str | None = Field(default=None, max_length=256)
    evidence: str | None = Field(default=None, max_length=300)


class CommitRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    value: Any
    memory_type: str = "semantic"
    importance: float = Field(default=1.0, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
    canonical: bool | None = None
    priority: float | None = Field(default=None, ge=0.0, le=1.0)
    ttl: float | None = Field(default=None, gt=0.0)
    if_absent: bool = False
    claims: list[StatementClaim] | None = Field(default=None, max_length=MAX_STATEMENTS)
    #: Not part of the mutation: it only labels the write trace event (contract v2). Keep it out of any request hash.
    trace: TraceAttribution | None = None
    idempotency: Idempotency | None = None


class RecallRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4096)
    profile: str = "balanced"
    limit: int = Field(default=10, ge=1, le=MAX_RECALL_LIMIT)
    memory_types: list[str] | None = None
    explain: bool = False
    query_timestamp: str | None = Field(default=None, max_length=64)
    #: Say which value is current for the memories that state one.
    statements: bool = False
    trace: TraceAttribution | None = None


class ReviseRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    value: Any
    importance: float = Field(default=1.0, ge=0.0, le=1.0)
    strategy: str = "entrenchment"
    claims: list[StatementClaim] | None = Field(default=None, max_length=MAX_STATEMENTS)
    reason: str | None = Field(default=None, max_length=512)
    expected_version: str | None = Field(default=None, max_length=128)
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
    #: Not part of the mutation: it only labels the write trace event. Keep it out of any request hash.
    trace: TraceAttribution | None = None
    idempotency: Idempotency | None = None


class ForgetRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    reason: str = Field(min_length=1, max_length=512)
    expected_version: str | None = Field(default=None, max_length=128)
    purge: bool = False
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
    trace: TraceAttribution | None = None
    #: With `purge` it is a 400 `invalid_request` (a purge rewrites stored rows, so it is never idempotent).
    idempotency: Idempotency | None = None


class ConfirmRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    expected_version: str | None = Field(default=None, max_length=128)
    reason: str | None = Field(default=None, max_length=512)
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
    trace: TraceAttribution | None = None
    idempotency: Idempotency | None = None


class TraceEventsRequest(BaseModel):
    #: Each event is checked one by one (core/trace.py build_client_event); a bad event is answered, not fatal.
    events: list[Any] = Field(min_length=1, max_length=100)
    trace: TraceAttribution


class StatementsRequest(BaseModel):
    #: None: the changes that wait for a person, in the whole project.
    key: str | None = Field(default=None, min_length=1, max_length=512)


class StatementDecisionRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    statement_id: str = Field(min_length=1, max_length=64)
    decision: Literal["approve", "reject"]
    #: The ids the person was shown; the answer is refused when they are no longer what the store says.
    #: None: the page showed no current value (a person's approved value is no longer stored).
    seen_current: str | None = Field(default=..., max_length=64)
    seen_pending: str | None = Field(default=None, max_length=64)
    trace: TraceAttribution


class HistoryRequest(BaseModel):
    key: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=20, ge=1, le=MAX_HISTORY_LIMIT)
    values: Literal["full", "preview", "none"] = "full"


class ViewerHashes(BaseModel):
    """Who is looking, as the control plane knows it: the plain sha256 values it sends in `trace` on its own calls."""

    actors: list[str] = Field(default_factory=list, max_length=MAX_VIEWER_ENTRIES)
    connections: list[str] = Field(default_factory=list, max_length=MAX_VIEWER_ENTRIES)

    @field_validator("actors", "connections")
    @classmethod
    def _bounded_entries(cls, values: list[str]) -> list[str]:
        if any(len(value) > MAX_VIEWER_VALUE_LENGTH for value in values):
            raise ValueError(f"each entry is at most {MAX_VIEWER_VALUE_LENGTH} characters")
        return values


class RecallLogRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=100)
    before: float | None = Field(default=None, allow_inf_nan=False)
    #: With `before`: the id of the previous page's last row (`next_before_id`), so rows sharing an `at` are not skipped.
    before_id: str | None = Field(default=None, max_length=128)
    #: Contract v2: each recall in the answer carries `match` (list positions, never a value) only when this is sent.
    viewer: ViewerHashes | None = None


class TracePruneRequest(BaseModel):
    older_than_days: int = Field(ge=PRUNE_MIN_DAYS, le=3650, strict=True)


class ListRequest(BaseModel):
    prefix: str | None = Field(default=None, max_length=512)
    memory_type: str | None = Field(default=None, max_length=32)
    updated_after: float | None = None
    updated_before: float | None = None
    #: Exact match on the effective source ("" = no source). A wrong type is a
    #: 422 from validation; empty, too many, too long or NUL-containing values
    #: are a 400 invalid_request from the runtime.
    sources: list[str] | None = None
    cursor: str | None = Field(default=None, max_length=MAX_CURSOR_LENGTH)
    limit: int = Field(default=50, ge=1, le=MAX_LIST_LIMIT)
    values: Literal["full", "preview", "none"] = "preview"
    order: Literal["key", "newest", "oldest"] = "key"


class SnapshotCreateRequest(BaseModel):
    label: str | None = Field(default=None, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RollbackPreviewRequest(BaseModel):
    snapshot_id: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=100, ge=1, le=MAX_DIFF_LIMIT)


class RollbackExecuteRequest(BaseModel):
    snapshot_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=512)
    #: The state root the control plane bound its confirmation token to.
    expected_current_root: str | None = Field(default=None, max_length=128)


class DiffRequest(BaseModel):
    from_snapshot_id: str = Field(min_length=1, max_length=128)
    to_snapshot_id: str | None = Field(default=None, max_length=128)
    include_values: bool = False
    limit: int = Field(default=100, ge=1, le=MAX_DIFF_LIMIT)


#: Runtime failures the control plane is allowed to see verbatim. Anything else
#: is reported as a generic runtime error so filesystem paths, SQL, and stack
#: text can never reach a public caller through the sidecar.
_PUBLIC_RUNTIME_ERRORS = frozenset(
    {
        "invalid_project_id",
        "invalid_memory_type",
        "invalid_request",
        "invalid_cursor",
        "memory_not_found",
        "write_outcome_unknown",
        "seal_not_found",
        "memory_exists",
        "snapshot_not_found",
        "snapshot_unreadable",
        "version_conflict",
        "state_changed_since_preview",
        "response_too_large",
        "secret_detected",
        "purge_disabled",
        "purge_unsupported",
        "purge_blocked",
        "audit_store_unavailable",
        "trace_pepper_unavailable",
        "trace_pepper_mismatch",
        "trace_cleanup_incomplete",
        "statements_unavailable",
    }
)

_ERROR_STATUS = {
    "memory_not_found": 404,
    "seal_not_found": 404,
    "memory_exists": 409,
    # An idempotent write whose request id has a claim but no stored response (a write started, its outcome not
    # recorded), or that another process claimed first: nothing was written by this request.
    "write_outcome_unknown": 409,
    "snapshot_not_found": 404,
    "snapshot_unreadable": 404,
    "version_conflict": 409,
    "state_changed_since_preview": 409,
    "secret_detected": 422,
    "purge_disabled": 403,
    "purge_unsupported": 501,
    "purge_blocked": 409,
    "audit_store_unavailable": 503,
    "trace_pepper_unavailable": 503,
    # The stored key digests were made with another pepper than the current one (a rotated or wrong
    # BILINC_TRACE_PEPPER): trace is off for that store and a purge is refused until the original pepper is restored.
    "trace_pepper_mismatch": 503,
    # forget(purge): the data is removed, the trace tombstone did not finish in time. Retryable: a repeat finishes it.
    "trace_cleanup_incomplete": 503,
    # A write's statement rows could not be stored and are tried again with the next write: which value is current is not known.
    "statements_unavailable": 503,
}


def _snapshot_body(snapshot) -> dict:
    """Snapshot fields for the response; ``warnings`` only when a label or metadata was masked."""
    body = dict(snapshot.__dict__)
    if not body.get("warnings"):
        body.pop("warnings", None)
    return body


@contextmanager
def _runtime_errors():
    """Translate runtime ``ValueError`` codes, and a lost audit store, into stable sidecar responses."""
    try:
        yield
    except HTTPException:
        raise
    except ValueError as exc:
        code = str(exc)
        if code not in _PUBLIC_RUNTIME_ERRORS:
            code = "invalid_request"
        raise HTTPException(status_code=_ERROR_STATUS.get(code, 400), detail=code) from exc
    except Exception as exc:
        # Only a lost or refused connection; any other error (a lock timeout too) escapes as before.
        if not is_connection_failure(exc):
            raise
        logger.warning("Audit store connection failed: %s", describe_error(exc))
        code = "audit_store_unavailable"
        raise HTTPException(status_code=_ERROR_STATUS[code], detail=code) from exc


def create_app(
    *,
    runtime_dir: str | Path | None = None,
    sidecar_token: str | None = None,
) -> FastAPI:
    """Create an internal-only sidecar app with explicit service-token auth."""
    runtime_root = runtime_dir or os.getenv("BILINC_CLOUD_RUNTIME_DIR", "~/.bilinc-cloud-runtime")
    expected_token = sidecar_token or os.getenv("BILINC_CLOUD_SIDECAR_TOKEN")
    if not expected_token:
        raise RuntimeError("BILINC_CLOUD_SIDECAR_TOKEN is required")

    manager = ProjectRuntimeManager(runtime_root)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await manager.close()

    if not trace_ready():
        logger.warning(
            "BILINC_TRACE_PEPPER is missing or invalid: recall trace is disabled and purge will return "
            "trace_pepper_unavailable"
        )

    app = FastAPI(title="Bilinc Cloud Runtime", version="0.1.0", lifespan=lifespan)
    app.state.runtime_manager = manager

    async def require_sidecar_token(x_bilinc_sidecar_token: str | None = Header(default=None)) -> None:
        if not x_bilinc_sidecar_token or not hmac.compare_digest(x_bilinc_sidecar_token, expected_token):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    async def health(_: None = Depends(require_sidecar_token)):
        # The control plane reads `capabilities` and fails closed when a feature
        # is missing: an older sidecar would silently ignore `if_absent` and
        # overwrite, so create-only writes must never reach one.
        # Trace is off for the whole worker while the pepper is missing or any project this process opened did not
        # match it. There is one pepper for the fleet, so a mismatch is an ops incident, not a tenant problem: the
        # worker drops the trace capabilities (the mismatched project still answers 503 `trace_pepper_mismatch` on its
        # own purge, seal check and recall log) until those projects are purged or reopened matching, or the worker is
        # restarted with the right pepper.
        ready = trace_ready() and not manager.trace_pepper_mismatch
        return {
            "status": "ok",
            "contract_version": CONTRACT_VERSION,
            "runtimeIsolation": "project_filesystem",
            "capabilities": [c for c in SIDECAR_CAPABILITIES if ready or c not in TRACE_CAPABILITIES],
            "trace_ready": ready,
            # Projects opened by this process whose store did not match the pepper (any one turns trace off above).
            "trace_pepper_mismatch_projects": len(manager.trace_pepper_mismatch_projects),
            # Recall trace rows that never reached the store since this process started.
            "trace_drop_total": manager.trace_recorder.drop_total,
            # Seal attempts that failed (rows stay unsealed and are retried).
            "trace_seal_failure_total": manager.trace_recorder.seal_failure_total,
            # Purges whose tombstone is still unfinished after a sweep attempt failed (retried every seal round).
            "trace_purge_sweep_failure_total": manager.trace_recorder.purge_sweep_failure_total,
            # Rewrite stamps (made before a write) that could not be made: a refused write, or, with no usable salt, a write that
            # went ahead unstamped. Alert on > 0.
            "trace_ledger_failure_total": manager.trace_recorder.ledger_failure_total,
            # Writes whose statement rows could not be stored at once (open projects; the next write tries them again).
            "statement_failure_total": manager.statement_failure_total,
        }

    @app.post("/v1/projects/{project_id}/commit")
    async def commit(
        project_id: str,
        payload: CommitRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            result = await manager.commit(project_id, **payload.model_dump())
        if not result["success"]:
            raise HTTPException(status_code=409, detail="commit_rejected")
        return result

    @app.post("/v1/projects/{project_id}/recall")
    async def recall(
        project_id: str,
        payload: RecallRequest,
        response: Response,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors(), stage_timing.collect() as timings:
            started = time.perf_counter()
            result = await manager.recall(project_id, **payload.model_dump())
            timings["runtime"] = (time.perf_counter() - started) * 1000.0
        # Stage durations only (no content), for the control plane to pass on as Server-Timing.
        response.headers["Server-Timing"] = stage_timing.server_timing_header(timings)
        return result

    @app.post("/v1/projects/{project_id}/revise")
    async def revise(
        project_id: str,
        payload: ReviseRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.revise(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/forget")
    async def forget(
        project_id: str,
        payload: ForgetRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.forget(project_id, **payload.model_dump())

    @app.delete("/v1/projects/{project_id}")
    async def purge_project(
        project_id: str,
        dry_run: bool = False,
        _: None = Depends(require_sidecar_token),
    ):
        """Irreversibly remove a project's runtime data; refused unless BILINC_PURGE_ENABLED is on."""
        with _runtime_errors():
            return await manager.purge_project(project_id, dry_run=dry_run)

    @app.post("/v1/projects/{project_id}/trace/events")
    async def trace_events(project_id: str, payload: TraceEventsRequest, _: None = Depends(require_sidecar_token)):
        with _runtime_errors():
            return await manager.ingest_trace_events(project_id, events=payload.events, trace=payload.trace.model_dump())

    @app.post("/v1/projects/{project_id}/statements")
    async def statements(project_id: str, payload: StatementsRequest, _: None = Depends(require_sidecar_token)):
        with _runtime_errors():
            return await manager.statements(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/statements/decide")
    async def decide_statement(
        project_id: str, payload: StatementDecisionRequest, _: None = Depends(require_sidecar_token)
    ):
        with _runtime_errors():
            return await manager.decide_statement(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/confirm")
    async def confirm(
        project_id: str,
        payload: ConfirmRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.confirm(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/history")
    async def history(
        project_id: str,
        payload: HistoryRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.history(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/trace/recalls")
    async def recall_log(
        project_id: str,
        payload: RecallLogRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.recall_log(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/trace/seals/{seal_id}/verify")
    async def verify_seal(
        project_id: str,
        seal_id: str,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.verify_seal(project_id, seal_id)

    @app.post("/v1/projects/{project_id}/trace/prune")
    async def prune_trace(
        project_id: str,
        payload: TracePruneRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.prune_trace(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/memories")
    async def list_memories(
        project_id: str,
        payload: ListRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.list_memories(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/diff")
    async def diff(
        project_id: str,
        payload: DiffRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.diff(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/rollback/preview")
    async def rollback_preview(
        project_id: str,
        payload: RollbackPreviewRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.rollback_preview(project_id, **payload.model_dump())

    @app.post("/v1/projects/{project_id}/rollback")
    async def rollback_execute(
        project_id: str,
        payload: RollbackExecuteRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.rollback_execute(project_id, **payload.model_dump())

    @app.get("/v1/projects/{project_id}/snapshots")
    async def list_snapshots(
        project_id: str,
        limit: int = MAX_SNAPSHOT_LIST_LIMIT,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            snapshots = await manager.list_snapshots(project_id, limit=limit)
        return {"snapshots": [_snapshot_body(snapshot) for snapshot in snapshots]}

    @app.post("/v1/projects/{project_id}/snapshots")
    async def create_snapshot(
        project_id: str,
        payload: SnapshotCreateRequest | None = None,
        _: None = Depends(require_sidecar_token),
    ):
        request = payload or SnapshotCreateRequest()
        with _runtime_errors():
            snapshot = await manager.create_snapshot(
                project_id,
                label=request.label,
                metadata=request.metadata,
            )
        return {"snapshot": _snapshot_body(snapshot)}

    return app
