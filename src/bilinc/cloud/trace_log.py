"""Best-effort, non-blocking trace event writes for the hosted runtime.

Recall builds the row, hands it to `record`, and returns. `record` only appends to a bounded in-memory queue
(one per store); ONE writer task per store drains it in batches, so a slow or locked store never delays recall
and trace work never fans out into one task and one pool connection per row. A row that cannot be queued (queue
full) or stored is counted in `drop_total` (exported as `trace_drop_total` on /health), never raised. A recall
whose row could not even be built still returns a `recall_id` (the caller must not fail), but the drop is
counted, so that id may point at nothing; `trace_drop_total` is the measure of how often that happens.

Trace inserts and seals share a per-store semaphore of one, so trace work holds at most one pool connection
while a seal runs (its lock connection plus one more for the ledger append and stamps) and never more than
that; the project pool has five (a running mutation holds one of them for its project lock), so recalls always have connections left.

Seals (spec 5.2): written rows are sealed into the `memory_events` hash chain as one `trace_seal`
event, 500 rows or 60 s after the first unsealed write, and once more when a store closes.
Sealing runs in background tasks under a per-store lock and never fails or delays a recall; a
failed seal is counted in `seal_failure_total` and retried, the rows simply stay unsealed. A round
skipped because another worker holds the Postgres seal lock re-arms the timer the same way.

Purges (spec 12) are durable and shared and run in two phases. `mark_purge` records the key's digest in the project's
`trace_purged` table before anything is removed, as a PENDING row (`committed_at` NULL); once the key's removal and
history purge have succeeded, `commit_purge` commits it, and only then does `finish_purge` tombstone what is stored.
The writer checks the table before every insert, pending or committed, so a row still in flight in any worker never
keeps a purged name (that scrub only hides names). Every tombstone of a STORED row (the seal's, `finish_purge`, the
sweep) acts on committed rows only: a purge that fails while the key is still alive is undone (`restore_purge`) and
never rewrote its history. A pending row whose purge died (a crash after the removal) is not swept, because the
ledger holds no key name to check for presence: the next purge of that key commits it. A row of the table stays once
a purge has happened (the one case it goes is that undo): writing the key again only stamps `rewritten_at`, and a row
naming the key is scrubbed when `rewritten_at` is NULL or the row is older than it (`ledger_scrubs`), so a straggler
built before the key came back is still scrubbed while rows built after it keep the name. A new purge of the key
clears the stamp (and the commit) again.

One invariant keeps the purge flow simple: a purge's whole sequence and every other durable mutation of the same project
are mutually exclusive (the runtime's per-project lock, and on Postgres an advisory lock shared by every worker), and
the background sweep finishes a committed ledger row only while it holds that exclusion in try mode (`_sweep_purges`,
through the guard the runtime registers in `attach`). So nothing can re-create a key mid-purge, and the sweep can
neither overtake a purge in flight nor race the undo of one.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from bilinc.core.event_ledger import EventOperation
from bilinc.core.trace import batch_hash, canonical_event_hash, key_digest, named_keys, scrub_purged_keys

logger = logging.getLogger(__name__)

#: `source` of every ledger event this module writes (seals and prunes).
TRACE_SOURCE = "bilinc.cloud.trace"

SEAL_LIMIT = 5000
#: Retention defaults (spec 17.1): trace events are kept 90 days on Free and Pro, one year on Team and up,
#: configurable on Enterprise; the seals themselves stay as long as the audit log. The control plane passes the
#: plan's value as `older_than_days` to the prune route; the sidecar applies it, but never below PRUNE_MIN_DAYS.
RETENTION_DAYS_FREE_PRO = 90
RETENTION_DAYS_TEAM_UP = 365
#: Seals pruned per `trace_prune` ledger event (and per hold of the trace lane), and the most one prune call looks at.
PRUNE_EVENT_SEALS = 200
PRUNE_MAX_SEALS = 5000
#: Rows one chunk may delete while it holds the trace lane (a chunk is at most PRUNE_EVENT_SEALS seals).
PRUNE_CHUNK_ROWS = 25_000
#: Rows one prune call removes at most; a capped call answers `more: true` and the next call carries on.
PRUNE_MAX_ROWS = 50_000
#: Shortest retention the sidecar accepts, whatever the caller asks for (plans default to 90 / 365 days).
PRUNE_MIN_DAYS = 30
#: Rows waiting per store before new ones are dropped (and counted).
MAX_QUEUE = 10_000
#: Rows waiting across every store of this process (a row can be ~15 KB, and many planes can be live at once).
MAX_QUEUE_TOTAL = 20_000
#: How long `close` waits for the queues to land before it abandons them (counted as drops).
CLOSE_TIMEOUT = 10.0
#: Rows per insert statement.
WRITE_BATCH = 100
#: How long `drain` waits by default; callers on a request path must never wait longer.
DRAIN_TIMEOUT = 5.0
#: What a backend must offer for purges to be safe: the ledger writes and reads, and the read-only name lookup.
LEDGER_METHODS = (
    "mark_trace_purged",
    "commit_trace_purge",
    "restore_trace_purged",
    "mark_trace_rewritten",
    "trace_purged_digests",
    "has_trace_key",
    "tombstone_trace_digest",
    "trace_purge_rows",
    "mark_trace_cleaned",
)
#: Unfinished committed ledger rows (`cleaned_at` NULL) one seal round finishes before it seals.
PURGE_SWEEP_LIMIT = 20
#: The lane wait `finish_purge` always gets, even when the drain used up the whole budget: a drain that timed out
#: must still be followed by a tombstone attempt in the same call (bounded, so a busy lane cannot hold the request).
FINISH_PURGE_LANE_MIN_WAIT = 2.0
#: How long the background sweep waits for the trace lane while it holds the project's mutation exclusion. Every wait
#: on that path is short and bounded (this, the Postgres pool acquires `bounded_pool_waits` limits to
#: `PostgresBackend.SWEEP_POOL_ACQUIRE_WAIT`, 2 s, and the exclusion's own try-guard acquire): a sweep that cannot get
#: what it needs in that time gives the exclusion back, answers "still pending", and the next round retries.
SWEEP_LANE_WAIT = 2.0


async def _seal_batch(backend: Any, limit: int) -> tuple[str | None, int, bool]:
    """Seal one batch; returns (seal id, row count, skipped). On Postgres this runs under a per-schema advisory lock, so two workers never seal at once.

    A worker that cannot take the lock skips the round: its rows stay unsealed and join the next seal
    (this process's, or another worker's). Stores without `trace_seal_guard` (SQLite) are single-writer.
    """
    guard = getattr(backend, "trace_seal_guard", None)
    if guard is None:
        return (*await _seal_batch_locked(backend, limit), False)
    async with guard() as acquired:
        if not acquired:
            return None, 0, True
        return (*await _seal_batch_locked(backend, limit), False)


async def _stamp(backend: Any, ids: list[str], seal_id: str) -> int:
    """Stamp rows with the seal that covers them, retrying a failed stamp a couple of times."""
    marked = 0
    for attempt in range(3):
        try:
            marked = await backend.mark_trace_sealed(ids, seal_id)
            break
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(0)
    if marked != len(ids):
        logger.warning("trace seal %s covers %d rows but only %d were stamped", seal_id, len(ids), marked)
    return marked


async def _finish_interrupted_seal(backend: Any) -> tuple[str, int] | None:
    """If the latest seal was appended but its rows were not (all) stamped, stamp the rest with that same seal.

    A stamp can fail after the ledger append (store hiccup). Writing a second seal over the same rows would leave
    the first one verifying as `checked 0` (a false alarm), so the retry completes the first. The rows to adopt are
    chosen by the seal's own `(at, id)` range (`from_at`/`from_id` to `to_at`/`to_id`), never by position, so a row
    that landed late with an older `at` cannot shift the window. They are only claimed when the seal's `batch_hash`
    proves they are exactly its missing rows: the already stamped rows plus the unsealed rows of the range must
    re-hash to it, with the right count. Anything else (a stray row in the range included) is left to a normal new seal.
    Returns (seal id, rows stamped now), or None when there is nothing to finish.
    """
    latest = await backend.list_memory_events(operation=EventOperation.TRACE_SEAL.value, newest_first=True, limit=1)
    if not latest:
        return None
    seal = latest[0]
    body = _event_payload(seal)
    count, from_at, to_at = body.get("count"), body.get("from_at"), body.get("to_at")
    if not isinstance(count, int) or not body.get("batch_hash") or from_at is None or to_at is None:
        return None
    stamped = await backend.list_trace_events(sealed_by=seal.id)
    missing = count - len(stamped)
    if missing <= 0:
        return None
    low, high = (from_at, body.get("from_id")), (to_at, body.get("to_id"))
    rest = [
        row
        for row in await backend.list_trace_events(unsealed_only=True, since_at=from_at, until_at=to_at)
        if low <= (row["at"], row["id"]) <= high
    ]
    if len(rest) != missing:
        return None
    await _tombstone_purged_rows(backend, rest)
    covered = sorted([*stamped, *rest], key=lambda row: (row["at"], row["id"]))
    if (
        covered[0]["id"] != body.get("from_id")
        or covered[-1]["id"] != body.get("to_id")
        or batch_hash([row["event_hash"] for row in covered]) != body["batch_hash"]
    ):
        return None
    await _stamp(backend, [row["id"] for row in rest], seal.id)
    return seal.id, len(rest)


async def _seal_batch_locked(backend: Any, limit: int) -> tuple[str | None, int]:
    rows = await backend.list_trace_events(unsealed_only=True, limit=limit)
    if not rows:
        return None, 0
    finished = await _finish_interrupted_seal(backend)
    if finished is not None:
        # Rows newer than the finished seal's range still wait; seal them in this round (a store with no further
        # writes would otherwise never get a timer for them).
        rows = await backend.list_trace_events(unsealed_only=True, limit=limit)
        if not rows:
            return finished
    await _tombstone_purged_rows(backend, rows)  # before the batch is hashed and sealed
    payload = {
        "from_id": rows[0]["id"],
        "to_id": rows[-1]["id"],
        "from_at": rows[0]["at"],
        "to_at": rows[-1]["at"],
        "count": len(rows),
        "batch_hash": batch_hash([row["event_hash"] for row in rows]),
    }
    # The store's own append path, so the seal joins the hash chain. (The stateplane wrapper
    # swallows errors and returns nothing, which a seal must not do.)
    event = await backend.append_memory_event(
        operation=EventOperation.TRACE_SEAL.value,
        subject=f"trace:{rows[0]['id']}..{rows[-1]['id']}",
        source=TRACE_SOURCE,
        payload_json=payload,
    )
    await _stamp(backend, [row["id"] for row in rows], event.id)
    return event.id, len(rows)


async def seal_pending(backend: Any, *, limit: int = SEAL_LIMIT) -> str | None:
    """Seal every unsealed trace event (oldest first, at most `limit`) with one `trace_seal` ledger event.

    Returns the seal's memory event id, or None when nothing was unsealed (no empty seal is written).
    Callers that can race (the recorder) serialize on a per-store lock.
    """
    seal_id, _, _ = await _seal_batch(backend, limit)
    return seal_id


def _event_payload(event: Any) -> dict[str, Any]:
    body = event.payload_json
    body = json.loads(body) if isinstance(body, str) else (body or {})
    return body if isinstance(body, dict) else {}


def ledger_scrubs(row: dict[str, Any], rewritten_at: float | None) -> bool:
    """Whether a row that names a ledger key must lose the name: the key's purge is the last word (`rewritten_at` is
    NULL) or the row is older than the stamp (it was built before the key was written again). A row without a usable
    time is scrubbed."""
    at = row.get("at")
    return rewritten_at is None or not isinstance(at, (int, float)) or at < rewritten_at


async def _purged_among(
    backend: Any, rows: list[dict[str, Any]], *, committed_only: bool = False
) -> dict[str, float | None]:
    """The ledger rows for the key names these rows carry: `{digest: rewritten_at or None}`.

    The ledger (`trace_purged`, one table per project) is the only record of a purge, so this works for rows written
    by any worker. Pending and committed rows both count (hiding a name is always safe); `committed_only` keeps the
    committed ones, which is what rewriting a STORED row requires. One lookup for the whole list. Raises when the
    store cannot answer: callers fail closed.
    """
    lookup = getattr(backend, "trace_purged_digests", None)
    salt = getattr(backend, "trace_salt", None)
    if lookup is None or not isinstance(salt, bytes):
        return {}
    digests = {key_digest(salt, name) for row in rows for name in named_keys(row)}
    if not digests:
        return {}
    if committed_only:
        return dict(await lookup(list(digests), committed_only=True))
    return dict(await lookup(list(digests)))


async def scrub_rows(backend: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rewrite rows that name a key in the purge ledger to the tombstone form (the rows themselves are not changed).

    One ledger lookup for the whole list, so a purge by any worker is seen. A key written again since its purge is
    only scrubbed in rows older than the ledger's `rewritten_at` (see `ledger_scrubs`). Used before rows are stored
    and before stored rows are shown, so a pending purge never exposes a name. Raises when the ledger cannot be read.
    """
    ledger = await _purged_among(backend, rows)
    if not ledger:
        return rows
    out = []
    for row in rows:
        purged = {digest for digest, rewritten_at in ledger.items() if ledger_scrubs(row, rewritten_at)}
        out.append(scrub_purged_keys(row, purged, backend.trace_salt))
    return out


