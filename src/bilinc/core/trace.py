"""Trace events (recall, write, bind, tool_event): ids, canonical hashes and seal batches.

Pure functions, no I/O. Rows hold key names, versions, scores and hashes; never memory values,
and never query text (that needs the workspace "trace detail" setting, which M1 does not have).
"""

from __future__ import annotations

import hashlib
import json
import os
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


def query_hash(query: str) -> str:
    return hashlib.sha256(str(query).strip().encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def canonical_event_hash(row: dict[str, Any]) -> str:
    body = {field: row.get(field) for field in HASHED_FIELDS}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def batch_hash(event_hashes: Iterable[str]) -> str:
    return hashlib.sha256("".join(event_hashes).encode("utf-8")).hexdigest()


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
                "score": float(score) if isinstance(score, (int, float)) else None,
                # Filled by the statements layer (M2); null until then.
                "claim_status": None,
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
) -> dict[str, Any]:
    who = attribution or {}
    row: dict[str, Any] = {
        "id": new_trace_id("recall", at),
        "kind": "recall",
        "trust": TRUST_SERVER,
        "at": float(at),
        "received_at": float(at),
        "actor_id_hash": who.get("actor_id_hash"),
        "connection": who.get("connection"),
        "source": who.get("source"),
        "session_id": who.get("session_id"),
        "prompt_id": None,
        "tool_use_id": None,
        "ref_id": None,
        "payload": {"query_hash": query_hash(query), "profile": profile, "results": _result_rows(results)},
        "sealed_by": None,
    }
    row["event_hash"] = canonical_event_hash(row)
    return row


WRITE_OPS = ("revise", "forget", "purge", "confirm")


def build_write_event(
    *,
    op: str,
    key: str,
    entry_version: Optional[str],
    at: float,
    attribution: Optional[dict[str, Any]],
    source: Optional[str] = None,
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    """A `server_observed` write event (spec 5.1): which key changed, to which version, and who asked.

    Carries no memory value and no reason text. `source` and `session_id` given here win over the
    attribution's (the explicit label on the write beats the connection's default).
    """
    if op not in WRITE_OPS:
        raise ValueError("invalid_trace_op")
    who = attribution or {}
    source = source or who.get("source")
    session_id = session_id or who.get("session_id")
    payload: dict[str, Any] = {"op": op, "key": key, "entry_version": entry_version, "source": source}
    if session_id:
        payload["session_id"] = session_id
    row: dict[str, Any] = {
        "id": new_trace_id("write", at),
        "kind": "write",
        "trust": TRUST_SERVER,
        "at": float(at),
        "received_at": float(at),
        "actor_id_hash": who.get("actor_id_hash"),
        "connection": who.get("connection"),
        "source": source,
        "session_id": session_id or None,
        "prompt_id": None,
        "tool_use_id": None,
        "ref_id": f"{key}@{entry_version}" if entry_version else key,
        "payload": payload,
        "sealed_by": None,
    }
    row["event_hash"] = canonical_event_hash(row)
    return row


def tombstone_marker(key: str) -> str:
    return "purged:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def tombstone_payload(payload: dict[str, Any], key: str) -> tuple[dict[str, Any], bool]:
    """Replace a purged key's name in a trace payload. The stored event hash is left as it was.

    Recall events hold the key in `results` items; write events hold it in `payload.key`
    (matched by exact equality, never by prefix) and get `payload.purged = true`.
    """
    marker = tombstone_marker(key)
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
