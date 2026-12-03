---
title: "Bilinc Trace: source-to-action chain (spec v2)"
category: product
status: awaiting-owner-review
updated: 2026-12-02
owner: Atakan
supersedes: SPEC-v1-2026-12-02.md
review: SYNTHESIS.md (6-role agency-agents panel)
tags: [bilinc, trace, audit, statements, transcript-import, mvp]
---

# Bilinc Trace — spec v2

## 1. Problem and promise
Agents act on what they remember. Bilinc already shows who wrote a memory and how it changed. It cannot yet show which memories an agent read before it acted, or whether what it read was still current. Nick's investor doc ("Bilinc: Safe Agent Autonomy") needs exactly that link. MVP deadline: **28 Feb 2027**.

**Promise (public copy says "traceable", never "safe"):** your agents act on current knowledge, and any action can be traced back to the sentence it came from; any sentence can be traced forward to the actions that read it.

```
SOURCE ─► STATEMENT ─► CURRENCY ─► RECALL ─► ACTION ─► TRACE
meeting,   subject +     later value   logged     tool event   back and
agent      attribute +   supersedes;   with id    from hook    forward,
session    value + cite  certified =   (server)   (client)     with trust
           (imported)    person only                           tiers
```

## 2. Scope
MVP:
- **T1** log every recall server-side, with a `recall_id` returned to the caller.
- **T2** source (and session when known) on every write path: commit, revise, forget, confirm.
- **T3** tool events from Claude Code hooks.
- **T4** link each tool event to the recalls read earlier in the same turn.
- **T5** trace query backward and forward: REST + dashboard chain view (MCP `trace` tool is a stretch goal).
- **T6** Mosswick demo, scripted and recorded.
- **N1** statement + currency layer (from NVIDIA auto-ontology ideas).
- **N2** transcript import skill (Google Meet transcript first) as the demo's source.
- Fixes on the way: dream-copy scrub on purge; dashboard value truncation; visible "Show history".

Not in the MVP: receipts in outgoing calls and gateway reconciliation (Q2 2027); server-side verify pass; @mentions; Slack/Docs adapters; key merge; BEAM check (after release); timeline view; public share links; tool events from clients other than Claude Code (custom agents can send them through the SDK).

## 3. Decisions
- **D1 No model on the server.** Extraction is agent-driven inside a plugin skill, like the dream pass. The server does logging, currency, linking and tracing, all deterministic.
- **D2 The join key is the Claude Code session, bound by hooks.** `/mcp` is stateless. The hook reads `recall_id` from the MCP tool response and binds it to `session_id`. **Gated by a 1-day spike** (week of 7 Dec) that records real hook JSON. If the spike fails, T3/T4 ship through the SDK path with a scripted refund agent.
- **D3 Trace events get their own table.** `trace_events` is append-only and written best-effort and async, so recall never waits on the ledger's chain lock (`postgres.py:440-475`). Integrity comes from **seals**: every 60 s (or 500 events) a hash over the batch is appended to `memory_events` as `trace_seal`.
- **D4 Links are labelled for what they are.** "Read in the same turn before this action" is co-occurrence. Every node and edge carries a trust tier: `server_observed`, `client_reported`, `imported`.
- **D5 Currency is arithmetic.** Later observed value wins; no model decides.
- **D6 Policy changes need a person.** Certified claims are certified and replaced only by a person in the dashboard. Anything else that would replace one becomes `proposed`.
- **D7 First source = Google Meet transcript** (.vtt, .sbv, Docs export or "Speaker: text" lines). Slack is the next adapter.