async def _tombstone_purged_rows(backend: Any, rows: list[dict[str, Any]]) -> None:
    """Rewrite stored rows that name a purged key before they are sealed (a worker that never saw the purge may have written them).

    Only COMMITTED ledger rows count: a pending row's purge may still fail with the key alive, and a seal must not
    rewrite (irreversibly) the history of a key that is still in use. A pending row's name is hidden on the way in
    (`scrub_rows`) and, once the purge commits, by `finish_purge` or the sweep.

    A key written again since its purge only loses the name in rows older than its `rewritten_at` (`ledger_scrubs`);
    rows built after that keep it. The stored `event_hash` commits to the key's digest, not its name, so tombstoning
    does not change what the seal hashes.
    """
    ledger = await _purged_among(backend, rows, committed_only=True)
    if not ledger:
        return
    salt = backend.trace_salt
    due: set[str] = set()
    for row in rows:
        for name in named_keys(row):
            digest = key_digest(salt, name)
            if digest in ledger and ledger_scrubs(row, ledger[digest]):
                due.add(digest)
    for digest in due:
        # The cutoff is the ledger's as of the UPDATE itself, not `ledger[digest]` from the read above: a worker that
        # rewrote the key in between keeps the name in the rows it wrote after its stamp.
        await backend.tombstone_trace_digest(digest)


