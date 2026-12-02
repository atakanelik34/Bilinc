"""Fixes from the whole-module review of Trace M1 (round 3): one test per finding.

SQLite always; the Postgres variants run only when BILINC_TEST_POSTGRES_DSN is set (two runtime managers on one
database stand in for two workers).
"""

import asyncio
import time
from uuid import uuid4

import pytest

from bilinc.cloud import runtime as runtime_module
from bilinc.cloud import trace_log
from bilinc.core.trace import build_write_event, key_digest
from tests.test_trace_purged import (
    DSN,
    KEY,
    KINDS,
    TRACE,
    close_backend,
    manager_for,
    mark_committed,
    names_key,
    open_backend,
    recall_row,
    seeded,
    stored_text,
)

PGKINDS = [pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set"))]


# --- 4: a mutation never waits for another project's plane open ---


@pytest.mark.asyncio
async def test_a_slow_plane_open_of_one_project_does_not_delay_a_commit_on_another(tmp_path, monkeypatch):
    manager = runtime_module.ProjectRuntimeManager(tmp_path)
    a, b = str(uuid4()), str(uuid4())
    await manager.commit(a, key="seed", value="v")  # A's plane is open and cached
    release = asyncio.Event()
    entered = asyncio.Event()
    real_init = runtime_module.StatePlane.init
    b_dir = str(manager.project_dir(manager.normalize_project_id(b)))

    async def slow_init(self):
        if b_dir in str(getattr(self.backend, "db_path", "")):
            entered.set()
            await release.wait()
        return await real_init(self)

    monkeypatch.setattr(runtime_module.StatePlane, "init", slow_init)
    opening = asyncio.create_task(manager.get_plane(b))  # holds the manager-wide lock for the whole open
    await asyncio.wait_for(entered.wait(), 5)
    try:
        started = time.monotonic()
        await asyncio.wait_for(manager.commit(a, key="k", value="v2"), 2)
        assert time.monotonic() - started < 2
    finally:
        release.set()
        await opening
        await manager.close()