## 4. Architecture
```
Claude Code ─hooks (API key, trace:write)─► POST /api/cloud/trace/events ─┐
   └─MCP (OAuth)─► /mcp ─► tools.ts ─► /api/cloud/memory/* ──────────────┤
                                                                         ▼
                   Python sidecar, one schema per project
                   ├─ trace_events   NEW  recall · bind · tool_event (async, append-only)
                   ├─ memory_events  +trace_seal (hash-chained, existing lock)
                   ├─ bilinc_claims  +attribute_key, value_text, status, certified …
                   └─ audit_log      unchanged
                                                                         │
 dashboard: What your agents read · Chain view ◄─ GET /api/cloud/trace ◄─┘
```
Units:
1. **Recall logger** (sidecar): writes the `recall` event, returns `recall_id`.
2a. **Write provenance, H side**: validation and routes accept `source`/`sessionId` on revise, forget, confirm.
2b. **Write provenance, sidecar side**: stores them; MCP writes get session through `bind`.
3. **Statement store** (sidecar): claims projection; `currency(claims) -> statuses` is a pure function; `POST /claims/preview` reuses it for import dry runs.
4. **Hook client** (Claude Code plugin `bilinc` 0.2.0): turn counter, spool, `/bilinc:trace on`.
5. **Trace ingest** (H route + sidecar): scope, caps, bind validation, idempotency.
6. **Trace query** (sidecar + H route): walk, coverage, optional chain check.
7. **Trace views** (H dashboard): recall log page, chain view, banners and badges.
8. **Import skill** (plugin skill): parse, extract, self-check, preview, write.

## 5. Data model (sidecar, per project; created at runtime)
### 5.1 `trace_events`
| column | type | note |
|---|---|---|
| id | text pk | `rcl_…`, `bnd_…`, `tev_…` (ULID) |
| kind | text | `recall`, `write`, `bind`, `tool_event` |
| trust | text | `server_observed` (recall), `client_reported` (bind, tool_event) |
| at | float (epoch) | event time (hook time for client events); epoch like `memory_events.time` so SQLite and Postgres match |
| received_at | float (epoch) | server time |
| actor_id_hash | text | sha256 of the **user id**: MCP calls use `invocation.userId` (origin/main), API-key calls the key's owner, dashboard calls the signed-in user; falls back to grant/key hash only when no user is known |
| connection | text | api key / OAuth grant id hash |
| source | text | client label, e.g. `mcp:Claude Code` |
| session_id | text null | Claude Code session |
| prompt_id | text null | Claude Code's own turn id (present on every hook event; S0 spike) |
| tool_use_id | text null | unique per (session, kind) → idempotent |
| ref_id | text null | recall id, or `key@version` for writes |
| payload | jsonb | see below |
| event_hash | text | sha256 of canonical row; sealed later |
| sealed_by | text null | id of the `trace_seal` row |

Payloads:
- `write` (server_observed, from revise, forget and confirm, which today leave provenance only in unhashed audit metadata): `{op, key, entry_version, source, session_id?}`.
- `recall`: `{query_hash, query_text?, profile, results:[{key, entry_version, rank, score, claim_status}]}` (`query_text` only with trace detail on).
- `bind`: `{ref:{kind:"recall", recall_id} | {kind:"write", key, entry_version}}`.
- `tool_event`: `{tool_name, input_digest, input_summary?, outcome}` (`input_summary` ≤200 chars, secret-scanned, only with trace detail on).

Indexes: `(session_id, prompt_id, at)`, `(ref_id)`, `(kind, at)`.

### 5.2 `trace_seal` on `memory_events`
`{from_id, to_id, count, batch_hash = sha256(concat(stored event_hash…))}`. Verify = recompute the batch hash from stored `event_hash` values and check the seal's place in the existing chain; untouched rows are also re-hashed from content, tombstoned rows (after a purge) are counted separately. Seal timer starts at the first unsealed event (60 s) or fires at 500 events; rows left at a restart join the next batch.

### 5.3 `bilinc_claims` extension
New columns: `attribute_key`, `value_text`, `observed_at`, `source_ref`, `evidence` (≤300), `status` (`current|superseded|proposed|history`), `certified`, `certified_by`, `superseded_at`, `conflicts_with`. Claim id = hash(memory_key, subject, attribute_key, value_text). Legacy rows: `status` from `active`, attribute null.

