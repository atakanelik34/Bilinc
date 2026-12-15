"""Project-isolated hosted runtime manager for Bilinc Cloud.

Loaded projects ("planes") stay in memory until the process ends, unless eviction is switched on:

- ``BILINC_CLOUD_PLANE_IDLE_SECONDS``: evict a plane that no operation has touched for this many seconds
  (default 0 = off).
- ``BILINC_CLOUD_PLANE_MAX``: keep at most this many planes loaded, evicting the least recently used idle ones
  (default 0 = no cap).

A plane is never evicted while an operation on its project is in flight. An evicted plane is rebuilt from storage on
the next call; state that only lives in process memory (the AGM operation log, working memory, the knowledge graph)
starts empty again, as it does after a restart.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import inspect
import json
import math
import logging
import os
import re
import secrets
import shutil
import time
import dataclasses
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Awaitable, Callable
from uuid import UUID

from bilinc.cloud.project_settings import load_project_settings
from bilinc.cloud.trace_log import LEDGER_METHODS, PRUNE_MIN_DAYS, TraceRecorder, scrub_rows, verify_trace_seal
from bilinc.core import postgres_chain_lock
from bilinc.core.audit import OpType
from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core.stateplane import StatePlane
from bilinc.core.statements import STATEMENTS_METADATA_KEY, bind_statements, currency, entry_statements, statement_report
from bilinc.core.trace import build_client_event, build_recall_event, build_write_event, key_digest, keyed, new_trace_id
from bilinc.observability.stage_timing import Stopwatch
from bilinc.core.time_intent import mentions_low_signal, parse_time_intent, resolve_timezone
from bilinc.storage.sqlite import SQLiteBackend
from bilinc.storage.postgres import PostgresBackend
from bilinc.storage.postgres_tenancy import project_schema, quoted
from bilinc.security.secret_scan import ScanResult, scan_write, scanning_enabled, scrub_note

logger = logging.getLogger(__name__)

#: Seconds a request may wait for queued trace rows (recall log reads, purge tombstoning).
TRACE_DRAIN_TIMEOUT = 5.0
#: Most a plane close spends on each trace phase (drain, final seal); also capped at a third of the close timeout.
TRACE_CLOSE_PHASE_TIMEOUT = 3.0
#: Seconds a durable mutation waits for the project's in-process lock (the cross-process layer on Postgres has its own
#: 30 s bound, `PostgresBackend.PROJECT_MUTATION_LOCK_WAIT`); a longer wait raises the retryable `audit_store_unavailable`.
PROJECT_LOCK_WAIT = 30.0
#: Seconds a durable mutation waits for its project's plane to open (another project's open holding the manager-wide lock,
#: a held schema-migration lock, a slow connect); a longer wait raises the retryable `audit_store_unavailable`.
PLANE_OPEN_WAIT = 30.0


class _ProjectLock:
    """A project's in-process mutation lock that knows its holder and its waiters.

    `asyncio.Lock.locked()` is False in the instant between a release and the woken waiter running, so a caller that
    must never queue behind a waiter (the purge sweep) cannot rely on it. `busy()` is True while the lock is held OR
    anyone is waiting for it, and `try_acquire()` takes it only when it is not busy, without ever suspending.
    """

    __slots__ = ("_lock", "_waiting")

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._waiting = 0

    def locked(self) -> bool:
        return self._lock.locked()

    def busy(self) -> bool:
        """Held, or somebody is queued for it (a released lock whose woken waiter has not run yet is still busy)."""
        return self._lock.locked() or self._waiting > 0

    async def try_acquire(self) -> bool:
        """Take the lock if it is free and nobody is waiting; never waits (the acquire below cannot suspend then)."""
        if self.busy():
            return False
        await self._lock.acquire()
        return True

    async def acquire(self, timeout: float | None = None) -> None:
        """Take the lock, waiting at most `timeout` seconds (None: no limit); a longer wait raises `audit_store_unavailable`."""
        if not self.busy():
            await self._lock.acquire()
            return
        self._waiting += 1
        try:
            if timeout is None:
                await self._lock.acquire()
                return
            # The acquire is its own task (not `wait_for`): a timeout racing a successful acquire must not strand the lock.
            task = asyncio.ensure_future(self._lock.acquire())
            try:
                await asyncio.wait({task}, timeout=max(0.0, timeout))
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if not task.cancelled() and task.exception() is None:
                    self._lock.release()
                raise
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if task.cancelled() or task.exception() is not None:
                raise ValueError("audit_store_unavailable")
        finally:
            self._waiting -= 1

    def release(self) -> None:
        self._lock.release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *exc_info: Any) -> None:
        self.release()

#: Hermes-contract fields that ride along in entry metadata rather than as
#: first-class MemoryEntry columns. Mirrors the local MCP server's behavior so
#: hosted and local entries stay shape-compatible.
_METADATA_PASSTHROUGH = ("source", "session_id", "canonical", "priority", "ttl")


def _log_indexer_exit(task: asyncio.Task) -> None:
    """The embedding indexer runs until shutdown; say so if it stops for any other reason."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Embedding indexer stopped: %s", type(exc).__name__, exc_info=exc)


def _setting(name: str, default: float, cast: Callable[[str], Any]) -> Any:
    """A numeric environment setting; anything unusable falls back to ``default`` (the variable is named, not its value)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw.strip())
    except ValueError:
        value = None
    if value is None or not math.isfinite(value) or value < 0:
        logger.warning("Ignoring invalid value for %s; using %s", name, default)
        return default
    return value if value > 0 else default


def _log_reaper_exit(task: asyncio.Task) -> None:
    """The plane reaper runs until shutdown; say so if it stops for any other reason."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Plane reaper stopped: %s", type(exc).__name__)