async def _finish_ledger_row(backend: Any, row: dict[str, Any]) -> int:
    """Tombstone every stored row of the purge a ledger row records, then say so (`cleaned_at`). Returns rows rewritten.

    Rows older than the ledger row's `rewritten_at` go (all rows while it is NULL): the key came back at that time, and
    rows built after it keep the name. The backend reads that cutoff from the CURRENT ledger row inside its UPDATE (the
    `row` passed here may be stale), and a row that is not committed any more rewrites nothing. `cleaned_at` is stamped only after the tombstone succeeded, and only if the
    ledger row is still the one that was read (a new purge or a rewrite since leaves it pending for another pass).
    A pending (uncommitted) row is never finished: its purge may still fail with the key alive.
    """
    if row.get("committed_at") is None:
        return 0
    changed = int(await backend.tombstone_trace_digest(row["digest"]))
    await backend.mark_trace_cleaned(row["digest"], row["purged_at"], row["rewritten_at"])
    return changed


async def _acquire(sem: asyncio.Semaphore, timeout: float) -> bool:
    """Take the semaphore if it frees up within `timeout`; True when held (the caller releases it).

    Not `wait_for(sem.acquire())`: on Python 3.10/3.11 a timeout racing a successful acquire can leave the permit
    taken with nobody to release it. Here the acquire is its own task, so it either finished (held) or was cancelled
    (not held), and a cancel of the caller while it waits cannot strand a permit either.
    """
    task = asyncio.ensure_future(sem.acquire())
    try:
        await asyncio.wait({task}, timeout=max(0.0, timeout))
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if not task.cancelled() and task.exception() is None:
            sem.release()
        raise
    if not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return not task.cancelled() and task.exception() is None