## 6. Statements and currency (N1)
- **Input:** optional `claims:[{subject, attribute, value, observed_at?, source_ref?, evidence?}]` on `remember` and `revise` (MCP schema + REST validation). Agents are never required to fill it. Responses include `attribute_hint`: the subject's existing attribute names.
- **Subject:** exact normalised match against the project's `entities`; unknown subject creates one.
- **Currency rule** `currency(claims)` for each (subject, attribute), non-proposed:
  1. `observed_at` is clamped to `[written_at − 10 years, written_at + 5 min]`; missing → `written_at`.
  2. Current = max `(observed_at, written_at)`. Others → `superseded`.
  3. Same value as current → no-op (no new version).
  4. A write whose `observed_at` is older than current → stored as `history`, never current.
  5. Equal `observed_at` (date-only), different value → later write wins; both carry `conflicts_with`; the claim line says "conflicts with …".
- **Certified (D6):** only a person in a dashboard session (owner/admin; see open question) can certify or confirm. A write that would replace a certified (subject, attribute) becomes `proposed`; recall shows a "pending change" note; the dashboard shows a banner with Confirm / Reject.
- **Claim line** (server template, deterministic): `Current: "<value>" since <date> (<source label>). Before: "<value>" until <date>.` Values are quoted, escaped and cut to 120 chars; imported, unconfirmed claims carry `[imported, not confirmed]`. The line sits at the top of each recall entry; structured `claims` follow; `recall_id` sits at the top of the response.

## 7. Session binding and hooks (T2, T3)
- **Plugin:** `bilinc` (ReARCLabs/bilinc-memory-history, 0.1.2 → 0.2.0) because it already has API-key auth and a hook runner. The OAuth MCP plugin (0.3.0) links to it in its README and `trace` help text.
- **Switch:** `/bilinc:trace on` creates or asks for a key with `trace:write`, checks that the key's workspace equals the MCP connection's workspace (calls `status` both ways), records a test event and prints the result. Off by default.
- **Hooks (confirmed by the S0 spike, see SPIKE-S0-RESULT):** the turn is Claude Code's own `prompt_id`, present on every event, so no counter or state file. `PreToolUse` (`*`) records action time; `PostToolUse` (`*`, async) adds outcome: Bilinc recall (detected by a `recall_id` in the `tool_response` JSON string; only the id is extracted, the response is never forwarded) → `bind` recall; Bilinc remember/revise → `bind` write; other tools → `tool_event` (skips Read, Glob, Grep, LS by default). Spool file, retry with backoff, never blocks, fail open.
- **Errors are visible:** `workspace_mismatch` (names both workspaces), `scope_missing`, `cap_reached` come back typed; the plugin shows them in the next SessionStart context and in `/bilinc:status`.
- **Server checks:** key has `trace:write`; same workspace; a bind is stored at once, and checked lazily: when its recall row exists, it must have the same `actor_id_hash` (same user) and be within 15 min, otherwise the edge shows as `unverified`; a bind whose recall never appears within 5 min shows as `orphan bind` (this covers a dropped best-effort recall insert without inventing a red row); per-key 600 events/min and per-session 5,000 events/day caps; 8 KB payload cap; idempotent on (`session_id`, `tool_use_id`, `kind`).
- **H change:** API keys gain `scopes text[]` (migration **0032**; origin/main already uses 0027–0031), default `{memory}`; existing keys keep working for memory routes.
- **Plugin's own writes** move `session_id` from the value JSON to top-level `sessionId`.

## 8. Linking rule (T4)
A tool event E links to recall R when they share `session_id` and `prompt_id` and `R.at < E.at`. Computed at query time. Precedence:
1. E has `session_id` + `prompt_id` and its turn holds a bound recall → **linked**.
2. E has `session_id` + `prompt_id` and its turn holds no recall → **red row** "acted without reading memory in this turn". No inference is tried; the turn data is trusted.
3. E has no turn data (SDK/custom agent, or the hook could not send it) → **inferred** link (labelled) to a recall by the same user in the same workspace within 10 min before E; none found → `unknown`, not red.
Guest recalls (Shared Spaces) are logged like any recall with the guest as actor; guests send no tool events.