def _leased_plane(
    method: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Mark a project's plane as in use for the whole call, so it cannot be evicted underneath it.

    Outermost decorator: the lease is taken before the first ``await`` (the mutation wrapper awaits the project lock first).
    """

    @wraps(method)
    async def wrapped(
        self: ProjectRuntimeManager,
        project_id: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        normalized = self.normalize_project_id(project_id)  # invalid id: raises before any bookkeeping
        self._inflight[normalized] = self._inflight.get(normalized, 0) + 1
        self._last_used[normalized] = self._clock()
        try:
            return await method(self, project_id, *args, **kwargs)
        finally:
            remaining = self._inflight.get(normalized, 1) - 1
            if remaining > 0:
                self._inflight[normalized] = remaining
            else:
                self._inflight.pop(normalized, None)
                if normalized in self._planes:
                    self._last_used[normalized] = self._clock()
                else:
                    self._last_used.pop(normalized, None)  # no plane was kept: leave no bookkeeping behind

    return wrapped


def _serialized_project_mutation(
    method: Callable[..., Awaitable[Any]] | None = None,
    *,
    cross_process: bool = True,
) -> Any:
    """Serialize durable mutations per project without blocking other tenants.

    Three steps, in this order: on Postgres the project's plane is opened first (at most `PLANE_OPEN_WAIT`, before any lock of
    the project is taken, so a slow open never holds the project's lock); then the project's asyncio lock (this process);
    then, on a backend that offers `project_mutation_guard()` (Postgres), its cross-process lock, so several workers on
    one database are serialized too. Together they make every durable mutation of a project, and a purge's whole sequence, mutually exclusive; the
    background purge sweep takes the same exclusion in try mode (`_sweep_exclusion`). Every wait is bounded: the
    in-process lock waits at most `PROJECT_LOCK_WAIT` (30 s) and the cross-process layer at most 30 s (the advisory
    lock, and the pool connection that holds it); either raises the retryable `audit_store_unavailable`. Only the
    methods themselves run under it: their inner writes (plane, audit, ledger) are not decorated and never ask for the
    lock again.

    `cross_process=False` is for `purge_project`, which drops the project's schema and closes its pool: no plane may be
    opened for it, so it takes the same advisory lock itself, on a plain connection, keyed on the schema name
    (`_drop_schema_exclusively`).
    """

    def decorate(inner: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @wraps(inner)
        async def wrapped(
            self: ProjectRuntimeManager,
            project_id: str,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            # Before the lock: the open can take long (manager-wide lock held by another project's open, a schema
            # migration), and nobody may queue behind this project's lock meanwhile. Bounded; a failed or timed-out open
            # leaves no plane cached (`get_plane`).
            plane = await self._plane_before_lock(project_id) if cross_process else None
            lock = await self._project_mutation_lock(project_id)
            await lock.acquire(PROJECT_LOCK_WAIT)
            try:
                if plane is not None and self._planes.get(self.normalize_project_id(project_id)) is not plane:
                    # A mutation that ran while this one queued (a purge of the whole project, say) closed and dropped the
                    # plane resolved above: its backend is closed. Open the project afresh (bounded, as above).
                    plane = await self._plane_before_lock(project_id)
                guard = getattr(getattr(plane, "backend", None), "project_mutation_guard", None)
                if guard is None:
                    result = await inner(self, project_id, *args, **kwargs)
                else:
                    async with guard():
                        result = await inner(self, project_id, *args, **kwargs)
            finally:
                lock.release()
            if self._indexer is not None:
                self._indexer.nudge()
            return result

        return wrapped

    return decorate if method is None else decorate(method)


@dataclass(frozen=True)
class _Idempotency:
    """A write's `idempotency` block, validated (the runtime is also called directly, without the request model).

    Only `request_id` is used. The block also carries `retry` and `issued_at` (the control plane sends them and the request
    model accepts them), but nothing here depends on either: a repeated id is answered from its claim row alone.
    """

    request_id: str


def _idempotency(value: Any) -> _Idempotency | None:
    """Validate an `idempotency` argument (a dict or the request model); None when the write does not carry one."""
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, dict):
        raise ValueError("invalid_request")
    request_id = value.get("request_id")
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise ValueError("invalid_request")
    return _Idempotency(request_id=request_id)


def _stored_result(body: dict[str, Any], own_key: str) -> dict[str, Any]:
    """The route's response as kept on its claim row: without `state_version` (a replay answers the current one) and
    naming no key but the row's own.

    `affected_keys` / `removed_keys` can name other keys (beliefs the AGM engine contracted). A purge of one of them
    clears only the rows whose `memory_key` it is, so its name would survive in this row's result.
    """
    stored = {name: value for name, value in body.items() if name != "state_version"}
    for name in ("affected_keys", "removed_keys"):
        if isinstance(stored.get(name), list):
            stored[name] = [item for item in stored[name] if item == own_key]
    return stored


#: Most entries in each list of a recall log `viewer`, and the longest entry (the request model enforces the same).
MAX_VIEWER_ENTRIES = 32
MAX_VIEWER_VALUE_LENGTH = 128


def _viewer_lists(viewer: Any) -> tuple[list[str], list[str]] | None:
    """Validate a recall log `viewer` (a dict or the request model) into `(actors, connections)`; None when not sent."""
    if viewer is None:
        return None
    if hasattr(viewer, "model_dump"):
        viewer = viewer.model_dump()
    if not isinstance(viewer, dict):
        raise ValueError("invalid_request")
    lists = []
    for name in ("actors", "connections"):
        values = viewer.get(name) or []
        if (
            not isinstance(values, list)
            or len(values) > MAX_VIEWER_ENTRIES
            or any(not isinstance(v, str) or len(v) > MAX_VIEWER_VALUE_LENGTH for v in values)
        ):
            raise ValueError("invalid_request")
        lists.append(values)
    return lists[0], lists[1]


def _first_match(stored: Any, candidates: list[str]) -> int | None:
    """Index of the first candidate equal to `stored`, compared in constant time; None for a row with nothing stored."""
    if not isinstance(stored, str) or not stored:
        return None
    wanted = stored.encode("utf-8")
    found = None
    for index, candidate in enumerate(candidates):
        if hmac.compare_digest(candidate.encode("utf-8"), wanted) and found is None:
            found = index
    return found


def _scan_write(
    *,
    key: str,
    value: Any,
    metadata: Any = None,
    reason: str | None = None,
    labels: dict[str, Any] | None = None,
) -> ScanResult:
    """Reject provider-shaped secrets and redact credential fields before anything is stored.

    It runs before the write touches storage (on Postgres the mutation wrapper has opened the plane already, for the
    cross-process lock), so a rejected write stores nothing. Logs name the rule and field, never the value.
    """
    if not scanning_enabled():
        return ScanResult(value=value, metadata=metadata, reason=reason)
    scan = scan_write(key=key, value=value, metadata=metadata, reason=reason, labels=labels)
    if scan.rejection:
        logger.warning(
            "Rejected a memory write that looks like it contains a secret: rule=%s field=%s",
            scan.rejection.rule,
            scan.rejection.field,
        )
        raise ValueError("secret_detected")
    return scan


def _trace_salt(plane: Any) -> bytes | None:
    """The project's key-commitment salt, held by its backend; None when the store has none (no pepper: no row can be built)."""
    salt = getattr(getattr(plane, "backend", None), "trace_salt", None)
    return salt if isinstance(salt, bytes) else None


def _split_labels(who: dict[str, Any], source: Any, session_id: Any) -> dict[str, str | None]:
    """Server labels (from the connection's attribution) and client claims (the write body), kept apart.

    `source` is an authority claim: it comes only from `who` (set by the control plane from the connection), and
    what the client sent is kept as `claimed_source` when it differs. `session_id` is an identifier, not an
    authority claim: the connection's value wins, else the one the client sent. `claimed_session_id` appears only
    when both are set and differ.
    """
    server_source = who.get("source") or None
    server_session = who.get("session_id") or None
    client_session = session_id or None
    return {
        "source": server_source,
        "session_id": server_session or client_session,
        "claimed_source": source if source and source != server_source else None,
        "claimed_session_id": client_session if server_session and client_session and client_session != server_session else None,
    }


def _provenance(labels: dict[str, str | None]) -> dict[str, str]:
    """Write provenance for audit metadata; empty values are left out rather than stored as null."""
    return {name: value for name, value in labels.items() if value}


def _write_labels(trace: Any, source: str | None, session_id: str | None) -> tuple[dict[str, Any], dict[str, str | None]]:
    """Who asked, and the server labels and client claims of a write (see `_split_labels`).

    Returns the attribution as a plain dict (`trace` may arrive as a dict from the request model or as the
    model itself), then the label set.
    """
    if trace is not None and hasattr(trace, "model_dump"):
        trace = trace.model_dump()
    who = dict(trace) if isinstance(trace, dict) else {}
    return who, _split_labels(who, source, session_id)


def _forgiving_write_labels(
    trace: Any, source: str | None, session_id: str | None
) -> tuple[dict[str, Any], dict[str, str | None], list[dict[str, str]]]:
    """Like `_write_labels`, for forget and confirm, which must always stay possible.

    A secret-shaped `source` or `session_id` (a client claim or inside `trace`) is dropped, not rejected: it is
    never stored or echoed, and the response carries a `label_dropped` warning naming only the field and rule.
    """
    if trace is not None and hasattr(trace, "model_dump"):
        trace = trace.model_dump()
    who = dict(trace) if isinstance(trace, dict) else {}
    warnings: list[dict[str, str]] = []

    def clean(name: str, value: Any) -> Any:
        if not value or not scanning_enabled():
            return value or None
        rejection = scan_write(key="", value=None, labels={name: value}).rejection
        if rejection is None:
            return value
        logger.warning("Dropped a secret-shaped %s label: rule=%s", name, rejection.rule)
        warnings.append({"code": "label_dropped", "rule": rejection.rule, "field": name})
        return None

    for name in ("source", "session_id"):
        if name in who:
            who[name] = clean(name, who[name])
    source = clean("source", source)
    session_id = clean("session_id", session_id)
    return who, _split_labels(who, source, session_id), warnings


def _redaction_warnings(scan: ScanResult) -> list[dict[str, str]]:
    return [{"code": "secret_redacted", "rule": item.rule, "field": item.field} for item in scan.redactions]


def _scrub_reason(reason: Any, field: str = "reason") -> tuple[Any, list[dict[str, str]]]:
    """Mask secrets in an operator note (reason, label, snapshot metadata); never refuses."""
    if not scanning_enabled():
        return reason, []
    scrubbed, findings = scrub_note(reason, field)
    return scrubbed, [{"code": "secret_redacted", "rule": item.rule, "field": item.field} for item in findings]


def build_entry_metadata(
    metadata: dict[str, Any] | None,
    **passthrough: Any,
) -> dict[str, Any]:
    """Merge caller metadata with the Hermes provenance fields that are set."""
    merged = dict(metadata) if isinstance(metadata, dict) else {}
    for name in _METADATA_PASSTHROUGH:
        value = passthrough.get(name)
        if value is not None:
            merged[name] = value
    return merged


def entry_version(entry_state: dict[str, Any]) -> str:
    """Return an opaque, content-derived version for one memory entry.

    Callers pass this back as ``expected_version`` to get optimistic
    concurrency. It is deliberately not a timestamp or a counter: it must not
    let a client infer write volume or ordering across a shared project.
    """
    payload = json.dumps(entry_state, sort_keys=True, default=str)
    return f"v1_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]}"


@lru_cache(maxsize=8)
def _supported_recall_kwargs(plane_type: type) -> frozenset[str]:
    """Return the keyword arguments this StatePlane's ``recall_profiled`` accepts.

    The hosted sidecar and the core runtime are deployed independently, and the
    core has grown optional recall arguments over time. Rather than hard-coupling
    to one signature — which turns a version skew into an opaque 503 — ask the
    plane what it supports and pass only that.
    """
    try:
        return frozenset(inspect.signature(plane_type.recall_profiled).parameters)
    except (AttributeError, TypeError, ValueError):  # pragma: no cover - defensive
        return frozenset()


def _effective_source(state: dict[str, Any]) -> str | None:
    """The source a list entry reports, and the one the ``sources`` filter matches.

    The top-level source when it is a non-empty string, else ``metadata.source`` when that is a
    non-empty string, else ``None``. Both storage backends compute the same value in SQL.
    """
    top = state.get("source")
    if isinstance(top, str) and top:
        return top
    meta = state.get("metadata") or {}
    nested = meta.get("source") if isinstance(meta, dict) else None
    return nested if isinstance(nested, str) and nested else None


def _coerce_memory_types(names: list[str] | None) -> list[MemoryType] | None:
    """Map public memory-type names onto the enum, rejecting unknown names."""
    if not names:
        return None
    try:
        return [MemoryType(str(name)) for name in names]
    except ValueError as exc:
        raise ValueError("invalid_memory_type") from exc


def state_version(plane: StatePlane) -> str | None:
    """Return the audit-trail root hash identifying the project's whole state."""
    if not plane.enable_audit or not plane.audit:
        return None
    return plane.audit.get_root_hash()


def fresh_state_version(plane: StatePlane) -> str | None:
    """Like ``state_version`` but read from the store, for values that are bound or compared.

    ``state_version`` is this process's cached head, right only while it is the one writer. A failed read
    raises; the cached value is never used instead.
    """
    if not plane.enable_audit or not plane.audit:
        return None
    return plane.audit.refresh_root_hash()


#: Snapshot identifiers are used as filenames inside the project directory.
#: Anything outside this alphabet — notably ``/`` and ``..`` — is rejected
#: before touching the filesystem, so a public identifier can never escape the
#: normalized project boundary.
_SNAPSHOT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def new_snapshot_id() -> str:
    """Return a collision-resistant, time-ordered snapshot identifier.

    Snapshots used to be named by their float timestamp, so two snapshots taken
    in the same microsecond would overwrite each other. The millisecond prefix
    keeps filenames roughly ordered for humans; the random suffix makes
    collisions impossible in practice.
    """
    return f"snap_{int(time.time() * 1000):013d}_{secrets.token_hex(8)}"


def normalize_snapshot_id(snapshot_id: Any) -> str:
    """Validate a caller-supplied snapshot identifier before any file access."""
    value = str(snapshot_id or "")
    if not _SNAPSHOT_ID_PATTERN.match(value) or value in {".", ".."}:
        raise ValueError("snapshot_not_found")
    return value


#: Hard ceiling on a value-bearing diff. Past this the caller is asking for a
#: bulk export, which is a different product with different retention rules.
MAX_DIFF_RESPONSE_BYTES = 1_000_000


def _snapshot_entries(payload: dict[str, Any]) -> dict[str, Any]:
    entries = payload.get("snapshot", {}).get("entries")
    return dict(entries) if isinstance(entries, dict) else {}


def _normalized_entries(entries: dict[str, Any]) -> dict[str, Any]:
    """Snapshot entries as the runtime now builds them, so they compare equal to the stored state.

    An old snapshot can hold fields an entry no longer carries (the reserved ``previous_value``);
    compared raw, every such key would look changed. ``MemoryEntry.from_dict`` edits its input, so
    each entry is copied first. An entry that cannot be rebuilt is left as it is.
    """
    normalized: dict[str, Any] = {}
    for key, raw in entries.items():
        try:
            normalized[key] = StatePlane._entry_to_state(MemoryEntry.from_dict(dict(raw)))
        except (TypeError, ValueError, KeyError):
            normalized[key] = raw
    return normalized


def _diff_record(
    key: str,
    before: Any,
    after: Any,
    include_values: bool,
) -> dict[str, Any]:
    """Describe one changed key, carrying values only when asked."""
    record: dict[str, Any] = {"key": key}
    if not include_values:
        return record
    if before is not None:
        record["before"] = before.get("value") if isinstance(before, dict) else before
    if after is not None:
        record["after"] = after.get("value") if isinstance(after, dict) else after
    return record


#: Value modes shared by history and list: full values, a short preview, or
#: none at all (keys and metadata only).
VALUE_MODES = frozenset({"full", "preview", "none"})
VALUE_PREVIEW_CHARS = 200

#: Same ceiling as a value-bearing diff, for the same reason.
MAX_HISTORY_RESPONSE_BYTES = MAX_DIFF_RESPONSE_BYTES
MAX_LIST_RESPONSE_BYTES = MAX_DIFF_RESPONSE_BYTES
#: Bounds for the list ``sources`` filter. Out-of-bounds filters (and an
#: empty list) are rejected as ``invalid_request`` rather than truncated.
MAX_LIST_SOURCES = 20
MAX_SOURCE_LENGTH = 256


def value_preview(value: Any) -> str:
    """Return a bounded, single-string rendering of a stored value."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= VALUE_PREVIEW_CHARS:
        return text
    return text[:VALUE_PREVIEW_CHARS] + "…"


def _render_value(value: Any, mode: str) -> Any:
    return value if mode == "full" else value_preview(value)


def encode_cursor(key: str) -> str:
    return base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii").rstrip("=")


_CURSOR_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


def decode_cursor(cursor: str) -> str:
    """Decode a list cursor; anything malformed is a caller error, not a 500.

    The decoder silently skips characters outside the alphabet, which would
    turn junk into an empty key and restart the listing. Only cursors this
    module could have produced are accepted.
    """
    if not _CURSOR_PATTERN.match(cursor or ""):
        raise ValueError("invalid_cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        key = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("invalid_cursor") from exc
    if not key or encode_cursor(key) != cursor:
        raise ValueError("invalid_cursor")
    return key


LIST_ORDERS = ("key", "newest", "oldest")


def encode_order_cursor(order: str, updated_at: float | None, key: str) -> str:
    """A cursor for an update-time order: the last entry's (updated_at, key), bound to the order."""
    # ensure_ascii=False: escaped non-ASCII keys would push the cursor past MAX_CURSOR_LENGTH.
    payload = json.dumps(
        {"o": order, "u": float(updated_at or 0.0), "k": key}, separators=(",", ":"), ensure_ascii=False
    )
    return encode_cursor(payload)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def decode_order_cursor(cursor: str, order: str) -> tuple[float, str]:
    """Decode a cursor issued for ``order``; one from another order is malformed."""
    try:
        payload = json.loads(decode_cursor(cursor), parse_constant=_reject_constant)
        if (
            not isinstance(payload, dict)
            or set(payload) != {"o", "u", "k"}
            or payload["o"] != order
            or not isinstance(payload["k"], str)
            or not payload["k"]
            or isinstance(payload["u"], bool)
            or not isinstance(payload["u"], (int, float))
        ):
            raise ValueError("invalid_cursor")
        stamp = float(payload["u"])
    except (ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("invalid_cursor") from exc
    if not math.isfinite(stamp):
        raise ValueError("invalid_cursor")
    return stamp, payload["k"]


def _is_order_cursor_payload(key: str) -> bool:
    if not key.startswith("{"):
        return False
    try:
        payload = json.loads(key, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False
    return isinstance(payload, dict) and set(payload) == {"o", "u", "k"}


def _audit_json(raw: Any) -> Any:
    if raw is None or isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _state_value(state: Any) -> Any:
    return state.get("value") if isinstance(state, dict) else None


MAX_RECALL_LOG_LIMIT = 100


def _recall_log_item(row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload") or {}
    results = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        if item.get("purged"):
            results.append(
                {
                    "key": None,
                    "entry_version": None,
                    "rank": item.get("rank"),
                    "score": item.get("score"),
                    "claim_status": None,
                    "purged": True,
                }
            )
        else:
            results.append(
                {
                    "key": item.get("key"),
                    "entry_version": item.get("entry_version"),
                    "rank": item.get("rank"),
                    "score": item.get("score"),
                    "claim_status": item.get("claim_status"),
                    "purged": False,
                }
            )
    entry: dict[str, Any] = {
        "id": row["id"],
        "at": row["at"],
        "trust": row.get("trust"),
        "source": row.get("source"),
        "session_id": row.get("session_id"),
        "profile": payload.get("profile"),
        "results": results,
        "sealed": row.get("sealed_by") is not None,
    }
    if isinstance(payload.get("query_text"), str):
        entry["query_text"] = payload["query_text"]
    return entry


def history_records(rows: list[Any], *, values: str) -> list[dict[str, Any]]:
    """Turn newest-first audit rows for one key into public history records.

    Forgetting a memory removes its value from every read path: values recorded
    at or before the newest FORGET are never returned, only the fact that the
    change happened. The runtime writes two FORGET rows per forget (the core's,
    carrying the deleted state, and a value-free one carrying the reason); they
    are reported as one event.
    """
    records: list[dict[str, Any]] = []
    forgotten = False
    previous_was_reasoned_forget = False
    for row in rows:
        op = str(row.op_type)
        metadata = _audit_json(row.metadata) or {}
        if op == OpType.FORGET.value:
            forgotten = True
            if previous_was_reasoned_forget and not metadata.get("reason"):
                previous_was_reasoned_forget = False
                continue
            previous_was_reasoned_forget = bool(metadata.get("reason"))
        else:
            previous_was_reasoned_forget = False

        before = _audit_json(row.before_value)
        after = _audit_json(row.after_value)
        source = _effective_source(after) if isinstance(after, dict) else None

        record: dict[str, Any] = {
            "op": "confirm" if metadata.get("confirmed") else op,
            "at": float(row.timestamp),
            "reason": metadata.get("reason"),
            "source": source or None,
        }
        if op == OpType.PURGE.value:
            # The receipt lists the emptied rows; it never carries values.
            record["source"] = None
            record["purged_rows"] = len(after.get("purged", [])) if isinstance(after, dict) else 0
            records.append(record)
            continue
        if metadata.get("purged_at") is not None:
            record["purged"] = True
        if metadata.get("rollback"):
            record["rollback_snapshot_id"] = metadata.get("snapshot_id")
        if values != "none":
            if forgotten:
                record["values_redacted"] = True
            elif op != OpType.FORGET.value:
                if before is not None:
                    record["before"] = _render_value(_state_value(before), values)
                if after is not None:
                    record["after"] = _render_value(_state_value(after), values)
        records.append(record)
    return records


#: The fields that decide an AGM revision. Timestamps and access counters are
#: left out: maintenance can move them without making the belief stale.
_BELIEF_IDENTITY_FIELDS = ("value", "memory_type", "importance")


def _belief_is_stale(cached: Any, persisted_state: dict[str, Any]) -> bool:
    """Whether the in-memory belief's content no longer matches the persisted entry."""
    if cached is None:
        return True
    cached_state = cached.to_dict()
    return any(cached_state.get(name) != persisted_state.get(name) for name in _BELIEF_IDENTITY_FIELDS)


# Time-question pre-check zone: a calendar date has started here before anywhere else.
_EARLIEST_ZONE = timezone(timedelta(hours=14))


@dataclass(frozen=True)
class ProjectSnapshot:
    """Persisted project snapshot metadata.

    Deliberately excludes the snapshot's entries: listing checkpoints must not
    stream a project's entire memory back to the caller.
    """

    id: str
    created_at: float
    total_entries: int
    by_type: dict[str, int]
    root_hash: str | None
    label: str | None = None
    metadata: dict[str, Any] | None = None
    warnings: list[dict[str, str]] | None = None


class ProjectRuntimeManager:
    """
    Keep each hosted project in its own physical SQLite runtime.

    The control plane owns org/project authorization. This manager deliberately
    accepts only a validated project UUID and maps it to:

    ``<base_dir>/<project_id>/bilinc.db``

    That gives the private-beta runtime a hard filesystem boundary while the
    higher-level Cloud control plane keeps billing and entitlements in Postgres.
    """

    def __init__(self, base_dir: str | Path):
        self.base_dir = Path(base_dir).expanduser()
        self._planes: dict[str, StatePlane] = {}
        self._mutation_locks: dict[str, _ProjectLock] = {}
        self._lock = asyncio.Lock()
        # Semantic recall (Postgres only): one encoder and one indexer task per
        # process, shared by every loaded project. Off unless
        # BILINC_CLOUD_EMBEDDINGS names an encoder.
        self._encoder: Any = None
        self._encoder_failed = False
        self._indexer: Any = None
        self._indexer_task: asyncio.Task | None = None
        self._encoder_lock = asyncio.Lock()
        # Plane eviction (off unless configured): see the module docstring.
        self._clock: Callable[[], float] = time.monotonic
        self._plane_idle_seconds: float = _setting("BILINC_CLOUD_PLANE_IDLE_SECONDS", 0, float)
        self._plane_max: int = _setting("BILINC_CLOUD_PLANE_MAX", 0, int)
        self._reap_interval: float = min(60.0, max(5.0, self._plane_idle_seconds / 4)) if self._plane_idle_seconds else 60.0
        self._close_timeout: float = 10.0
        self._inflight: dict[str, int] = {}
        self._last_used: dict[str, float] = {}
        self._closing: dict[asyncio.Task, str] = {}
        self._reaper_task: asyncio.Task | None = None
        # Recall trace rows are written in the background; see bilinc.cloud.trace_log.
        self.trace_recorder = TraceRecorder()
        #: Projects whose store, when opened by this process, did not match the current pepper (a rotated or wrong
        #: BILINC_TRACE_PEPPER, or a store moved to another scope; see `PostgresBackend._check_trace_pepper`). A project
        #: leaves the set when its store is reopened and matches (an evicted plane, a project purged and created again) or
        #: when the project is purged; otherwise only a restart with the right pepper clears it. There is one pepper for the whole fleet, so a mismatch is an ops
        #: incident, not a tenant problem: `trace_pepper_mismatch` turns the worker's trace off (/health `trace_ready`
        #: false, trace capabilities dropped) while the mismatched project also answers `trace_pepper_mismatch` (503)
        #: on its own purge, seal check and recall log. Project ids only, never a key or digest.
        self.trace_pepper_mismatch_projects: set[str] = set()

    @property
    def trace_pepper_mismatch(self) -> bool:
        """Whether any project opened by this process did not match the current pepper: trace is off for the whole worker."""
        return bool(self.trace_pepper_mismatch_projects)

    @staticmethod
    def normalize_project_id(project_id: str) -> str:
        """Validate and normalize a project UUID before using it as a path segment."""
        try:
            return str(UUID(str(project_id)))
        except (ValueError, AttributeError) as exc:
            raise ValueError("invalid_project_id") from exc

    def project_dir(self, project_id: str) -> Path:
        return self.base_dir / self.normalize_project_id(project_id)

    def db_path(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "bilinc.db"

    def snapshot_dir(self, project_id: str) -> Path:
        return self.project_dir(project_id) / "snapshots"

    async def get_plane(self, project_id: str) -> StatePlane:
        normalized = self.normalize_project_id(project_id)
        existing = self._planes.get(normalized)
        if existing is not None:
            return existing

        backend_mode = os.getenv("BILINC_STORAGE_BACKEND", "sqlite").lower()
        # Built (once) before the project lock: loading a model takes seconds.
        query_encoder = await self._semantic_encoder() if backend_mode == "postgres" else None

        async with self._lock:
            existing = self._planes.get(normalized)
            if existing is not None:
                return existing

            db_path = self.db_path(normalized)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            if backend_mode == "postgres":
                dsn = os.getenv("BILINC_POSTGRES_DSN")
                if not dsn:
                    raise RuntimeError("BILINC_POSTGRES_DSN is required for postgres backend")
                # One schema per project: the same isolation the SQLite runtime
                # gets from one database file per project.
                backend = PostgresBackend(dsn=dsn, schema=project_schema(normalized))
                audit_enabled = True
            else:
                backend = SQLiteBackend(db_path=str(db_path), trace_scope=project_schema(normalized))
                audit_enabled = True
            plane = StatePlane(
                backend=backend,
                enable_verification=True,
                enable_audit=audit_enabled,
            )
            try:
                await plane.init()
                plane.init_agm()
                plane.init_knowledge_graph()

                if plane.backend and plane.agm_engine:
                    entries = await plane.backend.list_all()
                    plane.agm_engine.load_beliefs_from_entries(entries)

                plane.query_encoder = query_encoder
                if getattr(plane.backend, "trace_pepper_mismatch", False):
                    self.trace_pepper_mismatch_projects.add(normalized)
                else:
                    self.trace_pepper_mismatch_projects.discard(normalized)  # reopened and matching: the worker's trace comes back
                # A purge a restart left unfinished is swept without a write; the sweep runs under the mutation exclusion.
                await self.trace_recorder.attach(plane.backend, exclusion=self._sweep_exclusion(normalized, plane.backend))
            except BaseException:
                # A failed, timed-out or cancelled open caches nothing and leaks nothing: the pool and the audit trail
                # this open created are closed, and the next call opens afresh.
                await self._discard_unopened(plane)
                raise

            self._planes[normalized] = plane
            self._last_used.setdefault(normalized, self._clock())
            if self._indexer is not None:
                self._indexer.nudge()
            if self._plane_idle_seconds > 0 and self._reaper_task is None:
                self._reaper_task = asyncio.create_task(self._reap_loop(), name="bilinc-plane-reaper")
                self._reaper_task.add_done_callback(_log_reaper_exit)
            if self._plane_max > 0:
                self._evict_idle(keep=normalized)
            return plane

    async def _discard_unopened(self, plane: StatePlane) -> None:
        """Release what a plane open that did not finish had created (best effort; never raises, never masks the open's own error)."""
        backend = getattr(plane, "backend", None)
        self.trace_recorder.forget_store(backend)  # an open that got as far as `attach` left its exclusion and timer registered
        self._terminate_pool(backend)
        try:
            if getattr(backend, "pool", None) is None:  # no pool to terminate: a file backend holds its connection open
                close = getattr(backend, "close", None)
                if close is not None:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
        except Exception as error:
            logger.warning("Releasing a plane open that did not finish raised %s", type(error).__name__)
        await self._close_audit(plane)

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(self._reap_interval)
            try:
                self._evict_idle()
            except Exception as exc:  # one failed round must not stop the reaper
                logger.warning("Plane eviction round failed: %s", type(exc).__name__)

    def _evict_idle(self, keep: str | None = None) -> list[str]:
        """Pop the planes that are idle past the limit, or over the cap, and close them in the background.

        Only planes with no operation in flight are taken. There is no ``await`` between the check and the pop, so a call
        that starts later simply builds a fresh plane. ``keep`` is never taken (the plane a ``get_plane`` call returns).
        """
        now = self._clock()
        idle = [
            (self._last_used.get(project, 0.0), project)
            for project in self._planes
            if self._inflight.get(project, 0) == 0 and project != keep
        ]
        victims = [project for stamp, project in idle if self._plane_idle_seconds > 0 and now - stamp >= self._plane_idle_seconds]
        if self._plane_max > 0:
            survivors = sorted((stamp, project) for stamp, project in idle if project not in victims)
            excess = len(self._planes) - len(victims) - self._plane_max
            victims += [project for _stamp, project in survivors[: max(0, excess)]]
        for project in victims:
            self._begin_eviction(project)
        return victims

    def _begin_eviction(self, project: str) -> None:
        plane = self._planes.pop(project)
        self._inflight.pop(project, None)
        self._last_used.pop(project, None)
        task = asyncio.create_task(self._close_plane(plane), name="bilinc-plane-close")
        self._closing[task] = project
        task.add_done_callback(lambda finished: self._closing.pop(finished, None))

    async def _close_plane(self, plane: StatePlane) -> None:
        """Close what a plane holds; never raises. The same routine serves eviction, purge and shutdown.

        The storage close has one budget (``_close_timeout``): the final trace seal is waited for inside it, then the
        pool is closed with what is left. A seal still running when the pool must close is ended by that close (a
        graceful close waits for its connections, a terminate does not) and says so in a log line; its rows stay
        unsealed and join the next seal. A cancellation (``_await_closing`` gives a straggler twice ``_close_timeout``)
        landing in any phase still terminates the pool and closes the audit trail before it is let through.
        """
        backend = getattr(plane, "backend", None)
        schema = getattr(backend, "schema", None)
        seal: asyncio.Task | None = None
        try:
            seal = await self._close_trace(backend)
            deadline = asyncio.get_running_loop().time() + self._close_timeout
            await self._await_final_seal(seal, deadline)
            if self._indexer is not None and schema:
                self._indexer.forget_tenant(schema)
            close = getattr(backend, "close", None)
            if close is not None:
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await asyncio.wait_for(result, max(0.0, deadline - asyncio.get_running_loop().time()))
                except Exception as exc:
                    logger.warning("Closing a plane's storage failed: %s", type(exc).__name__)
                    self._warn_if_seal_running(seal)
                    self._terminate_pool(backend)
            self._warn_if_seal_running(seal)
            await self._close_audit(plane)
            if self._indexer is not None and schema:
                self._indexer.forget_tenant(schema)  # a pass still running may have written leftovers meanwhile
        except asyncio.CancelledError:
            self._warn_if_seal_running(seal)
            self._terminate_pool(backend)
            await self._close_audit(plane)  # best effort, then let the cancellation through
            if self._indexer is not None and schema:
                self._indexer.forget_tenant(schema)
            raise

    async def _close_trace(self, backend: Any) -> asyncio.Task | None:
        """Land this store's pending trace writes (within a third of the close timeout, at most ``TRACE_CLOSE_PHASE_TIMEOUT``), then start the final seal.

        Returns the tracked final-seal task; ``_close_plane`` waits for it inside the storage-close budget.
        """
        budget = min(TRACE_CLOSE_PHASE_TIMEOUT, self._close_timeout / 3)
        try:
            if not await self.trace_recorder.drain(backend, timeout=budget):
                # What is still queued must not be written onto the pool that is about to close: count it as dropped.
                dropped = self.trace_recorder.abandon(backend)
                logger.warning("Pending trace writes did not finish before the plane closed (%d dropped)", dropped)
            return self.trace_recorder.start_final_seal(backend)
        except Exception as error:
            # The exception type only: driver messages can quote rows (key names) and logs outlive a purge.
            logger.warning("Final trace seal could not start before the plane closed (%s)", type(error).__name__)
            return None

    async def _await_final_seal(self, seal: asyncio.Task | None, deadline: float) -> None:
        """Wait for the final seal until half of what is left of the storage-close budget has gone; the pool close gets the rest."""
        if seal is None:
            return
        loop = asyncio.get_running_loop()
        done, _ = await asyncio.wait({seal}, timeout=max(0.0, (deadline - loop.time()) / 2))
        if done and not seal.cancelled() and seal.exception() is not None:
            # The exception type only: driver messages can quote rows (key names) and logs outlive a purge.
            logger.warning("Final trace seal did not finish before the plane closed (%s)", type(seal.exception()).__name__)

    @staticmethod
    def _warn_if_seal_running(seal: asyncio.Task | None) -> None:
        if seal is not None and not seal.done():
            logger.warning(
                "Final trace seal was still running when the plane's pool closed; its rows stay unsealed for the next seal"
            )

    @staticmethod
    async def _close_audit(plane: StatePlane) -> None:
        audit_close = getattr(getattr(plane, "audit", None), "close", None)
        if audit_close is not None:
            try:
                result = audit_close()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning("Closing a plane's audit trail failed: %s", type(exc).__name__)

    @staticmethod
    def _terminate_pool(backend: Any) -> None:
        """A pool's close() waits for connections still held, so force the rest."""
        terminate = getattr(getattr(backend, "pool", None), "terminate", None)
        if terminate is not None:
            try:
                terminate()
            except Exception as exc:
                logger.warning("Terminating a plane's pool failed: %s", type(exc).__name__)

    async def _await_closing(self, project: str | None = None) -> None:
        """Wait for background closes (of one project, or all). Each close bounds itself at ``_close_timeout`` and
        then terminates; twice that is the ceiling here, after which a straggler is cancelled (which terminates too)."""
        pending = [task for task, owner in self._closing.items() if project is None or owner == project]
        if pending:
            _done, still = await asyncio.wait(pending, timeout=self._close_timeout * 2)
            for task in still:
                task.cancel()
            if still:
                await asyncio.wait(still, timeout=1.0)

    async def _semantic_encoder(self) -> Any:
        """The shared encoder, built on first use; None when semantic recall is off or failed to load."""
        if self._encoder is not None or self._encoder_failed:
            return self._encoder
        async with self._encoder_lock:
            if self._encoder is not None or self._encoder_failed:
                return self._encoder
            return await self._build_semantic_encoder()

    async def _build_semantic_encoder(self) -> Any:
        choice = (os.getenv("BILINC_CLOUD_EMBEDDINGS") or "").strip().lower()
        if choice in {"", "0", "off", "false", "no"}:
            # Off: never import the embedding stack (numpy and the model
            # libraries are not needed, and may not be installed).
            self._encoder_failed = True
            return None
        try:
            from bilinc.embeddings.hosted import HostedIndexer, build_encoder

            encoder = await asyncio.to_thread(build_encoder, choice)
        except Exception as exc:
            # Recall keeps working without the signal; the log says why.
            logger.error("Semantic recall disabled: encoder failed to load (%s)", type(exc).__name__)
            self._encoder_failed = True
            return None
        if encoder is None:
            self._encoder_failed = True
            return None
        self._encoder = encoder
        self._indexer = HostedIndexer(encoder, lambda: list(self._planes.values()))
        self._indexer_task = asyncio.create_task(self._indexer.run(), name="bilinc-embedding-indexer")
        self._indexer_task.add_done_callback(_log_indexer_exit)
        return encoder

    async def _project_mutation_lock(self, project_id: str) -> _ProjectLock:
        normalized = self.normalize_project_id(project_id)
        # Not under `self._lock`: `get_plane` holds that for a whole plane open (schema creation, migrations, the belief
        # load), and a mutation of one project must not wait for another project's slow open. `dict.setdefault` is atomic
        # under asyncio (no await inside), so two callers still get the same lock; `_sweep_exclusion` does the same.
        return self._mutation_locks.setdefault(normalized, _ProjectLock())

    async def _plane_before_lock(self, project_id: str) -> StatePlane | None:
        """On Postgres, the project's plane opened before the mutation takes any lock of the project, within `PLANE_OPEN_WAIT`; else None.

        The Postgres cross-process guard lives on the plane's backend, so every mutation opens the plane straight away
        there (a write refused for its content costs an open before the refusal). The open of a plane that is not cached
        yet waits for the manager-wide lock and may migrate the schema; a wait past the bound raises the retryable
        `audit_store_unavailable`, and the cancelled open leaves nothing cached or half open (`get_plane`). SQLite needs no
        guard and opens its file lazily in the mutation's body, so a write refused for its content opens nothing.
        """
        normalized = self.normalize_project_id(project_id)
        plane = self._planes.get(normalized)
        if plane is not None:
            return plane
        if os.getenv("BILINC_STORAGE_BACKEND", "sqlite").lower() != "postgres":
            return None
        await self._semantic_encoder()  # a model load takes seconds and runs once: not part of the bound
        try:
            return await asyncio.wait_for(self.get_plane(normalized), PLANE_OPEN_WAIT)
        except asyncio.TimeoutError as error:
            raise ValueError("audit_store_unavailable") from error

    def _sweep_exclusion(self, normalized: str, backend: Any) -> Callable[[], Any]:
        """The purge sweep's way into the project's mutation exclusion, in try mode (registered with the recorder at attach).

        Returns a callable giving an async context manager that yields True when this caller now holds the exclusion
        (the project's in-process lock, and on Postgres the advisory lock too) and False, without waiting, when a
        mutation of the project is running or queued here, or running in another worker. It never awaits the
        in-process lock: it skips when the lock is held or has waiters (a mutation that was woken but has not run yet
        counts), and on Postgres the try-guard's pool acquire is bounded too (a skipped round when the pool is busy).
        """

        @contextlib.asynccontextmanager
        async def exclusion():
            lock = self._mutation_locks.setdefault(normalized, _ProjectLock())
            if not await lock.try_acquire():
                yield False
                return
            try:
                try_guard = getattr(backend, "project_mutation_try_guard", None)
                if try_guard is None:
                    yield True
                else:
                    async with try_guard() as held:
                        yield held
            finally:
                lock.release()

        return exclusion

    @staticmethod
    async def _idempotent_replay(plane: StatePlane, idem: _Idempotency, key: str, route: str) -> dict[str, Any] | None:
        """Look up the request id of an idempotent write: the stored answer to replay, None to go on, or a refusal.

        Called first in the route, inside the project's mutation exclusion, before any check that could refuse (so a
        repeat never turns into `memory_exists`, `version_conflict` or `memory_not_found`). By the row for the id:

        - none: no store write was ever started for it, go on (None).
        - `result` set: the write completed. Its stored response comes back with `replayed: true` and the CURRENT
          `state_version`, nothing is written. A row of another route or key is a client bug: `invalid_request`.
        - `result` NULL: a write was started and its outcome was not recorded (a crash, an error after the save, a key
          purge): `write_outcome_unknown` (409), nothing is written.
        """
        lookup = getattr(plane.backend, "get_write_request", None)
        if lookup is None:
            raise ValueError("invalid_request")
        row = await lookup(idem.request_id)
        if row is None:
            return None
        result = row.get("result")
        if not isinstance(result, dict):
            raise ValueError("write_outcome_unknown")
        if row.get("route") != route or row.get("memory_key") != key:
            raise ValueError("invalid_request")
        return {**result, "state_version": state_version(plane), "replayed": True}

    @staticmethod
    async def _claim_write(plane: StatePlane, idem: _Idempotency, key: str, route: str) -> None:
        """Insert the claim row for the request id, right before the route's first store write.

        An insert that raises propagates: nothing was saved. No row inserted means another process holds the id:
        `write_outcome_unknown`, nothing saved. The claim is never deleted or reset, whatever the write does next.
        """
        claim = getattr(plane.backend, "claim_write_request", None)
        if claim is None:
            raise ValueError("invalid_request")
        if not await claim(idem.request_id, route, key):
            raise ValueError("write_outcome_unknown")

    @staticmethod
    async def _store_write_result(plane: StatePlane, idem: _Idempotency, key: str, response: dict[str, Any]) -> None:
        """Last step of an idempotent write: keep its response on the claim row. Best effort.

        When it fails the write has landed and the caller gets its normal answer; a repeat of the id then answers
        `write_outcome_unknown`. The log carries the exception type only.
        """
        try:
            await plane.backend.store_write_result(idem.request_id, _stored_result(response, key))
        except Exception as error:
            logger.warning("idempotent write result could not be stored (%s)", type(error).__name__)

    @_leased_plane
    @_serialized_project_mutation
    async def commit(
        self,
        project_id: str,
        *,
        key: str,
        value: Any,
        memory_type: str = MemoryType.SEMANTIC.value,
        importance: float = 1.0,
        metadata: dict[str, Any] | None = None,
        source: str | None = None,
        session_id: str | None = None,
        canonical: bool | None = None,
        priority: float | None = None,
        ttl: float | None = None,
        if_absent: bool = False,
        trace: Any = None,
        idempotency: Any = None,
        claims: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Write ``key``, revising it if it already exists.

        ``claims`` is what the value says about attributes of subjects (core/statements.py). It is kept with the value.

        With ``if_absent`` the write is create-only: an existing entry is left
        untouched and ``memory_exists`` is raised instead. The check runs inside
        the per-project mutation lock, so it cannot race another writer. It uses
        the same existence test as ``revise``, so exactly one of the two succeeds.

        With ``trace`` (contract v2) a commit that changed the entry logs a write trace event: ``commit`` when the key
        did not exist before, ``revise`` when it did (the ledger names it the same way). A refused commit or one that left
        the entry's version as it was logs nothing. Without ``trace`` nothing is logged, as before.

        With ``idempotency`` the request id is looked up first (see ``_idempotent_replay``): a completed write is
        answered from its claim row with ``replayed: true`` and writes nothing. Otherwise the claim row is inserted right
        before the store write and the response is stored on it last.
        """
        idem = _idempotency(idempotency)
        if idem is not None:
            replay = await self._idempotent_replay(await self.get_plane(project_id), idem, key, "commit")
            if replay is not None:
                return replay
        scan_labels: dict[str, Any] = {"source": source, "session_id": session_id}
        who: dict[str, Any] = {}
        labels: dict[str, str | None] = {}
        if trace is not None:
            who, labels = _write_labels(trace, source, session_id)
            # The write trace event carries the connection's source and session too: same rule as revise.
            scan_labels.update({"trace_source": who.get("source"), "trace_session_id": who.get("session_id")})
        # A caller's own metadata cannot pose as statements: they come from ``claims`` only.
        metadata = {name: item for name, item in (metadata or {}).items() if name != STATEMENTS_METADATA_KEY}
        if claims:
            metadata[STATEMENTS_METADATA_KEY] = claims
        scan = _scan_write(key=key, value=value, metadata=metadata, labels=scan_labels)
        value, metadata = scan.value, dict(scan.metadata or {})
        if claims:
            metadata[STATEMENTS_METADATA_KEY] = bind_statements(
                value, metadata[STATEMENTS_METADATA_KEY], source=labels.get("source") or ""  # the connection's, never the body's
            )
        plane = await self.get_plane(project_id)
        previous = None
        if if_absent:
            if not plane.backend:
                raise ValueError("invalid_request")
            if await plane.backend.load(key) is not None:
                raise ValueError("memory_exists")
        elif trace is not None and plane.backend:
            previous = await plane.backend.load(key)  # before the write: decides `commit` or `revise` for the event
        await self._stamp_trace_before_write(plane, key)  # before the write: the key's new rows keep the name

        claimed = False

        async def claim() -> None:
            nonlocal claimed
            await self._claim_write(plane, idem, key, "commit")
            claimed = True

        try:
            result = await plane.commit_with_agm_async(
                key=key,
                value=value,
                memory_type=memory_type,
                importance=importance,
                metadata=build_entry_metadata(
                    metadata,
                    source=source,
                    session_id=session_id,
                    canonical=canonical,
                    priority=priority,
                    ttl=ttl,
                ),
                source=source or "bilinc_cloud",
                session_id=session_id or "",
                ttl=ttl,
                # Awaited by the plane before it changes the belief state or the store: what it raises (the claim lost, the
                # insert failing) ends the commit with both as they were. An AGM refusal comes later, so it has a claim.
                **({"on_saving": claim} if idem is not None else {}),
            )
        except BaseException:
            plane.doubt_statements(key)  # the save may have landed
            raise
        success = bool(getattr(result, "success", False))
        response = {
            "success": success,
            "operation": getattr(getattr(result, "operation", None), "value", None),
            "affected_keys": list(getattr(result, "affected_keys", []) or []),
            "removed_keys": list(getattr(result, "removed_keys", []) or []),
            "entry_version": await self._entry_version(plane, key) if success else None,
            "state_version": state_version(plane),
        }
        if scan.redactions:
            response["warnings"] = _redaction_warnings(scan)
        if trace is not None and success:
            version = response["entry_version"]
            # A refused commit, or one that left the entry as it was, is not a write.
            if version != (entry_version(previous.to_dict()) if previous is not None else None):
                self._record_write_event(
                    plane, op="revise" if previous is not None else "commit", key=key, version=version, who=who, labels=labels
                )
        if claimed:
            await self._store_write_result(plane, idem, key, response)
        return response

    @staticmethod
    async def _attach_provenance(plane: StatePlane, results: Any, *, statements: bool = False) -> None:
        """Add ``entry_version``, ``source`` and timestamps to each recalled entry.

        The version is what ``revise`` and ``forget`` accept as
        ``expected_version``, so a caller can act on exactly what it read.
        Only public provenance is added, never internal scoring state.

        With ``statements`` a memory that says something about an attribute also gets ``statements``: which value is
        current now (core/statements.py). A failure there never fails the recall; the memories then come without it.
        """
        if not plane.backend or not isinstance(results, list):
            return
        items = [item for item in results if isinstance(item, dict) and isinstance(item.get("key"), str)]
        if not items:
            return
        entries = await plane.backend.load_many([item["key"] for item in items])
        for item in items:
            entry = entries.get(item["key"])
            if entry is None:
                continue
            state = entry.to_dict()
            item["entry_version"] = entry_version(state)
            item["source"] = _effective_source(state)
            item["created_at"] = state.get("created_at")
            item["updated_at"] = state.get("updated_at")
        if statements:
            timer = Stopwatch()
            try:
                slots = await plane.statement_slots(list(entries))
                if slots is not None and slots[0]:
                    for item in items:
                        entry = entries.get(item["key"])
                        reports = entry_statements(entry, *slots, plane.statement_salt) if entry is not None else None
                        if reports:
                            item["statements"] = reports
            except Exception as error:
                logger.warning("statements could not be read (%s)", type(error).__name__)
            timer.lap("statements")

    @staticmethod
    async def _entry_version(plane: StatePlane, key: str) -> str | None:
        """Return the opaque version of the entry currently stored under ``key``."""
        if not plane.backend:
            return None
        entry = await plane.backend.load(key)
        return entry_version(entry.to_dict()) if entry else None

    @_leased_plane
    async def recall(
        self,
        project_id: str,
        *,
        query: str,
        profile: str,
        limit: int = 10,
        memory_types: list[str] | None = None,
        explain: bool = False,
        query_timestamp: str | None = None,
        trace: dict[str, Any] | None = None,
        statements: bool = False,
    ) -> dict[str, Any]:
        """Recall, then log what was returned. Both recall paths (time window and profiled) pass here.

        The log write runs in the background: the caller gets `recall_id` without waiting for it,
        and a logging failure never fails the recall (it is counted in `trace_recorder.drop_total`).

        The row's time is taken after the plane is open and BEFORE anything is read: a recall that read a key's old life,
        and finishes after that key was purged and written again, must not get a time later than the rewrite stamp (it
        would keep the purged name). It is taken after the plane is open, so a slow open does not push it back; work
        between it and the backend read (settings, query embedding) can still put it a little before the read, which
        can only hide a name, never reveal one.

        The row goes only to the plane the recall read from, and only while that plane is still the project's open one:
        a workspace purge that evicted it meanwhile must not have its key names written into a re-created project.
        """
        plane = await self.get_plane(project_id)
        at = time.time()
        payload = await self._recall_payload(
            project_id,
            query=query,
            profile=profile,
            limit=limit,
            memory_types=memory_types,
            explain=explain,
            query_timestamp=query_timestamp,
            plane=plane,
            statements=statements,
        )
        try:
            if self._planes.get(self.normalize_project_id(project_id)) is not plane:
                # The plane was evicted (a workspace purge, say) while the recall read: log nothing anywhere.
                self.trace_recorder.count_drop()
                return {"recall_id": new_trace_id("recall"), **payload}
            salt = _trace_salt(plane)
            if salt is None:
                # No pepper: skip building the row (the store already warned once); just count the drop.
                self.trace_recorder.count_drop()
                return {"recall_id": new_trace_id("recall"), **payload}
            row = build_recall_event(
                query=query,
                profile=profile,
                results=payload.get("results"),
                at=at,
                attribution=trace,
                salt=salt,
            )
            recall_id = row["id"]
            self.trace_recorder.record(getattr(plane, "backend", None), row)
        except Exception as error:
            logger.warning("recall trace event could not be built (%s)", type(error).__name__)
            self.trace_recorder.count_drop()
            recall_id = new_trace_id("recall")
        return {"recall_id": recall_id, **payload}

    async def _recall_payload(
        self,
        project_id: str,
        *,
        query: str,
        profile: str,
        limit: int = 10,
        memory_types: list[str] | None = None,
        explain: bool = False,
        query_timestamp: str | None = None,
        plane: StatePlane | None = None,
        statements: bool = False,
    ) -> dict[str, Any]:
        statements = statements and query_timestamp is None  # an as-of recall must not say what is current today
        if plane is None:
            plane = await self.get_plane(project_id)

        # Validate before dispatching, so an unknown memory type is rejected
        # even on a runtime that could not have filtered by it anyway.
        coerced_types = _coerce_memory_types(memory_types)
        supported = _supported_recall_kwargs(type(plane))

        # Time questions ("what changed today") read a time window; as-of queries keep their own path.
        # Whether a query is a time question does not depend on the time zone, so the
        # settings file is read only for time questions. The check runs in the most
        # advanced zone (UTC+14), where "since <date>" is never still ahead.
        now = datetime.now(timezone.utc)
        if (
            query_timestamp is None
            and hasattr(plane, "recall_time_window")
            and parse_time_intent(query, now=now, tz=_EARLIEST_ZONE) is not None
        ):
            settings = await asyncio.to_thread(load_project_settings, self.project_dir(project_id))
            intent = parse_time_intent(query, now=now, tz=resolve_timezone(settings.timezone))
            if intent is not None:
                routed = await plane.recall_time_window(
                    intent,
                    limit=limit,
                    memory_types=coerced_types,
                    low_signal_sources=list(settings.low_signal_sources),
                    include_low_signal=mentions_low_signal(query),
                    query=query,
                    profile=profile,
                    explain=explain,
                    time_zone=settings.timezone,
                )
                if routed is not None:
                    routed["state_version"] = state_version(plane)
                    provenance_timer = Stopwatch()
                    await self._attach_provenance(plane, routed.get("results"), statements=statements)
                    provenance_timer.lap("provenance")
                    return routed

        kwargs: dict[str, Any] = {"query": query, "profile": profile, "limit": limit}
        if coerced_types is not None and "memory_types" in supported:
            kwargs["memory_types"] = coerced_types
        if explain and "explain" in supported:
            kwargs["explain"] = True
        if query_timestamp is not None and "query_timestamp" in supported:
            kwargs["query_timestamp"] = query_timestamp

        payload = await plane.recall_profiled(**kwargs)
        payload["state_version"] = state_version(plane)
        provenance_timer = Stopwatch()
        await self._attach_provenance(plane, payload.get("results"), statements=statements)
        provenance_timer.lap("provenance")

        # Never let a caller believe it received evidence it did not get.
        if explain and "explain" not in supported:
            payload["explain_supported"] = False
        if query_timestamp is not None and "query_timestamp" not in supported:
            payload["query_timestamp_supported"] = False
        return payload

    @_leased_plane
    async def history(
        self,
        project_id: str,
        *,
        key: str,
        limit: int = 20,
        values: str = "full",
    ) -> dict[str, Any]:
        """Return one key's recorded changes, newest first. Read-only."""
        if values not in VALUE_MODES:
            raise ValueError("invalid_request")
        plane = await self.get_plane(project_id)
        if not plane.enable_audit or not plane.audit:
            raise ValueError("invalid_request")

        bound = max(1, int(limit))
        # Each event is at most two audit rows (a forget writes a pair), so
        # one fetch of 2 * (bound + 1) rows always shows one event past the
        # page when older history exists.
        rows = plane.audit.get_history(key, limit=2 * (bound + 1))
        records = history_records(rows, values=values)
        exists = plane.backend is not None and await plane.backend.load(key) is not None
        result = {
            "key": key,
            "exists": exists,
            "entries": records[:bound],
            "truncated": len(records) > bound,
            "values": values,
        }
        # One entry is always returned whole, so a caller can always page down
        # to a single change instead of losing it to the bound.
        if len(result["entries"]) > 1 and len(json.dumps(result, default=str)) > MAX_HISTORY_RESPONSE_BYTES:
            raise ValueError("response_too_large")
        return result

    @_leased_plane
    async def verify_seal(self, project_id: str, seal_id: str) -> dict[str, Any]:
        """Re-check one trace seal of this project from its stored rows. Read-only.

        Returns `{seal_id, checked, ok, tombstoned}`: how many rows the seal covers now, whether they still add up to
        the seal's `batch_hash`/`count` and each re-hashes to its stored hash (purged rows included, they keep their
        hash), and how many were tombstoned by a purge. An id that is not a trace seal of this project raises
        `seal_not_found`; seals live in each project's own store, so another project's seal id is unknown here.
        """
        if not isinstance(seal_id, str) or not seal_id or len(seal_id) > 200 or "\x00" in seal_id:
            raise ValueError("invalid_request")
        plane = await self.get_plane(project_id)
        backend = getattr(plane, "backend", None)
        list_events = getattr(backend, "list_memory_events", None)
        if list_events is None or not hasattr(backend, "list_trace_events"):
            raise ValueError("seal_not_found")
        found = await list_events(ids=[seal_id])
        if not found or found[0].operation != "trace_seal":
            raise ValueError("seal_not_found")
        return {"seal_id": seal_id, **await verify_trace_seal(backend, seal_id)}

    @_leased_plane
    async def prune_trace(self, project_id: str, *, older_than_days: int) -> dict[str, Any]:
        """Retention: delete this project's whole sealed trace batches that are entirely older than `older_than_days`.

        Returns `{seals_pruned, rows_pruned, older_than}` (`older_than` is the epoch cutoff used; `skipped: true`
        appears when another worker held the prune lock; `more: true` when the call's row cap stopped it, so call again).
        `older_than_days` is at least 30 (the plan defaults are 90 and 365). A `trace_prune` event in the ledger lists what went, and
        `verify_seal` then reports those seals as `pruned`. Unsealed rows and batches with any newer row stay.
        """
        if (
            isinstance(older_than_days, bool)
            or not isinstance(older_than_days, int)
            or not PRUNE_MIN_DAYS <= older_than_days <= 3650
        ):
            raise ValueError("invalid_request")
        plane = await self.get_plane(project_id)
        backend = getattr(plane, "backend", None)
        cutoff = time.time() - older_than_days * 86400.0
        if not hasattr(backend, "list_trace_seal_batches"):
            return {"seals_pruned": 0, "rows_pruned": 0, "older_than": cutoff}
        return {**await self.trace_recorder.prune(backend, cutoff), "older_than": cutoff}

    @_leased_plane
    async def recall_log(
        self,
        project_id: str,
        *,
        limit: int = 50,
        before: float | None = None,
        before_id: str | None = None,
        viewer: Any = None,
    ) -> dict[str, Any]:
        """Recent recalls of this project, newest first. Read-only: key names, versions and scores.

        Never returns memory values, the query hash, or who asked (`actor_id_hash`, connection). Query text
        appears only if a row stored it (workspace trace detail, not available in M1). A result whose key was
        purged is returned as `{"key": null, "entry_version": null, "purged": true, rank, score}`: the
        tombstone marker is not exposed. A store that has a trace log but no usable salt answers `trace_pepper_unavailable`
        or `trace_pepper_mismatch` (503) instead of listing rows it cannot scrub.

        Pages by `before`, the previous page's `next_before`, which compares `at` alone: a recall sharing the exact float
        `at` of a page's last row is skipped. Contract v2 closes that: with `before_id` (the previous page's
        `next_before_id`, only together with `before`) rows are ordered and cut by `(at, id)`, so none is skipped or
        repeated. `next_before_id` is null on the last page.

        With `viewer {actors, connections}` (the control plane's plain sha256 values, at most 32 each) every recall gets
        `match {actor, connection}`: the index of the first entry whose project-keyed form equals the stored one, or null.
        A row with nothing stored never matches. Only list positions leave the runtime, never a stored or a given hash.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_RECALL_LOG_LIMIT:
            raise ValueError("invalid_request")
        if before is not None and (isinstance(before, bool) or not isinstance(before, (int, float)) or not math.isfinite(before)):
            raise ValueError("invalid_request")
        if before_id is not None and (before is None or not isinstance(before_id, str) or not 1 <= len(before_id) <= 128):
            raise ValueError("invalid_request")
        viewer_lists = _viewer_lists(viewer)
        plane = await self.get_plane(project_id)
        backend = getattr(plane, "backend", None)
        list_events = getattr(backend, "list_trace_events", None)
        if list_events is None:
            return {"recalls": [], "next_before": None, "next_before_id": None}
        if not isinstance(getattr(backend, "trace_salt", None), bytes):
            # The ledger scrub needs the salt. Without it (no pepper, or one that does not match the stored digests)
            # a purged key's name could be shown, so the log is refused rather than returned unscrubbed.
            raise ValueError("trace_pepper_mismatch" if getattr(backend, "trace_pepper_mismatch", False) else "trace_pepper_unavailable")
        # Writes already handed over show up in the very next read; bounded, never waits on later traffic.
        await self.trace_recorder.drain(backend, timeout=TRACE_DRAIN_TIMEOUT)
        cursor = {"before_id": before_id} if before_id is not None else {}
        rows = await list_events(kind="recall", before=before, limit=limit + 1, newest_first=True, **cursor)
        page = rows[:limit]
        # A purge whose tombstone is still pending must not show its key's name: scrub by the ledger before building
        # items (the cursor below still uses the stored rows' `at`, which scrubbing does not change).
        shown = await scrub_rows(backend, page)
        recalls = [_recall_log_item(row) for row in shown]
        if viewer_lists is not None:
            salt = backend.trace_salt
            actors = [keyed(salt, value) for value in viewer_lists[0]]
            connections = [keyed(salt, value) for value in viewer_lists[1]]
            for item, row in zip(recalls, shown):
                item["match"] = {
                    "actor": _first_match(row.get("actor_id_hash"), actors),
                    "connection": _first_match(row.get("connection"), connections),
                }
        more = len(rows) > limit
        return {
            "recalls": recalls,
            "next_before": page[-1]["at"] if more else None,
            "next_before_id": page[-1]["id"] if more else None,
        }

    @_leased_plane
    async def list_memories(
        self,
        project_id: str,
        *,
        prefix: str | None = None,
        memory_type: str | None = None,
        updated_after: float | None = None,
        updated_before: float | None = None,
        sources: list[str] | None = None,
        cursor: str | None = None,
        limit: int = 50,
        values: str = "preview",
        order: str = "key",
    ) -> dict[str, Any]:
        """Return one page of stored memories. Read-only.

        ``order`` is ``"key"`` (default), ``"newest"`` (most recently updated
        first) or ``"oldest"``. Paging is keyset-based in every order, so a
        cursor stays valid while other writes land; a cursor is bound to the
        order it was issued under. In an update-time order a memory updated
        during a walk moves: under ``newest`` it is skipped for that walk,
        under ``oldest`` it can appear twice. Key order has no such effect.
        ``total`` counts every entry matching the filters, not just this page.

        ``sources`` keeps only entries whose effective source -- the value
        returned as ``source`` below -- equals one of the given strings
        exactly. ``""`` selects entries with no source (returned as ``None``).
        Hosted commits without a source are stored as ``"bilinc_cloud"`` and
        match that string. The filter runs inside the backend query, so the
        page, ``total`` and ``next_cursor`` all respect it; reuse a cursor
        with the same filters it was issued under.
        """
        if values not in VALUE_MODES or order not in LIST_ORDERS:
            raise ValueError("invalid_request")
        if memory_type is not None:
            _coerce_memory_types([memory_type])
        if sources is not None:
            if (
                not sources
                or len(sources) > MAX_LIST_SOURCES
                or any(
                    not isinstance(item, str) or len(item) > MAX_SOURCE_LENGTH or "\x00" in item
                    for item in sources
                )
            ):
                raise ValueError("invalid_request")
            sources = sorted(set(sources))
        plane = await self.get_plane(project_id)
        backend = plane.backend
        if backend is None or not hasattr(backend, "list_page"):
            raise ValueError("invalid_request")

        # An explicit empty cursor is malformed, not "start over".
        after_key: str | None = None
        after_updated: float | None = None
        if cursor is not None:
            if order == "key":
                after_key = decode_cursor(cursor)
                if _is_order_cursor_payload(after_key):
                    raise ValueError("invalid_cursor")  # issued for an update-time order
            else:
                after_updated, after_key = decode_order_cursor(cursor, order)
        bound = max(1, int(limit))
        filters = {
            "prefix": prefix or None,
            "memory_type": memory_type,
            "updated_after": updated_after,
            "updated_before": updated_before,
        }
        if sources is not None:
            # Only passed when set, so an unfiltered list calls the backend
            # exactly as before.
            filters["sources"] = sources
        paging: dict[str, Any] = {"after_key": after_key}
        if order != "key":
            # Only passed when set, so a key-ordered list calls the backend exactly as before.
            paging.update(order=order, after_updated=after_updated)
        page = await backend.list_page(**filters, **paging, limit=bound + 1)
        has_more = len(page) > bound
        page = page[:bound]

        entries = []
        for entry in page:
            state = entry.to_dict()
            item: dict[str, Any] = {
                "key": entry.key,
                "memory_type": state.get("memory_type"),
                "importance": entry.importance,
                "source": _effective_source(state),
                "created_at": entry.created_at,
                "updated_at": entry.updated_at,
                "entry_version": entry_version(state),
            }
            if values != "none":
                item["value"] = _render_value(entry.value, values)
            entries.append(item)

        result = {
            "entries": entries,
            "next_cursor": (
                None
                if not (has_more and page)
                else encode_cursor(page[-1].key)
                if order == "key"
                else encode_order_cursor(order, getattr(page[-1], "list_stamp", page[-1].updated_at), page[-1].key)
            ),
            "order": order,
            # Echoed so callers can tell an applied filter from one an older service dropped.
            **({"sources": sources} if sources is not None else {}),
            "total": await backend.count_filtered(**filters),
            "values": values,
            "state_version": state_version(plane),
        }
        # One entry is always returned whole: an export that pages down to a
        # single memory gets its full value, however large.
        if (
            values == "full"
            and len(entries) > 1
            and len(json.dumps(result, default=str)) > MAX_LIST_RESPONSE_BYTES
        ):
            raise ValueError("response_too_large")
        return result

    @_leased_plane
    @_serialized_project_mutation
    async def revise(
        self,
        project_id: str,
        *,
        key: str,
        value: Any,
        importance: float = 1.0,
        strategy: str = "entrenchment",
        reason: str | None = None,
        expected_version: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        trace: Any = None,
        idempotency: Any = None,
        claims: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Deliberately replace a known memory, preserving AGM conflict handling.

        Without ``claims`` a changed value says nothing about any attribute any more; an unchanged one keeps what it said.

        Unlike ``commit``, this refuses to create the entry: revising something
        that is not there is a caller mistake, not a silent insert. That is what
        makes a revision distinguishable from an accidental overwrite.

        With ``idempotency`` the request id is looked up first and the claim row is inserted right before the store write
        (see ``commit`` and ``_idempotent_replay``).
        """
        idem = _idempotency(idempotency)
        if idem is not None:
            replay = await self._idempotent_replay(await self.get_plane(project_id), idem, key, "revise")
            if replay is not None:
                return replay
        who, labels = _write_labels(trace, source, session_id)
        scan = _scan_write(
            key=key, value=value, reason=reason, labels=_provenance(labels) or None,
            metadata={STATEMENTS_METADATA_KEY: claims} if claims else None,
        )
        statements = None
        if claims:
            statements = bind_statements(
                scan.value, scan.metadata[STATEMENTS_METADATA_KEY], source=labels.get("source") or ""  # the connection's, never the body's
            )
        plane = await self.get_plane(project_id)
        if not plane.backend or not plane.agm_engine:
            raise ValueError("invalid_request")

        previous = await plane.backend.load(key)
        if previous is None:
            raise ValueError("memory_not_found")

        previous_state = previous.to_dict()
        self._assert_expected_version(previous_state, expected_version)
        claimed = False

        async def claim() -> None:
            nonlocal claimed
            await self._claim_write(plane, idem, key, "revise")
            claimed = True

        response = await self._revise_loaded(
            plane,
            key=key,
            previous_state=previous_state,
            value=scan.value,
            importance=importance,
            strategy=strategy,
            audit_metadata={"reason": scan.reason, **_provenance(labels)},
            before_write=claim if idem is not None else None,
            statements=statements,
        )
        # A revision the AGM engine refused, or one that left the entry as it was, is not a write.
        if response.get("success") and response.get("entry_version") != entry_version(previous_state):
            self._record_write_event(
                plane, op="revise", key=key, version=response.get("entry_version"), who=who, labels=labels
            )
        if scan.redactions:
            response["warnings"] = _redaction_warnings(scan)
        if claimed:
            await self._store_write_result(plane, idem, key, response)
        return response

    @staticmethod
    def _slot_reports(slots: tuple[list[Any], list[Any]], *, pending_only: bool = False) -> list[dict[str, Any]]:
        """One report per slot, about the row a person would look at: the waiting change if there is one, else the current."""
        rows, decisions = slots
        reports = []
        for slot in dict.fromkeys(row.slot for row in rows):
            view = currency([row for row in rows if row.slot == slot], [item for item in decisions if item.slot == slot])
            if view is not None and (view.pending is not None or not pending_only):
                row = view.pending or view.current
                reports.append({**statement_report(view, row), "key": row.memory_key})
        return sorted(reports, key=lambda report: (report["subject"], report["attribute"], report["key"]))

    @_leased_plane
    async def statements(self, project_id: str, *, key: str | None = None) -> dict[str, Any]:
        """What ``key`` says about its attributes and which value is current; without a key, the changes that wait.

        A change waits when a write would replace a value a person approved. Read-only.
        """
        plane = await self.get_plane(project_id)
        if not plane.backend or not await plane.statements_settled():
            raise ValueError("statements_unavailable")
        if key is None:
            slots = await plane.verified_statement_slots(await plane.backend.load_approved_slots())
            return {"statements": self._slot_reports(slots, pending_only=True)}
        entry = await plane.backend.load(key)
        if entry is None:
            raise ValueError("memory_not_found")
        slots = await plane.statement_slots([key])
        reports = entry_statements(entry, *slots, plane.statement_salt) if slots is not None else None
        if reports is None:
            raise ValueError("statements_unavailable")
        return {"statements": [{**report, "key": key} for report in reports]}

    @_leased_plane
    @_serialized_project_mutation
    async def decide_statement(
        self,
        project_id: str,
        *,
        key: str,
        statement_id: str,
        decision: str,
        seen_current: str | None,
        seen_pending: str | None = None,
        trace: Any = None,
    ) -> dict[str, Any]:
        """Record a person's answer: ``approve`` the current value or the waiting change, or ``reject`` the waiting change.

        The control plane must have checked that a person in a dashboard session, allowed to do this, gave it. ``seen_*``
        are the ids that person was shown. If they are no longer what the store says, nothing is recorded
        (`version_conflict`): nobody approves a change they did not see.
        """
        who, labels = _write_labels(trace, None, None)
        if decision not in ("approve", "reject") or not who.get("actor_id_hash"):
            raise ValueError("invalid_request")
        plane = await self.get_plane(project_id)
        if not plane.backend or not await plane.statements_settled():
            raise ValueError("statements_unavailable")
        raw = await plane.backend.load_statement_slots([key])
        rows, decisions = await plane.verified_statement_slots(raw)
        row = next((row for row in rows if row.id == statement_id), None)
        if row is None:
            # A row that is there but whose memory moved on without it: which value is current is not known now.
            raise ValueError("statements_unavailable" if any(item.id == statement_id for item in raw[0]) else "memory_not_found")
        rows = [other for other in rows if other.slot == row.slot]
        view = currency(rows, [item for item in decisions if item.slot == row.slot])
        if (
            view is None
            or (view.current.id if view.current else None) != seen_current
            or (view.pending.id if view.pending else None) != seen_pending
        ):
            raise ValueError("version_conflict")
        waits = view.pending is not None and view.pending.id == statement_id
        if not (waits or (decision == "approve" and view.current is not None and view.current.id == statement_id)):
            raise ValueError("invalid_request")
        # Decisions are ordered by time and apply to rows written before them: a clock that stepped back must not put
        # this one before the last decision or before the rows the person was shown.
        at = max([time.time(), *(item.at + 1e-3 for item in decisions), *(other.written_at + 1e-3 for other in rows)])
        # Keyed with the project's salt like every trace identifier: one person's answers in two projects never match.
        salt = _trace_salt(plane)
        actor = keyed(salt, who["actor_id_hash"]) if salt is not None else ""
        if not await plane.backend.add_statement_decision(statement_id, decision, actor, at):
            raise ValueError("memory_not_found")
        self._record_write_event(plane, op=decision, key=row.memory_key, version=None, who=who, labels=labels)
        after = [item for item in (await plane.backend.load_statement_slots([key]))[1] if item.slot == row.slot]
        reports = self._slot_reports((rows, after))
        # Rejecting the only waiting value of a held slot leaves nothing to report: the answer is still recorded.
        return {"success": True, "statement": reports[0] if reports else None}

    #: Caps on client-reported events (spec 7): per connection a minute, per session a day. Per process.
    CLIENT_EVENTS_PER_MINUTE = 600
    CLIENT_EVENTS_PER_SESSION_DAY = 5000
    MAX_CLIENT_EVENTS_PER_REQUEST = 100

    def _client_event_allowance(self, project_id: str, connection: str, session_id: str, now: float) -> bool:
        """Count one event against both caps; False when either is reached (the event is not stored).

        The session window is the connection's own (a session id is a client value: another tenant sending the same
        string must not use up this one's cap). Windows that went quiet are dropped, so the map stays bounded.
        """
        windows = self.__dict__.setdefault("_client_event_windows", {})
        if len(windows) > 10_000:
            for name in [name for name, times in windows.items() if not times or times[-1] <= now - 86_400.0]:
                del windows[name]
        minute_key, day_key = ("c", connection), ("s", project_id, connection, session_id)
        minute = [t for t in windows.get(minute_key, []) if t > now - 60.0]
        day = [t for t in windows.get(day_key, []) if t > now - 86_400.0]
        if len(minute) >= self.CLIENT_EVENTS_PER_MINUTE or len(day) >= self.CLIENT_EVENTS_PER_SESSION_DAY:
            windows[minute_key], windows[day_key] = minute, day
            return False
        windows[minute_key], windows[day_key] = minute + [now], day + [now]
        return True

    @_leased_plane
    async def ingest_trace_events(self, project_id: str, *, events: list[Any], trace: Any) -> dict[str, Any]:
        """Store events a client reported about its session (binds and tool events), one answer per event in order:
        `stored`, `duplicate` (the same session, tool_use_id and kind is already stored) or `rejected` with a reason.

        The control plane must have checked the key's `trace:write` scope and its workspace. Nothing here is proof of
        what happened: rows are `client_reported`, and whether a bind matches its recall is checked when it is read.
        """
        who, _ = _write_labels(trace, None, None)
        if not who.get("connection"):
            raise ValueError("invalid_request")
        if not isinstance(events, list) or not 1 <= len(events) <= self.MAX_CLIENT_EVENTS_PER_REQUEST:
            raise ValueError("invalid_request")
        plane = await self.get_plane(project_id)
        salt = _trace_salt(plane)
        if salt is None:
            raise ValueError("trace_pepper_unavailable")
        now = time.time()
        results: list[dict[str, Any]] = []
        for event in events:
            try:
                row = build_client_event(event, attribution=who, received_at=now, salt=salt)
            except ValueError as error:
                results.append({"status": "rejected", "reason": str(error)})
                continue
            if not self._client_event_allowance(project_id, who["connection"], row["session_id"], now):
                results.append({"status": "rejected", "reason": "cap_reached"})
                continue
            try:
                # The purge ledger check every writer runs: a bind that names a key purged meanwhile is stored tombstoned.
                [row] = await scrub_rows(plane.backend, [row])
                stored = await plane.backend.append_trace_event(row)
            except Exception as error:
                logger.warning("client trace event not stored (%s)", type(error).__name__)
                results.append({"status": "rejected", "reason": "unavailable"})
                continue
            if stored:
                # Like any recorder write: count the row towards the next seal and make sure a seal is scheduled.
                self.trace_recorder._after_write(self.trace_recorder._state(plane.backend), 1)
                results.append({"status": "stored", "id": row["id"]})
            elif await plane.backend.trace_event_connection(row["session_id"], row["tool_use_id"], row["kind"]) == row["connection"]:
                results.append({"status": "duplicate"})
            else:
                # Another connection of the project sent this id first: say so, never pretend it was this event.
                results.append({"status": "rejected", "reason": "taken_by_another_connection"})
        return {"results": results}

    @property
    def statement_failure_total(self) -> int:
        """Writes, in the projects open now, whose statement rows could not be stored at once."""
        return sum(getattr(plane, "statement_failure_total", 0) for plane in list(self._planes.values()))

    @_leased_plane
    @_serialized_project_mutation
    async def confirm(
        self,
        project_id: str,
        *,
        key: str,
        expected_version: str | None = None,
        reason: str | None = None,
        source: str | None = None,
        session_id: str | None = None,
        trace: Any = None,
        idempotency: Any = None,
    ) -> dict[str, Any]:
        """Record that a memory is still accurate, without resending its value.

        Only ``updated_at`` changes. The entry is not re-verified or revised:
        value, type, importance, verification results and metadata stay
        exactly as stored. The audit trail gets an UPDATE marked ``confirmed``
        so history can tell a confirmation from an edit.

        With ``idempotency`` the request id is looked up first and the claim row is inserted right before the store write
        (see ``commit`` and ``_idempotent_replay``). A confirm writes no ledger row, with or without it.
        """
        from bilinc.core.models import MemoryEntry

        idem = _idempotency(idempotency)
        if idem is not None:
            replay = await self._idempotent_replay(await self.get_plane(project_id), idem, key, "confirm")
            if replay is not None:
                return replay
        reason, warnings = _scrub_reason(reason)
        who, labels, label_warnings = _forgiving_write_labels(trace, source, session_id)
        warnings = [*warnings, *label_warnings]
        plane = await self.get_plane(project_id)
        if not plane.backend:
            raise ValueError("invalid_request")

        previous = await plane.backend.load(key)
        if previous is None:
            raise ValueError("memory_not_found")

        previous_state = previous.to_dict()
        self._assert_expected_version(previous_state, expected_version)

        next_state = dict(previous_state)
        next_state["updated_at"] = time.time()
        confirmed = MemoryEntry.from_dict(dict(next_state))
        await self._stamp_trace_before_write(plane, key)  # before the write: the key's new rows keep the name
        if idem is not None:
            await self._claim_write(plane, idem, key, "confirm")
        if not await plane.backend.save(confirmed):
            raise ValueError("invalid_request")
        plane.working_memory.remove(key)
        if plane.agm_engine:
            # Same belief, newer timestamp: entrenchment is left as it is.
            plane.agm_engine.belief_state.add_belief(MemoryEntry.from_dict(dict(next_state)))
        saved_state = confirmed.to_dict()
        if plane.enable_audit and plane.audit:
            plane.audit.log(
                OpType.UPDATE,
                key,
                before_value=previous_state,
                after_value=saved_state,
                metadata={
                    "reason": reason,
                    "confirmed": True,
                    "origin": "bilinc_cloud",
                    **_provenance(labels),
                },
            )
        response = {
            "success": True,
            "key": key,
            "confirmed": True,
            "updated_at": saved_state.get("updated_at"),
            "entry_version": entry_version(saved_state),
            "state_version": state_version(plane),
        }
        self._record_write_event(
            plane, op="confirm", key=key, version=response["entry_version"], who=who, labels=labels
        )
        if warnings:
            response["warnings"] = warnings
        if idem is not None:
            await self._store_write_result(plane, idem, key, response)
        return response

    def _record_write_event(
        self,
        plane: Any,
        *,
        op: str,
        key: str,
        version: str | None,
        who: dict[str, Any],
        labels: dict[str, str | None],
        at: float | None = None,
    ) -> str | None:
        """Log a `server_observed` write event after a successful write. Best effort: never raises, never waits.

        `at` stamps the row with an earlier moment than now: a purge uses the moment it marked the ledger, so its own
        event is older than the `rewritten_at` stamp of the first write after the purge, even when a `trace_cleanup_incomplete`
        answer leaves the event still queued and the key is written again at once (the writer scrubs a row older than the stamp).

        Returns the row's id when it was queued, else None (a full queue, a missing pepper or a build error drops it).

        The row's `source` is the connection's (the client's own is only `claimed_source`); its `session_id` is the
        connection's, else the caller's, and a differing client value is kept as `claimed_session_id`.
        """
        try:
            salt = _trace_salt(plane)
            if salt is None:
                self.trace_recorder.count_drop()  # no pepper: nothing to build, nothing to log per write
                return None
            row = build_write_event(
                op=op,
                key=key,
                entry_version=version,
                at=time.time() if at is None else at,
                attribution=who,
                session_id=labels["session_id"],
                claimed_source=labels["claimed_source"],
                claimed_session_id=labels["claimed_session_id"],
                salt=salt,
            )
            return row["id"] if self.trace_recorder.record(getattr(plane, "backend", None), row) else None
        except Exception as error:
            logger.warning("write trace event could not be built (%s)", type(error).__name__)
            self.trace_recorder.count_drop()
            return None

    async def _stamp_trace_before_write(self, plane: Any, key: str) -> None:
        """A key that is about to be written keeps its name in the trace rows built from now on: stamp its purge-ledger row FIRST.

        Every path that creates or updates a key (commit, revise, confirm, rollback) calls this under the project's
        mutation exclusion, before its durable write. The ledger row is only stamped (never deleted), by one UPDATE that
        takes effect for the first write after a purge and does nothing for a key that was never purged. Stamping before
        the write is what makes the stamp impossible to lose: a stamp made after it could fail or be cancelled with the
        key already stored, and a seal would then tombstone the live key's new rows.

        - The stamp fails while the store has a usable salt: the write is refused with the retryable
          `audit_store_unavailable` and nothing is written (the error type is logged and counted in
          `trace_recorder.ledger_failure_total`; a retry stamps again).
        - The stamp succeeds and the write then fails: the stamp stays. That is harmless: the key is absent (or unchanged),
          so no trace row can name it, and rows built before the stamp stay scrubbed, so no straggler of the purge is
          revived. The retry's stamp is a no-op (only the first write after a purge stamps) and the write goes ahead.
        - The store has no usable salt (no pepper, or one that does not match the store): the stamp cannot be computed, so
          the write goes ahead and the miss is counted and logged. Such a write can let a later seal tombstone the key's
          new rows, which is why a fleet must not serve traffic while `trace_ready` is false.

        The log carries the exception type only: driver messages can quote the key name and logs outlive a purge.
        """
        stamp = getattr(getattr(plane, "backend", None), "mark_trace_rewritten", None)
        if stamp is None:
            return
        try:
            await stamp(key)
        except Exception as error:
            self.trace_recorder.ledger_failure_total += 1
            usable = _trace_salt(plane) is not None
            logger.warning(
                "trace purge ledger stamp before a write could not be made (%s; trace_ledger_failure_total=%d)%s",
                type(error).__name__,
                self.trace_recorder.ledger_failure_total,
                "" if usable else "; no usable salt, the write goes ahead unstamped",
            )
            if usable:
                raise ValueError("audit_store_unavailable") from None

    async def _revise_loaded(
        self,
        plane: StatePlane,
        *,
        key: str,
        previous_state: dict[str, Any],
        value: Any,
        importance: float,
        strategy: str,
        audit_metadata: dict[str, Any],
        before_write: Callable[[], Awaitable[None]] | None = None,
        statements: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply a revision to an entry the caller already loaded and version-checked.

        Callers hold the project mutation lock. ``before_write`` is awaited before the belief state or the store is
        changed (an idempotent revise records its claim there); what it raises ends the revision with both as they were.
        """
        from bilinc.adaptive.agm_engine import ConflictStrategy
        from bilinc.core.models import MemoryEntry

        # Validate before touching the cached belief, so a malformed request
        # never resets it.
        try:
            conflict_strategy = ConflictStrategy(strategy)
        except ValueError as exc:
            raise ValueError("invalid_request") from exc

        # Before anything of the belief state is touched: a refused stamp (`audit_store_unavailable`) leaves the in-memory
        # belief exactly as it was, like the stored entry.
        await self._stamp_trace_before_write(plane, key)
        if before_write is not None:
            await before_write()

        # The backend is the source of truth. A rollback restores entries in
        # the backend only, so the in-memory belief and its entrenchment can
        # still reflect a newer, more entrenched value that would make AGM
        # judge this revision against state that no longer exists. The
        # entrenchment is reset only when the content differs: in normal
        # iterated revision AGM deliberately keeps the higher entrenchment of
        # a replaced belief, and that must survive.
        cached = plane.agm_engine.belief_state.get_belief(key)
        # The belief itself always becomes the persisted entry, so every
        # strategy (recency included) compares against what is stored.
        plane.agm_engine.belief_state.add_belief(MemoryEntry.from_dict(dict(previous_state)))
        if _belief_is_stale(cached, previous_state):
            plane.agm_engine.set_entrenchment(key, float(previous_state.get("importance", 0.5)))

        entry_data = dict(previous_state)
        entry_data.update(
            {
                "key": key,
                "value": value,
                "importance": importance,
                "updated_at": time.time(),
            }
        )
        if statements is not None:
            entry_data["metadata"] = {**(entry_data.get("metadata") or {}), STATEMENTS_METADATA_KEY: statements}
        entry = MemoryEntry.from_dict(entry_data)
        plane._apply_entry_verification(entry)

        result = plane.agm_engine.revise(entry, strategy=conflict_strategy)
        winning = plane.agm_engine.belief_state.get_belief(key)

        # AGM treats an identical value as a no-op, but an explicit revision can
        # still carry importance or metadata corrections that must persist.
        if result.success and winning and entry.value == winning.value and entry.to_dict() != winning.to_dict():
            plane.agm_engine.belief_state.add_belief(entry)
            if key not in result.affected_keys:
                result.affected_keys.append(key)
            result.new_beliefs[key] = entry
            winning = entry

        if not result.success or winning is None:
            return {
                "success": False,
                "key": key,
                "strategy": conflict_strategy.value,
                "conflicts_resolved": result.conflicts_resolved,
                "affected_keys": list(result.affected_keys or []),
                "removed_keys": list(result.removed_keys or []),
                "entry_version": entry_version(previous_state),
                "state_version": state_version(plane),
            }

        try:
            if not await plane.backend.save(winning):
                raise ValueError("invalid_request")
            await plane._project_claims_for_entry(winning)
        except BaseException:
            plane.doubt_statements(key)  # the save may have landed
            raise
        await plane._record_revision(
            key, previous_state, winning, revision_strategy=conflict_strategy.value, origin="bilinc_cloud"
        )

        next_state = winning.to_dict()

        if plane.enable_audit and plane.audit and next_state != previous_state:
            plane.audit.log(
                OpType.UPDATE,
                key,
                before_value=previous_state,
                after_value=next_state,
                metadata={
                    "revision_strategy": conflict_strategy.value,
                    "conflicts_resolved": result.conflicts_resolved,
                    # The reason is audit-visible; the value is already in the diff.
                    **audit_metadata,
                    "origin": "bilinc_cloud",
                },
            )

        return {
            "success": True,
            "key": key,
            "strategy": conflict_strategy.value,
            "conflicts_resolved": result.conflicts_resolved,
            "affected_keys": list(result.affected_keys or []),
            "removed_keys": list(result.removed_keys or []),
            "entry_version": entry_version(next_state),
            "state_version": state_version(plane),
            "updated_at": next_state.get("updated_at"),
        }

    @_leased_plane
    @_serialized_project_mutation
    async def forget(
        self,
        project_id: str,
        *,
        key: str,
        reason: str,
        expected_version: str | None = None,
        purge: bool = False,
        source: str | None = None,
        session_id: str | None = None,
        trace: Any = None,
        idempotency: Any = None,
    ) -> dict[str, Any]:
        """Remove a memory from active recall, keeping an audit-safe receipt.

        With ``idempotency`` (not with ``purge``: a purge rewrites stored rows, so the two together are
        ``invalid_request``) the request id is looked up first and the claim row is inserted right before the removal
        (see ``commit`` and ``_idempotent_replay``).

        The deleted value is never returned. Without ``purge`` the audit trail
        keeps the prior state (history hides it), so the change stays
        reviewable. With ``purge`` the key's stored values are also removed
        from the audit trail and from every snapshot of the project, behind a
        PURGE receipt that keeps the hash chain verifiable. A purge also works
        on a key that was forgotten earlier, and a repeated purge of a purged key answers success again (its purge-ledger row
        is the evidence), so a retry never turns into ``memory_not_found``. It is removal from storage and
        history, not cryptographic erasure: key names and value hashes remain.
        """
        idem = _idempotency(idempotency)
        if idem is not None:
            if purge:
                raise ValueError("invalid_request")  # fail loudly: the control plane never sends this
            replay = await self._idempotent_replay(await self.get_plane(project_id), idem, key, "forget")
            if replay is not None:
                return replay
        reason, warnings = _scrub_reason(reason)
        who, labels, label_warnings = _forgiving_write_labels(trace, source, session_id)
        warnings = [*warnings, *label_warnings]
        normalized = self.normalize_project_id(project_id)
        plane = await self.get_plane(normalized)
        if not plane.backend:
            raise ValueError("invalid_request")
        if purge and plane.enable_audit and plane.audit and not (
            hasattr(plane.audit, "purge_key") and hasattr(plane.audit, "has_purgeable_rows")
        ):
            # Refuse before anything changes rather than report a purge the audit trail did not do.
            raise ValueError("purge_unsupported")
        if purge and hasattr(plane.backend, "tombstone_trace_key"):
            if getattr(plane.backend, "trace_pepper_mismatch", False):
                # The stored digests were made with another pepper: a purge would find no row and report success.
                raise ValueError("trace_pepper_mismatch")
            if getattr(plane.backend, "trace_salt", None) is None:
                # No pepper, so the trace log cannot be tombstoned: refuse before anything changes rather than
                # leave key names in trace rows (or write them anywhere raw).
                raise ValueError("trace_pepper_unavailable")
            if any(getattr(plane.backend, name, None) is None for name in LEDGER_METHODS):
                # Without the durable ledger a purge cannot be made safe for rows in flight: refuse up front.
                raise ValueError("purge_unsupported")

        # Read every snapshot before changing anything, so an unreadable one stops the purge up front.
        snapshot_files = self._snapshot_files(normalized, strict=True) if purge else []
        existing = await plane.backend.load(key)
        if existing is None and not purge:
            raise ValueError("memory_not_found")
        if existing is not None:
            self._assert_expected_version(existing.to_dict(), expected_version)
        if existing is None and not (
            (plane.enable_audit and plane.audit and plane.audit.has_purgeable_rows(key))
            or any(key in _snapshot_entries(payload) for _, payload in snapshot_files)
            or await self._trace_knows_key(plane, key)
            # A purge cut short after the audit step left ledger payloads or write requests: it can be finished.
            or await self._has_unpurged_events(plane, key)
        ):
            # Decided read-only, before the ledger is touched: nothing left to purge, no trace row names the key and the
            # ledger never saw it, so it is really unknown and the permanent ledger does not grow.
            raise ValueError("memory_not_found")
        # The ledger first: from here on every writer scrubs the key's name in the rows it stores, whatever happens next (no
        # stored row is rewritten before the purge commits). The whole
        # sequence below runs under the project's mutation exclusion, so no other writer can create the key again until
        # this call has returned or raised, and the background sweep cannot finish the ledger row meanwhile.
        mark = None
        prepared = None
        removed = False
        claimed = False
        response: dict[str, Any] = {}
        try:
            # Inside the try: an error or a cancellation after the ledger row was written but before the mark came back
            # still reaches the settle below. `prepared` (the row as it was, and the `purged_at` this call writes) is
            # known before anything is written, so the settle can tell this call's row from another purge's.
            prepared = await self.trace_recorder.prepare_purge(plane.backend, key) if purge else None
            mark = await self.trace_recorder.mark_purge(plane.backend, key, prepared=prepared) if prepared is not None else None
            # The purge's own event is stamped with the ledger row's `purged_at` (the store's clock, one host's, whatever
            # happens to the key after the call): `mark_trace_rewritten` never stamps `rewritten_at` below it, so the event
            # is older than the first write's stamp even when that write comes from a worker whose clock is behind.
            purge_at = mark.purged_at if mark is not None else time.time()
            if existing is not None:
                if idem is not None:
                    await self._claim_write(plane, idem, key, "forget")
                    claimed = True
                removed = await plane.forget(key)
                if plane.enable_audit and plane.audit:
                    # A second, value-free entry so the reason is auditable without
                    # duplicating the memory payload.
                    plane.audit.log(
                        OpType.FORGET,
                        key,
                        metadata={
                            "reason": reason,
                            "origin": "bilinc_cloud",
                            "deleted": bool(removed),
                            **_provenance(labels),
                        },
                    )

            response = {
                "success": bool(removed) or purge,
                "key": key,
                "removed": bool(removed),
                "reason_recorded": True,
            }
            if purge:
                response["purged"] = await self._purge_key(plane, key, reason, snapshot_files)
        except BaseException:
            if purge:
                await self._settle_failed_purge(plane, key, mark, prepared)
            raise
        if mark is not None:
            # The key is removed and its history purged: commit the ledger row, which is what lets a stored trace row be
            # rewritten. Raises `trace_cleanup_incomplete` (the data is gone; the row stays pending; a retry commits it).
            await self.trace_recorder.commit_purge(plane.backend, mark)
        purge_event_id = None
        if removed or purge:
            # One event per call: a purge supersedes the plain forget it contains.
            purge_event_id = self._record_write_event(
                plane,
                op="purge" if purge else "forget",
                key=key,
                version=entry_version(existing.to_dict()) if existing is not None else None,
                who=who,
                labels=labels,
                at=purge_at if purge else None,
            )
        if purge:
            # Land the queue, then tombstone what is stored (raises `trace_cleanup_incomplete` unless both finished).
            # The purge's own write event was stored already tombstoned (the ledger has the key), so it is counted
            # with the rows the tombstone rewrote, and only when the store really has it (a full queue or a refused
            # insert drops it).
            trace_rows = await self.trace_recorder.finish_purge(plane.backend, key, timeout=TRACE_DRAIN_TIMEOUT)
            stored = await self._trace_event_stored(plane, purge_event_id)
            response["purged"]["trace_events"] = trace_rows + (1 if stored else 0)
        if warnings:
            response["warnings"] = warnings
        response["state_version"] = state_version(plane)
        if claimed:
            await self._store_write_result(plane, idem, key, response)
        return response

    @staticmethod
    async def _has_unpurged_events(plane: Any, key: str) -> bool:
        """Whether the store still holds ledger payloads or idempotent write requests of the key (a purge left unfinished)."""
        lookup = getattr(getattr(plane, "backend", None), "has_unpurged_memory_events", None)
        return bool(await lookup(key)) if lookup is not None else False

    @staticmethod
    async def _trace_knows_key(plane: Any, key: str) -> bool:
        """Whether the trace log still has evidence of the key (read-only; False on a store without a trace log).

        A stored row that names it, or its purge-ledger row in any state: a purge whose tombstone has been finished
        (by the background sweep, say) leaves no row naming the key, and a retry of the 503 must still succeed.
        """
        backend = getattr(plane, "backend", None)
        lookup = getattr(backend, "has_trace_key", None)
        if lookup is not None and await lookup(key):
            return True
        ledger_rows = getattr(backend, "trace_purge_rows", None)
        salt = getattr(backend, "trace_salt", None)
        if ledger_rows is None or not isinstance(salt, bytes):
            return False
        return bool(await ledger_rows(digests=[key_digest(salt, key)]))

    @staticmethod
    async def _trace_event_stored(plane: Any, event_id: str | None) -> bool:
        """Whether the trace event with this id is in the store now. A store that cannot be asked counts it as stored
        (it was queued and the drain finished); a failed look never fails a purge that already removed the data."""
        if event_id is None:
            return False
        lookup = getattr(getattr(plane, "backend", None), "list_trace_events", None)
        if lookup is None:
            return True
        try:
            return bool(await lookup(ids=[event_id]))
        except Exception as error:
            logger.warning("purge trace event could not be looked up (%s)", type(error).__name__)
            return True

    async def _settle_failed_purge(self, plane: Any, key: str, mark: Any, prepared: Any = None) -> None:
        """A purge failed. `prepared` is what the runtime decided before the mark (the previous ledger row, this call's `purged_at`).

        No mark (it raised or was cancelled, outcome unknown): `_settle_unmarked_purge` restores the previous row, but only
        if the row now present is this call's own. With a mark, under the mutation exclusion the key's presence is authoritative:

        - The key is alive: nothing was removed (the removal comes first and is all or nothing), so it was never purged.
          The ledger row goes back exactly as it was (or is removed when there was none). The row was only pending
          meanwhile, so no seal, sweep or `finish_purge` rewrote the history of this key, which stays intact; only rows
          inserted during the failed attempt may stay scrubbed (names hidden, never shown).
        - The key is absent: the purge stays in force and its ledger row is kept PENDING (it is committed only when the
          removal and the history purge both succeeded). A retry of the purge, which is retryable, commits it and
          tombstones; the sweep does not, because the ledger holds no key name to check for presence. Until then the
          name stays scrubbed from new trace rows (a write of the key stamps it again), and stored rows keep it.

        Nothing can create the key between the failure and this look: the exclusion is held until the call returns.
        Best effort (never masks the purge's own error).
        """
        try:
            # A failed removal on SQLite can leave a transaction open on the shared connection, which the ledger write
            # below would commit: drop it first (the removal is all or nothing, and it did not finish).
            discard = getattr(plane.backend, "discard_open_transaction", None)
            if discard is not None:
                discard()
            if mark is not None:
                if await plane.backend.load(key) is not None:
                    await self.trace_recorder.restore_purge(plane.backend, mark)
            elif prepared is not None:
                await self._settle_unmarked_purge(plane, prepared)
        except Exception as error:
            logger.warning("trace purge ledger could not be reconciled after a failed purge (%s)", type(error).__name__)

    async def _settle_unmarked_purge(self, plane: Any, prepared: Any) -> None:
        """`mark_purge` raised or was cancelled, so there is no mark: it may or may not have written its ledger row.

        `prepared` is what the runtime decided before writing: the ledger row as it was (`previous`, None when there was
        none) and the `purged_at` this call writes. The row now present for the key's digest is this call's only if its
        `purged_at` is that value; then it is put back exactly as it was (every column, `committed_at`, `rewritten_at`
        and `cleaned_at` included) or deleted when there was none. Any other row (an earlier purge's pending row, a
        committed one the mark did not reach, a purge another worker recorded since) is left untouched. The mark comes
        before the removal, so nothing of the key was removed by this call, whether the key is alive or not.
        """
        backend = plane.backend
        read, restore = getattr(backend, "trace_purge_rows", None), getattr(backend, "restore_trace_purged", None)
        if read is None or restore is None:
            return
        rows = await read(digests=[prepared.digest])
        if not rows or float(rows[0]["purged_at"]) != prepared.purged_at:
            return
        await restore(prepared.digest, prepared.previous, prepared.purged_at)

    def _snapshot_files(self, project_id: str, *, strict: bool = False) -> list[tuple[Path, dict[str, Any]]]:
        """Load the project's snapshot files.

        Lenient mode skips unreadable files. Strict mode (used before a purge
        changes anything) refuses with ``purge_blocked`` instead, because a
        file that cannot be read cannot be scrubbed and the purge would be
        reported complete while the value is still on disk.
        """
        directory = self.snapshot_dir(project_id)
        if not directory.exists():
            return []
        files = []
        for path in sorted(directory.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                if strict:
                    raise ValueError("purge_blocked")
                continue
            snapshot = payload.get("snapshot", {}) if isinstance(payload, dict) else None
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("entries", {}), dict):
                if strict:
                    raise ValueError("purge_blocked")
                continue
            files.append((path, payload))
        return files

    async def _purge_key(
        self,
        plane: StatePlane,
        key: str,
        reason: str,
        snapshot_files: list[tuple[Path, dict[str, Any]]],
    ) -> dict[str, int]:
        """Remove one key's values from the audit trail, event ledger, write requests, snapshots and entity index.

        The in-process revision log goes first: it only touches memory and cannot fail, so it is
        clean even if a later step raises. The capture rows that name the key go next: if that step
        fails, the audit rows are still purgeable, so the forget gate admits a retry (after the audit
        purge it would answer ``memory_not_found`` and leave them behind). A failure there is not
        swallowed.
        """
        from bilinc.adaptive.agm_engine import redact_operation_log

        if plane.agm_engine is not None:
            redact_operation_log(plane.agm_engine, key)
        purge_capture = getattr(plane.backend, "purge_eval_candidates", None)
        if purge_capture is not None:
            await purge_capture(key)
        audit_rows = 0
        if plane.enable_audit and plane.audit:
            audit_rows = plane.audit.purge_key(key, metadata={"reason": reason, "origin": "bilinc_cloud"})
        events = 0
        purge_events = getattr(plane.backend, "purge_memory_event_payloads", None)
        if purge_events is not None:
            events = await purge_events(key)
        # The idempotent write requests of the key: its name and the stored responses go in the same step as the ledger
        # payloads, so a repeat of such an id after the purge answers `write_outcome_unknown` and names no key.
        purge_requests = getattr(plane.backend, "purge_write_requests", None)
        if purge_requests is not None:
            await purge_requests(key)
        # What the key said about a subject, and people's answers about it: a forget leaves the answers for a rollback.
        purge_statements = getattr(plane.backend, "purge_statements", None)
        if purge_statements is not None:
            await purge_statements(key)
        delete_mentions = getattr(plane.backend, "delete_entity_mentions_for_memory_key", None)
        if delete_mentions is not None:
            await delete_mentions(key)
        # SQLite compacts here (secure_delete, FTS merge, WAL truncate). PostgresBackend has no such method on
        # purpose: Postgres has no secure delete, a vacuum inside a purge would stall the request, and none of
        # it would reach the write-ahead log or the backups. What a Postgres purge leaves is stated in
        # docs/security.md; the operator's opt-in tool is described in the docstring of scripts/vacuum_pg_tenants.py.
        compact_index = getattr(plane.backend, "compact_search_index", None)
        if compact_index is not None:
            await compact_index()
        snapshots = 0
        for path, payload in snapshot_files:
            entries = payload.get("snapshot", {}).get("entries")
            if not isinstance(entries, dict) or key not in entries:
                continue
            del entries[key]
            payload["snapshot"]["total_entries"] = len(entries)
            payload["total_entries"] = len(entries)
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(payload, sort_keys=True, default=str), encoding="utf-8")
            os.replace(temporary, path)
            snapshots += 1
        return {"audit_rows": audit_rows, "events": events, "snapshots": snapshots}

    @_leased_plane
    @_serialized_project_mutation(cross_process=False)
    async def purge_project(self, project_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Delete everything the runtime holds for a project: its schema or database, snapshots and files.

        Irreversible, so it refuses unless ``BILINC_PURGE_ENABLED`` is on; a
        dry run only reports what would be removed. Purging a project that is
        already gone succeeds with nothing removed.
        """
        normalized = self.normalize_project_id(project_id)
        if not dry_run and os.getenv("BILINC_PURGE_ENABLED", "").strip().lower() not in {"1", "true", "on", "yes"}:
            raise ValueError("purge_disabled")
        if not dry_run:
            await self._await_closing(normalized)  # never delete under a connection that is still closing
        directory = self.project_dir(normalized)
        snapshot_count = len(list(self.snapshot_dir(normalized).glob("*.json"))) if self.snapshot_dir(normalized).exists() else 0
        postgres = os.getenv("BILINC_STORAGE_BACKEND", "sqlite").lower() == "postgres"
        schema = project_schema(normalized) if postgres else None
        schema_exists = False
        if schema:
            import asyncpg

            conn = await asyncpg.connect(dsn=os.environ["BILINC_POSTGRES_DSN"])
            try:
                schema_exists = bool(
                    await conn.fetchval("SELECT 1 FROM information_schema.schemata WHERE schema_name = $1", schema)
                )
                if schema_exists and not dry_run:
                    await self._drop_schema_exclusively(conn, normalized, schema)
            finally:
                await conn.close()
        receipt = {
            "project_id": normalized,
            "dry_run": dry_run,
            "schema": schema_exists,
            "files": directory.exists(),
            "snapshots": snapshot_count,
        }
        if not dry_run:
            await self._evict_plane(normalized)
            if directory.exists():
                shutil.rmtree(directory)
            self.trace_pepper_mismatch_projects.discard(normalized)  # the mismatched store is gone
            receipt["purged"] = True
        return receipt

    async def _drop_schema_exclusively(self, conn: Any, normalized: str, schema: str) -> None:
        """Drop a project's schema while holding its cross-process mutation lock, so no other worker is mid-mutation.

        `conn` is a plain connection (no tenant search path, no plane): the advisory lock key is computed from the
        schema NAME passed as `$1` (`postgres_chain_lock.PROJECT_MUTATION_LOCK_KEY_SQL`), the same expression the
        normal guard (`PostgresBackend.project_mutation_guard`) uses with its backend's schema, so both sides take the
        same lock. The wait for it is bounded by `PROJECT_MUTATION_LOCK_TIMEOUT` (a mutation in another worker has
        to finish first; its own wait for us is bounded the same way) and the `DROP SCHEMA` by `PROJECT_DROP_LOCK_TIMEOUT`
        (it needs a lock on every table, and an idle-in-transaction reader would hold it up forever otherwise); either
        timing out raises the retryable `audit_store_unavailable` and drops nothing. The local plane is evicted only
        once the lock is held, so this process's in-flight work is finished first too. The lock is session-level and
        ends with the connection, which the caller closes right after.

        Not fixed here: another worker that still caches a plane for the dropped project keeps a stale one, and
        nothing evicts it across processes. Its statements fail on the missing tables only while the schema is gone;
        schema and tables are created only when a plane is opened (`PostgresBackend.init`, the audit trail's `init`),
        so a project opened again after its purge, by any worker, is a new, empty one, and a stale plane elsewhere then
        works against it with its old in-memory state. The operational rule (docs/security.md): recycle the other
        workers, or do not reuse the project id, after a whole-project purge.
        """
        import asyncpg

        try:
            await conn.execute("SELECT set_config('lock_timeout', $1, false)", postgres_chain_lock.PROJECT_MUTATION_LOCK_TIMEOUT)
            await conn.execute(postgres_chain_lock.project_mutation_lock_sql(wait=True), schema)
        except asyncpg.exceptions.LockNotAvailableError as error:
            raise ValueError("audit_store_unavailable") from error
        try:
            await self._evict_plane(normalized)
            await self._await_closing(normalized)
            await conn.execute("SELECT set_config('lock_timeout', $1, false)", postgres_chain_lock.PROJECT_DROP_LOCK_TIMEOUT)
            try:
                await conn.execute(f"DROP SCHEMA IF EXISTS {quoted(schema)} CASCADE")
            except asyncpg.exceptions.LockNotAvailableError as error:
                raise ValueError("audit_store_unavailable") from error
        finally:
            with contextlib.suppress(Exception):
                await conn.execute(postgres_chain_lock.project_mutation_unlock_sql(), schema)

    async def _evict_plane(self, project_id: str) -> None:
        self._last_used.pop(project_id, None)
        plane = self._planes.pop(project_id, None)
        if plane is not None:
            await self._close_plane(plane)

    @staticmethod
    def _assert_expected_version(entry_state: dict[str, Any], expected: str | None) -> None:
        if expected and entry_version(entry_state) != expected:
            raise ValueError("version_conflict")

    @_leased_plane
    @_serialized_project_mutation
    async def create_snapshot(
        self,
        project_id: str,
        *,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ProjectSnapshot:
        label, label_warnings = _scrub_reason(label, "label")
        metadata, metadata_warnings = _scrub_reason(metadata, "metadata")
        normalized = self.normalize_project_id(project_id)
        plane = await self.get_plane(normalized)
        snapshot = await plane.snapshot()
        snapshot_id = new_snapshot_id()
        payload = {
            "id": snapshot_id,
            "created_at": snapshot["timestamp"],
            "total_entries": snapshot["total_entries"],
            "by_type": snapshot["by_type"],
            "root_hash": snapshot["root_hash"],
            "label": label,
            "metadata": dict(metadata) if isinstance(metadata, dict) else {},
            "snapshot": snapshot,
        }

        directory = self.snapshot_dir(normalized)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{snapshot_id}.json"
        path.write_text(
            json.dumps(payload, sort_keys=True, default=str),
            encoding="utf-8",
        )
        self._write_snapshot_summary(path, payload)
        created = self._snapshot_from_payload(payload)
        warnings = label_warnings + metadata_warnings
        return dataclasses.replace(created, warnings=warnings) if warnings else created

    async def list_snapshots(self, project_id: str, *, limit: int = 20) -> list[ProjectSnapshot]:
        directory = self.snapshot_dir(project_id)
        if not directory.exists():
            return []

        snapshots: list[ProjectSnapshot] = []
        for path in directory.glob("*.json"):
            try:
                snapshots.append(self._snapshot_from_payload(self._snapshot_summary(path)))
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                # A corrupted or half-written checkpoint must not break listing.
                continue

        # Sort on recorded creation time, not filename: identifiers changed from
        # timestamp-derived to random, and both forms must stay listable.
        snapshots.sort(key=lambda snapshot: snapshot.created_at, reverse=True)
        return snapshots[: max(1, int(limit))]

    async def load_snapshot(self, project_id: str, snapshot_id: str) -> dict[str, Any]:
        """Load a stored snapshot payload for the given project.

        A snapshot identifier belonging to another project simply does not
        exist under this project's directory, so cross-tenant probing is
        indistinguishable from asking for something that never existed.
        """
        normalized = self.normalize_project_id(project_id)
        path = self.snapshot_dir(normalized) / f"{normalize_snapshot_id(snapshot_id)}.json"
        if not path.exists():
            raise ValueError("snapshot_not_found")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("snapshot_unreadable") from exc
        if not isinstance(payload, dict) or "snapshot" not in payload:
            raise ValueError("snapshot_unreadable")
        return payload

    @_leased_plane
    async def diff(
        self,
        project_id: str,
        *,
        from_snapshot_id: str,
        to_snapshot_id: str | None = None,
        include_values: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Compare a snapshot against another snapshot or against current state.

        Read-only, and values are redacted unless explicitly requested, so an
        operator can decide whether to restore a checkpoint without the diff
        itself becoming a bulk export of the project's memory.
        """
        normalized = self.normalize_project_id(project_id)
        source = await self.load_snapshot(normalized, from_snapshot_id)
        from_entries = _normalized_entries(_snapshot_entries(source))

        if to_snapshot_id is None:
            plane = await self.get_plane(normalized)
            to_entries = await plane._persistent_state()
            to_root = fresh_state_version(plane)
            target_label = "current"
        else:
            target = await self.load_snapshot(normalized, to_snapshot_id)
            to_entries = _normalized_entries(_snapshot_entries(target))
            to_root = target.get("root_hash")
            target_label = "snapshot"

        from_keys = set(from_entries)
        to_keys = set(to_entries)
        added = sorted(to_keys - from_keys)
        removed = sorted(from_keys - to_keys)
        modified = sorted(
            key for key in from_keys & to_keys if from_entries[key] != to_entries[key]
        )

        bound = max(1, int(limit))
        truncated = any(len(group) > bound for group in (added, removed, modified))

        result = {
            "from_snapshot_id": normalize_snapshot_id(from_snapshot_id),
            "to_snapshot_id": normalize_snapshot_id(to_snapshot_id) if to_snapshot_id else None,
            "target": target_label,
            "from_root_hash": source.get("root_hash"),
            "to_root_hash": to_root,
            "counts": {"added": len(added), "modified": len(modified), "removed": len(removed)},
            "added": [
                _diff_record(key, None, to_entries[key], include_values) for key in added[:bound]
            ],
            "modified": [
                _diff_record(key, from_entries[key], to_entries[key], include_values)
                for key in modified[:bound]
            ],
            "removed": [
                _diff_record(key, from_entries[key], None, include_values) for key in removed[:bound]
            ],
            "values_included": bool(include_values),
            "truncated": truncated,
        }

        if include_values and len(json.dumps(result, default=str)) > MAX_DIFF_RESPONSE_BYTES:
            raise ValueError("response_too_large")
        return result

    @_leased_plane
    async def rollback_preview(
        self,
        project_id: str,
        *,
        snapshot_id: str,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Describe what restoring ``snapshot_id`` would do, without doing it.

        The returned ``current_root_hash`` is what the control plane binds its
        confirmation token to, so an execute issued after the project moved on
        can be refused rather than silently destroying newer state.
        """
        normalized = self.normalize_project_id(project_id)
        payload = await self.load_snapshot(normalized, snapshot_id)
        target_state = _normalized_entries(_snapshot_entries(payload))

        plane = await self.get_plane(normalized)
        # The head first, the state after it: a write landing in between makes the bound root older than the
        # state, so an execute confirmed against this preview is refused instead of passing.
        current_root = fresh_state_version(plane)
        current_state = await plane._persistent_state()

        create = sorted(set(target_state) - set(current_state))
        remove = sorted(set(current_state) - set(target_state))
        update = sorted(
            key
            for key in set(target_state) & set(current_state)
            if target_state[key] != current_state[key]
        )
        bound = max(1, int(limit))

        return {
            "snapshot_id": normalize_snapshot_id(snapshot_id),
            "current_root_hash": current_root,
            "target_root_hash": payload.get("root_hash"),
            "counts": {"create": len(create), "update": len(update), "remove": len(remove)},
            # Keys only. A preview must not stream back what is about to change.
            "create_keys": create[:bound],
            "update_keys": update[:bound],
            "remove_keys": remove[:bound],
            "truncated": any(len(group) > bound for group in (create, update, remove)),
            "destructive": True,
        }

    @_leased_plane
    @_serialized_project_mutation
    async def rollback_execute(
        self,
        project_id: str,
        *,
        snapshot_id: str,
        reason: str,
        expected_current_root: str | None,
    ) -> dict[str, Any]:
        """Restore the project to a stored snapshot. Destructive.

        Restores from the snapshot's own recorded entries rather than replaying
        the audit trail to a timestamp: the stored checkpoint is the artifact
        the operator previewed and approved.
        """
        reason, warnings = _scrub_reason(reason)
        normalized = self.normalize_project_id(project_id)
        payload = await self.load_snapshot(normalized, snapshot_id)
        target_state = _normalized_entries(_snapshot_entries(payload))

        plane = await self.get_plane(normalized)
        if not plane.backend:
            raise ValueError("invalid_request")

        current_root = fresh_state_version(plane)
        if expected_current_root is not None and current_root != expected_current_root:
            raise ValueError("state_changed_since_preview")

        current_state = await plane._persistent_state()
        created: list[str] = []
        updated: list[str] = []
        deleted: list[str] = []

        # Every key the rollback will create or update is stamped in the purge ledger BEFORE anything changes: a key
        # that comes back is written again like any other (its new trace rows must keep their name), and a refused
        # stamp (the retryable `audit_store_unavailable`) must leave the project untouched, so the same preview can be
        # executed again.
        to_restore: list[tuple[str, Any, Any]] = []
        for key, target_entry_state in sorted(target_state.items()):
            existing = await plane.backend.load(key)
            if existing and existing.to_dict() == target_entry_state:
                continue
            to_restore.append((key, target_entry_state, existing))
        for key, _, _ in to_restore:
            await self._stamp_trace_before_write(plane, key)

        for key in sorted(set(current_state) - set(target_state)):
            existing = await plane.backend.load(key)
            await plane.backend.delete(key)
            plane.working_memory.remove(key)
            plane._sync_cached_state(key, None)
            if plane.enable_audit and plane.audit:
                plane.audit.log(
                    OpType.DELETE,
                    key,
                    before_value=existing.to_dict() if existing else current_state[key],
                    metadata={"rollback": True, "snapshot_id": snapshot_id, "reason": reason},
                )
            deleted.append(key)

        for key, target_entry_state, existing in to_restore:  # read once above, under the same mutation lock
            restored = plane._coerce_audit_state_entry(key, target_entry_state)
            # Stamped above, before the first change (a rollback that fails part way leaves stamps, never unstamped
            # restored keys).
            plane.doubt_statements(key)  # until its rows are rebuilt below: a rollback can fail part way
            await plane._restore_backend_entry(restored)
            if hasattr(plane.backend, "delete_claims_for_memory_key"):
                await plane.backend.delete_claims_for_memory_key(key)
            await plane._project_claims_for_entry(restored)
            await plane._project_entities_for_entry(restored)  # replaces the mentions itself
            plane.working_memory.remove(key)
            # A rolled-back key must not revise against the belief it had before the rollback.
            plane._sync_cached_state(key, restored)

            if plane.enable_audit and plane.audit:
                plane.audit.log(
                    OpType.UPDATE if existing else OpType.CREATE,
                    key,
                    before_value=existing.to_dict() if existing else None,
                    after_value=target_entry_state,
                    metadata={"rollback": True, "snapshot_id": snapshot_id, "reason": reason},
                )
            (updated if existing else created).append(key)

        if plane.enable_audit and plane.audit:
            plane.audit.log(
                OpType.ROLLBACK,
                "__system",
                metadata={
                    "snapshot_id": snapshot_id,
                    "reason": reason,
                    "origin": "bilinc_cloud",
                    "counts": {
                        "created": len(created),
                        "updated": len(updated),
                        "deleted": len(deleted),
                    },
                },
            )

        # Counts only: a rollback response must never carry restored or
        # deleted values back to the caller.
        response = {
            "success": True,
            "snapshot_id": normalize_snapshot_id(snapshot_id),
            "counts": {"created": len(created), "updated": len(updated), "deleted": len(deleted)},
            "previous_root_hash": current_root,
            "state_version": state_version(plane),
            "reason_recorded": True,
        }
        if warnings:
            response["warnings"] = warnings
        return response

    async def close(self) -> None:
        await self.trace_recorder.close()  # pending trace writes land before the planes close
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reaper_task = None
        if self._indexer_task is not None:
            self._indexer_task.cancel()
            try:
                await self._indexer_task
            except (asyncio.CancelledError, Exception):
                pass
            self._indexer_task = None
        await self._await_closing()
        for plane in list(self._planes.values()):
            await self._close_plane(plane)
        self._planes.clear()
        self._inflight.clear()
        self._last_used.clear()
        self._mutation_locks.clear()

    #: Listing needs only each checkpoint's header, but a checkpoint file holds every memory, so
    #: listing used to parse megabytes per checkpoint. The header is kept beside it in ``index/``.
    SNAPSHOT_SUMMARY_DIR = "index"

    @classmethod
    def _snapshot_summary_path(cls, path: Path) -> Path:
        return path.parent / cls.SNAPSHOT_SUMMARY_DIR / path.name

    @classmethod
    def _write_snapshot_summary(cls, path: Path, payload: dict[str, Any]) -> None:
        """Best effort: a missing or stale summary is rebuilt from the full file on the next listing."""
        summary = {key: value for key, value in payload.items() if key != "snapshot"}
        target = cls._snapshot_summary_path(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(".tmp")
            temporary.write_text(json.dumps(summary, sort_keys=True, default=str), encoding="utf-8")
            temporary.replace(target)
        except OSError:
            logger.warning("Could not write checkpoint summary %s", target.name)

    @classmethod
    def _snapshot_summary(cls, path: Path) -> dict[str, Any]:
        """The checkpoint's header, from its summary when that is at least as new as the file."""
        summary_path = cls._snapshot_summary_path(path)
        try:
            if summary_path.stat().st_mtime >= path.stat().st_mtime:
                return json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
        payload = json.loads(path.read_text(encoding="utf-8"))
        cls._write_snapshot_summary(path, payload)
        return {key: value for key, value in payload.items() if key != "snapshot"}

    @staticmethod
    def _snapshot_from_payload(payload: dict[str, Any]) -> ProjectSnapshot:
        metadata = payload.get("metadata")
        return ProjectSnapshot(
            id=str(payload["id"]),
            created_at=float(payload["created_at"]),
            total_entries=int(payload["total_entries"]),
            by_type={str(key): int(value) for key, value in dict(payload["by_type"]).items()},
            root_hash=str(payload["root_hash"]) if payload.get("root_hash") is not None else None,
            label=str(payload["label"]) if payload.get("label") else None,
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
        )
