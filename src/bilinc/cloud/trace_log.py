"""Best-effort, non-blocking trace event writes for the hosted runtime.

Recall builds the row, hands it to `record`, and returns. `record` only appends to a bounded in-memory queue
(one per store); ONE writer task per store drains it in batches, so a slow or locked store never delays recall
and trace work never fans out into one task and one pool connection per row. A row that cannot be queued (queue
full) or stored is counted in `drop_total` (exported as `trace_drop_total` on /health), never raised. A recall
whose row could not even be built still returns a `recall_id` (the caller must not fail), but the drop is
counted, so that id may point at nothing; `trace_drop_total` is the measure of how often that happens.

Trace inserts and seals share a per-store semaphore of one, so trace work holds at most one pool connection
while a seal runs (its lock connection plus one more for the ledger append and stamps) and never more than
that; the project pool has four, so recalls always have connections left.

Seals (spec 5.2): written rows are sealed into the `memory_events` hash chain as one `trace_seal`
event, 500 rows or 60 s after the first unsealed write, and once more when a store closes.
Sealing runs in background tasks under a per-store lock and never fails or delays a recall; a
failed seal is counted in `seal_failure_total` and retried, the rows simply stay unsealed. A round
skipped because another worker holds the Postgres seal lock re-arms the timer the same way.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from bilinc.core.event_ledger import EventOperation
from bilinc.core.trace import batch_hash, canonical_event_hash, key_digest, scrub_purged_keys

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
#: Purged keys remembered per store (by digest) so a row recorded after the purge cannot bring the name back.
PURGED_TTL = 900.0
PURGED_MAX = 4096
#: How long a follow-up tombstone waits for the trace lane (a batch that was in flight when a purge timed out).
TOMBSTONE_FOLLOWUP_TIMEOUT = 120.0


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
        raise ValueError("trace_pepper_unavailable")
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
    #: `key_digest` -> monotonic time of a purge done in this process; bounded by PURGED_TTL and PURGED_MAX.
    purged: dict = field(default_factory=dict)
    #: `key_digest` -> wall time the key was written again (commit/revise/confirm) after its purge. Only rows built
    #: before that time are scrubbed for the digest; always a subset of `purged`.
    rewritten: dict = field(default_factory=dict)
    #: Follow-up tombstones waiting for the lane; cancelled when the store's rows are abandoned or it closes.
    followups: set = field(default_factory=set)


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
        #: Seal attempts that raised; their rows stay unsealed and join the next batch.
        self.seal_failure_total = 0
        self._seals: dict[int, _SealState] = {}
        #: Rows that never reached the store (queue full, write raised, or the row could not be built).
        self.drop_total = 0
        # Strong references to seal tasks: the event loop keeps only weak ones to running tasks.
        self._tasks: dict[asyncio.Task, Any] = {}

    def record(self, backend: Any, row: dict[str, Any]) -> None:
        """Queue the row for the store's writer and return at once; never awaits the store. A full queue drops and counts the row."""
        if backend is None or not hasattr(backend, "append_trace_event"):
            return
        state = self._state(backend)
        if len(state.queue) >= self.max_queue or self._queued >= self.max_total:
            self.count_drop()
            return
        state.queue.append(row)
        self._queued += 1
        state.enqueued += 1
        if state.writer is None:
            state.writer = asyncio.get_running_loop().create_task(self._run_writer(state))

    def count_drop(self, count: int = 1) -> None:
        self.drop_total += count

    def _spawn(self, backend: Any, coroutine) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks[task] = backend
        task.add_done_callback(self._forget)

    def _forget(self, task: asyncio.Task) -> None:
        self._tasks.pop(task, None)

    async def _run_writer(self, state: _SealState) -> None:
        """The store's one writer: take up to WRITE_BATCH queued rows, insert them, repeat until the queue is empty."""
        try:
            while state.queue:
                async with state.sem:
                    # Take the rows only once the lane is free: while a seal holds it they stay in the (bounded) queue.
                    batch = [state.queue.popleft() for _ in range(min(len(state.queue), WRITE_BATCH))]
                    self._queued -= len(batch)
                    try:
                        batch = self._scrub(state, batch)
                        stored = await self._insert(state.backend, batch)
                        if stored:
                            # Before the batch counts as done, so a drain that returns already sees the seal task / timer.
                            self._after_write(state, stored)
                    finally:
                        self._finish(state, len(batch))
        finally:
            if state.writer is asyncio.current_task():  # `abandon` may have handed the slot to a newer writer
                state.writer = None

    def _scrub(self, state: _SealState, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rewrite rows that name a key purged in this process to the tombstone form, just before they are stored.

        A key that was written again after its purge (`note_rewritten`) is only scrubbed in rows built before that.
        """
        salt = getattr(state.backend, "trace_salt", None)
        if not state.purged or not isinstance(salt, bytes):
            return batch
        cutoff = time.monotonic() - PURGED_TTL
        for digest in [d for d, at in state.purged.items() if at < cutoff]:
            self._forget_purged(state, digest)
        if not state.rewritten:
            return [scrub_purged_keys(row, state.purged, salt) for row in batch]
        scrubbed = []
        for row in batch:
            at = row.get("at")
            live = {
                digest: seen
                for digest, seen in state.purged.items()
                if digest not in state.rewritten or (isinstance(at, (int, float)) and at < state.rewritten[digest])
            }
            scrubbed.append(scrub_purged_keys(row, live, salt))
        return scrubbed

    @staticmethod
    def _forget_purged(state: _SealState, digest: str) -> None:
        state.purged.pop(digest, None)
        state.rewritten.pop(digest, None)

    def note_purged(self, backend: Any, key: str) -> None:
        """Remember that `key` was purged in this process: rows still to be written are stored tombstoned.

        Closes the race where a recall computed its results before a purge but is recorded after it. Only this
        process knows; another worker's queued rows are not covered (see `tombstone_key`).
        """
        salt = getattr(backend, "trace_salt", None)
        if not isinstance(salt, bytes):
            return
        state = self._state(backend)
        digest = key_digest(salt, key)
        state.rewritten.pop(digest, None)  # a new purge covers every row built so far, whatever a rewrite said
        state.purged[digest] = time.monotonic()
        while len(state.purged) > PURGED_MAX:
            self._forget_purged(state, next(iter(state.purged)))

    def note_rewritten(self, backend: Any, key: str) -> None:
        """Remember that `key` was written again after a purge: rows built from now on keep its name.

        Without this, a recall or write event for the re-created key would be stored tombstoned for the rest of
        PURGED_TTL. Rows built before this call (a straggler from before the purge) are still scrubbed. Call it
        before building the row that records the write. A no-op for a key this process has not purged.
        """
        salt = getattr(backend, "trace_salt", None)
        state = self._seals.get(id(backend))
        if state is None or not state.purged or not isinstance(salt, bytes):
            return
        digest = key_digest(salt, key)
        if digest in state.purged:
            state.rewritten.setdefault(digest, time.time())  # the first rewrite counts; later ones must not re-scrub rows built after it

    async def tombstone_key(self, backend: Any, key: str, *, timeout: float = DRAIN_TIMEOUT) -> tuple[int, bool]:
        """Land the queued rows, then tombstone every stored row that names `key`; returns `(rows rewritten, pending)`.

        The key is remembered (`note_purged`) while the trace lane is held, so no insert is in flight when the
        tombstone statement runs and every row written afterwards by this process is rewritten on its way in.
        If the queue does not drain or the lane stays busy within `timeout`, the purge goes ahead anyway:
        the remembered key still scrubs whatever is written later. A batch the writer had already scrubbed (it
        names the key) and is still inserting when the lane timed out would commit after the statement, so in
        that case a follow-up tombstone waits for the lane and runs again once that batch is stored, and
        `pending` is True: the trace part of the purge is not finished yet. Not covered: a row queued in ANOTHER
        worker process (each worker has its own queue), which can still be stored with the name for as long as
        it takes that worker to write it (seconds, bounded by its drain/seal cadence); a repeated purge of the
        same key clears it.
        """
        tombstone = getattr(backend, "tombstone_trace_key", None)
        if tombstone is None:
            return 0, False
        if getattr(backend, "trace_salt", None) is None:
            raise ValueError("trace_pepper_unavailable")  # no pepper: never touch trace rows with a raw key
        await self.drain(backend, timeout=timeout)
        state = self._state(backend)
        held = False
        try:
            await asyncio.wait_for(state.sem.acquire(), timeout)
            held = True
        except asyncio.TimeoutError:
            pass
        try:
            self.note_purged(backend, key)
            rows = int(await tombstone(key))
        finally:
            if held:
                state.sem.release()
        if not held:
            task = asyncio.get_running_loop().create_task(self._tombstone_when_free(state, key, tombstone))
            state.followups.add(task)
            self._tasks[task] = backend
            task.add_done_callback(lambda done: (self._forget(done), state.followups.discard(done)))
        return rows, not held

    async def _tombstone_when_free(self, state: _SealState, key: str, tombstone: Callable[[str], Awaitable[Any]]) -> None:
        """Run the tombstone again once the lane frees, i.e. after any batch that was in flight has been stored."""
        try:
            await asyncio.wait_for(state.sem.acquire(), TOMBSTONE_FOLLOWUP_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("follow-up trace tombstone gave up waiting for the trace lane")
            return
        try:
            if not state.released:
                await tombstone(key)
        except Exception as error:
            logger.warning("follow-up trace tombstone failed (%s)", type(error).__name__)
        finally:
            state.sem.release()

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
        pending = state.enqueued - state.done
        queued = len(state.queue)
        state.queue.clear()
        self._queued -= queued
        self._finish(state, queued)  # the cleared rows will never be written: waiters need not wait for them
        writer, state.writer = state.writer, None  # a row recorded from now on gets a fresh writer, not a dying one
        if writer is not None and not writer.done():
            writer.cancel()  # its in-flight batch counts itself done on the way out
        for task in list(state.followups):
            task.cancel()  # the batch it waited for will never land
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
        # Only the wait can be cancelled. The seal itself runs as a tracked task, so a cancel (close,
        # eviction) can never stop it between appending the ledger event and stamping the rows.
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
        """Final seal for a store that is about to close; forgets its seal state. Never raises."""
        state = self._seals.get(id(backend))
        if state is None:
            return
        try:
            await self._seal_state(state)
        finally:
            state.released = True
            self._discard_queue(state)  # rows queued with no writer to land them
            timer, state.timer = state.timer, None  # a failed final seal re-armed; the store is going away
            if self._seals.get(id(backend)) is state:
                del self._seals[id(backend)]
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)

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
            try:
                await asyncio.wait_for(self.seal_and_release(state.backend), max(0.0, deadline - loop.time()))
            except asyncio.TimeoutError:
                self.seal_failure_total += 1
                logger.warning("final trace seal did not finish before close timed out")
        for state in list(self._seals.values()):  # whatever a timeout left registered
            state.released = True
            self._discard_queue(state)
            timer, state.timer = state.timer, None
            if timer is not None:
                timer.cancel()
            self._seals.pop(id(state.backend), None)
        await self.drain(timeout=max(0.0, deadline - loop.time()))
