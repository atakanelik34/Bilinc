---
title: "Bilinc Trace S0+M1 implementation plan"
category: product
status: draft-for-owner-review
updated: 2026-12-02
spec: SPEC-v2-2026-12-02.md
codemap: CODEMAP.md
tags: [bilinc, trace, plan, s0, m1]
---

# Bilinc Trace S0+M1 Implementation Plan

> **For agentic workers:** Implement this plan task-by-task (one fresh subagent per task, or inline with checkpoints). Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record real Claude Code hook JSON to decide the session-binding path (S0), then log every hosted recall server-side with a `recall_id`, seal those logs into the hash-chained ledger, carry source/session on every write path, close the dream-copy purge gap and ship the dashboard fixes plus a first "What your agents read" page (M1).

**Architecture:** The Python sidecar (P) gets a `trace_events` table per project (SQLite and Postgres), a pure `bilinc.core.trace` module for ids and hashes, and a `TraceRecorder` that writes recall events in background tasks so recall never waits; seals are `trace_seal` rows appended to the existing `memory_events` chain every 60 s or 500 events. The Next.js control plane (H) passes attribution into recall, passes `source`/`sessionId` on revise, forget and confirm, scrubs dream copies after a purge, and renders the recall log. No model runs on the server.

**Tech Stack:** Python 3.11, FastAPI, asyncpg / sqlite3, pytest + pytest-asyncio (P). Next.js App Router, TypeScript, zod, `tsx --test` with `node:test` (H). POSIX sh + Python for the S0 recording hook.

**Spec:** `/Users/busecimen/Downloads/Projeler/Vault/Vault/02-Products/Bilinc-Trace-Spec-2026-12-02/SPEC-v2-2026-12-02.md` (read with `CODEMAP.md` in the same folder).

**Code bases and refs used for this plan**
- H = `/Users/busecimen/Downloads/Projeler/bilinc-site 2` at `main` 52544bc. Quote the path in every shell command (it has a space).
- P = `/Users/busecimen/Downloads/Projeler/Agent/Bilinc`. The working tree is on `docs/cloudflare-agents-provider-spec`; `git diff --stat origin/main -- src tests` touches only `src/bilinc/__init__.py`, `client.py`, `cloud_mcp.py` and three unrelated tests, so every P file cited here (`cloud/runtime.py`, `cloud/service.py`, `storage/sqlite.py`, `storage/postgres.py`, `storage/postgres_tenancy.py`, `core/event_ledger.py`, `core/audit.py`) is identical to `origin/main`. **Start P work in a worktree off `origin/main`** (`git worktree add ../Bilinc-trace-m1 -b feat/trace-m1 origin/main`) and run every P command in `/Users/busecimen/Downloads/Projeler/Agent/Bilinc-trace-m1`; the main tree stays on its docs branch.
- Hooks plugin `~/.claude/plugins/marketplaces/bilinc/claude-code` is **read only** in this plan (S0 uses a throwaway project, not the installed plugin).


> **Rebase notice (2 Dec, added after review):** H tasks (8–13) were written against a local `bilinc-site 2` checkout 99 commits behind origin/main. Before running them: pull main, re-derive file:line references (`lib/mcp/tools.ts`, `lib/mcp/http.ts`, `lib/mcp/invocation.ts` changed), use `invocation.userId` for `actor_id_hash` (spec §5.1), add the `write` trace event for revise/forget/confirm (spec §17.4), and note the scopes migration is 0032 (M3). Spec v2 §5, §7, §8, §15, §17 were updated after this plan was written; the spec wins.

## Global Constraints

- No model call on the server (spec D1, section 15).
- Recall p95 latency does not rise by more than 5% (spec section 15).
- `trace_events` is append-only and written best-effort and async, so recall never waits on the ledger's chain lock (spec D3).
- Seals: every 60 s (or 500 events) a hash over the batch is appended to `memory_events` as `trace_seal` (spec D3); `batch_hash = sha256(concat(event_hash…))` (spec 5.2).
- Trust tiers: `server_observed` (recall), `client_reported` (bind, tool_event) (spec 5.1).
- Defaults store hashes and digests; text only with workspace "trace detail" (spec section 12). M1 has no trace-detail setting, so `query_text` is never stored in M1.
- 8 KB payload cap, 600 events/min per key, 5,000 events/day per session, idempotent on (`session_id`, `tool_use_id`, `kind`) (spec section 7). Ingest is M3; M1 creates the unique index only.
- Purge: event hashes stay so seals still verify (spec section 12).
- Public copy says "traceable", never "safe" (spec section 1).
- Bilinc commits carry NO AI co-author lines (owner rule `feedback_bilinc_repo_attribution`). No `Co-Authored-By` in any commit below.
- H migrations are applied by hand (spec section 14). M1 adds no H migration; scopes migration 0027 belongs to M3.
- Each sidecar change needs a deploy; deploy order is sidecar first, then H (Task 14).
- The release chain (PyPI, site, plugins, docs, changelog, Bilinc 2.8.0) is milestone M5, not part of this plan.
- Review: local tests plus `/code-review` before merge; hosted PR review is disabled (owner rule `feedback_local_code_review_until_dec1`).

---

## File Structure

### S0 (throwaway, outside both repos)
| Path | Responsibility |
|---|---|
| Create `~/bilinc-trace-spike/.claude/settings.local.json` | Registers the recording hook for `UserPromptSubmit` and `PostToolUse` (matcher `*`, async and sync variants). |
| Create `~/bilinc-trace-spike/record_hook.py` | Dumps each hook's stdin JSON plus receive time to `~/bilinc-trace-spike/out/<event>-<ns>.json`. |
| Create `~/bilinc-trace-spike/summarize.py` | Prints one line per recorded event in order, for the checklist. |
| Create `Vault/.../Bilinc-Trace-Spec-2026-12-02/S0-RESULT-<date>.md` | Checklist answers + go/fallback decision (the only Vault write besides this plan). |

### P (sidecar)
| Path | Responsibility |
|---|---|
| Create `src/bilinc/core/trace.py` | Pure: ULID ids with `rcl_`/`bnd_`/`tev_` prefixes, query hash, canonical event hash, batch hash, `build_recall_event`, `tombstone_payload`. |
| Modify `src/bilinc/core/event_ledger.py:18-36` | Adds `EventOperation.TRACE_SEAL` and its CloudEvents type. |
| Modify `src/bilinc/storage/sqlite.py:165-193` (DDL) and after `:1046` (methods) | `trace_events` table + `append_trace_event`, `list_trace_events`, `mark_trace_sealed`, `tombstone_trace_key`. |
| Modify `src/bilinc/storage/postgres.py:318-346` (DDL) and after `:1368` (methods) | Same table and methods on Postgres. |
| Modify `src/bilinc/storage/postgres_tenancy.py:16-26` | Adds `trace_events` to `TENANT_TABLES` (fail-closed check at `postgres.py:409-420`). |
| Create `src/bilinc/cloud/trace_log.py` | `TraceRecorder` (background writes, drain, 60 s / 500 seal trigger), `seal_pending`, `verify_trace_seal`. |
| Modify `src/bilinc/cloud/runtime.py:550` (init), `:879-947` (recall), `:1111-1211` (revise, confirm), `:1325-1390` (forget), `:1420-1471` (purge), `:1822` (close) | Recall returns `recall_id` on both return paths; provenance on revise/confirm/forget; purge tombstones trace rows; recall log read. |
| Modify `src/bilinc/cloud/service.py:36-53`, `:70-99`, `:262-312` | `TraceAttribution` model, `trace` on recall, `source`/`session_id` on revise/forget/confirm, `POST /v1/projects/{id}/trace/recalls`, capabilities `recall_trace`, `write_provenance`, `trace_recall_log`. |
| Create `tests/test_trace_core.py`, `tests/test_trace_store.py`, `tests/test_trace_recall.py`, `tests/test_trace_seal.py`, `tests/test_write_provenance.py`, `tests/test_trace_purge.py`, `tests/test_trace_recall_log.py` | One file per task. |

### H (control plane)
| Path | Responsibility |
|---|---|
| Create `lib/cloud/trace-attribution.ts` | `traceAttribution(grant, invocation)` → `{actor_id_hash, connection, source}` hashed ids, no raw ids sent. |
| Modify `app/api/cloud/memory/recall/route.ts:68-72` | Sends `trace` to the sidecar; response already passes `recall_id` through `cloudSuccess`. |
| Modify `lib/mcp/tools.ts:90-152` (recall), `:205-253` (revise), `:255-285` (forget) | Recall surfaces `recall_id` (structured + first text line); revise and forget send `source: sourceFor(invocation)`. |
| Modify `lib/cloud/validation.ts:372-434`, `:521-541` | `source`/`session_id` on `RevisePayload`, `ForgetPayload`, `ConfirmPayload`, with the `mcp:` refusal for API keys. |
| Modify `app/api/cloud/memory/{revise,forget,confirm}/route.ts` | Pass `fromConnectedApp` like `commit/route.ts:33-37`. |
| Create `lib/cloud/dream-purge-scrub.ts` | `scrubDreamCopiesOf(projectId, key, requestId)`: after a purge, purge dream change entries that hold the key's before-state. |
| Modify `lib/cloud/dream.ts:319` | Export `walkReports` and its `ReportWalk` type. |
| Modify `app/api/cloud/memory/forget/route.ts:47-60` | Calls the scrub after a successful purge of a non-dream key. |
| Modify `lib/cloud/history-labels.ts:9-14` | `valuePreview` gains `isTruncated(value)` helper. |
| Modify `app/(cloud)/workspaces/[id]/memory/page.tsx:356-395` | "Show full value" disclosure on cut values; visible "Show history" link-button per row. |
| Create `lib/cloud/recall-log.ts` | `fetchRecallLog(projectId, {limit, before})` → typed rows. |
| Create `app/(cloud)/workspaces/[id]/reads/page.tsx` | "What your agents read" page. |
| Modify `components/cloud/CloudShell.tsx:37` | Nav link to the page. |
| Create `tests/cloud/trace-recall.test.ts`, `tests/cloud/write-provenance.test.ts`, `tests/cloud/dream-purge-scrub.test.ts`, `tests/cloud/memory-page-values.test.ts`, `tests/cloud/reads-page.test.ts` | One file per task. |
| Modify `tests/mcp/mcp.test.ts:275-277` | The recall body now carries `trace`. |

---

## Task 0 (S0): Hook spike, 1 day

**Files:**
- Create: `~/bilinc-trace-spike/record_hook.py`, `~/bilinc-trace-spike/summarize.py`, `~/bilinc-trace-spike/.claude/settings.local.json`
- Create (result): `/Users/busecimen/Downloads/Projeler/Vault/Vault/02-Products/Bilinc-Trace-Spec-2026-12-02/S0-RESULT-<YYYY-MM-DD>.md`

