"""Trace events (recall, write, bind, tool_event): ids, canonical hashes and seal batches.

Pure functions, no I/O. Rows hold key names, versions, scores and keyed hashes (`keyed`: HMAC under the
project salt, for queries, actors and connections); never memory values, and never query text (that needs the workspace "trace detail" setting, which M1 does not have).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import time
from typing import Any, Iterable, Optional

TRUST_SERVER = "server_observed"
TRUST_CLIENT = "client_reported"

_PREFIXES = {"recall": "rcl", "write": "wrt", "bind": "bnd", "tool_event": "tev"}
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

#: Columns the event hash commits to. `event_hash` and `sealed_by` are excluded on purpose:
#: the first is the result, the second is set later by the seal.
HASHED_FIELDS = (
    "id",
    "kind",
    "trust",
    "at",
    "received_at",
    "actor_id_hash",
    "connection",
    "source",
    "session_id",
    "prompt_id",
    "tool_use_id",
    "ref_id",
    "payload",
)


def _ulid(now: Optional[float] = None) -> str:
    millis = int((time.time() if now is None else now) * 1000)
    value = (millis << 80) | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def new_trace_id(kind: str, now: Optional[float] = None) -> str:
    prefix = _PREFIXES.get(kind)
    if prefix is None:
        raise ValueError("invalid_trace_kind")
    return f"{prefix}_{_ulid(now)}"


def keyed(salt: bytes, value: Any) -> str:
    """`HMAC-SHA256(salt, value)` as hex: how every identifier a trace row stores is made project-private.

    Query text, the actor hash and the connection id all go through this one function, so equal inputs in two
    projects never produce equal stored values, and anything that later has to compare against a stored value
    (the M3 bind check) must derive it here with the same project salt.
    """
    return hmac.new(salt, str(value).encode("utf-8"), hashlib.sha256).hexdigest()


def query_hash(salt: bytes, query: str) -> str:
    """Keyed hash of a recall query (trimmed); the text itself is never stored."""
    return keyed(salt, str(query).strip())


def _keyed_or_none(salt: bytes, value: Any) -> Optional[str]:
    return keyed(salt, value) if value else None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


TOMBSTONE_PREFIX = "purged:"
_ABSENT = object()


#: Env var holding the server pepper: 64 or more hex characters (>= 32 bytes), e.g. `openssl rand -hex 32`.
PEPPER_ENV = "BILINC_TRACE_PEPPER"
PEPPER_MIN_BYTES = 32


def trace_pepper() -> Optional[bytes]:
    """The server pepper from `BILINC_TRACE_PEPPER` (hex, at least 32 bytes), or None when unset or malformed.

    None means trace digests cannot be made: callers fail closed (no trace rows, no purge) instead of falling
    back to anything stored next to the data.
    """
    raw = os.environ.get(PEPPER_ENV, "").strip()
    if len(raw) < PEPPER_MIN_BYTES * 2 or len(raw) % 2:
        return None
    try:
        return bytes.fromhex(raw)
    except ValueError:
        return None


def derive_trace_salt(pepper: bytes, scope: str) -> bytes:
    """`HMAC-SHA256(pepper, "bilinc-trace-salt:" + scope)`: the per-project salt for key commitments.

    `scope` is the project's tenant schema (or an equivalent stable project id). Nothing here is ever stored in
    the project's data, so a backup or a dump of one tenant cannot be used to test guessed key names.
    """
    return hmac.new(pepper, b"bilinc-trace-salt:" + str(scope).encode("utf-8"), hashlib.sha256).digest()


#: Name of the one `trace_meta` row that holds the pepper fingerprint.
PEPPER_CHECK_NAME = "pepper_check"


def pepper_fingerprint(salt: bytes) -> str:
    """`HMAC-SHA256(salt, "bilinc-trace-pepper-check:v1")` as hex: stored once per store to notice a rotated or wrong pepper.

    `salt` is the store's own derived trace salt (`derive_trace_salt(pepper, scope)`), so the fingerprint commits to the
    pepper AND to the store's scope (tenant schema, or the database path): a store that was copied to another schema or
    path no longer matches, even with the right pepper, because every digest in it was made under the old scope's salt.
    A one-way commitment: neither the pepper nor the salt can be recovered from it, and it says nothing about key names.
    """
    return hmac.new(salt, b"bilinc-trace-pepper-check:v1", hashlib.sha256).hexdigest()


def pepper_verdict(
    *, stored: Optional[str], current: str, row_matches: Optional[bool], has_rows: bool
) -> tuple[bool, bool]:
    """Whether the current pepper (and scope) is the store's, and whether the fingerprint must now be written: `(ok, write)`.

    - A stored fingerprint must equal the current one, else it is a mismatch. Where a stored digest row can be
      recomputed (`row_matches`, see `stored_digest_matches_salt`) it must match as well: `False` is a mismatch even
      with an equal fingerprint. Nothing is written.
    - No fingerprint stored: a store that already has trace rows (events or purge-ledger rows) cannot be shown to
      match, so it fails closed (`has_rows`; no production store is in this state, a development store is recreated).
      A store with neither is fresh: ok, and the fingerprint is written.
    """
    if stored is not None:
        if not hmac.compare_digest(stored, current):
            return False, False
        return row_matches is not False, False
    if has_rows:
        return False, False
    return True, True


def key_digest(salt: bytes, key: str) -> str:
    """`HMAC-SHA256(salt, key)` as hex: what the event hash commits to instead of a key name.

    Without the salt a stored digest cannot be tested against a guessed key.
    """
    return hmac.new(salt, str(key).encode("utf-8"), hashlib.sha256).hexdigest()


def tombstone_marker(salt: bytes, key: str) -> str:
    """What replaces a purged key's name in a trace row: `purged:` plus the key's commitment digest."""
    return TOMBSTONE_PREFIX + key_digest(salt, key)


def _key_commitment(salt: bytes, key: Any, flag: Any) -> str:
    """The hashed form of one key slot, the same before and after a purge.

    A raw key (no `purged` flag) is committed as its digest. A tombstoned slot (`purged: true` and
    `purged:<digest>` as the key) carries the digest already. Any other combination is a forgery and
    gets a form no honest row can produce, so the row's hash stops matching.
    """
    if flag is _ABSENT:
        return "d:" + key_digest(salt, key) if isinstance(key, str) else "invalid:" + repr(key)
    if flag is True and isinstance(key, str) and key.startswith(TOMBSTONE_PREFIX):
        return "d:" + key[len(TOMBSTONE_PREFIX) :]
    return "invalid:" + repr((key, flag))


def _committed_payload(payload: Any, salt: bytes) -> Any:
    """The payload as the event hash sees it: key names replaced by their commitments, `purged` flags dropped."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    if "key" in out or "purged" in out:
        out["key"] = _key_commitment(salt, out.get("key"), out.pop("purged", _ABSENT))
    results = out.get("results")
    if isinstance(results, list):
        rows = []
        for item in results:
            if isinstance(item, dict) and ("key" in item or "purged" in item):
                item = dict(item)
                item["key"] = _key_commitment(salt, item.get("key"), item.pop("purged", _ABSENT))
            rows.append(item)
        out["results"] = rows
    return out