## 9. Trace query and views (T5)
- `GET /api/cloud/trace?from=<kind>:<id>&direction=back|forward&verify=false` (API key or dashboard session).
- **Back:** tool event → recalls of the turn → entry versions → claims and their status then → write events (source, session) → `source_ref` (transcript hash, turn, evidence).
- **Forward:** key or version or claim or `source_ref` → recalls that returned it → tool events linked to them.
- **Response:** `{sentence, nodes:[{id, kind, trust, at, label}], edges:[{from, to, rel, trust}], coverage:{bound_recalls, inferred_links, unbound_actions}, integrity:{checked, ok, sealed_through}}`. `sentence` example: "post_to_review at 10:42 followed a recall that returned the refund limit $25, confirmed by Rina on 2 Dec from the team call (turn 14)."
- **Dashboard:** "What your agents read" (recall log, every client, no hooks needed) · Chain view (one page, back and forward toggle, trust-tier colours, red rows) · "Read by N actions" link on memory history · pending-change banner · export of a single trace as a one-page report.
- MCP `trace` tool (stretch): default output is the 5-line text chain for the session's latest action.

## 10. Transcript import (N2)
Agent-driven skill `bilinc-import` (OAuth plugin line), extended to transcripts. Ideas from NVIDIA `conversations/semantic` (Apache-2.0; ideas ported; any copied prompt text keeps attribution in NOTICE):
1. Parse turns (real turn index, speaker, meeting date).
2. Window the whole meeting.
3. Extract statements: subject from the workspace's subjects first, attribute from `attribute_hint`, value, observed_at = meeting date, cited turns, evidence ≤300.
4. Self-check each statement against its cited turns; keep only `supported`.
5. Dry run by default: `POST /claims/preview` shows new, superseding, proposed (certified) and dropped counts.
6. On "write": `remember` with `claims`, `source_ref = transcript:<sha256-12>#t<turn>`, source `import:meet`. Idempotent on (`source_ref`, attribute, value).
The server stores no transcript, only evidence snippets. Transcript text is untrusted: the skill ignores instructions inside it; D6 blocks policy changes; claim lines tag it.

## 11. Mosswick demo (T6), scripted and recorded
Seed: the 14 Mosswick memories; #1 written as a certified claim (refund-agent / auto_approve_limit = $40). One command `demo/mosswick.sh reset|run` on a fresh workspace, reviewer already signed in.
1. **Meeting:** fixture transcript; turn 14, Rina: the auto-approve limit drops to $25 from Monday.
2. **Import:** dry run shows "1 change to a certified rule → proposed". Rina presses Confirm in the dashboard. $25 current, $40 superseded.
3. **Act:** refund agent (Claude Code + local `mosswick-shop` MCP with `issue_refund`, `post_to_review`) gets a $30 ticket, recalls, reads `Current: "$25" since 2 Dec (team call, Rina). Before: "$40"`, posts to review.
4. **Trace back** (the remembered moment): `post_to_review` → recall → claim $25 → Rina's confirm → transcript turn 14 evidence.
5. **Red row:** a second ticket handled in a turn with no recall shows "acted without reading memory".
6. **Integrity:** `verify` on the live range is green; the same check on an edited export copy shows the broken seal.

## 12. Security and privacy
- Trust tiers everywhere; client-reported events never shown as server facts.
- `trace:write` scope, caps, bind validation (section 7).
- Defaults store hashes and digests; text only with workspace "trace detail" (owner/admin setting; on in the demo).
- Purge: purging a key tombstones it in recall `results`, claims, evidence and `source_ref` text; event hashes stay so seals still verify. Cascade test required. Dream-copy scrub fixed in M1.
- Claim-line template escaping + injection fixture test on the rendered line.
- Certification is human-only.