def _prune_chunks(batches: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group batches for pruning: at most PRUNE_EVENT_SEALS seals and PRUNE_CHUNK_ROWS rows each (one seal at least)."""
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    rows = 0
    for batch in batches:
        if current and (len(current) >= PRUNE_EVENT_SEALS or rows + batch["count"] > PRUNE_CHUNK_ROWS):
            chunks.append(current)
            current, rows = [], 0
        current.append(batch)
        rows += batch["count"]
    if current:
        chunks.append(current)
    return chunks


async def plan_prune(backend: Any, older_than: float) -> tuple[list[list[dict[str, Any]]], bool]:
    """The batches one prune call will work through, in chunks, and whether more remain beyond what this call takes.

    Takes batches oldest first until PRUNE_MAX_ROWS rows are covered; read-only.
    """
    batches = await backend.list_trace_seal_batches(older_than, PRUNE_MAX_SEALS)
    more = len(batches) >= PRUNE_MAX_SEALS
    taken: list[dict[str, Any]] = []
    rows = 0
    for batch in batches:
        if rows >= PRUNE_MAX_ROWS:
            more = True
            break
        taken.append(batch)
        rows += batch["count"]
    return _prune_chunks(taken), more


async def prune_chunk(backend: Any, older_than: float, chunk: list[dict[str, Any]]) -> tuple[int, int]:
    """Prune one chunk (at most PRUNE_EVENT_SEALS seals): log it, then delete it. Returns (seals, rows) removed.

    Retention (spec 17.1) never deletes single rows: that would make the seal fail its count. A batch goes only
    when all of its rows are older than the cutoff and they are exactly the rows its seal covers; a batch with
    one newer row stays whole, and unsealed rows are never touched. Before deleting, one `trace_prune` event is
    appended to the hash chain listing the seal ids and row counts being removed, so an audit can explain why a
    seal has no rows (`verify_trace_seal` reports it as `pruned`). Callers hold the trace lane for the call.
    """
    covered: dict[str, int] = {}
    for event in await backend.list_memory_events(ids=[batch["seal_id"] for batch in chunk]):
        if event.operation == EventOperation.TRACE_SEAL.value:
            covered[event.id] = _event_payload(event).get("count")
    eligible = [batch for batch in chunk if covered.get(batch["seal_id"]) == batch["count"]]
    if not eligible:
        return 0, 0
    await backend.append_memory_event(
        operation=EventOperation.TRACE_PRUNE.value,
        subject=f"trace-prune:{eligible[0]['seal_id']}..{eligible[-1]['seal_id']}",
        source=TRACE_SOURCE,
        payload_json={
            "older_than": float(older_than),
            "seals": [{"seal_id": batch["seal_id"], "count": batch["count"]} for batch in eligible],
            "seals_pruned": len(eligible),
            "rows_pruned": sum(batch["count"] for batch in eligible),
        },
    )
    rows = await backend.delete_trace_batches([batch["seal_id"] for batch in eligible], older_than)
    return len(eligible), rows


async def prune_trace(backend: Any, older_than: float) -> dict[str, Any]:
    """Delete whole sealed batches whose every row is older than `older_than` (epoch seconds), and say so in the ledger.

    The unlocked form (see `prune_chunk` for the rules): the recorder's `prune` runs the same chunks but takes the
    trace lane per chunk. Returns `{seals_pruned, rows_pruned}`, plus `more: True` when the call's row cap stopped it.
    """
    chunks, more = await plan_prune(backend, older_than)
    seals_pruned = rows_pruned = 0
    for chunk in chunks:
        seals, rows = await prune_chunk(backend, older_than, chunk)
        seals_pruned += seals
        rows_pruned += rows
    result: dict[str, Any] = {"seals_pruned": seals_pruned, "rows_pruned": rows_pruned}
    if more and seals_pruned:
        result["more"] = True
    return result


def _prune_event_is_genuine(event: Any) -> bool:
    """True for a `trace_prune` event shaped exactly as `prune_chunk` writes it.

    The source must be the trace writer's, the subject must name the first and last listed seal, and the totals
    must add up, so a look-alike event cannot excuse missing rows.
    """
    if event.operation != EventOperation.TRACE_PRUNE.value or event.source != TRACE_SOURCE:
        return False
    body = _event_payload(event)
    seals = body.get("seals")
    if not isinstance(seals, list) or not seals:
        return False
    if not all(isinstance(item, dict) and isinstance(item.get("seal_id"), str) and isinstance(item.get("count"), int) for item in seals):
        return False
    return (
        event.subject == f"trace-prune:{seals[0]['seal_id']}..{seals[-1]['seal_id']}"
        and body.get("seals_pruned") == len(seals)
        and body.get("rows_pruned") == sum(item["count"] for item in seals)
    )


async def _was_pruned(backend: Any, seal_id: str, count: Any) -> bool:
    """True when a genuine `trace_prune` event (see `_prune_event_is_genuine`) lists this seal with the seal's own row count."""
    for event in await backend.list_memory_events(operation=EventOperation.TRACE_PRUNE.value, newest_first=True):
        if not _prune_event_is_genuine(event):
            continue
        for item in _event_payload(event)["seals"]:
            if item["seal_id"] == seal_id and item["count"] == count:
                return True
    return False


def _is_tombstoned(row: dict[str, Any]) -> bool:
    payload = row.get("payload") or {}
    if payload.get("purged") is True:  # write events
        return True
    results = payload.get("results")  # recall events
    return isinstance(results, list) and any(isinstance(item, dict) and item.get("purged") for item in results)


async def verify_trace_seal(backend: Any, seal_id: str) -> dict[str, Any]:
    """Re-check one seal from the stored rows.

    A seal whose whole batch was removed by retention (a `trace_prune` event lists it) returns
    `{"checked": 0, "ok": True, "tombstoned": 0, "pruned": True}`: nothing is left to check, and that is not a failure.

    Stored `event_hash` values must still add up to the seal's `batch_hash` and `count`, and every row, purged
    or not, must still hash to its stored `event_hash`: the hash commits to key digests, which a purge keeps.
    `tombstoned` only counts the rows a purge rewrote.
    """
    events = await backend.list_memory_events(ids=[seal_id])
    if not events or events[0].operation != EventOperation.TRACE_SEAL.value:
        return {"checked": 0, "ok": False, "tombstoned": 0}
    seal = events[0].payload_json
    seal = json.loads(seal) if isinstance(seal, str) else (seal or {})
    rows = await backend.list_trace_events(sealed_by=seal_id)
    if not rows and seal.get("count") and await _was_pruned(backend, seal_id, seal.get("count")):
        # Retention removed the whole batch and logged it: the seal stays in the chain, its rows are gone by design.
        return {"checked": 0, "ok": True, "tombstoned": 0, "pruned": True}
    tombstoned = sum(1 for row in rows if _is_tombstoned(row))
    salt = getattr(backend, "trace_salt", None)
    if salt is None:
        raise ValueError("trace_pepper_mismatch" if getattr(backend, "trace_pepper_mismatch", False) else "trace_pepper_unavailable")
    rows_ok = all(canonical_event_hash(row, salt) == row["event_hash"] for row in rows)
    batch_ok = len(rows) == seal.get("count") and batch_hash([row["event_hash"] for row in rows]) == seal.get(
        "batch_hash"
    )
    return {"checked": len(rows), "ok": bool(rows_ok and batch_ok), "tombstoned": tombstoned}


@dataclass
class _SealState:
    """Per-store bookkeeping: seal state, the write queue and its single writer. Holds the backend so its id cannot be reused."""

    backend: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: Serializes trace inserts and seals: one trace job at a time per store.
    sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    unsealed: int = 0
    timer: asyncio.Task | None = None
    released: bool = False
    seal_queued: bool = False
    queue: collections.deque = field(default_factory=collections.deque)
    writer: asyncio.Task | None = None
    #: Rows ever accepted into the queue / finished (stored or dropped). FIFO, so `done` only moves forward.
    enqueued: int = 0
    done: int = 0
    waiters: list = field(default_factory=list)
    #: Set once the store's rows were abandoned or it is closing: new rows are dropped (and counted), no writer starts.
    closing: bool = False


@dataclass(frozen=True)
class PurgeMark:
    """What `mark_purge` did to the ledger, so a purge that did not happen can be undone exactly."""

    digest: str
    #: The `purged_at` the mark wrote (the restore only touches a row that still carries it).
    purged_at: float
    #: The ledger row as it was before the mark (`{digest, purged_at, rewritten_at, cleaned_at, committed_at}`), None if there was none.
    previous: dict[str, Any] | None


class TraceRecorder:
    def __init__(
        self,
        *,
        seal_interval: float = 60.0,
        seal_batch: int = 500,
        max_queue: int = MAX_QUEUE,
        max_total: int = MAX_QUEUE_TOTAL,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.seal_interval = seal_interval
        self.seal_batch = seal_batch
        self.max_queue = max_queue
        self.max_total = max_total
        #: Rows waiting in every store's queue right now (the process-wide count `max_total` caps).
        self._queued = 0
        self._sleep = sleep  # injected by tests so no real 60 s wait is needed
        #: Per store, the try-guard of the project's mutation exclusion (see `attach`): `(backend, guard)`, the backend
        #: kept so its id cannot be reused while the entry lives.
        self._exclusions: dict[int, tuple[Any, Callable[[], Any]]] = {}
        #: Seal attempts that raised; their rows stay unsealed and join the next batch.
        self.seal_failure_total = 0
        #: Ledger rows the purge sweep could not finish (the row stays pending and is retried in the next seal round).
        self.purge_sweep_failure_total = 0
        self._seals: dict[int, _SealState] = {}
        #: Rows that never reached the store (queue full, write raised, or the row could not be built).
        self.drop_total = 0
        #: Rewrite stamps (made before a write) that could not be made: a refused write when the store has a salt, or, with no
        #: usable salt (no pepper / a mismatch), a write that went ahead unstamped. Alert on it > 0.
        self.ledger_failure_total = 0
        # Strong references to seal tasks: the event loop keeps only weak ones to running tasks.
        self._tasks: dict[asyncio.Task, Any] = {}

    def record(self, backend: Any, row: dict[str, Any]) -> bool:
        """Queue the row for the store's writer and return at once; never awaits the store.

        A full queue, or a store that is closing, drops and counts the row. Returns whether it was queued.
        """
        if backend is None or not hasattr(backend, "append_trace_event"):
            return False
        state = self._state(backend)
        if state.closing or len(state.queue) >= self.max_queue or self._queued >= self.max_total:
            self.count_drop()
            return False
        state.queue.append(row)
        self._queued += 1
        state.enqueued += 1
        if state.writer is None:
            state.writer = asyncio.get_running_loop().create_task(self._run_writer(state))
        return True

    def count_drop(self, count: int = 1) -> None:
        self.drop_total += count

    def _spawn(self, backend: Any, coroutine) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks[task] = backend
        task.add_done_callback(self._forget)

    def _forget(self, task: asyncio.Task) -> None:
        self._tasks.pop(task, None)
        if not task.cancelled() and task.exception() is not None:
            # Reaped, so a task nobody awaits (a seal left to finish) leaves one line instead of an "unretrieved" warning.
            logger.warning("trace task failed (%s)", type(task.exception()).__name__)

    async def _run_writer(self, state: _SealState) -> None:
        """The store's one writer: take up to WRITE_BATCH queued rows, insert them, repeat until the queue is empty."""
        try:
            while state.queue:
                async with state.sem:
                    # Take the rows only once the lane is free: while a seal holds it they stay in the (bounded) queue.
                    batch = [state.queue.popleft() for _ in range(min(len(state.queue), WRITE_BATCH))]
                    self._queued -= len(batch)
                    try:
                        try:
                            batch = await self._scrub(state.backend, batch)
                        except Exception as error:
                            # Cannot tell whether a row names a purged key: storing it could bring a purged name
                            # back, so the batch is dropped. The exception type only (drivers can quote rows).
                            self.count_drop(len(batch))
                            logger.warning(
                                "trace batch dropped: purge ledger lookup failed (%s; trace_drop_total=%d)",
                                type(error).__name__,
                                self.drop_total,
                            )
                            continue
                        stored = await self._insert(state.backend, batch)
                        if stored:
                            # Before the batch counts as done, so a drain that returns already sees the seal task / timer.
                            self._after_write(state, stored)
                    finally:
                        self._finish(state, len(batch))
        finally:
            if state.writer is asyncio.current_task():  # `abandon` may have handed the slot to a newer writer
                state.writer = None

    @staticmethod
    async def _scrub(backend: Any, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rewrite rows that name a purged key to the tombstone form, just before they are stored (see `scrub_rows`)."""
        return await scrub_rows(backend, batch)

    async def prepare_purge(self, backend: Any, key: str) -> PurgeMark | None:
        """Decide what `mark_purge` will write, and remember the ledger row as it is now. Writes nothing; None when the backend has no trace log.

        Reads the key's current ledger row (the "previous" row, None when there is none) and chooses the `purged_at` the
        mark will write: the store's clock, and strictly later than the previous row's (so the two can never be taken for
        one another). The caller keeps the result: if the mark's outcome is unknown (it raised, or was cancelled, and may
        or may not have been written), the row now present tells whose it is by its `purged_at`, and only the caller's
        own row is put back to `previous` (`restore_purge`). Same refusals as `mark_purge`.
        """
        if getattr(backend, "tombstone_trace_key", None) is None:
            return None
        salt = getattr(backend, "trace_salt", None)
        if salt is None:
            raise ValueError("trace_pepper_unavailable")  # no pepper: never touch trace rows with a raw key
        if any(getattr(backend, name, None) is None for name in LEDGER_METHODS):
            raise ValueError("purge_unsupported")
        digest = key_digest(salt, key)
        existing = await backend.trace_purge_rows(digests=[digest])
        previous = dict(existing[0]) if existing else None
        clock = getattr(backend, "trace_clock", None)
        purged_at = float(await clock()) if clock is not None else time.time()
        if previous is not None:
            purged_at = max(purged_at, float(previous["purged_at"]) + 0.001)
        return PurgeMark(digest=digest, purged_at=purged_at, previous=previous)

    async def mark_purge(self, backend: Any, key: str, *, prepared: PurgeMark | None = None) -> PurgeMark | None:
        """Record the purge in the project's ledger, pending; call it before anything is removed. None when the backend has no trace log.

        From then on every writer (this process or another worker) stores rows for the key already tombstoned. Stored
        rows are only rewritten once `commit_purge` has committed the row. The ledger row as it was is kept in the returned mark, so a purge that
        then fails with the key still alive can put it back (`restore_purge`). `prepared` is what `prepare_purge` returned
        (made here when not given): the mark writes exactly its `purged_at`. A hosted backend that has a trace log
        but no ledger raises `purge_unsupported` (the purge cannot be made safe); no pepper raises
        `trace_pepper_unavailable`.
        """
        if prepared is None:
            prepared = await self.prepare_purge(backend, key)
            if prepared is None:
                return None
        await backend.mark_trace_purged(key, purged_at=prepared.purged_at)
        return prepared

    async def commit_purge(self, backend: Any, mark: PurgeMark) -> None:
        """The purge happened (the key is removed and its history purged): commit the ledger row. Call it before `finish_purge`.

        One UPDATE, compare-and-set on the mark's `purged_at`. Raises `trace_cleanup_incomplete` (retryable) when the row
        cannot be committed, or is no longer the one this mark wrote: the data is gone, the row stays pending, and a
        retry of the purge marks and commits it again. A cancellation or failure here arms a seal round, so a row that
        did commit before it landed is still finished by the sweep.
        """
        state = self._state(backend)
        try:
            committed = bool(await backend.commit_trace_purge(mark.digest, mark.purged_at))
        except BaseException as error:
            if not state.released and not state.closing:
                self._arm(state)
            if isinstance(error, Exception):
                # The exception type only: driver messages can quote rows (key names) and logs outlive a purge.
                logger.warning("trace purge could not be committed (%s); the purge is left for a retry", type(error).__name__)
                raise ValueError("trace_cleanup_incomplete") from None
            raise
        if not committed:
            raise ValueError("trace_cleanup_incomplete")

    async def restore_purge(self, backend: Any, mark: PurgeMark) -> bool:
        """Undo `mark_purge` for a purge that did not happen (the key is still alive): the ledger row goes back exactly as it was.

        Only the row this mark wrote is touched; a purge another worker recorded since stays. Returns whether the row was restored.
        """
        return bool(await backend.restore_trace_purged(mark.digest, mark.previous, mark.purged_at))

    async def finish_purge(self, backend: Any, key: str, *, timeout: float = DRAIN_TIMEOUT) -> int:
        """Drain the queue, then tombstone every stored row naming `key` under the trace lane (the purge is committed by now).

        `timeout` is one budget for the drain and the wait for the lane together (the lane always gets at least
        `FINISH_PURGE_LANE_MIN_WAIT`, so a drain that timed out is still followed by a tombstone attempt). Returns how many rows were
        rewritten. The tombstone runs while this store's lane is held, so no batch of this
        process is mid-insert, and it stamps the ledger row's `cleaned_at` when it is done. If the drain or the lane
        runs out of time, or the tombstone raises, this raises `trace_cleanup_incomplete` (retryable): the ledger
        already makes every writer scrub what is left, a repeated purge tombstones again, and the background sweep
        (`_sweep_purges`) finishes the committed row on its own. It never reports success while unfinished. Whenever it
        leaves without having finished (that includes a cancellation in the drain, the lane wait or the tombstone) it
        arms a seal round first, so the sweep always gets its turn.
        """
        if getattr(backend, "tombstone_trace_digest", None) is None:
            return 0
        salt = getattr(backend, "trace_salt", None)
        if not isinstance(salt, bytes):
            raise ValueError("trace_pepper_unavailable")
        digest = key_digest(salt, key)
        state = self._state(backend)
        finished = False
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(0.0, timeout)  # one budget for the drain and the lane together
            drained = await self.drain(backend, timeout=max(0.0, deadline - loop.time()))
            # A drain that used the whole budget still leaves the lane a short, bounded wait, so the tombstone is attempted.
            held = await _acquire(state.sem, max(FINISH_PURGE_LANE_MIN_WAIT, deadline - loop.time()))
            rows = 0
            failed = not held
            try:
                if held:
                    try:
                        for ledger_row in await backend.trace_purge_rows(digests=[digest], committed_only=True):
                            rows += await _finish_ledger_row(backend, ledger_row)
                    except Exception as error:
                        failed = True
                        # The exception type only: driver messages can quote rows (key names) and logs outlive a purge.
                        logger.warning("trace tombstone failed (%s); the purge is left for a retry", type(error).__name__)
            finally:
                if held:
                    state.sem.release()
            if failed or not drained:
                raise ValueError("trace_cleanup_incomplete")
            finished = True
            return rows
        finally:
            if not finished and not state.released and not state.closing:
                self._arm(state)  # the next seal round runs the sweep, so an unretried purge still finishes

    async def purge_key(self, backend: Any, key: str, *, timeout: float = DRAIN_TIMEOUT) -> int:
        """`mark_purge`, `commit_purge` and `finish_purge` in one call (the caller has removed the key's data by now); returns how many stored rows were rewritten."""
        mark = await self.mark_purge(backend, key)
        if mark is not None:
            await self.commit_purge(backend, mark)
        return await self.finish_purge(backend, key, timeout=timeout)

    async def _insert(self, backend: Any, batch: list[dict[str, Any]]) -> int:
        """Store a batch; returns how many rows were stored. Drops (and counts) what the store refuses.

        A backend with `append_trace_events` takes the batch in one statement; if that raises, or the backend has
        none, rows go one at a time so a single bad row costs only itself.
        """
        bulk = getattr(backend, "append_trace_events", None)
        if bulk is not None:
            try:
                return int(await bulk(batch))
            except Exception as error:
                logger.warning("trace batch write failed (%s); retrying row by row", type(error).__name__)
        stored = 0
        for row in batch:
            try:
                stored += 1 if await backend.append_trace_event(row) else 0
            except Exception as error:
                self.count_drop()
                # The exception type only: driver messages can quote the row (key names) and logs outlive a purge.
                logger.warning(
                    "trace event write failed (%s; trace_drop_total=%d)", type(error).__name__, self.drop_total
                )
        return stored

    def abandon(self, backend: Any) -> int:
        """Give up on this store's rows that have not landed: clear its queue, stop its writer, count them as drops.

        For a store that is closing and did not drain in time: left alone, the writer would keep inserting into a
        closed pool (one warning and one drop per row). Returns how many rows were abandoned (the queued ones plus
        the batch in flight, if any).
        """
        state = self._seals.get(id(backend))
        if state is None:
            return 0
        state.closing = True  # a row recorded from now on is dropped, not given a new writer
        pending = state.enqueued - state.done
        queued = len(state.queue)
        state.queue.clear()
        self._queued -= queued
        self._finish(state, queued)  # the cleared rows will never be written: waiters need not wait for them
        writer, state.writer = state.writer, None
        if writer is not None and not writer.done():
            writer.cancel()  # its in-flight batch counts itself done on the way out
        if pending:
            self.count_drop(pending)
        return pending

    def _discard_queue(self, state: _SealState) -> None:
        """Drop whatever is still queued for a store that is going away: out of the process-wide count, counted as drops."""
        queued = len(state.queue)
        if not queued:
            return
        state.queue.clear()
        self._queued -= queued
        self._finish(state, queued)
        self.count_drop(queued)

    def _finish(self, state: _SealState, count: int) -> None:
        state.done += count
        for item in list(state.waiters):
            target, future = item
            if state.done >= target:
                state.waiters.remove(item)
                if not future.done():
                    future.set_result(None)

    def _state(self, backend: Any) -> _SealState:
        state = self._seals.get(id(backend))
        if state is None:
            state = self._seals[id(backend)] = _SealState(backend)
        return state

    def _after_write(self, state: _SealState, stored: int) -> None:
        """Count stored rows; seal at `seal_batch` rows (as its own task, so the writer keeps draining), else make sure a timer is running."""
        state.unsealed += stored
        if state.unsealed >= self.seal_batch:
            if not state.seal_queued:
                state.seal_queued = True
                self._spawn(state.backend, self._seal_state(state))
        elif state.timer is None:
            self._arm(state)

    def _arm(self, state: _SealState) -> None:
        if state.timer is not None and not state.timer.done():
            return  # one timer at a time: replacing a running one would leave it untracked
        state.timer = asyncio.get_running_loop().create_task(self._seal_later(state))

    async def _seal_later(self, state: _SealState) -> None:
        # Only the wait can be cancelled. The seal itself runs as its own tracked task, so cancelling this timer
        # (close, eviction) does not cancel a seal. Closing the pool under a running seal still ends it; its rows
        # then stay unsealed and the next seal picks them up (`_finish_interrupted_seal` completes a half-stamped one).
        await self._sleep(self.seal_interval)
        state.timer = None
        self._spawn(state.backend, self._seal_state(state))

    async def seal(self, backend: Any) -> str | None:
        """Seal this store's unsealed rows now. One seal at a time per store; never raises.

        Returns the id of the last seal written, or None (nothing unsealed, or the attempt failed and
        was counted and re-armed for later).
        """
        return await self._seal_state(self._state(backend))

    async def _seal_state(self, state: _SealState) -> str | None:
        async with state.lock:
            state.seal_queued = False
            if state.released:
                return None
            timer, state.timer = state.timer, None
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)  # the timer only sleeps; safe to reap
            state.unsealed = 0
            seal_id: str | None = None
            try:
                # Finish unfinished purges first (never raises). It takes the project's mutation exclusion before the
                # trace lane, the same order a purge uses, and gives both back before the seal below takes the lane.
                if await self._sweep_purges(state.backend):
                    self._arm(state)  # some are left (a full round, a failed item, or a mutation running): look again in one interval
                async with state.sem:  # the writer waits its turn; recalls never touch this
                    for _ in range(20):  # a backlog larger than SEAL_LIMIT takes several seals
                        sealed_id, count, skipped = await _seal_batch(state.backend, SEAL_LIMIT)
                        seal_id = sealed_id or seal_id
                        if skipped:
                            # Another worker holds the seal lock. The rows stay unsealed; without a timer they
                            # would wait for the next write, which may never come, so look again in one interval.
                            self._arm(state)
                            break
                        if count < SEAL_LIMIT:
                            break
            except Exception as error:
                self.seal_failure_total += 1
                logger.warning(
                    "trace seal failed (%s; trace_seal_failure_total=%d); rows stay unsealed for the next batch",
                    type(error).__name__,
                    self.seal_failure_total,
                )
                self._arm(state)
            return seal_id

    async def _sweep_purges(self, backend: Any) -> bool:
        """Finish the purges whose tombstone never completed: up to PURGE_SWEEP_LIMIT committed ledger rows with `cleaned_at` NULL.

        Runs at the start of a seal round, and only while it holds the project's mutation exclusion in try mode (the
        guard the runtime registered in `attach`): when a mutation of the project is running, in this process or
        on Postgres in another worker, the round is skipped (this returns True, so the caller arms another round).
        That is the invariant that keeps the sweep from overtaking a purge in flight: a purge holds the same exclusion
        from its ledger mark to its end, so a ledger row it has marked is never finished, or its undo (`restore_purge`)
        raced, by the sweep. Under the exclusion it takes the trace lane and, on Postgres, the per-schema seal lock (a
        worker that cannot take it skips, and the holder sweeps). While it holds the exclusion every wait is short and
        bounded, because the project's mutations queue behind it: the lane (`SWEEP_LANE_WAIT`), the pool connection of
        the seal lock and each ledger or tombstone statement (`bounded_pool_waits`, 2 s) and the exclusion's own try
        acquire; when one runs out the sweep gives the exclusion back and answers "pending", so the round re-arms. Each row is
        tombstoned by `tombstone_trace_digest`, whose cutoff (`rewritten_at`, no bound while it is NULL) is read from the
        ledger inside the UPDATE, and then stamped `cleaned_at`. A row that fails is counted in
        `purge_sweep_failure_total` and stays pending for the next round; nothing here raises. Returns whether ledger
        rows are still pending afterwards (a backlog larger than one round, a failed item, a round skipped because a
        mutation holds the exclusion or because another worker holds the seal lock, or any error), so the caller
        arms another round instead of waiting for a write that may never come: it returns False only when it looked
        and found nothing left. A store with no registered guard (a recorder used without the runtime) has no
        mutations to exclude. A PENDING (uncommitted) row is not the sweep's: the ledger holds no key name to check
        whether the key is still alive, so a purge that died between its removal and its commit is finished by the next
        purge of that key (which commits it).
        """
        if any(getattr(backend, name, None) is None for name in LEDGER_METHODS):
            return False
        if not isinstance(getattr(backend, "trace_salt", None), bytes):
            return False  # no pepper, or one that does not match the stored digests: nothing can be tombstoned (quietly)
        state = self._state(backend)
        bounded = getattr(backend, "bounded_pool_waits", None)
        try:
            with bounded() if bounded is not None else contextlib.nullcontext():
                if not await backend.trace_purge_rows(unfinished_only=True, limit=1):
                    return False
                async with self._project_exclusion(backend) as held:
                    if not held:
                        return True
                    # Every wait from here on is short: the project's mutations are blocked while this is held.
                    if not await _acquire(state.sem, SWEEP_LANE_WAIT):
                        return True  # a trace job holds the lane: give the exclusion back, look again in one interval
                    try:
                        guard = getattr(backend, "trace_seal_guard", None)
                        if guard is None:
                            return await self._sweep_pending(backend)
                        async with guard() as acquired:
                            return await self._sweep_pending(backend) if acquired else True  # not checked: look again
                    finally:
                        state.sem.release()
        except asyncio.TimeoutError:
            return True  # a bounded pool wait ran out: skipped, not failed; the round re-arms
        except Exception as error:
            self._count_sweep_failure(error)
            return True

    @contextlib.asynccontextmanager
    async def _project_exclusion(self, backend: Any):
        """The project's mutation exclusion in try mode: yields whether it is held (always True without a registered guard)."""
        entry = self._exclusions.get(id(backend))
        if entry is None or entry[0] is not backend:
            yield True
            return
        async with entry[1]() as held:
            yield bool(held)

    async def _sweep_pending(self, backend: Any) -> bool:
        rows = await backend.trace_purge_rows(unfinished_only=True, limit=PURGE_SWEEP_LIMIT)
        for row in rows:
            try:
                await _finish_ledger_row(backend, row)
            except asyncio.TimeoutError:
                raise  # a bounded pool wait ran out: stop the round (the caller treats it as skipped)
            except Exception as error:
                self._count_sweep_failure(error)
        return bool(rows) and bool(await backend.trace_purge_rows(unfinished_only=True, limit=1))

    async def attach(self, backend: Any, *, exclusion: Callable[[], Any] | None = None) -> None:
        """Called when a store is opened: if it has committed purges whose tombstone never finished (a restart, a lost worker),
        arm a seal round, whose sweep finishes them even if no row is ever written to this project again.

        `exclusion` is the runtime's try-guard for this project's durable mutations: a callable returning an async
        context manager that yields whether the exclusion is held, without waiting (see `_sweep_purges`). It is
        registered first, whatever the store holds, and dropped when the store is released. The recorder never imports
        the runtime, so this callback is the only link between them.

        Cheap (one ledger read), skips a store without a trace log, ledger or pepper, creates no per-store state when
        nothing is pending, and never raises: it must not fail opening a project.
        """
        if exclusion is not None:
            self._exclusions[id(backend)] = (backend, exclusion)
        try:
            if (
                not hasattr(backend, "append_trace_event")
                or not isinstance(getattr(backend, "trace_salt", None), bytes)
                or any(getattr(backend, name, None) is None for name in LEDGER_METHODS)
            ):
                return
            if not await backend.trace_purge_rows(unfinished_only=True, limit=1):
                return
            state = self._state(backend)
            if not state.released and not state.closing:
                self._arm(state)
        except Exception as error:
            # The exception type only: driver messages can quote rows and logs outlive a purge.
            logger.warning("pending trace purges could not be looked up when the store opened (%s)", type(error).__name__)

    def _count_sweep_failure(self, error: Exception) -> None:
        self.purge_sweep_failure_total += 1
        # The exception type only: driver messages can quote rows (key names) and logs outlive a purge.
        logger.warning(
            "trace purge sweep failed (%s; trace_purge_sweep_failure_total=%d); the purge stays pending",
            type(error).__name__,
            self.purge_sweep_failure_total,
        )

    async def prune(self, backend: Any, older_than: float) -> dict[str, Any]:
        """Retention for one store (see `prune_trace`), taking the seal lock and the trace lane per chunk.

        The lane is held for one chunk of at most PRUNE_EVENT_SEALS seals at a time and released in between, so the
        writer drains its queue between chunks and a large prune never makes the bounded queue overflow. A call
        stops after PRUNE_MAX_ROWS rows and answers `more: True`. On Postgres each chunk also takes the per-schema
        seal lock, so two workers never prune at once; a worker that cannot get it at the start returns zeros with
        `skipped: True`, and one that loses it later stops with `more: True`.
        """
        state = self._state(backend)
        chunks, more = await plan_prune(backend, older_than)
        seals_pruned = rows_pruned = 0
        guard = getattr(backend, "trace_seal_guard", None)
        for chunk in chunks:
            async with state.lock, state.sem:
                if guard is None:
                    seals, rows = await prune_chunk(backend, older_than, chunk)
                else:
                    async with guard() as acquired:
                        if not acquired:
                            if not seals_pruned:
                                return {"seals_pruned": 0, "rows_pruned": 0, "skipped": True}
                            more = True
                            break
                        seals, rows = await prune_chunk(backend, older_than, chunk)
            seals_pruned += seals
            rows_pruned += rows
        result: dict[str, Any] = {"seals_pruned": seals_pruned, "rows_pruned": rows_pruned}
        if more and seals_pruned:
            result["more"] = True
        return result

    async def seal_and_release(self, backend: Any) -> None:
        """Final seal for a store that is about to close; forgets its seal state and its registered exclusion. Never raises."""
        try:
            state = self._seals.get(id(backend))
            if state is None:
                return
            try:
                await self._seal_state(state)
            finally:
                state.released = True
                state.closing = True
                writer, state.writer = state.writer, None
                if writer is not None and not writer.done():
                    writer.cancel()  # a writer must not outlive the store it writes to
                self._discard_queue(state)  # rows queued with no writer to land them
                timer, state.timer = state.timer, None  # a failed final seal re-armed; the store is going away
                if self._seals.get(id(backend)) is state:
                    del self._seals[id(backend)]
                if timer is not None:
                    timer.cancel()
                    await asyncio.gather(timer, return_exceptions=True)
        finally:
            self._drop_exclusion(backend)  # also for a store that never had trace state (no pepper, nothing recorded)

    def forget_store(self, backend: Any) -> None:
        """Drop everything registered for a store that never finished opening: its exclusion, its seal state and timer.

        No final seal (there is nothing to seal) and no await: for the cleanup of a plane open that failed, timed out or
        was cancelled, which may have got as far as `attach`.
        """
        state = self._seals.pop(id(backend), None)
        if state is not None:
            state.released = True
            state.closing = True
            timer, state.timer = state.timer, None
            if timer is not None:
                timer.cancel()
            self._discard_queue(state)
        self._drop_exclusion(backend)

    def _drop_exclusion(self, backend: Any) -> None:
        entry = self._exclusions.get(id(backend))
        if entry is not None and entry[0] is backend:
            del self._exclusions[id(backend)]

    def start_final_seal(self, backend: Any) -> asyncio.Task:
        """Run `seal_and_release` as a tracked task (the loop keeps only a weak reference to a running one) and return it."""
        task = asyncio.get_running_loop().create_task(self.seal_and_release(backend))
        self._tasks[task] = backend
        task.add_done_callback(self._forget)
        return task

    async def seal_and_release_within(self, backend: Any, timeout: float) -> bool:
        """`seal_and_release` as a tracked task, waited on for at most `timeout` seconds; True when it finished.

        Running out of time stops the waiting, not the seal: this call does not cancel it, so it keeps running
        (a caller that is cancelled while waiting leaves it running too). Whoever closes the pool under it ends it.
        """
        task = self.start_final_seal(backend)
        done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout))
        if done:
            task.result()  # a failure is the caller's to log (the exception type only)
        return bool(done)

    async def drain(self, backend: Any = None, timeout: float | None = DRAIN_TIMEOUT) -> bool:
        """Wait until the rows queued so far are stored (all stores, or only `backend`'s), and for the seals already running.

        Only what exists when this is called counts: rows recorded afterwards, however steadily, never extend the
        wait. Bounded by `timeout` seconds (None waits without limit); returns False if it ran out, True when
        drained. Timing out cancels nothing: the writer and any seal carry on.
        """
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + max(0.0, timeout)

        def remaining() -> float | None:
            return None if deadline is None else max(0.0, deadline - loop.time())

        states = [state for state in list(self._seals.values()) if backend is None or state.backend is backend]
        for state, target in [(state, state.enqueued) for state in states]:
            if state.done >= target:
                continue
            future = loop.create_future()
            state.waiters.append((target, future))
            try:
                await asyncio.wait_for(future, remaining())
            except asyncio.TimeoutError:
                return False
            finally:
                if (target, future) in state.waiters:
                    state.waiters.remove((target, future))
        # Seals spawned by those writes are tracked by now. A snapshot, waited on without cancelling.
        pending = [
            task
            for task, owner in list(self._tasks.items())
            if not task.done() and (backend is None or owner is backend)
        ]
        if pending:
            _, still = await asyncio.wait(pending, timeout=remaining())
            if still:
                return False
        return True

    async def close(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Land pending writes, then seal every store once more and stop the timers; each phase bounded by `timeout` seconds.

        Rows that are still not stored when the drain runs out (a hung insert) are abandoned and counted in
        `drop_total`. A final seal that does not finish in the second `timeout` is given up (counted in
        `seal_failure_total`); its rows stay unsealed and the next seal picks them up.
        """
        if not await self.drain(timeout=timeout):
            for state in list(self._seals.values()):
                self.abandon(state.backend)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        for state in list(self._seals.values()):
            if not await self.seal_and_release_within(state.backend, max(0.0, deadline - loop.time())):
                self.seal_failure_total += 1
                logger.warning("final trace seal did not finish before close timed out; it is left running")
        for state in list(self._seals.values()):  # whatever a timeout left registered
            state.released = True
            self._discard_queue(state)
            timer, state.timer = state.timer, None
            if timer is not None:
                timer.cancel()
            self._seals.pop(id(state.backend), None)
        self._exclusions.clear()  # every store is going away (including those that never had trace state)
        await self.drain(timeout=max(0.0, deadline - loop.time()))