def _committed_ref_id(row: dict[str, Any], salt: bytes) -> Any:
    """A write event's `ref_id` is `key@version` (or the marker once purged): committed through the same digest."""
    ref_id = row.get("ref_id")
    payload = row.get("payload")
    if row.get("kind") != "write" or not isinstance(payload, dict) or not isinstance(payload.get("key"), str):
        return ref_id
    version = payload.get("entry_version")
    suffix = f"@{version}" if version else ""
    key = payload["key"]
    tombstoned = payload.get("purged") is True
    expected = key if tombstoned else key + suffix
    if ref_id == expected:
        return "k:" + _key_commitment(salt, key, payload.get("purged", _ABSENT)) + suffix
    return "raw:" + str(ref_id)


def canonical_event_hash(row: dict[str, Any], salt: bytes) -> str:
    """Hash of a trace row, committing to key names only through `HMAC(salt, key)`.

    A tombstoned row (key replaced by its digest, `purged: true`) hashes to the same value it had before the
    purge, so a verifier re-hashes every row and a purge never needs an exemption.
    """
    body = {field: row.get(field) for field in HASHED_FIELDS}
    body["payload"] = _committed_payload(row.get("payload"), salt)
    body["ref_id"] = _committed_ref_id(row, salt)
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def batch_hash(event_hashes: Iterable[str]) -> str:
    return hashlib.sha256("".join(event_hashes).encode("utf-8")).hexdigest()


