"""Best-effort, non-blocking trace event writes for the hosted runtime.

Recall builds the row, hands it to `record`, and returns. The write runs in a background task,
so a slow or locked store never delays recall, and a failed write is logged and counted in
`drop_total` (exported as `trace_drop_total` on /health), never raised.

Seals (spec 5.2): written rows are sealed into the `memory_events` hash chain as one `trace_seal`
event, 500 rows or 60 s after the first unsealed write, and once more when a store closes.
Sealing runs in background tasks under a per-store lock and never fails or delays a recall; a
failed seal is counted in `seal_failure_total` and retried, the rows simply stay unsealed. A round
skipped because another worker holds the Postgres seal lock re-arms the timer the same way.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from bilinc.core.event_ledger import EventOperation
from bilinc.core.trace import batch_hash, canonical_event_hash

logger = logging.getLogger(__name__)

SEAL_LIMIT = 5000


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


async def _finish_interrupted_seal(backend: Any, rows: list[dict[str, Any]]) -> tuple[str, int] | None:
    """If the latest seal was appended but its rows were not (all) stamped, stamp the rest with that same seal.

    A stamp can fail after the ledger append (store hiccup). Writing a second seal over the same rows would leave
    the first one verifying as `checked 0` (a false alarm), so the retry completes the first. The unsealed rows are
    only claimed when the seal's own `batch_hash` proves they are exactly its missing rows: the already stamped
    rows plus the oldest unsealed ones must re-hash to it. Anything else is left to a normal new seal.
    Returns (seal id, rows stamped now), or None when there is nothing to finish.
    """
    latest = await backend.list_memory_events(operation=EventOperation.TRACE_SEAL.value, newest_first=True, limit=1)
    if not latest:
        return None
    seal = latest[0]
    body = seal.payload_json
    body = json.loads(body) if isinstance(body, str) else (body or {})
    count = body.get("count")
    if not isinstance(count, int) or not body.get("batch_hash"):
        return None
    stamped = await backend.list_trace_events(sealed_by=seal.id)
    missing = count - len(stamped)
    if missing <= 0 or missing > len(rows):
        return None
    rest = rows[:missing]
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
    finished = await _finish_interrupted_seal(backend, rows)
    if finished is not None:
        return finished
    payload = {
        "from_id": rows[0]["id"],
        "to_id": rows[-1]["id"],
        "count": len(rows),
        "batch_hash": batch_hash([row["event_hash"] for row in rows]),
    }
    # The store's own append path, so the seal joins the hash chain. (The stateplane wrapper
    # swallows errors and returns nothing, which a seal must not do.)
    event = await backend.append_memory_event(
        operation=EventOperation.TRACE_SEAL.value,
        subject=f"trace:{rows[0]['id']}..{rows[-1]['id']}",
        source="bilinc.cloud.trace",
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


def _is_tombstoned(row: dict[str, Any]) -> bool:
    payload = row.get("payload") or {}
    if payload.get("purged") is True:  # write events
        return True
    results = payload.get("results")  # recall events
    return isinstance(results, list) and any(isinstance(item, dict) and item.get("purged") for item in results)


async def verify_trace_seal(backend: Any, seal_id: str) -> dict[str, Any]:
    """Re-check one seal from the stored rows.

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
    tombstoned = sum(1 for row in rows if _is_tombstoned(row))
    salt = getattr(backend, "trace_salt", None)
    rows_ok = salt is not None and all(canonical_event_hash(row, salt) == row["event_hash"] for row in rows)
    batch_ok = len(rows) == seal.get("count") and batch_hash([row["event_hash"] for row in rows]) == seal.get(
        "batch_hash"
    )
    return {"checked": len(rows), "ok": bool(rows_ok and batch_ok), "tombstoned": tombstoned}


@dataclass
class _SealState:
    """Seal bookkeeping for one store. Holds the backend so its id cannot be reused while the state lives."""

    backend: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    unsealed: int = 0
    timer: asyncio.Task | None = None
    released: bool = False


class TraceRecorder:
    def __init__(
        self,
        *,
        seal_interval: float = 60.0,
        seal_batch: int = 500,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.seal_interval = seal_interval
        self.seal_batch = seal_batch
        self._sleep = sleep  # injected by tests so no real 60 s wait is needed
        #: Seal attempts that raised; their rows stay unsealed and join the next batch.
        self.seal_failure_total = 0
        self._seals: dict[int, _SealState] = {}
        #: Rows that never reached the store (write raised, or the row could not be built).
        self.drop_total = 0
        # Strong references: the event loop keeps only weak ones to running tasks.
        self._tasks: dict[asyncio.Task, Any] = {}

    def record(self, backend: Any, row: dict[str, Any]) -> None:
        """Schedule the write and return at once; never awaits the store."""
        if backend is None or not hasattr(backend, "append_trace_event"):
            return
        self._spawn(backend, self._write(backend, row))

    def count_drop(self) -> None:
        self.drop_total += 1

    def _spawn(self, backend: Any, coroutine) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks[task] = backend
        task.add_done_callback(self._forget)

    def _forget(self, task: asyncio.Task) -> None:
        self._tasks.pop(task, None)

    async def _write(self, backend: Any, row: dict[str, Any]) -> None:
        try:
            await backend.append_trace_event(row)
        except Exception:
            self.count_drop()
            logger.warning("trace event write failed (trace_drop_total=%d)", self.drop_total, exc_info=True)
            return
        await self._after_write(backend)

    def _state(self, backend: Any) -> _SealState:
        state = self._seals.get(id(backend))
        if state is None:
            state = self._seals[id(backend)] = _SealState(backend)
        return state

    async def _after_write(self, backend: Any) -> None:
        """Count the write; seal at `seal_batch` rows, else make sure a timer is running for this store."""
        state = self._state(backend)
        state.unsealed += 1
        if state.unsealed >= self.seal_batch:
            await self._seal_state(state)
        elif state.timer is None:
            self._arm(state)

    def _arm(self, state: _SealState) -> None:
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
            if state.released:
                return None
            timer, state.timer = state.timer, None
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)  # the timer only sleeps; safe to reap
            state.unsealed = 0
            seal_id: str | None = None
            try:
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
            except Exception:
                self.seal_failure_total += 1
                logger.warning(
                    "trace seal failed (trace_seal_failure_total=%d); rows stay unsealed for the next batch",
                    self.seal_failure_total,
                    exc_info=True,
                )
                self._arm(state)
            return seal_id

    async def seal_and_release(self, backend: Any) -> None:
        """Final seal for a store that is about to close; forgets its seal state. Never raises."""
        state = self._seals.get(id(backend))
        if state is None:
            return
        try:
            await self._seal_state(state)
        finally:
            state.released = True
            timer, state.timer = state.timer, None  # a failed final seal re-armed; the store is going away
            if self._seals.get(id(backend)) is state:
                del self._seals[id(backend)]
            if timer is not None:
                timer.cancel()
                await asyncio.gather(timer, return_exceptions=True)

    async def drain(self, backend: Any = None) -> None:
        """Wait for pending writes (all, or only those aimed at `backend`). Tests call this instead of sleeping."""
        while True:
            # A finished task can linger until its done-callback runs; skip it, or this loop would spin
            # without ever yielding to the event loop.
            pending = [
                task
                for task, owner in list(self._tasks.items())
                if not task.done() and (backend is None or owner is backend)
            ]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        """Land pending writes, then seal every store once more and stop the timers."""
        await self.drain()
        for state in list(self._seals.values()):
            await self.seal_and_release(state.backend)
        await self.drain()
