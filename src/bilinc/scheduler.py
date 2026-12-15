"""Source-only Phase 7 background scheduler and job orchestration.

This module supports the internal StatePlane runtime. It is intentionally
excluded from the public cloud-only wheel and sdist; callers importing it must
run from the source/runtime distribution.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from bilinc.core.stateplane import StatePlane
from bilinc.jobs import (
    background_consolidation_job,
    decay_pass_job,
    entity_linking_backlog_job,
    health_metrics_report_job,
    kg_maintenance_job,
)


JobHandler = Callable[[], Awaitable[Dict[str, Any]]]


logger = logging.getLogger(__name__)


def initial_delay_from_env() -> float:
    """First-tick delay for servers: BILINC_SCHEDULER_INITIAL_DELAY (default 120 s) plus jitter.

    The delay lets a server answer its client before the first tick's jobs block the event loop;
    the jitter keeps servers that start together from ticking together.
    """
    base = float(os.getenv("BILINC_SCHEDULER_INITIAL_DELAY", "120"))
    if base <= 0:
        return 0.0
    return base + random.uniform(0.0, min(60.0, base / 2))


@dataclass
class ScheduledJob:
    """Single scheduled job definition."""

    name: str
    interval_seconds: int
    handler: JobHandler
    last_run_at: float = 0.0
    run_count: int = 0
    # Shared jobs write to a store other processes also use; one claimant per interval runs them.
    shared: bool = False

    def is_due(self, now: float) -> bool:
        if self.last_run_at <= 0:
            return True
        return (now - self.last_run_at) >= self.interval_seconds


class BackgroundScheduler:
    """Simple async scheduler for source-only periodic and trigger-based jobs."""

    def __init__(self, state_plane: StatePlane):
        self.state_plane = state_plane
        self._jobs: Dict[str, ScheduledJob] = {}
        self._task: Optional[asyncio.Task[None]] = None
        self._shutdown = False

    def register_job(self, name: str, interval_seconds: int, handler: JobHandler, shared: bool = False) -> None:
        """Register or replace a scheduled job."""
        self._jobs[name] = ScheduledJob(
            name=name,
            interval_seconds=max(1, int(interval_seconds)),
            handler=handler,
            shared=shared,
        )

    def register_phase7_jobs(self) -> None:
        """Register canonical internal-runtime periodic jobs."""
        self.register_job("background_consolidation", 5 * 60, self._job_background_consolidation)
        self.register_job("decay_pass", 30 * 60, self._job_decay_pass, shared=True)
        self.register_job("kg_maintenance", 60 * 60, self._job_kg_maintenance)
        self.register_job("entity_linking_backlog", 6 * 60 * 60, self._job_entity_linking_backlog)
        self.register_job("health_metrics_report", 24 * 60 * 60, self._job_health_metrics_report)

    def job_names(self) -> List[str]:
        return sorted(self._jobs.keys())

    async def run_job_once(self, name: str) -> Dict[str, Any]:
        """Run one named job immediately."""
        job = self._jobs.get(name)
        if not job:
            raise KeyError(f"unknown job: {name}")
        payload = await job.handler()
        job.last_run_at = time.time()
        job.run_count += 1
        return payload

    async def _claim_shared(self, job: ScheduledJob, now: float) -> bool:
        """True when this process may run a shared job now (always, for backends without claims)."""
        claim = getattr(getattr(self.state_plane, "backend", None), "claim_maintenance", None)
        if claim is None:
            return True
        return await claim(f"scheduler:{job.name}", job.interval_seconds, now)

    async def run_due_jobs(self, force: bool = False, max_jobs: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        """Run due jobs and return per-job output payload.

        A failing job is logged and reported in its payload; it does not stop the other jobs.
        max_jobs bounds how many handlers run in one call, so one tick never runs them all back to back.
        """
        now = time.time()
        outputs: Dict[str, Dict[str, Any]] = {}
        ran = 0
        for name, job in self._jobs.items():
            if max_jobs is not None and ran >= max_jobs:
                break
            if not force and not job.is_due(now):
                continue
            try:
                if job.shared and not force and not await self._claim_shared(job, now):
                    job.last_run_at = now
                    outputs[name] = {"skipped": "claimed by another process"}
                    continue
                ran += 1
                outputs[name] = await self.run_job_once(name)
            except Exception as exc:  # noqa: BLE001 - one job's failure must not kill the loop
                job.last_run_at = time.time()
                logger.warning("scheduled job %s failed: %s", name, exc)
                outputs[name] = {"error": f"{type(exc).__name__}: {exc}"}
        return outputs

    async def run_trigger_checks(self) -> Dict[str, Any]:
        """Consolidate immediately when working-memory capacity is high."""
        threshold = getattr(self.state_plane, "AUTO_CONSOLIDATE_CAPACITY_THRESHOLD", 0.8)
        usage = self.state_plane.working_memory.capacity_usage
        if usage < threshold:
            return {"triggered": False, "consolidated": 0, "usage": usage, "threshold": threshold}

        consolidated = await self.state_plane.consolidate()
        return {
            "triggered": True,
            "consolidated": consolidated,
            "usage": usage,
            "threshold": threshold,
        }

    async def start(self, tick_seconds: float = 5.0, initial_delay: float = 0.0) -> None:
        """Start the periodic scheduler loop as a background task.

        initial_delay lets a server answer its client before the first tick's jobs run.
        """
        if self._task and not self._task.done():
            return
        self._shutdown = False
        self._task = asyncio.create_task(
            self._loop(max(0.5, float(tick_seconds)), max(0.0, float(initial_delay)))
        )

    async def stop(self) -> None:
        """Stop the periodic scheduler loop."""
        self._shutdown = True
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self, tick_seconds: float, initial_delay: float = 0.0) -> None:
        if initial_delay:
            await asyncio.sleep(initial_delay)
        while not self._shutdown:
            # Exception, not BaseException: cancellation from stop() must still end the loop.
            try:
                await self.run_due_jobs(force=False, max_jobs=1)
            except Exception as exc:  # noqa: BLE001
                logger.warning("scheduler tick failed: %s", exc)
            try:
                await self.run_trigger_checks()
            except Exception as exc:  # noqa: BLE001
                logger.warning("scheduler trigger check failed: %s", exc)
            await asyncio.sleep(tick_seconds)

    async def _job_background_consolidation(self) -> Dict[str, Any]:
        return await background_consolidation_job(self.state_plane)

    async def _job_decay_pass(self) -> Dict[str, Any]:
        return await decay_pass_job(self.state_plane)

    async def _job_kg_maintenance(self) -> Dict[str, Any]:
        return await kg_maintenance_job(self.state_plane)

    async def _job_entity_linking_backlog(self) -> Dict[str, Any]:
        return await entity_linking_backlog_job(self.state_plane)

    async def _job_health_metrics_report(self) -> Dict[str, Any]:
        return await health_metrics_report_job(self.state_plane)