def _claim_status(reports: Any) -> Optional[str]:
    """One word for a recalled memory: the worst of its statements."""
    found = {report.get("status") for report in reports or [] if isinstance(report, dict)}
    return next((status for status in ("superseded", "pending", "current") if status in found), None)


def _result_rows(results: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in results or []:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        score = item.get("score")
        rows.append(
            {
                "key": item["key"],
                "entry_version": item.get("entry_version"),
                "rank": len(rows) + 1,
                # NaN/inf is not valid JSON (the jsonb insert would refuse the whole row).
                "score": float(score) if isinstance(score, (int, float)) and math.isfinite(score) else None,
                # Whether what was read was still valid then; null for a memory that states nothing (or was not asked).
                "claim_status": _claim_status(item.get("statements")),
            }
        )
    return rows


def build_recall_event(
    *,
    query: str,
    profile: str,
    results: Any,
    at: float,
    attribution: Optional[dict[str, Any]],
    salt: bytes,
) -> dict[str, Any]:
    who = attribution or {}
    row: dict[str, Any] = {
        "id": new_trace_id("recall", at),
        "kind": "recall",
        "trust": TRUST_SERVER,
        "at": float(at),
        "received_at": float(at),
        "actor_id_hash": _keyed_or_none(salt, who.get("actor_id_hash")),
        "connection": _keyed_or_none(salt, who.get("connection")),
        "source": who.get("source"),
        "session_id": who.get("session_id"),
        "prompt_id": None,
        "tool_use_id": None,
        "ref_id": None,
        "payload": {"query_hash": query_hash(salt, query), "profile": profile, "results": _result_rows(results)},
        "sealed_by": None,
    }
    if row["session_id"]:
        # Recall rows take the session only from the attribution (set by the control plane), never from a client body.
        row["payload"]["session_trust"] = TRUST_SERVER
    row["event_hash"] = canonical_event_hash(row, salt)
    return row


#: `commit` is a write that created a key (contract v2); a commit over an existing key is logged as `revise`.
#: `approve` and `reject` are a person's answers about a statement of the key; the memory itself does not change.
WRITE_OPS = ("commit", "revise", "forget", "purge", "confirm", "approve", "reject")


def build_write_event(
    *,
    op: str,
    key: str,
    entry_version: Optional[str],
    at: float,
    attribution: Optional[dict[str, Any]],
    session_id: Optional[str] = None,
    claimed_source: Optional[str] = None,
    claimed_session_id: Optional[str] = None,
    salt: bytes,
) -> dict[str, Any]:
    """A `server_observed` write event (spec 5.1): which key changed, to which version, and who asked.

    Carries no memory value and no reason text. The row's `source` comes only from the attribution, which the
    control plane sets from the connection (`mcp:<app>`, `dashboard`, `api`); a source the client put on the write
    is only a claim (`claimed_source` in the payload). `session_id` is an identifier, not an authority claim: the
    caller resolves it (attribution first, else the client's) and passes it here; it defaults to the attribution's.
    A differing client session id is kept as `claimed_session_id`.

    `payload.session_trust` says where the session id came from: `server_observed` when it is the attribution's
    (the connection), `client_reported` when it came from the request body. Whatever links events to a session
    later (M3) must NOT treat a `client_reported` session id as proof: any key holder can send any string.
    """
    if op not in WRITE_OPS:
        raise ValueError("invalid_trace_op")
    who = attribution or {}
    source = who.get("source") or None
    session_id = session_id or who.get("session_id") or None
    payload: dict[str, Any] = {"op": op, "key": key, "entry_version": entry_version, "source": source}
    if session_id:
        payload["session_id"] = session_id
        payload["session_trust"] = TRUST_SERVER if session_id == who.get("session_id") else TRUST_CLIENT
    if claimed_source:
        payload["claimed_source"] = claimed_source
    if claimed_session_id:
        payload["claimed_session_id"] = claimed_session_id
    row: dict[str, Any] = {
        "id": new_trace_id("write", at),
        "kind": "write",
        "trust": TRUST_SERVER,
        "at": float(at),
        "received_at": float(at),
        "actor_id_hash": _keyed_or_none(salt, who.get("actor_id_hash")),
        "connection": _keyed_or_none(salt, who.get("connection")),
        "source": source,
        "session_id": session_id,
        "prompt_id": None,
        "tool_use_id": None,
        "ref_id": f"{key}@{entry_version}" if entry_version else key,
        "payload": payload,
        "sealed_by": None,
    }
    row["event_hash"] = canonical_event_hash(row, salt)
    return row


#: What a client (the Claude Code hooks, an SDK) may report about a session: a bind ties a recall or a write that the
#: server logged to the session's turn; a tool event is one tool call. Always `client_reported`: nothing here is proof.
CLIENT_KINDS = ("bind", "tool_event")
TOOL_OUTCOMES = ("ok", "error", "unknown")
MAX_CLIENT_EVENT_BYTES = 8 * 1024
MAX_CLIENT_SKEW_PAST = 86_400.0
MAX_CLIENT_SKEW_AHEAD = 300.0
_ID = re.compile(r"^[A-Za-z0-9_.:@/+=-]{1,128}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _short(value: Any, limit: int) -> str | None:
    return value if isinstance(value, str) and value.strip() and len(value) <= limit and value.isprintable() else None


def build_client_event(event: Any, *, attribution: Optional[dict[str, Any]], received_at: float, salt: bytes) -> dict[str, Any]:
    """A `client_reported` trace row from one event a client sent. Raises ValueError(<reason>) for an event that is
    not usable; the reason names the field, never echoes a value.

    The event: `{kind, session_id, prompt_id, tool_use_id, at, ...}` plus, for `bind`, `ref: {kind: "recall",
    recall_id}` or `ref: {kind: "write", key, entry_version}`, and for `tool_event`, `tool_name`, `input_digest`
    (sha256 hex of the input; the input itself never comes), `outcome` and optionally `duration_ms`.
    """
    if not isinstance(event, dict):
        raise ValueError("not_an_object")
    if len(json.dumps(event, default=str)) > MAX_CLIENT_EVENT_BYTES:
        raise ValueError("too_large")
    kind = event.get("kind")
    if kind not in CLIENT_KINDS:
        raise ValueError("kind")
    ids = {}
    for name in ("session_id", "prompt_id", "tool_use_id"):
        value = event.get(name)
        if not isinstance(value, str) or not _ID.match(value):
            raise ValueError(name)
        ids[name] = value
    at = event.get("at")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        raise ValueError("at")
    if not received_at - MAX_CLIENT_SKEW_PAST <= at <= received_at + MAX_CLIENT_SKEW_AHEAD:
        raise ValueError("at")
    payload: dict[str, Any]
    if kind == "bind":
        ref = event.get("ref")
        if isinstance(ref, dict) and ref.get("kind") == "recall" and isinstance(ref.get("recall_id"), str) and _ID.match(ref["recall_id"]) and ref["recall_id"].startswith("rcl_"):
            payload, ref_id = {"ref": {"kind": "recall", "recall_id": ref["recall_id"]}}, ref["recall_id"]
        elif isinstance(ref, dict) and ref.get("kind") == "write" and _short(ref.get("key"), 512) and (
            ref.get("entry_version") is None or (isinstance(ref.get("entry_version"), str) and _ID.match(ref["entry_version"]))
        ):
            # The key sits in `payload.key`, like a write row's, so a purge of it finds and tombstones this row too. The
            # indexed `ref_id` holds only the key's digest: no column outside the payload ever names the key.
            payload = {"ref": {"kind": "write", "entry_version": ref.get("entry_version")}, "key": ref["key"]}
            digest = key_digest(salt, ref["key"])
            ref_id = f"{digest}@{ref['entry_version']}" if ref.get("entry_version") else digest
        else:
            raise ValueError("ref")
    else:
        tool = _short(event.get("tool_name"), 128)
        digest = event.get("input_digest")
        outcome = event.get("outcome")
        if tool is None:
            raise ValueError("tool_name")
        if not isinstance(digest, str) or not _HEX64.match(digest):
            raise ValueError("input_digest")
        if outcome not in TOOL_OUTCOMES:
            raise ValueError("outcome")
        payload = {"tool_name": tool, "input_digest": digest, "outcome": outcome}
        duration = event.get("duration_ms")
        if duration is not None:
            if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 <= duration <= 86_400_000:
                raise ValueError("duration_ms")
            payload["duration_ms"] = float(duration)
        ref_id = None
    who = attribution or {}
    # A session the control plane attested wins: a client may not file events under another session.
    if who.get("session_id") and who["session_id"] != ids["session_id"]:
        raise ValueError("session_id")
    row: dict[str, Any] = {
        "id": new_trace_id(kind, float(at)),
        "kind": kind,
        "trust": TRUST_CLIENT,
        "at": float(at),
        "received_at": float(received_at),
        "actor_id_hash": _keyed_or_none(salt, who.get("actor_id_hash")),
        "connection": _keyed_or_none(salt, who.get("connection")),
        "source": who.get("source") or None,
        "session_id": ids["session_id"],
        "prompt_id": ids["prompt_id"],
        "tool_use_id": ids["tool_use_id"],
        "ref_id": ref_id,
        "payload": payload,
        "sealed_by": None,
    }
    row["event_hash"] = canonical_event_hash(row, salt)
    return row


def tombstone_payload(payload: dict[str, Any], key: str, salt: bytes) -> tuple[dict[str, Any], bool]:
    """Replace a purged key's name in a trace payload with its commitment digest.

    The stored event hash is left as it was, and still matches: it committed to the digest, not the name.

    Recall events hold the key in `results` items; write events hold it in `payload.key`
    (matched by exact equality, never by prefix) and get `payload.purged = true`.
    """
    marker = tombstone_marker(salt, key)
    changed = False
    out = dict(payload)
    results = payload.get("results")
    if isinstance(results, list):
        rows = []
        for item in results:
            if isinstance(item, dict) and item.get("key") == key:
                rows.append({**item, "key": marker, "purged": True})
                changed = True
            else:
                rows.append(item)
        if changed:
            out["results"] = rows
    if isinstance(payload.get("key"), str) and payload["key"] == key:
        out["key"] = marker
        out["purged"] = True
        changed = True
    return (out, True) if changed else (payload, False)


def digest_marker(digest: str) -> str:
    """The tombstone marker for a key whose commitment digest is known (`tombstone_marker` without the name)."""
    return TOMBSTONE_PREFIX + digest


def row_key_digests(payload: Any, salt: bytes) -> tuple[Optional[str], Optional[list[Optional[str]]]]:
    """The digests a stored row is found by, derived from the keyed key digest (never a name).

    Returns `(key_digest, result_key_digests)`. `key_digest` is the digest of `payload.key` (write rows), or None.
    `result_key_digests` is aligned with `payload.results`: one entry per item, the item's key digest or None for an
    item that has no name left (already tombstoned, or no key); None when the payload has no `results` list. Neither
    is part of the event hash, so the hash commitments are unchanged.
    """
    if not isinstance(payload, dict):
        return None, None
    own = payload.get("key")
    own_digest = key_digest(salt, own) if isinstance(own, str) and not payload.get("purged") else None
    results = payload.get("results")
    if not isinstance(results, list):
        return own_digest, None
    digests: list[Optional[str]] = []
    for item in results:
        name = item.get("key") if isinstance(item, dict) else None
        digests.append(key_digest(salt, name) if isinstance(name, str) and not item.get("purged") else None)
    return own_digest, digests


def stored_digest_matches_salt(
    payload: Any, own_digest: Optional[str], result_digests: Optional[list[Optional[str]]], salt: bytes
) -> Optional[bool]:
    """Whether one stored key digest of a row still equals the digest of its name under `salt`.

    The check for a pepper that no longer matches the data: take one row's stored `key_digest` (a write row) or the
    first non-NULL entry of its `result_key_digests` (a recall row, aligned with `payload.results`), recompute the
    digest from the name the row still carries, and compare. Returns None when the row cannot tell (no digest, or
    its name was already tombstoned), so a log in which every key was purged is never reported as a mismatch.
    """
    if not isinstance(payload, dict):
        return None
    if own_digest is not None:
        name = payload.get("key")
        if isinstance(name, str) and not payload.get("purged"):
            return key_digest(salt, name) == own_digest
        return None
    results = payload.get("results")
    if result_digests and isinstance(results, list):
        for item, stored in zip(results, result_digests):
            name = item.get("key") if isinstance(item, dict) else None
            if stored is not None and isinstance(name, str) and not item.get("purged"):
                return key_digest(salt, name) == stored
    return None


def tombstone_payload_by_digest(payload: dict[str, Any], digest: str, salt: bytes) -> tuple[dict[str, Any], bool]:
    """`tombstone_payload` for a key known only by its commitment digest: the name is read from the row itself.

    A slot is rewritten when its (not yet tombstoned) key hashes to `digest`; the result is exactly what
    `tombstone_payload` gives for that name, so the stored event hash, which commits to the digest, still matches.
    """
    marker = digest_marker(digest)
    changed = False
    out = dict(payload)
    results = payload.get("results")
    if isinstance(results, list):
        rows = []
        hit_any = False
        for item in results:
            name = item.get("key") if isinstance(item, dict) else None
            if isinstance(name, str) and not item.get("purged") and key_digest(salt, name) == digest:
                rows.append({**item, "key": marker, "purged": True})
                hit_any = True
            else:
                rows.append(item)
        if hit_any:
            out["results"] = rows
            changed = True
    name = payload.get("key")
    if isinstance(name, str) and not payload.get("purged") and key_digest(salt, name) == digest:
        out["key"] = marker
        out["purged"] = True
        changed = True
    return (out, True) if changed else (payload, False)


def named_keys(row: dict[str, Any]) -> list[str]:
    """The key names a trace row still carries: a write event's `payload.key` and every recall result's `key`.

    Slots already tombstoned (`purged` set) are skipped, so a row with no names left returns an empty list.
    """
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return []
    names = []
    if isinstance(payload.get("key"), str) and not payload.get("purged"):
        names.append(payload["key"])
    results = payload.get("results")
    if isinstance(results, list):
        names.extend(
            item["key"] for item in results if isinstance(item, dict) and isinstance(item.get("key"), str) and not item.get("purged")
        )
    return names


def scrub_purged_keys(row: dict[str, Any], purged: Any, salt: bytes) -> dict[str, Any]:
    """Rewrite a not-yet-stored row so it names no key whose commitment digest is in `purged`.

    Same result a tombstone gives a stored row (marker in place of the name, `purged: true`, write rows'
    `ref_id` replaced), so the stored event hash, which commits to the digest, still matches. Returns the row
    itself when nothing in it was purged. `purged` is a set (or dict) of `key_digest` hex strings.
    """
    if not purged:
        return row
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return row

    def hit(name: Any, item: dict[str, Any]) -> bool:
        return isinstance(name, str) and not item.get("purged") and key_digest(salt, name) in purged

    changed = False
    out = dict(payload)
    ref_id = row.get("ref_id")
    if hit(payload.get("key"), payload):
        out["key"] = tombstone_marker(salt, payload["key"])
        out["purged"] = True
        if row.get("kind") == "write":
            ref_id = out["key"]
        changed = True
    results = payload.get("results")
    if isinstance(results, list):
        items = []
        for item in results:
            if isinstance(item, dict) and hit(item.get("key"), item):
                item = {**item, "key": tombstone_marker(salt, item["key"]), "purged": True}
                changed = True
            items.append(item)
        if changed:
            out["results"] = items
    if not changed:
        return row
    return {**row, "payload": out, "ref_id": ref_id}
