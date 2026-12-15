"""Reflective recall reads the store once, and returns exactly what per-round scans returned."""

import pytest

from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core.stateplane import StatePlane
from bilinc.storage.sqlite import SQLiteBackend


class CountingBackend(SQLiteBackend):
    scans = 0

    async def list_all(self):
        type(self).scans += 1
        return await super().list_all()


SEED = [
    ("project:alpha:status", "Alpha ships the import tool on Friday; owner Dana.", MemoryType.SEMANTIC),
    ("project:alpha:risk", "Alpha import is blocked by the CSV parser for large files.", MemoryType.SEMANTIC),
    ("meeting:2026-12-01", "Weekly sync: Alpha import moved, Beta billing done.", MemoryType.EPISODIC),
    ("pref:editor", "The owner prefers short release notes.", MemoryType.SEMANTIC),
    ("howto:deploy", "Deploy: build, smoke, swap, then read the live page back.", MemoryType.PROCEDURAL),
    ("project:beta:billing", "Beta billing uses monthly invoices since November.", MemoryType.SEMANTIC),
]
QUERIES = [
    "what is blocking alpha",
    "zzqx unrelated words nobody wrote",
    "how do we deploy",
    "billing",
]


async def _plane(tmp_path, cls=SQLiteBackend):
    backend = cls(str(tmp_path / f"{cls.__name__}.sqlite"))
    plane = StatePlane(backend=backend, enable_verification=False, enable_audit=False)
    await plane.init()
    for key, value, kind in SEED:
        await plane.commit_with_agm_async(key, value, memory_type=kind.value)
    return plane


def _strip_timings(payload):
    if isinstance(payload, dict):
        return {k: _strip_timings(v) for k, v in payload.items() if "latency" not in k and "ms" != k[-2:]}
    if isinstance(payload, list):
        return [_strip_timings(v) for v in payload]
    return payload


@pytest.mark.asyncio
@pytest.mark.parametrize("query", QUERIES)
async def test_reflective_recall_scans_the_store_once(tmp_path, query):
    plane = await _plane(tmp_path, CountingBackend)
    CountingBackend.scans = 0
    payload = await plane.recall_reflective(query, limit=3, max_reflections=3, adequacy_threshold=0.99)
    assert payload["reflections_used"] >= 1 or query == "billing"
    assert CountingBackend.scans == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("query", QUERIES)
@pytest.mark.parametrize("explain", [False, True])
async def test_shared_scan_returns_what_per_round_scans_returned(tmp_path, query, explain):
    plane = await _plane(tmp_path)
    shared = await plane.recall_reflective(query, limit=3, max_reflections=3, adequacy_threshold=0.99, explain=explain)

    async def per_round(q, **kwargs):
        kwargs.pop("_backend_snapshot", None)
        return await original(q, **kwargs)

    original = plane.recall_intelligent
    plane.recall_intelligent = per_round
    rescanned = await plane.recall_reflective(query, limit=3, max_reflections=3, adequacy_threshold=0.99, explain=explain)

    assert _strip_timings(shared) == _strip_timings(rescanned)


@pytest.mark.asyncio
async def test_no_reflections_keeps_a_single_scan(tmp_path):
    plane = await _plane(tmp_path, CountingBackend)
    CountingBackend.scans = 0
    await plane.recall_reflective("what is blocking alpha", limit=3, max_reflections=0)
    assert CountingBackend.scans == 1
