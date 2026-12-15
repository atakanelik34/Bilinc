"""Shared helpers for the contract v2 tests: one runtime manager on SQLite, or on Postgres when a DSN is set.

The Postgres variants run only when BILINC_TEST_POSTGRES_DSN points at a disposable PostgreSQL with pgvector (see
tests/test_cloud_postgres_tenancy.py).
"""

from __future__ import annotations

import os

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.storage.postgres_tenancy import project_schema

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
KINDS = [
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")),
]


async def open_manager(kind: str, tmp_path, monkeypatch) -> ProjectRuntimeManager:
    if kind == "postgres":
        pytest.importorskip("asyncpg")
        pytest.importorskip("pgvector")
        monkeypatch.setenv("BILINC_STORAGE_BACKEND", "postgres")
        monkeypatch.setenv("BILINC_POSTGRES_DSN", DSN or "")
    return ProjectRuntimeManager(tmp_path)


async def close_manager(kind: str, manager: ProjectRuntimeManager, *project_ids: str) -> None:
    """Close the manager; on Postgres drop the projects' schemas first so the database stays clean."""
    if kind == "postgres":
        for project_id in project_ids:
            plane = await manager.get_plane(project_id)
            async with plane.backend.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{project_schema(project_id)}" CASCADE')
    await manager.close()