**Interfaces:**
- Consumes: Claude Code hook stdin JSON (field names below are what we expect from the installed plugin's reader at `claude-code/hooks/capture.py:52-53, 410-419`; **confirm, do not assume**).
- Produces: recorded fixtures under `~/bilinc-trace-spike/out/` that M3 copies into the plugin's test fixtures (spec section 13 "recorded hook JSON fixtures from the spike"), and the go/fallback decision.

`recall_id` does not exist yet during S0 (Tasks 3 and 8 add it). Use the MCP recall's `state_version` as the stand-in: the question is *where* a value from the tool result appears in `tool_response`, not which value.

- [ ] **Step 1: Write the recording hook**

```python
#!/usr/bin/env python3
"""S0 spike: dump every hook payload to a file. Never blocks, always exits 0."""
import json
import os
import sys
import time

OUT = os.path.expanduser("~/bilinc-trace-spike/out")


def main() -> None:
    event = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    mode = sys.argv[2] if len(sys.argv) > 2 else "sync"
    received_ns = time.time_ns()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {"_unparsed": raw[:4000]}
    os.makedirs(OUT, exist_ok=True)
    record = {"_event": event, "_mode": mode, "_received_ns": received_ns, "_pid": os.getpid(), "payload": payload}
    path = os.path.join(OUT, f"{received_ns}-{event}-{mode}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)


if __name__ == "__main__":
    try:
        main()
    finally:
        sys.exit(0)
```

- [ ] **Step 2: Register it for UserPromptSubmit and PostToolUse (matcher `*`, one async and one sync copy to observe ordering)**

`~/bilinc-trace-spike/.claude/settings.local.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [ { "type": "command", "command": "python3 -I ~/bilinc-trace-spike/record_hook.py UserPromptSubmit sync", "timeout": 5 } ] }
    ],
    "PostToolUse": [
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python3 -I ~/bilinc-trace-spike/record_hook.py PostToolUse async", "async": true, "timeout": 5 } ] },
      { "matcher": "*", "hooks": [ { "type": "command", "command": "python3 -I ~/bilinc-trace-spike/record_hook.py PostToolUse sync", "timeout": 5 } ] }
    ],
    "SessionStart": [
      { "hooks": [ { "type": "command", "command": "python3 -I ~/bilinc-trace-spike/record_hook.py SessionStart sync", "timeout": 5 } ] }
    ]
  }
}
```

- [ ] **Step 3: Write the summarizer**

```python
#!/usr/bin/env python3
"""Print recorded hook events in arrival order with the fields the checklist needs."""
import glob
import json
import os

OUT = os.path.expanduser("~/bilinc-trace-spike/out")

for path in sorted(glob.glob(os.path.join(OUT, "*.json"))):
    with open(path, encoding="utf-8") as handle:
        record = json.load(handle)
    payload = record["payload"]
    response = payload.get("tool_response")
    shape = type(response).__name__
    if isinstance(response, dict):
        shape += "{" + ",".join(sorted(response)) + "}"
    elif isinstance(response, list) and response:
        shape += "[" + type(response[0]).__name__ + "]"
    print(
        record["_received_ns"],
        record["_event"],
        record["_mode"],
        "session=" + str(payload.get("session_id")),
        "tool=" + str(payload.get("tool_name")),
        "tool_use_id=" + str(payload.get("tool_use_id")),
        "response=" + shape,
        "keys=" + ",".join(sorted(payload)),
    )
```

- [ ] **Step 4: Run the session**

Run: `mkdir -p ~/bilinc-trace-spike/out && cd ~/bilinc-trace-spike && claude`
In the session (Bilinc MCP connector signed in to a test workspace, not the owner's main workspace), send four prompts in order:
1. `recall from bilinc: refund limit` (one MCP recall)
2. `list the files here` (a Bash or LS tool call)
3. `recall from bilinc: refund limit, then write the answer to note.txt` (recall then Write in one turn)
4. `just say hi` (no tool)

Then run: `python3 -I ~/bilinc-trace-spike/summarize.py`
Expected: one `UserPromptSubmit` line per prompt and `PostToolUse` lines for each tool, async and sync copies.

- [ ] **Step 5: Fill the checklist in `S0-RESULT-<date>.md`**

Answer each with the fixture file name as evidence:
1. Does `UserPromptSubmit` fire once per prompt, before that turn's `PostToolUse` events, and does it carry `session_id`?
2. Does every `PostToolUse` carry `session_id` and a `tool_use_id`? Is `tool_use_id` unique across the session?
3. What is `tool_name` for the Bilinc MCP recall (expected `mcp__<server>__recall`; write the exact string for both the claude.ai connector and a locally added server)?
4. `tool_response` shape for the MCP recall: a string, a list of content blocks, or an object with `structuredContent`? Is `state_version` (stand-in for `recall_id`) readable from it without parsing Markdown?
5. Does matcher `*` match MCP tools as well as built-in tools?
6. Ordering of async hooks: for prompt 3, do the async `PostToolUse` files for recall and Write arrive in tool order? Can an async hook for the recall arrive after the sync hook for the Write? Record the `_received_ns` gaps.
7. Do async hooks still run if the session ends right after the tool (exit Claude immediately after prompt 3 in a second run)?
8. Is there any per-turn id in the payloads (so the `turn_seq` counter of spec section 7 may be unnecessary)?

- [ ] **Step 6: Decide go or fallback (spec D2)**

Rule (spec D2 and section 14 exit check "go / fallback decided"):
- **Go** when items 1, 2, 4 and 5 are yes: the hook can read the recall's id from `tool_response`, and `session_id` + `UserPromptSubmit` give the turn. Ordering problems from item 6 are acceptable when every event carries the hook time (`at`) and linking orders by `at` (spec section 8 already compares `R.at < E.at`).
- **Fallback** when any of 1, 2, 4 or 5 is no: T3/T4 ship through the SDK path with a scripted refund agent; M3 is replanned for the SDK and the plugin stays at 0.1.x.

Write the decision as the first line of `S0-RESULT-<date>.md`: `Decision: GO` or `Decision: FALLBACK (reason)`. Copy the four or five most useful fixtures (redact any memory values) into the same folder under `s0-fixtures/`.

- [ ] **Step 7: Record the decision in memory**

Commit to local Bilinc under key `project:bilinc:trace:s0-result:<date>` with the decision line and the Vault path (owner's memory routing rule). No git commit: the spike lives outside both repos.

---
## Task 1 (P): Trace core module (ids, hashes, recall event)

**Files:**
- Create: `src/bilinc/core/trace.py`
- Modify: `src/bilinc/core/event_ledger.py:18-36` (enum + type map)
- Test: `tests/test_trace_core.py`

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `new_trace_id(kind: str, now: float | None = None) -> str` (`rcl_`/`bnd_`/`tev_` + 26-char ULID)
  - `query_hash(query: str) -> str` (sha256 hex)
  - `canonical_event_hash(row: dict) -> str`
  - `batch_hash(event_hashes: list[str]) -> str`
  - `build_recall_event(*, query: str, profile: str, results: list | None, at: float, attribution: dict | None) -> dict` (a full `trace_events` row, `event_hash` set, `sealed_by` None)
  - `tombstone_payload(payload: dict, key: str) -> tuple[dict, bool]`
  - constants `TRUST_SERVER = "server_observed"`, `TRUST_CLIENT = "client_reported"`, `HASHED_FIELDS`
  - `EventOperation.TRACE_SEAL = "trace_seal"`, CloudEvents type `bilinc.trace.sealed`

Row timestamps (`at`, `received_at`) are epoch seconds as float, matching `memory_events.time` (`postgres.py:326`, `sqlite.py:172`). The spec table says `timestamptz`; see the report's "code facts" list.

- [ ] **Step 1: Write the failing test**

```python
import re

from bilinc.core.event_ledger import EventOperation, event_type_for_operation
from bilinc.core.trace import (
    TRUST_SERVER,
    batch_hash,
    build_recall_event,
    canonical_event_hash,
    new_trace_id,
    query_hash,
    tombstone_payload,
)

ULID = r"[0-9A-HJKMNP-TV-Z]{26}"


def test_trace_ids_carry_the_kind_prefix_and_sort_by_time():
    first = new_trace_id("recall", now=1_800_000_000.0)
    later = new_trace_id("recall", now=1_800_000_001.0)
    assert re.fullmatch(rf"rcl_{ULID}", first)
    assert re.fullmatch(rf"bnd_{ULID}", new_trace_id("bind"))
    assert re.fullmatch(rf"tev_{ULID}", new_trace_id("tool_event"))
    assert first[4:14] < later[4:14]


def test_unknown_kind_is_refused():
    try:
        new_trace_id("write")
    except ValueError as exc:
        assert str(exc) == "invalid_trace_kind"
    else:
        raise AssertionError("expected ValueError")


def test_recall_event_stores_hashes_and_keys_never_query_text_or_values():
    row = build_recall_event(
        query="  refund limit ",
        profile="balanced",
        results=[
            {"key": "refund.limit", "value": "$25", "entry_version": "v1_a", "score": 0.91},
            {"value": "no key, skipped"},
            {"key": "refund.policy", "value": "...", "entry_version": "v1_b", "score": 0.5},
        ],
        at=1_800_000_000.0,
        attribution={"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code"},
    )
    assert row["kind"] == "recall"
    assert row["trust"] == TRUST_SERVER
    assert row["id"].startswith("rcl_")
    assert row["payload"] == {
        "query_hash": query_hash("refund limit"),
        "profile": "balanced",
        "results": [
            {"key": "refund.limit", "entry_version": "v1_a", "rank": 1, "score": 0.91, "claim_status": None},
            {"key": "refund.policy", "entry_version": "v1_b", "rank": 2, "score": 0.5, "claim_status": None},
        ],
    }
    assert "query_text" not in row["payload"]
    assert "$25" not in repr(row)
    assert row["source"] == "mcp:Claude Code"
    assert row["session_id"] is None and row["sealed_by"] is None
    assert row["event_hash"] == canonical_event_hash(row)


def test_event_hash_ignores_seal_and_hash_columns_but_covers_the_payload():
    row = build_recall_event(query="q", profile="fast", results=[], at=1.0, attribution=None)
    sealed = {**row, "sealed_by": "evt_x", "event_hash": "ignored"}
    assert canonical_event_hash(sealed) == row["event_hash"]
    changed = {**row, "payload": {**row["payload"], "profile": "deep"}}
    assert canonical_event_hash(changed) != row["event_hash"]


def test_batch_hash_is_sha256_of_the_concatenated_hashes():
    import hashlib

    assert batch_hash(["ab", "cd"]) == hashlib.sha256(b"abcd").hexdigest()


def test_tombstone_replaces_only_the_purged_key():
    payload = {"results": [{"key": "a", "rank": 1}, {"key": "b", "rank": 2}]}
    updated, changed = tombstone_payload(payload, "b")
    assert changed is True
    assert updated["results"][0] == {"key": "a", "rank": 1}
    assert updated["results"][1]["key"].startswith("purged:")
    assert updated["results"][1]["purged"] is True
    assert tombstone_payload(updated, "zzz") == (updated, False)


def test_trace_seal_is_a_ledger_operation():
    assert EventOperation.TRACE_SEAL.value == "trace_seal"
    assert event_type_for_operation("trace_seal") == "bilinc.trace.sealed"
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_core.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'bilinc.core.trace'`.

- [ ] **Step 3: Write the implementation**

`src/bilinc/core/trace.py`:

```python
"""Trace events (recall, bind, tool_event): ids, canonical hashes and seal batches.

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

_PREFIXES = {"recall": "rcl", "bind": "bnd", "tool_event": "tev"}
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
    "turn_seq",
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
        "turn_seq": None,
        "tool_use_id": None,
        "ref_id": None,
        "payload": {"query_hash": query_hash(query), "profile": profile, "results": _result_rows(results)},
        "sealed_by": None,
    }
    row["event_hash"] = canonical_event_hash(row)
    return row


def tombstone_payload(payload: dict[str, Any], key: str) -> tuple[dict[str, Any], bool]:
    """Replace a purged key's name in recall results. The stored event hash is left as it was."""
    results = payload.get("results")
    if not isinstance(results, list):
        return payload, False
    marker = "purged:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    changed = False
    rows = []
    for item in results:
        if isinstance(item, dict) and item.get("key") == key:
            rows.append({**item, "key": marker, "purged": True})
            changed = True
        else:
            rows.append(item)
    if not changed:
        return payload, False
    return {**payload, "results": rows}, True
```

`src/bilinc/core/event_ledger.py` (mirror the existing enum and map at `:18-36`): add `TRACE_SEAL = "trace_seal"` as the last `EventOperation` member and `EventOperation.TRACE_SEAL.value: "bilinc.trace.sealed",` as the last `_EVENT_TYPES` entry.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_core.py -q`
Expected: PASS (7 passed).

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/core/trace.py src/bilinc/core/event_ledger.py tests/test_trace_core.py
git commit -m "feat(trace): trace event ids, hashes and recall event builder"
```

---

## Task 2 (P): `trace_events` table on SQLite and Postgres

**Files:**
- Modify: `src/bilinc/storage/sqlite.py:191-193` (DDL after the `memory_events` indexes), methods after `purge_memory_event_payloads` (`:1033-1046`)
- Modify: `src/bilinc/storage/postgres.py:343-346` (DDL after the `memory_events` indexes), methods after `purge_memory_event_payloads` (`:1358-1368`)
- Modify: `src/bilinc/storage/postgres_tenancy.py:16-26`
- Test: `tests/test_trace_store.py`

**Interfaces:**
- Consumes: `build_recall_event`, `tombstone_payload` (Task 1).
- Produces, on both `SQLiteBackend` and `PostgresBackend`:
  - `async append_trace_event(row: dict) -> bool` (False when the idempotency index already holds (`session_id`, `tool_use_id`, `kind`))
  - `async list_trace_events(*, kind: str | None = None, unsealed_only: bool = False, sealed_by: str | None = None, before: float | None = None, limit: int | None = None, newest_first: bool = False) -> list[dict]` (rows as dicts, `payload` decoded)
  - `async mark_trace_sealed(ids: list[str], seal_id: str) -> int`
  - `async tombstone_trace_key(key: str) -> int`

- [ ] **Step 1: Write the failing test**

```python
import os
import uuid

import pytest

from bilinc.core.trace import build_recall_event, canonical_event_hash
from bilinc.storage.postgres_tenancy import TENANT_TABLES
from bilinc.storage.sqlite import SQLiteBackend

DSN = os.getenv("BILINC_TEST_POSTGRES_DSN")
needs_postgres = pytest.mark.skipif(not DSN, reason="BILINC_TEST_POSTGRES_DSN not set")


def recall_row(at: float, key: str = "refund.limit"):
    return build_recall_event(
        query="refund", profile="balanced", results=[{"key": key, "entry_version": "v1"}], at=at, attribution=None
    )


async def exercise(backend):
    first, second = recall_row(10.0), recall_row(20.0, key="other")
    assert await backend.append_trace_event(first) is True
    assert await backend.append_trace_event(second) is True

    rows = await backend.list_trace_events(kind="recall")
    assert [row["id"] for row in rows] == [first["id"], second["id"]]
    assert canonical_event_hash(rows[0]) == rows[0]["event_hash"], "the stored row re-hashes to its hash"
    assert rows[0]["payload"] == first["payload"]
    assert rows[0]["event_hash"] == first["event_hash"]

    newest = await backend.list_trace_events(kind="recall", newest_first=True, limit=1)
    assert [row["id"] for row in newest] == [second["id"]]
    assert [row["id"] for row in await backend.list_trace_events(before=20.0)] == [first["id"]]

    assert await backend.mark_trace_sealed([first["id"]], "evt_seal") == 1
    assert [row["id"] for row in await backend.list_trace_events(unsealed_only=True)] == [second["id"]]
    assert [row["id"] for row in await backend.list_trace_events(sealed_by="evt_seal")] == [first["id"]]

    assert await backend.tombstone_trace_key("refund.limit") == 1
    odd = recall_row(25.0, key='müşteri "notu"_%')
    await backend.append_trace_event(odd)
    assert await backend.tombstone_trace_key('müşteri "notu"_%') == 1
    assert "müşteri" not in repr(await backend.list_trace_events(before=26.0))
    stored = (await backend.list_trace_events(sealed_by="evt_seal"))[0]
    assert stored["payload"]["results"][0]["purged"] is True
    assert stored["event_hash"] == first["event_hash"], "a tombstone keeps the stored hash"

    bound = {**recall_row(30.0), "kind": "bind", "id": "bnd_X", "session_id": "s1", "tool_use_id": "t1"}
    assert await backend.append_trace_event(bound) is True
    assert await backend.append_trace_event({**bound, "id": "bnd_Y"}) is False


@pytest.mark.asyncio
async def test_sqlite_trace_events_round_trip(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "trace.db"))
    await backend.init()
    await exercise(backend)


def test_trace_events_is_a_tenant_table():
    assert "trace_events" in TENANT_TABLES


@needs_postgres
@pytest.mark.asyncio
async def test_postgres_trace_events_round_trip():
    from bilinc.storage.postgres import PostgresBackend

    backend = PostgresBackend(DSN, schema=f"bilinc_p_{uuid.uuid4().hex}")
    await backend.init()
    try:
        await exercise(backend)
    finally:
        await backend.close()
```

Before running, check the two constructor calls against `tests/test_cloud_postgres_tenancy.py` (how it builds a `PostgresBackend` with a tenant schema and drops it) and `SQLiteBackend.__init__` (`sqlite.py:70-80`); adjust the two constructor lines only, if their keyword names differ.

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_store.py -q`
Expected: FAIL with `AttributeError: 'SQLiteBackend' object has no attribute 'append_trace_event'` and `assert 'trace_events' in (...)`.

- [ ] **Step 3: Write the implementation**

`postgres_tenancy.py:16-26`: add `"trace_events",` after `"memory_events",`.

SQLite DDL, after the `idx_memory_events_memory_key` line (`sqlite.py:193`), mirroring the `memory_events` block at `:164-193`:

```python
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS trace_events (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                trust TEXT NOT NULL,
                at REAL NOT NULL,
                received_at REAL NOT NULL,
                actor_id_hash TEXT,
                connection TEXT,
                source TEXT,
                session_id TEXT,
                turn_seq INTEGER,
                tool_use_id TEXT,
                ref_id TEXT,
                payload TEXT NOT NULL DEFAULT '{}',
                event_hash TEXT NOT NULL,
                sealed_by TEXT
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_turn ON trace_events (session_id, turn_seq, at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_ref ON trace_events (ref_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_kind_at ON trace_events (kind, at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_unsealed ON trace_events (at, id) WHERE sealed_by IS NULL")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_trace_events_idem ON trace_events (session_id, tool_use_id, kind) "
            "WHERE tool_use_id IS NOT NULL"
        )
```

SQLite methods, after `purge_memory_event_payloads` (mirror its `_get_conn()` + `commit()` idiom at `:1040-1046`):

```python
    _TRACE_COLUMNS = (
        "id", "kind", "trust", "at", "received_at", "actor_id_hash", "connection", "source",
        "session_id", "turn_seq", "tool_use_id", "ref_id", "payload", "event_hash", "sealed_by",
    )

    async def append_trace_event(self, row: dict) -> bool:
        """Insert one trace event; False when (session_id, tool_use_id, kind) is already stored."""
        c = self._get_conn()
        values = [row.get(column) for column in self._TRACE_COLUMNS]
        values[self._TRACE_COLUMNS.index("payload")] = json.dumps(row.get("payload") or {}, sort_keys=True)
        cursor = c.execute(
            f"INSERT OR IGNORE INTO trace_events ({', '.join(self._TRACE_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in self._TRACE_COLUMNS)})",
            values,
        )
        c.commit()
        return bool(cursor.rowcount)

    async def list_trace_events(
        self,
        *,
        kind: Optional[str] = None,
        unsealed_only: bool = False,
        sealed_by: Optional[str] = None,
        before: Optional[float] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
    ) -> List[dict]:
        clauses: list[str] = []
        params: list[object] = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if unsealed_only:
            clauses.append("sealed_by IS NULL")
        if sealed_by is not None:
            clauses.append("sealed_by = ?")
            params.append(sealed_by)
        if before is not None:
            clauses.append("at < ?")
            params.append(before)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT {', '.join(self._TRACE_COLUMNS)} FROM trace_events{where} ORDER BY at {order}, id {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._get_conn().execute(sql, params).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"] or "{}")} for row in rows]

    async def mark_trace_sealed(self, ids: List[str], seal_id: str) -> int:
        if not ids:
            return 0
        c = self._get_conn()
        cursor = c.execute(
            f"UPDATE trace_events SET sealed_by = ? WHERE sealed_by IS NULL AND id IN ({', '.join('?' for _ in ids)})",
            [seal_id, *ids],
        )
        c.commit()
        return int(cursor.rowcount or 0)

    async def tombstone_trace_key(self, key: str) -> int:
        """Replace a purged key's name in recall results; stored event hashes stay (like purged ledger payloads)."""
        from bilinc.core.trace import tombstone_payload

        c = self._get_conn()
        # Payloads are stored with json.dumps (ASCII escapes), so search for the key as JSON text.
        # Escape the LIKE escape character first, then the wildcards.
        needle = json.dumps(key)[1:-1]
        pattern = "%" + needle.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
        rows = c.execute(
            "SELECT id, payload FROM trace_events WHERE kind = 'recall' AND payload LIKE ? ESCAPE '\\'", (pattern,)
        ).fetchall()
        changed = 0
        for row in rows:
            updated, hit = tombstone_payload(json.loads(row["payload"] or "{}"), key)
            if hit:
                c.execute("UPDATE trace_events SET payload = ? WHERE id = ?", (json.dumps(updated, sort_keys=True), row["id"]))
                changed += 1
        c.commit()
        return changed
```

Postgres DDL, inside the same `conn.execute("""...""")` block style as `postgres.py:318-346`, after the `memory_events` indexes:

```python
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS trace_events (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    trust TEXT NOT NULL,
                    at DOUBLE PRECISION NOT NULL,
                    received_at DOUBLE PRECISION NOT NULL,
                    actor_id_hash TEXT,
                    connection TEXT,
                    source TEXT,
                    session_id TEXT,
                    turn_seq INTEGER,
                    tool_use_id TEXT,
                    ref_id TEXT,
                    payload JSONB NOT NULL DEFAULT '{}',
                    event_hash TEXT NOT NULL,
                    sealed_by TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_trace_events_turn ON trace_events(session_id, turn_seq, at);
                CREATE INDEX IF NOT EXISTS idx_trace_events_ref ON trace_events(ref_id);
                CREATE INDEX IF NOT EXISTS idx_trace_events_kind_at ON trace_events(kind, at);
                CREATE INDEX IF NOT EXISTS idx_trace_events_unsealed ON trace_events(at, id) WHERE sealed_by IS NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_trace_events_idem
                    ON trace_events(session_id, tool_use_id, kind) WHERE tool_use_id IS NOT NULL;
            """)
```

Postgres methods, after `purge_memory_event_payloads` (mirror `_initialized` + `pool.acquire()` at `:1358-1368`):

```python
    _TRACE_COLUMNS = (
        "id", "kind", "trust", "at", "received_at", "actor_id_hash", "connection", "source",
        "session_id", "turn_seq", "tool_use_id", "ref_id", "payload", "event_hash", "sealed_by",
    )

    @staticmethod
    def _trace_row(record) -> dict:
        row = dict(record)
        payload = row.get("payload")
        row["payload"] = json.loads(payload) if isinstance(payload, str) else (payload or {})
        return row

    async def append_trace_event(self, row: dict) -> bool:
        if not self._initialized:
            await self.init()
        values = [row.get(column) for column in self._TRACE_COLUMNS]
        values[self._TRACE_COLUMNS.index("payload")] = json.dumps(row.get("payload") or {}, sort_keys=True)
        placeholders = ", ".join(
            f"${i}::jsonb" if column == "payload" else f"${i}" for i, column in enumerate(self._TRACE_COLUMNS, start=1)
        )
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                f"INSERT INTO trace_events ({', '.join(self._TRACE_COLUMNS)}) VALUES ({placeholders}) ON CONFLICT DO NOTHING",
                *values,
            )
        return result.split()[-1] == "1"

    async def list_trace_events(
        self,
        *,
        kind: Optional[str] = None,
        unsealed_only: bool = False,
        sealed_by: Optional[str] = None,
        before: Optional[float] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
    ) -> List[dict]:
        if not self._initialized:
            await self.init()
        clauses: list[str] = []
        params: list[object] = []
        if kind is not None:
            params.append(kind)
            clauses.append(f"kind = ${len(params)}")
        if unsealed_only:
            clauses.append("sealed_by IS NULL")
        if sealed_by is not None:
            params.append(sealed_by)
            clauses.append(f"sealed_by = ${len(params)}")
        if before is not None:
            params.append(before)
            clauses.append(f"at < ${len(params)}")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT {', '.join(self._TRACE_COLUMNS)} FROM trace_events{where} ORDER BY at {order}, id {order}"
        if limit is not None:
            params.append(int(limit))
            sql += f" LIMIT ${len(params)}"
        async with self.pool.acquire() as conn:
            records = await conn.fetch(sql, *params)
        return [self._trace_row(record) for record in records]

    async def mark_trace_sealed(self, ids: List[str], seal_id: str) -> int:
        if not ids:
            return 0
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE trace_events SET sealed_by = $1 WHERE sealed_by IS NULL AND id = ANY($2::text[])", seal_id, ids
            )
        return int(result.split()[-1])

    async def tombstone_trace_key(self, key: str) -> int:
        from bilinc.core.trace import tombstone_payload

        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            records = await conn.fetch(
                "SELECT id, payload FROM trace_events WHERE kind = 'recall' "
                "AND payload->'results' @> jsonb_build_array(jsonb_build_object('key', $1::text))",
                key,
            )
            changed = 0
            for record in records:
                payload = record["payload"]
                updated, hit = tombstone_payload(json.loads(payload) if isinstance(payload, str) else payload, key)
                if hit:
                    await conn.execute(
                        "UPDATE trace_events SET payload = $2::jsonb WHERE id = $1", record["id"], json.dumps(updated, sort_keys=True)
                    )
                    changed += 1
        return changed
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_store.py tests/test_cloud_postgres_tenancy.py -q`
Expected: PASS (Postgres cases skipped without `BILINC_TEST_POSTGRES_DSN`). Existing tenants: the Postgres DDL block (`postgres.py:185-346`) runs `CREATE TABLE IF NOT EXISTS` on every init and only the `schema_version` insert is version-gated (`:396-402`), so an existing schema gets `trace_events` on its next init before the fail-closed check at `:409-420`; no `SCHEMA_VERSION` bump is needed. Prove it with one extra Postgres case: init a schema, `DROP TABLE trace_events`, init a new backend on the same schema, expect no `tenant_schema_incomplete`. Then run once with the disposable Postgres from the docstring of `tests/test_cloud_postgres_tenancy.py:4-8` set; expected PASS, including the tenant-table completeness check.

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/storage/sqlite.py src/bilinc/storage/postgres.py src/bilinc/storage/postgres_tenancy.py tests/test_trace_store.py
git commit -m "feat(trace): trace_events table and store methods on SQLite and Postgres"
```

---

## Task 3 (P): Recall logger returns `recall_id` without waiting

**Files:**
- Create: `src/bilinc/cloud/trace_log.py`
- Modify: `src/bilinc/cloud/runtime.py:550-` (`__init__`: add recorder), `:878-947` (split recall), `:1822-` (`close`: close recorder)
- Modify: `src/bilinc/cloud/service.py:36-53` (capability), `:70-76` (`RecallRequest.trace`)
- Test: `tests/test_trace_recall.py`

**Interfaces:**
- Consumes: `build_recall_event` (Task 1), `append_trace_event` (Task 2).
- Produces:
  - `class TraceRecorder(seal_interval: float = 60.0, seal_batch: int = 500)` with `record(backend, row) -> None` (never awaits the write), `async drain() -> None`, `async close() -> None`, and seal hooks completed in Task 4.
  - `ProjectRuntimeManager.trace_recorder: TraceRecorder`
  - `ProjectRuntimeManager.recall(..., trace: dict | None = None) -> dict` whose result starts with `recall_id: str`.
  - Sidecar `RecallRequest.trace: TraceAttribution | None` with `actor_id_hash`, `connection`, `source`, `session_id`.
  - Capability string `"recall_trace"`.

- [ ] **Step 1: Write the failing test**

```python
import asyncio
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager


@pytest.mark.asyncio
async def test_recall_returns_before_the_trace_write_finishes(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="Refunds auto-approve up to $25")
    plane = await manager.get_plane(project_id)
    gate = asyncio.Event()
    original = plane.backend.append_trace_event

    async def blocked(row):
        await gate.wait()
        return await original(row)

    plane.backend.append_trace_event = blocked
    try:
        result = await asyncio.wait_for(
            manager.recall(
                project_id,
                query="refund limit",
                profile="balanced",
                trace={"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "mcp:Claude Code"},
            ),
            timeout=2,
        )
        assert list(result)[0] == "recall_id"
        assert result["recall_id"].startswith("rcl_")
        assert await original.__self__.list_trace_events(kind="recall") == []
    finally:
        gate.set()
    await manager.trace_recorder.drain()

    rows = await plane.backend.list_trace_events(kind="recall")
    assert [row["id"] for row in rows] == [result["recall_id"]]
    assert rows[0]["source"] == "mcp:Claude Code"
    assert rows[0]["payload"]["results"][0]["key"] == "refund.limit"
    await manager.close()


@pytest.mark.asyncio
async def test_time_window_recall_is_logged_too(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="deploy.note", value="deployed")

    result = await manager.recall(project_id, query="what changed today", profile="balanced")
    await manager.trace_recorder.drain()

    assert result["recall_id"].startswith("rcl_")
    plane = await manager.get_plane(project_id)
    assert [row["id"] for row in await plane.backend.list_trace_events(kind="recall")] == [result["recall_id"]]
    await manager.close()


@pytest.mark.asyncio
async def test_a_failing_trace_write_never_fails_recall(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value="v")
    plane = await manager.get_plane(project_id)

    async def broken(row):
        raise RuntimeError("disk full")

    plane.backend.append_trace_event = broken
    result = await manager.recall(project_id, query="k", profile="balanced")
    await manager.trace_recorder.drain()
    assert result["recall_id"].startswith("rcl_")
    assert result["results"][0]["key"] == "k"
    await manager.close()


def test_sidecar_recall_accepts_trace_and_advertises_the_capability(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app

    assert "recall_trace" in SIDECAR_CAPABILITIES
    project_id = str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{project_id}/commit", json={"key": "k", "value": "v"}, headers=headers)
        response = client.post(
            f"/v1/projects/{project_id}/recall",
            json={"query": "k", "trace": {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}},
            headers=headers,
        )
    assert response.status_code == 200
    assert response.json()["recall_id"].startswith("rcl_")
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_recall.py -q`
Expected: FAIL with `TypeError: recall() got an unexpected keyword argument 'trace'` and `AttributeError: ... 'trace_recorder'`.

- [ ] **Step 3: Write the implementation**

`src/bilinc/cloud/trace_log.py` (Task 4 adds `seal_pending`, `verify_trace_seal` and the seal trigger to this file):

```python
"""Best-effort, non-blocking trace event writes for the hosted runtime.

Recall builds the row, hands it to `record`, and returns. The write runs in a background task,
so a slow or locked store never delays recall, and a failed write is logged, never raised.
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
        self._tasks: set[asyncio.Task] = set()

    def record(self, backend: Any, row: dict[str, Any]) -> None:
        if backend is None or not hasattr(backend, "append_trace_event"):
            return
        self._spawn(self._write(backend, row))

    def _spawn(self, coroutine) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _write(self, backend: Any, row: dict[str, Any]) -> None:
        try:
            await backend.append_trace_event(row)
        except Exception:
            logger.warning("trace event write failed", exc_info=True)
            return
        await self._after_write(backend)

    async def _after_write(self, backend: Any) -> None:
        """Seal trigger; filled in by Task 4."""

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        await self.drain()
```

`runtime.py`:
1. Imports: `from bilinc.cloud.trace_log import TraceRecorder` and `from bilinc.core.trace import build_recall_event`.
2. In `ProjectRuntimeManager.__init__` (`:550`): `self.trace_recorder = TraceRecorder()`.
3. Rename the current `recall` (`:878-947`) to `_recall_payload`, **remove its `@_leased_plane` decorator** (the new public method holds the lease), and add above it:

```python
    @_leased_plane
    async def recall(
        self,
        project_id: str,
        *,
        query: str,
        profile: str,
        limit: int = 10,
        memory_types: list[str] | None = None,
        explain: bool = False,
        query_timestamp: str | None = None,
        trace: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Recall, then log what was returned. Both recall paths (time window and profiled) pass here.

        The log write runs in the background: the caller gets `recall_id` without waiting for it.
        """
        payload = await self._recall_payload(
            project_id,
            query=query,
            profile=profile,
            limit=limit,
            memory_types=memory_types,
            explain=explain,
            query_timestamp=query_timestamp,
        )
        plane = await self.get_plane(project_id)
        row = build_recall_event(
            query=query, profile=profile, results=payload.get("results"), at=time.time(), attribution=trace
        )
        self.trace_recorder.record(plane.backend, row)
        return {"recall_id": row["id"], **payload}
```

4. In `close()` (`:1822`), first line: `await self.trace_recorder.close()` (drain before planes close).

`service.py`:
- After `CommitRequest` add:

```python
class TraceAttribution(BaseModel):
    actor_id_hash: str | None = Field(default=None, max_length=128)
    connection: str | None = Field(default=None, max_length=128)
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
```

- `RecallRequest` (`:70-76`): add `trace: TraceAttribution | None = None`. In the route (`:262-275`) `payload.model_dump()` already turns it into a dict, so `manager.recall(project_id, **payload.model_dump())` needs no change.
- `SIDECAR_CAPABILITIES` (`:36-53`): append

```python
    # Recall returns `recall_id` and logs a `recall` trace event; `trace` carries who asked.
    "recall_trace",
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_recall.py tests/test_cloud_runtime.py tests/test_cloud_service.py -q`
Expected: PASS. If an existing test compares the whole recall response with `==`, add `recall_id` to its expectation by popping it first (`result.pop("recall_id")`) and note the file in the commit body.

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/cloud/trace_log.py src/bilinc/cloud/runtime.py src/bilinc/cloud/service.py tests/test_trace_recall.py
git commit -m "feat(trace): log every hosted recall in the background and return recall_id"
```

---

## Task 4 (P): Trace seals on `memory_events`

**Files:**
- Modify: `src/bilinc/cloud/trace_log.py`
- Test: `tests/test_trace_seal.py`

**Interfaces:**
- Consumes: `list_trace_events`, `mark_trace_sealed` (Task 2); `backend.append_memory_event(...) -> MemoryEvent` (`sqlite.py:913`, `postgres.py:424`), `backend.list_memory_events(ids=...)` (`sqlite.py:1048`, `postgres.py:498`); `batch_hash`, `canonical_event_hash` (Task 1).
- Produces:
  - `async seal_pending(backend, *, limit: int = 5000) -> str | None` (id of the `trace_seal` memory event, or None when nothing is unsealed)
  - `async verify_trace_seal(backend, seal_id: str) -> dict` → `{"checked": int, "ok": bool, "tombstoned": int}`
  - `TraceRecorder` seals after 500 unsealed writes, or 60 s after the first unsealed write.

Seal design (decided here, see Global Constraints): the seal is triggered lazily by writes, never by a sweep; a 60 s timer starts at the first unsealed write of a backend. The batch hash is computed over **stored** `event_hash` values, so a purge tombstone (Task 6) never breaks a seal; verify re-hashes untouched rows and counts tombstoned ones separately. The seal is appended with `backend.append_memory_event` directly, not the stateplane wrapper (`stateplane.py:638-645` swallows errors and returns nothing). Rows left unsealed when the process stops are sealed with the next batch, because `seal_pending` takes every unsealed row.

- [ ] **Step 1: Write the failing test**

```python
import asyncio
import json

import pytest

from bilinc.cloud.trace_log import TraceRecorder, seal_pending, verify_trace_seal
from bilinc.core.trace import batch_hash, build_recall_event
from bilinc.storage.sqlite import SQLiteBackend


async def backend_at(tmp_path):
    backend = SQLiteBackend(str(tmp_path / "seal.db"))
    await backend.init()
    return backend


def row(at, key="k"):
    return build_recall_event(query="q", profile="balanced", results=[{"key": key}], at=at, attribution=None)


@pytest.mark.asyncio
async def test_seal_appends_a_trace_seal_event_over_the_batch(tmp_path):
    backend = await backend_at(tmp_path)
    rows = [row(1.0), row(2.0), row(3.0)]
    for item in rows:
        await backend.append_trace_event(item)

    seal_id = await seal_pending(backend)

    [event] = await backend.list_memory_events(ids=[seal_id])
    assert event.operation == "trace_seal"
    payload = event.payload_json if isinstance(event.payload_json, dict) else json.loads(event.payload_json)
    assert payload == {
        "from_id": rows[0]["id"],
        "to_id": rows[-1]["id"],
        "count": 3,
        "batch_hash": batch_hash([item["event_hash"] for item in rows]),
    }
    assert await backend.list_trace_events(unsealed_only=True) == []
    assert await seal_pending(backend) is None
    assert await verify_trace_seal(backend, seal_id) == {"checked": 3, "ok": True, "tombstoned": 0}


@pytest.mark.asyncio
async def test_verify_detects_an_edited_row_and_tolerates_a_tombstone(tmp_path):
    backend = await backend_at(tmp_path)
    await backend.append_trace_event(row(1.0, key="secret.plan"))
    await backend.append_trace_event(row(2.0, key="kept"))
    seal_id = await seal_pending(backend)

    await backend.tombstone_trace_key("secret.plan")
    assert await verify_trace_seal(backend, seal_id) == {"checked": 2, "ok": True, "tombstoned": 1}

    conn = backend._get_conn()
    conn.execute("UPDATE trace_events SET source = 'forged' WHERE payload LIKE '%kept%'")
    conn.commit()
    assert (await verify_trace_seal(backend, seal_id))["ok"] is False


@pytest.mark.asyncio
async def test_recorder_seals_after_the_batch_size(tmp_path):
    backend = await backend_at(tmp_path)
    recorder = TraceRecorder(seal_interval=3600, seal_batch=3)
    for at in (1.0, 2.0, 3.0):
        recorder.record(backend, row(at))
    await recorder.drain()
    assert await backend.list_trace_events(unsealed_only=True) == []
    await recorder.close()


@pytest.mark.asyncio
async def test_recorder_seals_after_the_interval(tmp_path):
    backend = await backend_at(tmp_path)
    recorder = TraceRecorder(seal_interval=0.05, seal_batch=500)
    recorder.record(backend, row(1.0))
    await recorder.drain()
    await asyncio.sleep(0.2)
    await recorder.drain()
    assert await backend.list_trace_events(unsealed_only=True) == []
    await recorder.close()
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_seal.py -q`
Expected: FAIL with `ImportError: cannot import name 'seal_pending'`.

- [ ] **Step 3: Write the implementation**

Add to `src/bilinc/cloud/trace_log.py` (imports at the top: `import json`, `from bilinc.core.event_ledger import EventOperation`, `from bilinc.core.trace import batch_hash, canonical_event_hash`):

```python
async def seal_pending(backend: Any, *, limit: int = 5000) -> str | None:
    """Seal every unsealed trace event (oldest first, at most `limit`) with one `trace_seal` ledger event."""
    rows = await backend.list_trace_events(unsealed_only=True, limit=limit)
    if not rows:
        return None
    payload = {
        "from_id": rows[0]["id"],
        "to_id": rows[-1]["id"],
        "count": len(rows),
        "batch_hash": batch_hash([row["event_hash"] for row in rows]),
    }
    event = await backend.append_memory_event(
        operation=EventOperation.TRACE_SEAL.value,
        subject=f"trace:{rows[0]['id']}..{rows[-1]['id']}",
        source="bilinc.cloud.trace",
        payload_json=payload,
    )
    await backend.mark_trace_sealed([row["id"] for row in rows], event.id)
    return event.id


def _is_tombstoned(row: dict[str, Any]) -> bool:
    results = (row.get("payload") or {}).get("results")
    return isinstance(results, list) and any(isinstance(item, dict) and item.get("purged") for item in results)


async def verify_trace_seal(backend: Any, seal_id: str) -> dict[str, Any]:
    """Re-check one seal: stored hashes match the seal, and untouched rows still hash to them."""
    events = await backend.list_memory_events(ids=[seal_id])
    if not events or events[0].operation != EventOperation.TRACE_SEAL.value:
        return {"checked": 0, "ok": False, "tombstoned": 0}
    seal = events[0].payload_json
    seal = json.loads(seal) if isinstance(seal, str) else seal
    rows = await backend.list_trace_events(sealed_by=seal_id)
    tombstoned = sum(1 for row in rows if _is_tombstoned(row))
    rows_ok = all(_is_tombstoned(row) or canonical_event_hash(row) == row["event_hash"] for row in rows)
    batch_ok = len(rows) == seal.get("count") and batch_hash([row["event_hash"] for row in rows]) == seal.get("batch_hash")
    return {"checked": len(rows), "ok": bool(rows_ok and batch_ok), "tombstoned": tombstoned}
```

Replace the `TraceRecorder` body from Task 3 with (keep `record`, `_spawn`, `_write` as they are):

```python
class TraceRecorder:
    def __init__(self, *, seal_interval: float = 60.0, seal_batch: int = 500) -> None:
        self.seal_interval = seal_interval
        self.seal_batch = seal_batch
        self._tasks: set[asyncio.Task] = set()
        self._unsealed: dict[int, int] = {}
        self._timers: dict[int, asyncio.Task] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    # record, _spawn, _write: unchanged from Task 3

    async def _after_write(self, backend: Any) -> None:
        slot = id(backend)
        self._unsealed[slot] = self._unsealed.get(slot, 0) + 1
        if self._unsealed[slot] >= self.seal_batch:
            await self._seal(backend)
        elif slot not in self._timers:
            self._timers[slot] = asyncio.get_running_loop().create_task(self._seal_later(backend))

    async def _seal_later(self, backend: Any) -> None:
        try:
            await asyncio.sleep(self.seal_interval)
            await self._seal(backend)
        except asyncio.CancelledError:
            pass

    async def _seal(self, backend: Any) -> None:
        slot = id(backend)
        lock = self._locks.setdefault(slot, asyncio.Lock())
        async with lock:
            timer = self._timers.pop(slot, None)
            if timer is not None and timer is not asyncio.current_task():
                timer.cancel()
            self._unsealed[slot] = 0
            try:
                await seal_pending(backend)
            except Exception:
                logger.warning("trace seal failed; the rows stay unsealed for the next batch", exc_info=True)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        await self.drain()
        for timer in list(self._timers.values()):
            timer.cancel()
        self._timers.clear()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_seal.py tests/test_trace_recall.py tests/test_trace_store.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/cloud/trace_log.py tests/test_trace_seal.py
git commit -m "feat(trace): seal trace batches into the memory_events chain every 60 s or 500 events"
```

---
## Task 5 (P): Source and session on revise, forget and confirm (sidecar side)

**Files:**
- Modify: `src/bilinc/cloud/service.py:79-99` (request models), `:36-53` (capability)
- Modify: `src/bilinc/cloud/runtime.py:1111-1150` (revise), `:1154-1211` (confirm), `:1325-1380` (forget)
- Test: `tests/test_write_provenance.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces:
  - `ReviseRequest`, `ForgetRequest`, `ConfirmRequest` gain `source: str | None` (≤256) and `session_id: str | None` (≤256).
  - `ProjectRuntimeManager.revise/forget/confirm(..., source: str | None = None, session_id: str | None = None)`.
  - Audit metadata of each write carries `source` and `session_id` when given (same place the `reason` lands today: `runtime.py:1146`, `:1199`, `:1377`).
  - Capability string `"write_provenance"`.

Where provenance lands: `confirm` writes only an audit row (`runtime.py:1193-1200`); `forget` writes an audit FORGET row (`:1372-1378`); `revise` writes an audit UPDATE row with `**audit_metadata` (`:1297-1308`). The audit row is the one place all three already write, so provenance goes there. Labels are secret-scanned like commit's (`runtime.py:803-808`); skip the scan when both labels are None. Two limits to carry into M4b: the hosted revise path saves through `plane.backend.save` without a `memory_events` append (`runtime.py:1262-1295`), and the audit `data_hash` does not cover metadata (CODEMAP "Audit and ledger"), so this provenance is outside the hash chain; M4b's write-event walk must read it from `audit_log.metadata`.

- [ ] **Step 1: Write the failing test**

```python
import json
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager


async def audit_metadata(manager, project_id, key):
    plane = await manager.get_plane(project_id)
    rows = []
    for record in plane.audit.get_history(key=key, limit=20):
        if record.metadata:
            rows.append(json.loads(record.metadata))
    return rows


@pytest.mark.asyncio
async def test_revise_confirm_and_forget_record_source_and_session(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$40")

    await manager.revise(project_id, key="refund.limit", value="$25", reason="team call", source="api", session_id="s-1")
    await manager.confirm(project_id, key="refund.limit", source="mcp:Claude Code", session_id="s-2")
    await manager.forget(project_id, key="refund.limit", reason="obsolete", source="api", session_id="s-3")

    rows = await audit_metadata(manager, project_id, "refund.limit")
    seen = {(row.get("source"), row.get("session_id")) for row in rows}
    assert ("api", "s-1") in seen
    assert ("mcp:Claude Code", "s-2") in seen
    assert ("api", "s-3") in seen
    await manager.close()


@pytest.mark.asyncio
async def test_writes_without_provenance_store_no_empty_fields(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="k", value=1)
    await manager.revise(project_id, key="k", value=2)

    rows = await audit_metadata(manager, project_id, "k")
    assert all("source" not in row and "session_id" not in row for row in rows if row.get("origin") == "bilinc_cloud")
    await manager.close()


def test_sidecar_accepts_provenance_on_the_three_routes(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app

    assert "write_provenance" in SIDECAR_CAPABILITIES
    project_id = str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    prov = {"source": "api", "session_id": "s-9"}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        base = f"/v1/projects/{project_id}"
        assert client.post(f"{base}/commit", json={"key": "k", "value": 1}, headers=headers).status_code == 200
        assert client.post(f"{base}/revise", json={"key": "k", "value": 2, **prov}, headers=headers).status_code == 200
        assert client.post(f"{base}/confirm", json={"key": "k", **prov}, headers=headers).status_code == 200
        assert client.post(f"{base}/forget", json={"key": "k", "reason": "done", **prov}, headers=headers).status_code == 200
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_write_provenance.py -q`
Expected: FAIL with `TypeError: revise() got an unexpected keyword argument 'source'`.

- [ ] **Step 3: Write the implementation**

`runtime.py`, module level next to `_scan_write` (`:145`):

```python
def _provenance(source: str | None, session_id: str | None) -> dict[str, str]:
    """Write provenance for audit metadata; empty values are left out rather than stored as null."""
    return {name: value for name, value in (("source", source), ("session_id", session_id)) if value}
```

`revise` (`:1111-1150`): add `source: str | None = None, session_id: str | None = None,` to the keyword arguments; change the scan to `scan = _scan_write(key=key, value=value, reason=reason, labels={"source": source, "session_id": session_id})`; change `audit_metadata={"reason": scan.reason}` (`:1146`) to `audit_metadata={"reason": scan.reason, **_provenance(source, session_id)}`.

`confirm` (`:1154-1211`): add the same two keyword arguments; after `reason, warnings = _scrub_reason(reason)` add `_scan_write(key=key, value=None, labels={"source": source, "session_id": session_id})`; change the audit metadata (`:1199`) to `metadata={"reason": reason, "confirmed": True, "origin": "bilinc_cloud", **_provenance(source, session_id)}`.

`forget` (`:1325-1380`): add the same two keyword arguments; after `reason, warnings = _scrub_reason(reason)` add the same `_scan_write(...)` line; change the FORGET audit metadata (`:1377`) to `metadata={"reason": reason, "origin": "bilinc_cloud", "deleted": bool(removed), **_provenance(source, session_id)}`.

`service.py`: add to each of `ReviseRequest`, `ForgetRequest`, `ConfirmRequest`:

```python
    source: str | None = Field(default=None, max_length=256)
    session_id: str | None = Field(default=None, max_length=256)
```

and append to `SIDECAR_CAPABILITIES`:

```python
    # Revise, forget and confirm accept `source` and `session_id` and record them in the audit trail.
    "write_provenance",
```

Wrap the two `_scan_write(...)` calls in `if source or session_id:`. Check `_scan_write` with `value=None` against its body (`runtime.py:145-200`); if it refuses `None`, pass `value=""` instead.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_write_provenance.py tests/test_cloud_lifecycle_runtime.py tests/test_cloud_runtime.py tests/test_cloud_service.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/cloud/runtime.py src/bilinc/cloud/service.py tests/test_write_provenance.py
git commit -m "feat(trace): record source and session on revise, forget and confirm"
```

---

## Task 6 (P): Purge tombstones the key in trace recall results

Spec section 12 ("purging a key tombstones it in recall results ... event hashes stay so seals still verify. Cascade test required") has no milestone in section 14. It is placed here because M1 is the milestone that starts storing key names in `trace_events`; without it, a purge in M1 would leave the key name behind in a new table.

**Files:**
- Modify: `src/bilinc/cloud/runtime.py:1420-1471` (`_purge_key`)
- Test: `tests/test_trace_purge.py`

**Interfaces:**
- Consumes: `tombstone_trace_key` (Task 2), `verify_trace_seal`, `seal_pending` (Task 4).
- Produces: `_purge_key` result gains `"trace_events": int`; forget's `purged` object therefore carries `trace_events`.

- [ ] **Step 1: Write the failing test**

```python
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager
from bilinc.cloud.trace_log import seal_pending, verify_trace_seal


@pytest.mark.asyncio
async def test_purge_tombstones_the_key_in_trace_events_and_seals_still_verify(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="customer.ssn.note", value="private")
    await manager.commit(project_id, key="refund.limit", value="$25")
    await manager.recall(project_id, query="customer ssn note", profile="balanced")
    await manager.trace_recorder.drain()
    plane = await manager.get_plane(project_id)
    seal_id = await seal_pending(plane.backend)

    result = await manager.forget(project_id, key="customer.ssn.note", reason="erasure request", purge=True)

    assert result["purged"]["trace_events"] == 1
    rows = await plane.backend.list_trace_events(kind="recall")
    assert "customer.ssn.note" not in repr(rows)
    check = await verify_trace_seal(plane.backend, seal_id)
    assert check["ok"] is True and check["tombstoned"] == 1
    await manager.close()
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_purge.py -q`
Expected: FAIL with `KeyError: 'trace_events'`.

- [ ] **Step 3: Write the implementation**

In `_purge_key`, after the `purge_events` block (`runtime.py:1445-1448`), mirroring its `getattr(plane.backend, ...)` guard:

```python
        trace_events = 0
        tombstone_trace = getattr(plane.backend, "tombstone_trace_key", None)
        if tombstone_trace is not None:
            # Drain first, so a recall logged just before the purge cannot land after the tombstone pass.
            await self.trace_recorder.drain()
            trace_events = await tombstone_trace(key)
```

and change the return (`:1471`) to:

```python
        return {"audit_rows": audit_rows, "events": events, "snapshots": snapshots, "trace_events": trace_events}
```

Add `trace_events?: number` to the `purged` type in H `app/api/cloud/memory/forget/route.ts:16` in Task 10 (same release).

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_purge.py tests/test_purge.py tests/test_purge_capture_wiring.py -q`
Expected: PASS. If `tests/test_purge.py` compares `purged` with `==`, add `"trace_events": 0` to that expectation.

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/cloud/runtime.py tests/test_trace_purge.py tests/test_purge.py
git commit -m "feat(trace): purge tombstones the key in trace recall results"
```

---

## Task 7 (P): Recall log read endpoint

The M1 exit check (spec section 14) is "recall log page shows real recalls", so M1 needs a read path. Task 13 renders it.

**Files:**
- Modify: `src/bilinc/cloud/runtime.py` (new method after `history`, `:949-`)
- Modify: `src/bilinc/cloud/service.py` (new request model + route after `/history`, `:314-`; capability)
- Test: `tests/test_trace_recall_log.py`

**Interfaces:**
- Consumes: `list_trace_events` (Task 2), `drain` (Task 3).
- Produces:
  - `ProjectRuntimeManager.recall_log(project_id, *, limit: int = 50, before: float | None = None) -> dict` → `{"recalls": [{"id", "at", "source", "session_id", "profile", "results": [{"key", "entry_version", "rank", "score", "purged"?}], "sealed": bool}], "next_before": float | None}`
  - Route `POST /v1/projects/{project_id}/trace/recalls` with body `RecallLogRequest {limit: 1..100 = 50, before: float | None}`
  - Capability `"trace_recall_log"`

- [ ] **Step 1: Write the failing test**

```python
from uuid import uuid4

import pytest

from bilinc.cloud.runtime import ProjectRuntimeManager


@pytest.mark.asyncio
async def test_recall_log_lists_newest_first_with_paging(tmp_path):
    manager = ProjectRuntimeManager(tmp_path)
    project_id = str(uuid4())
    await manager.commit(project_id, key="refund.limit", value="$25")
    ids = []
    for _ in range(3):
        result = await manager.recall(project_id, query="refund", profile="balanced", trace={"source": "mcp:Claude Code"})
        ids.append(result["recall_id"])

    page = await manager.recall_log(project_id, limit=2)
    assert [item["id"] for item in page["recalls"]] == [ids[2], ids[1]]
    assert page["recalls"][0]["source"] == "mcp:Claude Code"
    assert page["recalls"][0]["results"][0]["key"] == "refund.limit"
    assert page["recalls"][0]["sealed"] is False
    assert "query_hash" not in page["recalls"][0]

    rest = await manager.recall_log(project_id, limit=2, before=page["next_before"])
    assert [item["id"] for item in rest["recalls"]] == [ids[0]]
    assert rest["next_before"] is None
    await manager.close()


def test_sidecar_recall_log_route(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bilinc.cloud.service import SIDECAR_CAPABILITIES, create_app

    assert "trace_recall_log" in SIDECAR_CAPABILITIES
    project_id = str(uuid4())
    headers = {"X-Bilinc-Sidecar-Token": "secret"}
    with TestClient(create_app(runtime_dir=tmp_path, sidecar_token="secret")) as client:
        client.post(f"/v1/projects/{project_id}/commit", json={"key": "k", "value": "v"}, headers=headers)
        client.post(f"/v1/projects/{project_id}/recall", json={"query": "k"}, headers=headers)
        response = client.post(f"/v1/projects/{project_id}/trace/recalls", json={"limit": 10}, headers=headers)
    assert response.status_code == 200
    assert len(response.json()["recalls"]) == 1
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_recall_log.py -q`
Expected: FAIL with `AttributeError: 'ProjectRuntimeManager' object has no attribute 'recall_log'`.

- [ ] **Step 3: Write the implementation**

`runtime.py`, after `history` (mirror its `@_leased_plane` read-only shape at `:949-960`):

```python
    @_leased_plane
    async def recall_log(self, project_id: str, *, limit: int = 50, before: float | None = None) -> dict[str, Any]:
        """Recent recalls of this project, newest first. Read-only; key names and scores, never values or query text."""
        if limit < 1 or limit > 100:
            raise ValueError("invalid_request")
        await self.trace_recorder.drain()
        plane = await self.get_plane(project_id)
        list_events = getattr(plane.backend, "list_trace_events", None)
        if list_events is None:
            return {"recalls": [], "next_before": None}
        rows = await list_events(kind="recall", before=before, limit=limit + 1, newest_first=True)
        page = rows[:limit]
        recalls = [
            {
                "id": row["id"],
                "at": row["at"],
                "source": row.get("source"),
                "session_id": row.get("session_id"),
                "profile": (row.get("payload") or {}).get("profile"),
                "results": list((row.get("payload") or {}).get("results") or []),
                "sealed": row.get("sealed_by") is not None,
            }
            for row in page
        ]
        return {"recalls": recalls, "next_before": page[-1]["at"] if len(rows) > limit else None}
```

Paging by `at` alone can skip a recall that shares the exact float `at` of the page's last row; at microsecond resolution this is accepted for M1 and noted in the code comment.

`service.py`: model after `HistoryRequest`:

```python
class RecallLogRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=100)
    before: float | None = None
```

route after `/history` (mirror `:314-321`):

```python
    @app.post("/v1/projects/{project_id}/trace/recalls")
    async def recall_log(
        project_id: str,
        payload: RecallLogRequest,
        _: None = Depends(require_sidecar_token),
    ):
        with _runtime_errors():
            return await manager.recall_log(project_id, **payload.model_dump())
```

capability:

```python
    # POST /v1/projects/{id}/trace/recalls lists logged recalls for the dashboard.
    "trace_recall_log",
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && python -m pytest tests/test_trace_recall_log.py tests/test_trace_recall.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc
git add src/bilinc/cloud/runtime.py src/bilinc/cloud/service.py tests/test_trace_recall_log.py
git commit -m "feat(trace): recall log read endpoint for the dashboard"
```

---
Before Task 8: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && git switch -c feat/trace-m1` (H work never commits on `main`). P work (Tasks 1-7) runs in a worktree: `cd /Users/busecimen/Downloads/Projeler/Agent/Bilinc && git worktree add ../Bilinc-trace-m1 -b feat/trace-m1 origin/main`, and every P command above runs in `/Users/busecimen/Downloads/Projeler/Agent/Bilinc-trace-m1` instead (the main tree stays on its docs branch).

## Task 8 (H): Recall route sends attribution; `recall_id` reaches REST callers

**Files:**
- Create: `lib/cloud/trace-attribution.ts`
- Modify: `app/api/cloud/memory/recall/route.ts:1-17` (imports), `:68-72` (sidecar body)
- Modify: `tests/mcp/mcp.test.ts:275-277`
- Test: `tests/cloud/trace-recall.test.ts`

**Interfaces:**
- Consumes: sidecar `RecallRequest.trace` and `recall_id` in the recall response (Task 3); `connectionSource` (`lib/cloud/client-label.ts:51`); `currentMcpInvocation` (`lib/mcp/invocation.ts:30`); `CloudRuntimeGrant` (`lib/cloud/types.ts:339-347`).
- Produces: `traceAttribution(grant: CloudRuntimeGrant, invocation: McpInvocation | null): TraceAttribution` where `TraceAttribution = { actor_id_hash: string; connection: string; source: string }`. REST recall responses carry `recall_id` at the top level (`cloudSuccess` spreads the sidecar result, `lib/cloud/errors.ts:140-152`).

Who the "account" is: an API-key call has no user, so the actor is the key; an MCP call has the OAuth grant id only (`McpInvocation` has no user id, `lib/mcp/invocation.ts:13-22`), so the actor is the grant; a dashboard call has `grant.actor.userId`. Only sha256 hashes leave H; raw ids never reach the sidecar.

- [ ] **Step 1: Write the failing test**

`tests/cloud/trace-recall.test.ts` (mirrors the harness use in `tests/cloud/revise-forget.test.ts:1-30`):

```ts
import assert from 'node:assert/strict'
import { afterEach, beforeEach, describe, it } from 'node:test'
import { traceAttribution } from '../../lib/cloud/trace-attribution'
import { ControlPlaneHarness, apiRequest, readJson } from './harness'

const RECALL_URL = 'https://bilinc.space/api/cloud/memory/recall'

let harness: ControlPlaneHarness

beforeEach(() => {
  harness = new ControlPlaneHarness().install()
  harness.addKey(harnessKey)
  harness.sidecarReturns({ recall_id: 'rcl_01JTEST', results: [], state_version: 'root_1' })
})

afterEach(() => {
  harness.restore()
})

// The harness test key (harness.addKey), built at runtime so it does not look like a real key.
const harnessKey = ['bil', 'live', 'ok'].join('_')

async function recall(body: unknown) {
  const { POST } = await import('../../app/api/cloud/memory/recall/route')
  return POST(apiRequest(RECALL_URL, { apiKey: harnessKey, body }))
}

describe('recall trace', () => {
  it('returns the sidecar recall_id to the caller', async () => {
    const response = await recall({ query: 'refund limit' })
    assert.equal(response.status, 200)
    assert.equal((await readJson(response)).recall_id, 'rcl_01JTEST')
  })

  it('sends hashed attribution, never raw ids', async () => {
    await recall({ query: 'refund limit' })
    const recallCall = harness.sidecarCalls.find((c) => c.path.endsWith('/recall'))!
    const trace = (recallCall.body as { trace: Record<string, string> }).trace
    assert.match(trace.actor_id_hash, /^[0-9a-f]{64}$/)
    assert.match(trace.connection, /^[0-9a-f]{64}$/)
    assert.equal(trace.source, 'api')
    assert.doesNotMatch(JSON.stringify(trace), /bil_live_ok/)
  })

  it('keys a dashboard recall to the person and an MCP recall to the grant', () => {
    const grant = { organizationId: 'org_1', projectId: 'p', apiKeyId: null, planKey: 'team' as never }
    const person = traceAttribution({ ...grant, actor: { userId: 'u_1', source: 'dashboard' } }, null)
    assert.equal(person.source, 'dashboard')
    const viaKey = traceAttribution({ ...grant, apiKeyId: 'key_1' }, null)
    assert.notEqual(person.actor_id_hash, viaKey.actor_id_hash)
    const viaMcp = traceAttribution(grant, {
      grantId: 'g_1',
      clientName: 'Claude Code',
      trust: 'verified',
      redirectHost: 'claude.ai',
      scopes: ['memory:read'],
      runtimeGrant: grant,
    })
    assert.match(viaMcp.source, /^mcp/)
    assert.notEqual(viaMcp.actor_id_hash, viaKey.actor_id_hash)
  })
})
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/trace-recall.test.ts`
Expected: FAIL with `Cannot find module '../../lib/cloud/trace-attribution'`.

- [ ] **Step 3: Write the implementation**

`lib/cloud/trace-attribution.ts`:

```ts
/**
 * Who asked for a recall, as hashes the runtime can store in its trace log. An API-key call is
 * attributed to the key, an MCP call to its OAuth grant (the invocation carries no user id), a
 * dashboard call to the signed-in person. Raw ids never leave the control plane.
 */
import { createHash } from 'node:crypto'
import type { McpInvocation } from '@/lib/mcp/invocation'
import { connectionSource } from './client-label'
import type { CloudRuntimeGrant } from './types'

export type TraceAttribution = { actor_id_hash: string; connection: string; source: string }

const sha256 = (value: string) => createHash('sha256').update(value).digest('hex')

export function traceAttribution(grant: CloudRuntimeGrant, invocation: McpInvocation | null): TraceAttribution {
  if (invocation) {
    return {
      actor_id_hash: sha256(`${grant.organizationId}:grant:${invocation.grantId}`),
      connection: sha256(`grant:${invocation.grantId}`),
      source: connectionSource(invocation),
    }
  }
  if (grant.actor) {
    return {
      actor_id_hash: sha256(`${grant.organizationId}:user:${grant.actor.userId}`),
      connection: sha256(`dashboard:${grant.organizationId}`),
      source: 'dashboard',
    }
  }
  const keyId = grant.apiKeyId ?? 'none'
  return {
    actor_id_hash: sha256(`${grant.organizationId}:key:${keyId}`),
    connection: sha256(`key:${keyId}`),
    source: 'api',
  }
}
```

`recall/route.ts`: add imports `import { traceAttribution } from '@/lib/cloud/trace-attribution'` and `import { currentMcpInvocation } from '@/lib/mcp/invocation'`; replace the sidecar body (`:70`) with:

```ts
      {
        method: 'POST',
        body: JSON.stringify({ ...payload.value, trace: traceAttribution(context.grant, currentMcpInvocation()) }),
      },
```

`tests/mcp/mcp.test.ts:277`: replace the `deepEqual` line with

```ts
    const { trace, ...recallBody } = recallCall.body as { trace: { source: string; actor_id_hash: string } }
    assert.deepEqual(recallBody, { query: 'database', profile: 'balanced', limit: 10, explain: false })
    assert.match(trace.source, /^mcp/)
    assert.match(trace.actor_id_hash, /^[0-9a-f]{64}$/)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/trace-recall.test.ts tests/mcp/mcp.test.ts && npx tsc --noEmit`
Expected: PASS, no type errors.

- [ ] **Step 5: Commit**

```bash
cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2"
git add lib/cloud/trace-attribution.ts app/api/cloud/memory/recall/route.ts tests/cloud/trace-recall.test.ts tests/mcp/mcp.test.ts
git commit -m "feat(trace): send hashed recall attribution and return recall_id"
```

---

## Task 9 (H): MCP recall shows `recall_id`

**Files:**
- Modify: `lib/mcp/tools.ts:97-152` (recall tool)
- Test: `tests/mcp/mcp.test.ts` (new case after `:279`)

**Interfaces:**
- Consumes: `recall_id` in the REST recall body (Task 8).
- Produces: MCP `recall` structured output `{ recall_id: string | null, query, results, state_version }`; the text output's first line is `recall_id: <id>` when present. S0 item 4 decides whether hooks read it from `structuredContent` or from the text; both are provided.

- [ ] **Step 1: Write the failing test**

Add inside the same `describe` as the test at `tests/mcp/mcp.test.ts:250-279` (reuses its `sidecar`, `connect` and `callTool` helpers):

```ts
  it('recall returns the recall_id first, in structured content and text', async () => {
    sidecar = (call) =>
      call.path.endsWith('/recall')
        ? {
            status: 200,
            body: {
              recall_id: 'rcl_01JMCP',
              results: [{ key: 'decision.db', value: 'Postgres', memory_type: 'semantic', score: 0.9, updated_at: 1790752424.5, entry_version: 'v1_abc' }],
              state_version: 'root_1',
            },
          }
        : { status: 200, body: {} }
    const { accessToken } = await connect()
    const result = await callTool(accessToken, 'recall', { query: 'database' })
    assert.equal(result.structuredContent!.recall_id, 'rcl_01JMCP')
    assert.equal(Object.keys(result.structuredContent!)[0], 'recall_id')
    const text = (result.content as Array<{ type: string; text: string }>)[0].text
    assert.equal(text.split('\n')[0], 'recall_id: rcl_01JMCP')
  })
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/mcp/mcp.test.ts`
Expected: FAIL on `structuredContent!.recall_id` being `undefined` (or an output-schema validation error).

- [ ] **Step 3: Write the implementation**

In the recall tool's `outputSchema` (`tools.ts:101-120`), first property: `recall_id: z.string().nullable(),`.

Replace the last three lines of its `run` (`tools.ts:146-149`) with:

```ts
      const recallId = str(result.body.recall_id)
      const structured = { recall_id: recallId, query: String(args.query), results, state_version: str(result.body.state_version) }
      const body = results.length ? formatRecallText(results, preview) : `No memories matched "${String(args.query)}".`
      const text = recallId ? `recall_id: ${recallId}\n${body}` : body
      return success(structured, text)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/mcp/mcp.test.ts && npx tsc --noEmit`
Expected: PASS. If another MCP test compares the whole `structuredContent` of recall, add `recall_id: null` to it (its fake sidecar returns no id).

- [ ] **Step 5: Commit**

```bash
cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2"
git add lib/mcp/tools.ts tests/mcp/mcp.test.ts
git commit -m "feat(trace): MCP recall returns recall_id"
```

---

## Task 10 (H): Source and session on revise, forget and confirm (control-plane side)

**Files:**
- Modify: `lib/cloud/validation.ts:372-434` (revise, forget), `:521-541` (confirm), plus a helper next to `validateCommit` (`:308-342`)
- Modify: `app/api/cloud/memory/revise/route.ts:31-36`, `app/api/cloud/memory/forget/route.ts:9-17, 37-41`, `app/api/cloud/memory/confirm/route.ts:27-33`
- Modify: `lib/mcp/tools.ts:226-240` (revise), `:273-277` (forget)
- Test: `tests/cloud/write-provenance.test.ts`

**Interfaces:**
- Consumes: sidecar `source`/`session_id` on the three routes (Task 5); `isConnectedAppSource` (`lib/cloud/client-label.ts:66`); `sourceFor` (`lib/mcp/tools.ts:753`).
- Produces: `RevisePayload`, `ForgetPayload`, `ConfirmPayload` gain `source?: string` and `session_id?: string`; REST bodies accept `source` and `sessionId`; API keys may not claim `mcp:`, `mcp-local:` or `mcp-unverified:` sources (same rule as commit, `validation.ts:319-322`); MCP revise and forget send the connection's source. Forget's `purged` type gains `trace_events?: number` (Task 6).

- [ ] **Step 1: Write the failing test**

`tests/cloud/write-provenance.test.ts` (capability stub mirrors `tests/cloud/memory-review.test.ts:46-56`):

```ts
import assert from 'node:assert/strict'
import { afterEach, beforeEach, describe, it } from 'node:test'
import { resetSidecarCapabilitiesForTesting } from '../../lib/cloud/runtime-access'
import { ControlPlaneHarness, apiRequest, readJson, type SidecarCall } from './harness'

const BASE = 'https://bilinc.space/api/cloud/memory'
const OK = {
  success: true,
  key: 'plan',
  strategy: 'entrenchment',
  conflicts_resolved: 0,
  affected_keys: ['plan'],
  removed_keys: [],
  entry_version: 'v1_next',
  state_version: 'root_2',
  removed: true,
  reason_recorded: true,
  confirmed: true,
  updated_at: 1_791_460_000,
}

const harnessKey = ['bil', 'live', 'ok'].join('_') // the harness test key, built at runtime

let harness: ControlPlaneHarness

beforeEach(() => {
  resetSidecarCapabilitiesForTesting()
  harness = new ControlPlaneHarness().install()
  harness.addKey(harnessKey)
  harness.onSidecar((call: SidecarCall) =>
    call.path === '/health'
      ? { status: 200, body: { status: 'ok', capabilities: ['memory_confirm', 'write_provenance'] } }
      : { status: 200, body: OK },
  )
})

afterEach(() => {
  harness.restore()
})

const BODIES = {
  revise: { key: 'plan', value: 2 },
  forget: { key: 'plan', reason: 'done' },
  confirm: { key: 'plan' },
} as const

async function call(route: keyof typeof BODIES, extra: Record<string, unknown>) {
  const { POST } = await import(`../../app/api/cloud/memory/${route}/route`)
  return (await POST(apiRequest(`${BASE}/${route}`, { apiKey: harnessKey, body: { ...BODIES[route], ...extra } }))) as Response
}

const writes = () => harness.sidecarCalls.filter((c) => c.path !== '/health')

for (const route of Object.keys(BODIES) as Array<keyof typeof BODIES>) {
  describe(`${route} provenance`, () => {
    it('passes source and sessionId to the runtime in snake_case', async () => {
      const response = await call(route, { source: 'ci-bot', sessionId: 'sess-1' })
      assert.equal(response.status, 200, JSON.stringify(await readJson(response.clone())))
      const body = writes()[0].body as Record<string, unknown>
      assert.equal(body.source, 'ci-bot')
      assert.equal(body.session_id, 'sess-1')
    })

    it('refuses a connected-app source from an API key before calling the runtime', async () => {
      const response = await call(route, { source: 'mcp:Claude' })
      assert.equal(response.status, 400)
      assert.equal((await readJson(response)).error, 'invalid_request')
      assert.deepEqual(writes(), [])
    })

    it('refuses an over-long sessionId', async () => {
      const response = await call(route, { sessionId: 'x'.repeat(257) })
      assert.equal(response.status, 400)
    })
  })
}
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/write-provenance.test.ts`
Expected: FAIL: `body.source` is `undefined` and the `mcp:Claude` case returns 200.

- [ ] **Step 3: Write the implementation**

`validation.ts`, above `validateCommit` (`:308`):

```ts
export type WriteProvenance = { source?: string; session_id?: string }

/** `source` and `sessionId` on any write; an API key may not claim a connected app's source. */
function writeProvenance(body: Record<string, unknown>, options: WriteValidationOptions): WriteProvenance {
  if (!options.fromConnectedApp && typeof body.source === 'string' && isConnectedAppSource(body.source)) {
    fail('source', 'may not start with mcp:, mcp-local: or mcp-unverified:, which are kept for connected apps')
  }
  const source = optionalString(body, 'source', 256)
  const sessionId = optionalString(body, 'sessionId', 256)
  return { ...(source ? { source } : {}), ...(sessionId ? { session_id: sessionId } : {}) }
}
```

Change the three payload types to intersect it:

```ts
export type RevisePayload = WriteProvenance & {
  key: string
  value: unknown
  importance: number
  strategy: string
  reason?: string
  expected_version?: string
}

export type ForgetPayload = WriteProvenance & {
  key: string
  reason: string
  expected_version?: string
  purge?: boolean
}

export type ConfirmPayload = WriteProvenance & {
  key: string
  expected_version?: string
  reason?: string
}
```

and spread `...writeProvenance(body, options),` as the last property of the object each of `validateRevise`, `validateForget` and `validateConfirm` returns.

The three routes: replace the `validateX(await readJsonBody(request), requestId, { inDream: Boolean(currentDreamInvocation()) })` call with (mirrors `commit/route.ts:31-37`):

```ts
  const inDream = Boolean(currentDreamInvocation())
  const payload = validateRevise(await readJsonBody(request), requestId, {
    fromConnectedApp: Boolean(currentMcpInvocation()) || inDream,
    inDream,
  })
```

(`validateForget` / `validateConfirm` in the other two) and add `import { currentMcpInvocation } from '@/lib/mcp/invocation'`. In `forget/route.ts:16` change the `purged` type to `{ audit_rows: number; snapshots: number; events?: number; trace_events?: number }`.

`tools.ts` revise: change `async run(args) {` (`:226`) to `async run(args, invocation) {` and add `source: sourceFor(invocation),` to the body object after `importance: args.importance,`. Forget: same signature change at its `run`, and body `{ key: args.key, reason: args.reason, expectedVersion: args.expected_version, source: sourceFor(invocation) }`.

The runtime only records these fields when it advertises `write_provenance`; an older runtime ignores unknown fields (pydantic's default), so no capability gate is needed for safety, and deploy order (Task 14) puts the sidecar first.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/write-provenance.test.ts tests/cloud/revise-forget.test.ts tests/cloud/memory-review.test.ts tests/cloud/memory-write.test.ts tests/mcp/mcp.test.ts && npx tsc --noEmit`
Expected: PASS. If an MCP test deep-equals the revise or forget sidecar body, add `source: <the test connection's source>` to it.

- [ ] **Step 5: Commit**

```bash
cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2"
git add lib/cloud/validation.ts app/api/cloud/memory/revise/route.ts app/api/cloud/memory/forget/route.ts app/api/cloud/memory/confirm/route.ts lib/mcp/tools.ts tests/cloud/write-provenance.test.ts tests/mcp/mcp.test.ts
git commit -m "feat(trace): accept source and sessionId on revise, forget and confirm"
```

---

## Task 11 (H): Dream-copy scrub on purge

Known gap: a purged key's before-state survives inside a dream change entry until the 7-day scrub at the next dream start (`docs/superpowers/specs/2026-11-09-dream-pass-design.md:186`, `:182` "purge-time scrubbing of reports that mention a purged key (spec option b)"). This task implements that option: right after a successful purge of a non-dream key, purge the change entries that hold that key.

**Files:**
- Create: `lib/cloud/dream-purge-scrub.ts`
- Modify: `lib/cloud/dream.ts:312-319` (export `ReportWalk` and `walkReports`)
- Modify: `app/api/cloud/memory/forget/route.ts:47-70`
- Test: `tests/cloud/dream-purge-scrub.test.ts`

**Interfaces:**
- Consumes: `walkReports(projectId, order)`, `exactRead(projectId, key)` (`dream.ts:84`), `parseChange` (`dream-report.ts:134`), `ChangeEntry.key` / `merged_from` (`dream-report.ts:79-88`), `isDreamKey` (`dream-keys.ts:20`), `callCloudSidecar`.
- Produces: `scrubDreamCopiesOf(projectId: string, key: string): Promise<{ scrubbed: number; complete: boolean }>`; forget responses with `purge: true` gain `dreamCopiesPurged: number`.

Design notes: the scrub calls the sidecar's forget directly (not the public route), so it is not billed again and the reserved `dream:` reason is allowed; it uses the same reason format as the 7-day scrub (`dream.ts:667`). It never runs for a dream key (no recursion) or inside a dream invocation. It reads at most `PURGE_SCRUB_READS = 200` change entries per purge; `complete: false` means older reports wait for the 7-day scrub. A scrub failure is logged and does not undo the purge. The forget route imports the module dynamically because `dream.ts` imports the write routes (`WRITE_ROUTES`), which would make a static import circular.

- [ ] **Step 1: Write the failing test**

```ts
import assert from 'node:assert/strict'
import { afterEach, describe, it } from 'node:test'
import { API_KEY, PROJECT, dreamCall, setupDream, startDream, targetWrites, teardownDream, versionOf, type DreamWorld } from './dream-helpers'
import { apiRequest, readJson } from './harness'

const FORGET_URL = 'https://bilinc.space/api/cloud/memory/forget'
let world: DreamWorld

afterEach(() => {
  teardownDream(world)
})

async function confirmInDream(keys: string[]) {
  const { body } = await startDream(world, { since: '2000-01-01' })
  const actions = keys.map((key) => ({
    op: 'confirm',
    key,
    expected_version: versionOf(world, key),
    reason: 'still valid',
    evidence_keys: [key],
  }))
  const applied = await dreamCall('apply', { dreamId: body.dream_id, actions, final: true })
  assert.equal(applied.status, 200, JSON.stringify(applied.body))
  return body.dream_id
}

async function purge(key: string) {
  const { POST } = await import('../../app/api/cloud/memory/forget/route')
  const response = (await POST(apiRequest(FORGET_URL, { apiKey: API_KEY, body: { key, reason: 'erasure', purge: true } }))) as Response
  return { status: response.status, body: await readJson(response) }
}

const changesOf = (id: string) => [...world.fake.entries.keys()].filter((key) => key.startsWith(`bilinc:dream:${id}:`))
const changeFor = (id: string, target: string) =>
  changesOf(id).find((key) => (world.fake.get(key)?.value as { key?: string } | undefined)?.key === target)

describe('dream copies on purge', () => {
  it('purges the change entry holding the purged key and keeps the others', async () => {
    world = setupDream({ purge: true })
    world.fake.seed([
      { key: 'customer.note', value: 'private text' },
      { key: 'team.plan', value: 'ship friday' },
    ])
    const id = await confirmInDream(['customer.note', 'team.plan'])
    assert.ok(changeFor(id, 'customer.note'))

    const result = await purge('customer.note')

    assert.equal(result.status, 200, JSON.stringify(result.body))
    assert.equal(result.body.dreamCopiesPurged, 1)
    assert.equal(changeFor(id, 'customer.note'), undefined)
    assert.ok(changeFor(id, 'team.plan'))
    const scrubs = world.fake.writes().filter((call) => call.path.endsWith('/forget') && String((call.body as { key: string }).key).startsWith('bilinc:dream:'))
    assert.ok(scrubs.every((call) => (call.body as { purge?: boolean; reason: string }).purge === true))
    assert.ok(scrubs.every((call) => (call.body as { reason: string }).reason === `dream:${id}:report`))
  })

  it('does not scrub when the purged key is itself a dream key', async () => {
    world = setupDream({ purge: true })
    world.fake.seed([{ key: 'a', value: 1 }])
    const id = await confirmInDream(['a'])
    const change = changesOf(id)[0]
    const before = world.fake.writes().length
    const { scrubDreamCopiesOf } = await import('../../lib/cloud/dream-purge-scrub')

    assert.deepEqual(await scrubDreamCopiesOf(PROJECT, change), { scrubbed: 0, complete: true })
    assert.equal(world.fake.writes().length, before)
  })

  it('undo after the scrub neither fails nor restores the purged value', async () => {
    world = setupDream({ purge: true })
    world.fake.seed([{ key: 'customer.note', value: 'private text' }])
    const id = await confirmInDream(['customer.note'])
    await purge('customer.note')
    const writesBefore = targetWrites(world).length

    const undo = await dreamCall('undo', { dreamId: id })

    assert.notEqual(undo.status, 500, JSON.stringify(undo.body))
    const restored = targetWrites(world)
      .slice(writesBefore)
      .filter((call) => (call.body as { key?: string }).key === 'customer.note')
    assert.deepEqual(restored, [])
  })
})
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/dream-purge-scrub.test.ts`
Expected: FAIL: `dreamCopiesPurged` is `undefined` and the change entry for `customer.note` still exists.

- [ ] **Step 3: Write the implementation**

`dream.ts:312-319`: change `type ReportWalk = {` to `export type ReportWalk = {` and `async function walkReports(` to `export async function walkReports(`.

`lib/cloud/dream-purge-scrub.ts`:

```ts
/**
 * Purge-time scrub of dream reports (dream-pass design, option b). A dream change entry keeps
 * the before-state of the key it changed, so purging that key must purge the entry as well,
 * not wait for the seven-day scrub at the next dream start.
 */
import { exactRead, walkReports } from './dream'
import { isDreamKey } from './dream-keys'
import { parseChange } from './dream-report'
import { callCloudSidecar } from './runtime-access'

export const PURGE_SCRUB_READS = 200

export async function scrubDreamCopiesOf(projectId: string, key: string): Promise<{ scrubbed: number; complete: boolean }> {
  if (isDreamKey(key)) return { scrubbed: 0, complete: true }
  const walk = await walkReports(projectId, 'newest')
  const candidates = walk.changes.slice(0, PURGE_SCRUB_READS)
  let scrubbed = 0
  for (const entry of candidates) {
    const stored = await exactRead(projectId, entry.key)
    const change = stored ? parseChange(stored.value) : null
    if (!change || (change.key !== key && !(change.merged_from ?? []).includes(key))) continue
    await callCloudSidecar(`/v1/projects/${projectId}/forget`, {
      method: 'POST',
      body: JSON.stringify({ key: entry.key, reason: `dream:${entry.dreamId}:report`, purge: true }),
    })
    scrubbed += 1
  }
  return { scrubbed, complete: walk.changes.length <= PURGE_SCRUB_READS }
}
```

`forget/route.ts`: add `import { logCloudFailure } from '@/lib/cloud/errors'` (keep `newRequestId` in the same import) and, inside `execute`, after the `callCloudSidecar<SidecarForgetResult>` call and before the `return`:

```ts
      let dreamCopiesPurged: number | undefined
      if (payload.value.purge && !currentDreamInvocation()) {
        try {
          const { scrubDreamCopiesOf } = await import('@/lib/cloud/dream-purge-scrub')
          dreamCopiesPurged = (await scrubDreamCopiesOf(context.grant.projectId, payload.value.key)).scrubbed
        } catch (error) {
          // The purge itself is done; a copy left behind is removed by the seven-day scrub.
          logCloudFailure('memory.forget.dream_scrub', requestId, error)
        }
      }
```

and add `...(dreamCopiesPurged === undefined ? {} : { dreamCopiesPurged }),` to the returned object.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/dream-purge-scrub.test.ts tests/cloud/dream-scrub.test.ts tests/cloud/dream-undo.test.ts tests/cloud/purge-and-secrets.test.ts tests/cloud/revise-forget.test.ts && npx tsc --noEmit`
Expected: PASS. If the undo case fails with a 500, stop: that is an undo bug on a missing change entry; debug it with the `systematic-debugging` skill before going on, and add the fix to this task.

- [ ] **Step 5: Commit**

```bash
cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2"
git add lib/cloud/dream.ts lib/cloud/dream-purge-scrub.ts app/api/cloud/memory/forget/route.ts tests/cloud/dream-purge-scrub.test.ts docs/superpowers/specs/2026-11-09-dream-pass-design.md
git commit -m "fix(dream): purge dream report copies of a key when the key is purged"
```

Before this commit, replace the "Known limits" line of `docs/superpowers/specs/2026-11-09-dream-pass-design.md:186` with: "Purging a key also purges the dream change entries that hold it (up to 200 report reads per purge; older ones wait for the seven-day scrub)." 

---
## Task 12 (H): Dashboard value truncation and a visible "Show history" button

Today the memory list cuts values at 200 characters with no way to read the rest from the row (`lib/cloud/history-labels.ts:9-14`, used at `app/(cloud)/workspaces/[id]/memory/page.tsx:386`), and "Show history" exists only as the `title` of the key link (`page.tsx:374-381`). The spec names the fix but not its form ("dashboard value truncation", section 2; the PM panel says "keep truncation", `panel/product-manager.md:33`). This plan reads it as: keep the 200-character cut, mark it, and give a one-click way to the full value; and turn "Show history" into a visible control. Confirm with the owner at review if a different reading was meant.

**Files:**
- Modify: `lib/cloud/history-labels.ts:9-14`
- Modify: `app/(cloud)/workspaces/[id]/memory/page.tsx:12` (import), `:356-395` (table head and rows)
- Test: `tests/cloud/memory-page-values.test.ts`

The list is fetched with `values: 'preview'` (`page.tsx:116`), and the sidecar cuts previews at the same 200 characters plus "…" (`runtime.py:336-352`), so a cut value reaches the page as 201 characters and `isTruncated` fires on it; an uncut value of exactly 201 characters also shows the link, which is harmless.

**Interfaces:**
- Consumes: `memoryHref(workspaceId, query)` (`page.tsx:45-52`), the existing full-values history view (`?key=<key>&values=full`, `page.tsx:73-74`, `:180-205`).
- Produces: `VALUE_PREVIEW_CHARS = 200` and `isTruncated(value: unknown): boolean` in `history-labels.ts`.

- [ ] **Step 1: Write the failing test**

(Source-level assertions on the page mirror `tests/cloud/workspaces.test.ts:400-402`.)

```ts
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { describe, it } from 'node:test'
import { VALUE_PREVIEW_CHARS, isTruncated, valuePreview } from '../../lib/cloud/history-labels'

const page = () => readFileSync('app/(cloud)/workspaces/[id]/memory/page.tsx', 'utf8')

describe('memory list values', () => {
  it('reports a cut exactly when the preview cuts', () => {
    const long = 'x'.repeat(VALUE_PREVIEW_CHARS + 1)
    assert.equal(isTruncated(long), true)
    assert.ok(valuePreview(long).endsWith('…'))
    assert.equal(isTruncated('x'.repeat(VALUE_PREVIEW_CHARS)), false)
    assert.equal(isTruncated({ a: 'y'.repeat(VALUE_PREVIEW_CHARS) }), true)
    assert.equal(isTruncated(undefined), false)
  })

  it('offers the full value for a cut row and a visible Show history button', () => {
    const source = page()
    assert.match(source, /isTruncated\(entry\.value\)/)
    assert.match(source, /values: 'full'/)
    assert.match(source, />\s*Full value\s*</)
    assert.match(source, /className="btn btn--line btn--sm"[^>]*>\s*Show history\s*</s)
    assert.match(source, /<th scope="col">History<\/th>/)
  })
})
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/memory-page-values.test.ts`
Expected: FAIL with `isTruncated` / `VALUE_PREVIEW_CHARS` not exported.

- [ ] **Step 3: Write the implementation**

`history-labels.ts:9-14` becomes:

```ts
/** Characters a list or history row shows before it cuts a value. */
export const VALUE_PREVIEW_CHARS = 200

function valueText(value: unknown) {
  return typeof value === 'string' ? value : JSON.stringify(value)
}

/** A stored value as one short line: strings as they are, anything else as JSON, cut at 200 characters. */
export function valuePreview(value: unknown) {
  if (value === undefined) return ''
  const text = valueText(value)
  return text.length > VALUE_PREVIEW_CHARS ? `${text.slice(0, VALUE_PREVIEW_CHARS)}…` : text
}

/** Whether `valuePreview` cut this value, so the row should offer the full one. */
export function isTruncated(value: unknown) {
  return value !== undefined && valueText(value).length > VALUE_PREVIEW_CHARS
}
```

`page.tsx:12`: `import { historyRowLabel, isTruncated, valuePreview as preview } from '@/lib/cloud/history-labels'`.

Table head (`page.tsx:360-364`): add `<th scope="col">History</th>` after `<th scope="col">Last written</th>`.

Value cell (`page.tsx:386`) becomes:

```tsx
                            <td data-label="Value">
                              {preview(entry.value)}
                              {isTruncated(entry.value) ? (
                                <>
                                  {' '}
                                  <Link
                                    className="val-more"
                                    href={memoryHref(id, { ...filters, cursor, key: entry.key, values: 'full' })}
                                  >
                                    Full value
                                  </Link>
                                </>
                              ) : null}
                            </td>
```

After the "Last written" cell (`page.tsx:388-395`), add:

```tsx
                            <td data-label="History">
                              <Link
                                className="btn btn--line btn--sm"
                                href={memoryHref(id, { ...filters, cursor, key: entry.key })}
                                aria-current={selected ? 'true' : undefined}
                              >
                                Show history
                              </Link>
                            </td>
```

Keep the key link and its `title` as they are. If `btn--sm` is not defined in the dashboard stylesheet (`grep -rn "btn--sm" app styles components`), add it next to `.btn--line` with `padding: 4px 10px; font-size: 0.85em;`, and add `.val-more { white-space: nowrap; }`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/memory-page-values.test.ts tests/cloud/workspaces.test.ts tests/cloud/checkpoints-page.test.ts && npx tsc --noEmit && npm run lint`
Expected: PASS. Then `npm run dev`, open `/workspaces/ws_project_alpha/memory` at phone width and desktop width and check the new column does not force horizontal scroll (the table uses `data-label` cells for the narrow layout).

- [ ] **Step 5: Commit**

```bash
cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2"
git add lib/cloud/history-labels.ts "app/(cloud)/workspaces/[id]/memory/page.tsx" tests/cloud/memory-page-values.test.ts
git commit -m "feat(dashboard): full value link for cut values and a visible Show history button"
```

(Add the stylesheet path to `git add` if Step 3 touched it.)

---

## Task 13 (H): "What your agents read" recall log page

**Files:**
- Create: `lib/cloud/recall-log.ts`
- Create: `app/(cloud)/workspaces/[id]/reads/page.tsx`
- Modify: `components/cloud/CloudShell.tsx:36-37`
- Test: `tests/cloud/reads-page.test.ts`

**Interfaces:**
- Consumes: sidecar `POST /v1/projects/{id}/trace/recalls` and capability `trace_recall_log` (Task 7); `resolveWorkspaceMemoryAccess` (`lib/cloud/workspace-memory.ts:24`); `sidecarCapabilityState`; `writerLabel` (`lib/cloud/client-label.ts:85`); `formatUtcDateTime(value: string | number | Date)` (`lib/format.ts:12`).
- Produces:
  - `type RecallLogRow = { id: string; at: string; source: string | null; sessionId: string | null; profile: string | null; results: Array<{ key: string; rank: number; purged: boolean }>; sealed: boolean }`
  - `fetchRecallLog(projectId: string, options?: { limit?: number; before?: number }): Promise<{ recalls: RecallLogRow[]; nextBefore: number | null }>`
  - Page `/workspaces/[id]/reads`, linked from the workspace nav as "What your agents read".

- [ ] **Step 1: Write the failing test**

(Page rendering mirrors `tests/cloud/checkpoints-page.test.ts:111-142`; capability stub mirrors `tests/cloud/memory-review.test.ts:46-56`.)

```ts
import assert from 'node:assert/strict'
import { afterEach, beforeEach, describe, it } from 'node:test'
import { createElement, type ReactElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { AppRouterContext } from 'next/dist/shared/lib/app-router-context.shared-runtime'
import { resetSidecarCapabilitiesForTesting } from '../../lib/cloud/runtime-access'
import { ControlPlaneHarness, type SidecarCall } from './harness'

const WORKSPACE_ID = 'ws_project_alpha'
const LOG = {
  recalls: [
    {
      id: 'rcl_01JB',
      at: 1_791_460_100,
      source: 'mcp:Claude Code',
      session_id: null,
      profile: 'balanced',
      results: [
        { key: 'refund.limit', entry_version: 'v1_a', rank: 1, score: 0.9, claim_status: null },
        { key: 'purged:abc123def456', entry_version: 'v1_b', rank: 2, score: 0.4, claim_status: null, purged: true },
      ],
      sealed: true,
    },
  ],
  next_before: null,
}

let harness: ControlPlaneHarness
let capabilities: string[]

beforeEach(() => {
  resetSidecarCapabilitiesForTesting()
  capabilities = ['memory_list', 'trace_recall_log']
  harness = new ControlPlaneHarness().install()
  harness.onSidecar((call: SidecarCall) =>
    call.path === '/health'
      ? { status: 200, body: { status: 'ok', capabilities } }
      : call.path === `/v1/projects/${WORKSPACE_ID}/trace/recalls`
        ? { status: 200, body: LOG }
        : { status: 404, body: { detail: 'not_found' } },
  )
})

afterEach(() => {
  harness.restore()
})

const routerStub = { back() {}, forward() {}, refresh() {}, push() {}, replace() {}, prefetch() {} }
const render = (element: ReactElement) =>
  renderToStaticMarkup(createElement(AppRouterContext.Provider, { value: routerStub as never }, element))

async function renderPage() {
  const { default: Page } = await import('../../app/(cloud)/workspaces/[id]/reads/page')
  return render(await Page({ params: Promise.resolve({ id: WORKSPACE_ID }), searchParams: Promise.resolve({}) }))
}

describe('what your agents read', () => {
  it('lists recent recalls with who asked and what came back', async () => {
    const html = await renderPage()
    assert.match(html, /What your agents read/)
    assert.match(html, /refund\.limit/)
    assert.match(html, /Claude Code/)
    assert.match(html, /a removed memory/)
    assert.doesNotMatch(html, /purged:abc123def456/)
    const call = harness.sidecarCalls.find((c) => c.path.endsWith('/trace/recalls'))!
    assert.deepEqual(call.body, { limit: 50 })
  })

  it('says the log is not available on an older runtime instead of calling it', async () => {
    capabilities = ['memory_list']
    const html = await renderPage()
    assert.match(html, /not available on the hosted runtime yet/)
    assert.equal(harness.sidecarCalls.filter((c) => c.path.endsWith('/trace/recalls')).length, 0)
  })
})
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/reads-page.test.ts`
Expected: FAIL with `Cannot find module '../../app/(cloud)/workspaces/[id]/reads/page'`.

- [ ] **Step 3: Write the implementation**

`lib/cloud/recall-log.ts`:

```ts
/** The recall log the runtime keeps: which memories each recall returned, newest first. Keys, never values. */
import { callCloudSidecar } from './runtime-access'

type SidecarRecallLog = {
  recalls: Array<{
    id: string
    at: number
    source: string | null
    session_id: string | null
    profile: string | null
    results: Array<{ key: string; rank: number; purged?: boolean }>
    sealed: boolean
  }>
  next_before: number | null
}

export type RecallLogRow = {
  id: string
  at: string
  source: string | null
  sessionId: string | null
  profile: string | null
  results: Array<{ key: string; rank: number; purged: boolean }>
  sealed: boolean
}

export async function fetchRecallLog(projectId: string, options: { limit?: number; before?: number } = {}) {
  const raw = await callCloudSidecar<SidecarRecallLog>(`/v1/projects/${projectId}/trace/recalls`, {
    method: 'POST',
    body: JSON.stringify({ limit: options.limit ?? 50, ...(options.before === undefined ? {} : { before: options.before }) }),
  })
  const recalls: RecallLogRow[] = raw.recalls.map((row) => ({
    id: row.id,
    at: new Date(row.at * 1000).toISOString(),
    source: row.source,
    sessionId: row.session_id,
    profile: row.profile,
    results: row.results.map((item) => ({ key: item.key, rank: item.rank, purged: item.purged === true })),
    sealed: row.sealed,
  }))
  return { recalls, nextBefore: raw.next_before }
}
```

`app/(cloud)/workspaces/[id]/reads/page.tsx` (structure mirrors `checkpoints/page.tsx:62-215`):

```tsx
import Link from 'next/link'
import { notFound } from 'next/navigation'
import CloudPanel from '@/components/cloud/CloudPanel'
import ViewHead from '@/components/cloud/ViewHead'
import { writerLabel } from '@/lib/cloud/client-label'
import { fetchRecallLog, type RecallLogRow } from '@/lib/cloud/recall-log'
import { sidecarCapabilityState } from '@/lib/cloud/runtime-access'
import { resolveWorkspaceMemoryAccess } from '@/lib/cloud/workspace-memory'
import { formatUtcDateTime } from '@/lib/format'

export const dynamic = 'force-dynamic'

type SearchParams = Promise<Record<string, string | string[] | undefined>>

function beforeParam(params: Record<string, string | string[] | undefined>) {
  const raw = params.before
  const value = Number(Array.isArray(raw) ? raw[0] : raw)
  return Number.isFinite(value) && value > 0 ? value : undefined
}

export default async function WorkspaceReadsPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>
  searchParams: SearchParams
}) {
  const { id } = await params
  const before = beforeParam(await searchParams)

  const access = await resolveWorkspaceMemoryAccess(id)
  if (!access.ok && (access.reason === 'not_found' || access.reason === 'unauthorized')) {
    notFound()
  }

  let rows: RecallLogRow[] = []
  let nextBefore: number | null = null
  let failure: string | null = null
  if (!access.ok) {
    failure =
      access.reason === 'not_hosted'
        ? 'This plan runs Bilinc on your own machine, so there is no hosted recall log here.'
        : 'The hosted memory runtime did not answer. Reload the page in a moment.'
  } else if ((await sidecarCapabilityState('trace_recall_log')) !== 'supported') {
    failure = 'The recall log is not available on the hosted runtime yet.'
  } else {
    try {
      const page = await fetchRecallLog(id, before === undefined ? {} : { before })
      rows = page.recalls
      nextBefore = page.nextBefore
    } catch {
      failure = 'The hosted memory runtime did not answer. Reload the page in a moment.'
    }
  }
  const workspaceName = access.ok ? access.workspace.name : 'Workspace'

  return (
    <>
      <ViewHead
        crumbs={[
          { href: '/workspaces', label: 'Workspaces' },
          { href: `/workspaces/${id}`, label: workspaceName },
          { label: 'What your agents read' },
        ]}
        title="What your agents read"
        lede="Every recall made in this workspace, from any app or key, with the memories it returned. Newest first. Values are not shown here; open a memory to see it."
        actions={
          <Link href={`/workspaces/${id}/memory`} className="btn btn--line">
            Browse memory
          </Link>
        }
      />
      <CloudPanel title="Recent recalls">
        {failure ? (
          <p className="empty">{failure}</p>
        ) : rows.length ? (
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">When</th>
                <th scope="col">Asked by</th>
                <th scope="col">Returned</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.id}>
                  <td data-label="When">{formatUtcDateTime(row.at)}</td>
                  <td data-label="Asked by">{writerLabel(row.source)}</td>
                  <td data-label="Returned">
                    {row.results.length ? (
                      <ol className="reads">
                        {row.results.map((item) =>
                          item.purged ? (
                            <li key={`${row.id}-${item.rank}`}>a removed memory</li>
                          ) : (
                            <li key={`${row.id}-${item.rank}`}>
                              <Link className="key" href={`/workspaces/${id}/memory?key=${encodeURIComponent(item.key)}`}>
                                {item.key}
                              </Link>
                            </li>
                          ),
                        )}
                      </ol>
                    ) : (
                      'nothing matched'
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="empty">No recalls yet. They appear here as soon as an agent or key recalls from this workspace.</p>
        )}
        {nextBefore ? (
          <Link className="btn btn--line" href={`/workspaces/${id}/reads?before=${nextBefore}`}>
            Older recalls
          </Link>
        ) : null}
      </CloudPanel>
    </>
  )
}
```

Check the table class name used by the memory page's list (`page.tsx:355-358`) and use the same one instead of `tbl` if it differs.

`CloudShell.tsx:36-37`: add after the Memory item:

```ts
          { href: `/workspaces/${activeWorkspace.id}/reads`, label: 'What your agents read', icon: 'memory', sub: true },
```

(`icon` must be a `CloudNavIcon`, `components/cloud/CloudNav.tsx:7`; `memory` is the closest existing one.)

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2" && npx tsx --test tests/cloud/reads-page.test.ts && npx tsc --noEmit && npm run lint && npm test`
Expected: PASS for the new file and the full suite.

- [ ] **Step 5: Commit**

```bash
cd "/Users/busecimen/Downloads/Projeler/bilinc-site 2"
git add lib/cloud/recall-log.ts "app/(cloud)/workspaces/[id]/reads/page.tsx" components/cloud/CloudShell.tsx tests/cloud/reads-page.test.ts
git commit -m "feat(dashboard): What your agents read recall log page"
```

---

## Task 14 (ops): Deploy in order and run the M1 exit check

No version bump and no release chain here (that is M5). Before each deploy: `/code-review` locally on the branch until clean (owner rule), full suites green: P `python -m pytest -q`, H `npm test && npx tsc --noEmit && npm run lint`.

- [ ] **Step 1: Baseline recall latency before the sidecar deploy**

Save as `~/bilinc-trace-spike/recall_p95.sh` (key of a test workspace in `BILINC_TEST_KEY`, never the owner's main key):

```sh
#!/bin/sh
# Usage: BILINC_TEST_KEY=... sh recall_p95.sh <label>   (200 recalls, prints p50 and p95 in ms)
OUT="$HOME/bilinc-trace-spike/latency-$1.txt"
: > "$OUT"
i=0
while [ $i -lt 200 ]; do
  # Server-side total from the route's Server-Timing header (network jitter would hide a 5% change).
  curl -s -o /dev/null -D - -X POST https://bilinc.space/api/cloud/memory/recall \
    -H "Authorization: Bearer $BILINC_TEST_KEY" -H 'Content-Type: application/json' \
    -d '{"query":"refund limit","limit":10}' \
    | tr -d '\r' | grep -i '^server-timing:' | sed -E 's/.*total;dur=([0-9.]+).*/\1/' >> "$OUT"
  i=$((i + 1))
done
sort -n "$OUT" | awk '{a[NR]=$1} END {printf "p50=%.1fms p95=%.1fms n=%d\n", a[int(NR*0.5)], a[int(NR*0.95)], NR}'
```

Run: `BILINC_TEST_KEY=<test key> sh ~/bilinc-trace-spike/recall_p95.sh before`
Expected: one line `p50=…ms p95=…ms n=200`; keep it. Cost: each run is 200 metered recalls on the test workspace (400 for before + after).

- [ ] **Step 2: Deploy the sidecar (P Tasks 1-7)**

Use the existing sidecar deploy path for the Azure host (see the Bilinc Site memory note and `project_bilinc_site.md`). Then check `/health` lists `recall_trace`, `write_provenance`, `trace_recall_log`.

- [ ] **Step 3: Deploy H (Tasks 8-13)**

Site deploy path per `feedback_site_only_deploy_direct.md` (no version bump, no PyPI chain). No migration in M1.

- [ ] **Step 4: Exit check (spec section 14: "recall log page shows real recalls")**

0. First call an **existing** workspace (recall over REST) and check the sidecar log shows no `tenant_schema_incomplete`.
1. Run one recall from Claude Code through the MCP connector and one through REST; both responses show `recall_id: rcl_…`.
2. Open `https://bilinc.space/workspaces/<test workspace id>/reads`: both recalls are listed with the right "Asked by".
3. Wait 60 s, recall once more, and confirm in the sidecar DB (read-only query through the existing ops path) that the earlier rows have `sealed_by` set to a `trace_seal` event id.
4. Run `BILINC_TEST_KEY=<test key> sh ~/bilinc-trace-spike/recall_p95.sh after`. Pass when `p95(after) <= 1.05 × p95(before)` (spec section 15). If it fails, stop and profile before going further.
5. Revise a memory over REST with `"source":"ci-bot","sessionId":"s-1"` and check its History row shows the reason and the audit row carries the source.

- [ ] **Step 5: Record**

Commit to local Bilinc `project:bilinc:trace:m1:<date>` with the exit-check result and both p95 numbers; update the Vault spec folder with a dated `M1-RESULT-<date>.md`.

---

## Later milestones (each gets its own plan after M1)

**M2 Statements (4-15 Jan).** Claims columns on `bilinc_claims` (`attribute_key`, `value_text`, `observed_at`, `source_ref`, `evidence`, `status`, `certified`, …), the pure `currency(claims)` function with the table tests, `POST /claims/preview`, certify/confirm by a person in the dashboard, the deterministic claim line and `attribute_hint`, and `claim_status` filled in recall trace results. Covers spec sections 3 (D5, D6), 5.3, 6, and the currency and claim-line tests in 13.

**M3 Hooks (4-22 Jan).** Plugin `bilinc` 0.2.0 (turn counter, spool, `/bilinc:trace on`, typed errors, plugin writes move `session_id` to top-level `sessionId`), H migration 0027 `scopes text[]` applied by hand, the trace ingest route with `trace:write`, workspace match, 15-min bind window, 600/min and 5,000/day caps, 8 KB cap and idempotency, plus the linking rule. Built on the S0 decision (or the SDK fallback). Covers spec sections 3 (D2, D4), 4 units 4-5, 7, 8, and the ingest/plugin tests in 13.

**M4a Import (18 Jan-5 Feb) and M4b Trace (25 Jan-12 Feb).** M4a: the `bilinc-import` transcript skill (parse, window, extract, self-check, dry run, write with `source_ref`), fixtures (clean, contradictory, injection). M4b: `GET /api/cloud/trace` back/forward walk with coverage and optional `verify`, the chain view, red rows, "Read by N actions", pending-change banner, single-trace export, MCP `trace` tool as stretch. Covers spec sections 9, 10, 12 (claim-line injection test) and the trace-walk tests in 13.

**M5 Demo + release (15-26 Feb).** `demo/mosswick.sh reset|run`, the snapshot test, the recording, Nick's three screens and sheets, and the Bilinc 2.8.0 synchronized release chain (PyPI, site, plugins, docs, changelog). Covers spec sections 11, 13 (end to end) and 15.

---
## Self-Review

### Spec coverage (S0 + M1)
| Spec requirement | Task |
|---|---|
| S0: record real hook JSON (recall, UserPromptSubmit, `*`, ordering); go / fallback decided (D2, section 14) | 0 |
| T1: every recall logged server-side, `recall_id` returned (section 2, unit 1) | 1, 2, 3 (sidecar), 8 (REST), 9 (MCP) |
| `trace_events` columns, id prefixes, trust tiers, indexes, idempotency key (5.1) | 1, 2 |
| `recall` payload `{query_hash, profile, results:[{key, entry_version, rank, score, claim_status}]}`, no `query_text` by default (5.1, 12) | 1 |
| Async, append-only, recall never waits (D3); latency test with the write blocked (13) | 3 |
| Seals: `trace_seal` on `memory_events`, 60 s or 500 events, `batch_hash`, verify (D3, 5.2, 13) | 4 |
| T2: source and session on revise, forget, confirm; H validation + routes (unit 2a) | 10 |
| T2: sidecar stores them (unit 2b) | 5 |
| Dream-copy scrub on purge (section 2, 12) | 11 |
| Dashboard value truncation, visible "Show history" (section 2) | 12 |
| M1 exit check "recall log page shows real recalls" (14), "What your agents read" (9) | 7, 13, 14 |
| Recall p95 latency +5% max (15) | 3 (design), 14 (measured) |
| No model call on the server (D1, 15) | all tasks: deterministic code only |
| Purge tombstones keys in recall results; hashes stay; cascade test (12) | 6 |

Items of spec section 12/13 that need later data (claims, evidence, `source_ref` tombstones) are left for M2/M4 with the plans above.

### Placeholder scan
Searched the plan for TBD, TODO, "implement later", "add error handling", "similar to Task": none. Angle-bracket values that remain (`<date>`, `<test key>`, `<test workspace id>`) are run-time inputs, not missing design. Three steps tell the implementer to confirm a name against code not quoted in full here (Task 2 backend constructors, Task 5 `_scan_write(value=None)`, Task 13 table class); each gives the exact file and the one line to adjust.

### Type and name consistency
- `build_recall_event`, `canonical_event_hash`, `batch_hash`, `tombstone_payload`, `TRUST_SERVER` (Task 1) are the names used in Tasks 2, 3, 4, 6.
- Backend methods `append_trace_event`, `list_trace_events(kind, unsealed_only, sealed_by, before, limit, newest_first)`, `mark_trace_sealed`, `tombstone_trace_key` (Task 2) match their calls in Tasks 3, 4, 6, 7.
- `TraceRecorder.record/drain/close` and `manager.trace_recorder` (Task 3) match Tasks 4, 6, 7.
- `seal_pending`, `verify_trace_seal` (Task 4) match Task 6's test.
- Sidecar capability strings `recall_trace`, `write_provenance`, `trace_recall_log` (Tasks 3, 5, 7) match H's checks in Tasks 10 and 13 and the deploy check in Task 14.
- Sidecar field `session_id` vs REST field `sessionId`: H validation maps `sessionId` → `session_id` (Task 10), same as commit (`validation.ts:335`).
- Recall log: sidecar returns `next_before`/`session_id` (Task 7); H maps to `nextBefore`/`sessionId` (Task 13).
