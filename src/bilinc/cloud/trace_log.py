"""Best-effort, non-blocking trace event writes for the hosted runtime.

Recall builds the row, hands it to `record`, and returns. The write runs in a background task,
so a slow or locked store never delays recall, and a failed write is logged and counted in
`drop_total` (exported as `trace_drop_total` on /health), never raised.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class TraceRecorder:
    def __init__(self, *, seal_interval: float = 60.0, seal_batch: int = 500) -> None:
        self.seal_interval = seal_interval
        self.seal_batch = seal_batch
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

    async def _after_write(self, backend: Any) -> None:
        """Seal trigger; filled in by Task 4."""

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
        await self.drain()