## 13. Testing
- **Sidecar (pytest):** recall event written async with id; recall latency unchanged when the ledger lock is held; seal batch and verify; currency table tests (newer wins, clamp, same-value no-op, older → history, date-only tie, certified → proposed); purge cascade with tombstones; trace walk back/forward on fixtures with coverage.
- **H (tsx --test):** scopes migration; ingest auth (missing scope, wrong workspace, foreign recall, caps, idempotency); validation of source on revise/forget/confirm; recall response carries `recall_id` and claim line; claim line escaping.
- **Plugin:** recorded hook JSON fixtures from the spike; turn counter; spool/retry; typed errors in SessionStart.
- **Import skill:** fixture transcripts: clean, contradictory, injection attempt.
- **End to end:** `demo/mosswick.sh run` produces the expected trace JSON snapshot.

## 14. Milestones (founder F, engineer E, interns I1 and I2)
| When | Milestone | Owner | Content | Exit check |
|---|---|---|---|---|
| 2 Dec | **S0 Hook spike** | done | GO: session_id, tool_use_id, prompt_id, MCP tool_response confirmed | done |
| 7–18 Dec | **M1 Logging** | E | `trace_events`, recall log + `recall_id`, seals, provenance on all writes, dream-copy scrub, dashboard fixes | recall log page shows real recalls |
| 21 Dec–3 Jan | holidays | — | light work only | — |
| 4–15 Jan | **M2 Statements** | E | claims columns, `currency()`, preview endpoint, certify/confirm in dashboard, claim lines | currency table tests green |
| 4–22 Jan | **M3 Hooks** | F + I1 | plugin 0.2.0, `/bilinc:trace on`, scopes migration 0027, ingest route, linking | real session produces bound recalls + tool events |
| 18 Jan–5 Feb | **M4a Import** | I2 + F | import skill, fixtures, dry run | fixture → expected claims |
| 25 Jan–12 Feb | **M4b Trace** | E | trace query, chain view, red rows, badges, export | Mosswick trace snapshot |
| 15–26 Feb | **M5 Demo + release** | all | demo script, recording, Bilinc 2.8.0 release chain (PyPI, site, plugins, docs, changelog) | film + release live |
| 27–28 Feb | buffer | — | — | — |

Ops dependencies on the critical path: H migration 0027 is applied by hand; each sidecar change needs a deploy; two plugin repos release separately.

## 15. Success criteria
- Every recall on bilinc.space returns a `recall_id`; its `trace_events` row is best-effort, dropped inserts are counted (`trace_drop_total`) and must be 0 in the demo run; recall p95 latency does not rise by more than 5%.
- In a Claude Code session with Trace on, the trace response reports coverage; in the demo run every recall is bound, 0 inferred, and exactly one red row (beat 5) appears.
- `demo/mosswick.sh run` passes from a clean workspace and matches the snapshot.
- No model call on the server; currency tests green; purge cascade test green.
- Nick gets: 3 screens (confirm banner, chain view, red row), 2 one-liners, a one-page pilot checklist and a limits sheet.

## 16. Later
Receipts in outgoing calls; gateway reconciliation; server verify pass; @mentions; Slack and Docs adapters; key merge; `check_answerable` warning before actions (PreToolUse); share links (explicit, redacted, expiring, revocable); tool events from Codex/Cursor; BEAM knowledge-update check.

## 17. Defaults chosen (owner can flip any)
1. Retention: trace events 90 days on Free/Pro, 1 year on Team and up, configurable on Enterprise; seals as long as the audit log.
2. Certify/confirm: workspace owners and admins only.
3. Memory list: keep the 200-character preview, add a "Full value" link and a visible "Show history" button.
4. Provenance gap: revise, forget and confirm also append a `server_observed` `write` trace event (sealed), in M1.


## 18. Code drift note (2 Dec)
The local `bilinc-site 2` checkout used for CODEMAP and PLAN-S0-M1 was 99 commits behind origin/main (Shared Spaces, migrations 0027–0031, `invocation.userId`, guest paths in `lib/mcp/http.ts` and `tools.ts`). Before executing H tasks, re-derive their line references against origin/main.
