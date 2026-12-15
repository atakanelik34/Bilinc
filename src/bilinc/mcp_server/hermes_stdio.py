"""Standard Bilinc stdio launcher for Hermes integration."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from mcp.server.stdio import stdio_server

from bilinc.core.stateplane import StatePlane
from bilinc.mcp_server.server_v2 import create_mcp_server_v2
from bilinc.storage.sqlite import SQLiteBackend

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


async def _build_server():
    db_path = os.getenv("BILINC_DB_PATH", str(Path.home() / "bilinc.db"))
    auth_token = os.getenv("BILINC_MCP_AUTH_TOKEN")
    max_tokens = int(os.getenv("BILINC_RATE_LIMIT_MAX_TOKENS", "10"))
    refill_rate = float(os.getenv("BILINC_RATE_LIMIT_REFILL_RATE", "1.0"))
    verify = _env_bool("BILINC_ENABLE_VERIFICATION", True)
    audit = _env_bool("BILINC_ENABLE_AUDIT", True)

    plane = StatePlane(
        backend=SQLiteBackend(db_path=db_path),
        enable_verification=verify,
        enable_audit=audit,
    )
    await plane.init()
    plane.init_agm()
    plane.init_knowledge_graph()

    # Restore AGM beliefs from persistent backend
    if plane.backend and plane.agm_engine:
        try:
            all_entries = await plane.backend.list_all()
            loaded = plane.agm_engine.load_beliefs_from_entries(all_entries)
            logger.info(f"AGM beliefs restored: {loaded}/{len(all_entries)} entries loaded from {db_path}")
        except Exception as e:
            logger.warning(f"Failed to restore AGM beliefs from backend: {e}")

    server = create_mcp_server_v2(
        plane=plane,
        auth_token=auth_token,
        max_tokens=max_tokens,
        refill_rate=refill_rate,
    )
    scheduler = None
    if _env_bool("BILINC_ENABLE_SCHEDULER", True):
        try:
            from bilinc.scheduler import BackgroundScheduler, initial_delay_from_env
        except ModuleNotFoundError:
            logger.warning("Background scheduler module is unavailable; continuing without scheduled jobs")
        else:
            scheduler = BackgroundScheduler(plane)
            scheduler.register_phase7_jobs()
            tick_seconds = float(os.getenv("BILINC_SCHEDULER_TICK_SECONDS", "5.0"))
            await scheduler.start(tick_seconds=tick_seconds, initial_delay=initial_delay_from_env())
    return server, scheduler


async def main():
    server, scheduler = await _build_server()
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        if scheduler is not None:
            await scheduler.stop()


if __name__ == "__main__":
    asyncio.run(main())
