# Security Guide

Bilinc implements defense-in-depth security for memory operations.

## Input Validation

All inputs pass through `InputValidator` before reaching the storage layer:

```python
from bilinc.security.validator import InputValidator

# Key validation
key = InputValidator.validate_key("my_memory_key")
# Allowed: alphanumeric, hyphens, underscores, dots, colons
# Max length: 256 characters

# Value validation
value = InputValidator.validate_value({"data": "sensitive_content"})
# Check: JSON serializable, max 1MB

# Sanitization for KGraph node names
clean = InputValidator.sanitize_for_kg("<script>alert('xss')</script>RealNode")
# Result: "alert('xss')RealNode" (tags removed)
```

### Blocked Patterns
- **Path Traversal**: `../`, `/tmp/evil`, `\etc\passwd`
- **XSS Injection**: `<script>`, `javascript:`, `<style>`
- **Null Bytes**: `\x00` injection
- **Empty Keys**: `""`, `"  "`, `None`

## Resource Limits

| Resource | Limit | Action on Exceed |
|----------|-------|-----------------|
| Working Memory | 16 entries | Reject new commits |
| Episodic | 50,000 entries | Reject new commits |
| Semantic | 25,000 entries | Reject new commits |
| KG Nodes | 100,000 | Reject new nodes |
| KG Edges | 500,000 | Reject new edges |
| Value Size | 1MB | Reject commit |
| Audit Log | 1,000,000 entries | Rotation recommended |

## MCP Auth Policy (Prod-Strict)

Bilinc enforces transport-specific auth behavior:

- `stdio`: trusted-local mode, token optional.
- `http`: token required; missing/invalid token returns structured `unauthorized` error.

- **stdio transport**: trusted local process boundary, no request-level auth
- **HTTP transport**: Bearer API key auth is enforced

For HTTP deployments:
- set `BILINC_MCP_AUTH_TOKEN` or pass `auth_token=...`
- send `Authorization: Bearer <token>`
- token validation uses **constant-time comparison** (`hmac.compare_digest`)

HTTP app factory:

```python
from bilinc.mcp_server.server_v2 import create_mcp_http_app

app = create_mcp_http_app(auth_token="your-auth-token")
```

```python
from bilinc.mcp_server.server_v2 import create_mcp_server_v2
server = create_mcp_server_v2(plane, auth_token="your-secure-key-here", transport_mode="http")
```

For local development only:

```python
app = create_mcp_http_app(allow_unauthenticated=True)
```

## Rate Limiting

Default: **10 requests burst, 1 request/second refill** per client.

- **stdio**: single local bucket (`stdio`)
- **HTTP authenticated**: per-token bucket using a stable token hash
- **HTTP unauthenticated dev mode**: per-client-IP bucket

```python
server = create_mcp_server_v2(plane, max_tokens=20, refill_rate=2.0)
```

For HTTP:

```python
app = create_mcp_http_app(auth_token="your-auth-token", max_tokens=20, refill_rate=2.0)
```

HTTP error codes:
- `401`: missing or invalid bearer token
- `429`: rate limit exceeded
- `400`: malformed request / validation failure
- `500`: internal tool failure

## Audit Trail

When `enable_audit=True`, every operation is logged to a linear SHA-256 hash chain (each row's root hashes the previous root and the row's data hash; it is not a Merkle tree):

```python
plane = StatePlane(enable_audit=True)
# All creates, updates, deletions, consolidations → audit trail
```

The audit trail includes:
- Timestamp
- Operation type (CREATE, UPDATE, DELETE, CONSOLIDATE, FORGET, ROLLBACK, SNAPSHOT, PURGE)
- Key and value diff
- Source identifier

## Forgetting and purging (hosted runtime)

- **Forget** removes a memory from recall. History hides its value from then on, but the audit trail keeps the prior state so the change stays reviewable.
- **Forget with purge** (`forget(..., purge=True)` in the SDK, `bilinc forget --purge` in the CLI, `"purge": true` on the REST route) also removes the key's stored values from every audit row and from every snapshot of the workspace. It works on a key that was forgotten earlier, and it cannot be undone.
  - The hash chain keeps verifying: a PURGE receipt (itself part of the chain) lists the `{id, data_hash}` of every emptied row, and verification accepts an emptied row only when a later receipt names it. Emptying a row without a receipt still fails verification.
  - It is removal from storage and history, **not cryptographic erasure**. Key names remain in the audit trail, the event ledger keeps value hashes, and a hash of a short value can be matched against a guess. Choose keys that do not themselves contain personal data.
  - Database backups taken before the purge keep the old values until they expire under the backup retention period.
  - The purge also replaces the payloads of the key's event-ledger entries with a purge marker (each entry keeps its stored hash), and a later write to the same key starts fresh: it does not revise against the purged value.
  - A purged value is no longer returned by any Bilinc API, tool, search or export. Local SQLite databases also overwrite deleted content (`secure_delete`), and the purge merges the full-text index and checkpoints the write-ahead log. Bilinc Cloud runs on PostgreSQL, which, like other databases of its kind, does not overwrite data in place: removed bytes can remain at the storage layer, where the product cannot reach them (dead row versions, index pages, free space and the write-ahead log), until database maintenance reclaims them, including the vacuum and index rebuilds run by the service operator.
  - On a key that was already forgotten there is no live entry to compare, so `expected_version` is not checked.
  - The audit rows are emptied before the snapshot files are rewritten. If a snapshot write fails, the call returns an error with the audit values already gone; repeating the purge finishes the snapshots.
- **Trace key commitments**: trace rows hold `HMAC(salt, key)` digests, never key names after a purge. The salt comes from the server secret `BILINC_TRACE_PEPPER` (see the runbook) and the project's scope, and is not stored in the database, so a database backup alone cannot confirm a guessed key. The pepper must never rotate: stored digests, ledger rows and event hashes all depend on it.
  - **Pepper check.** A store keeps a one-way fingerprint of its derived salt (`HMAC(salt, "bilinc-trace-pepper-check:v1")`, in the one-row `trace_meta` table, never the pepper or the salt), so it commits to the pepper and to the store's scope (tenant schema, or database path): the same pepper on a store that was moved to another schema or path does not match. A stored fingerprint must equal the current one, and while digest rows exist one of them is recomputed as well. A store with trace rows (events or purge-ledger rows) and no fingerprint cannot be verified and fails closed; a fresh store gets the fingerprint (insert if absent, then read back and compare, so of several workers opening it together the first one decides). Digests are written with every row, so there is no backfill. On a mismatch the store is trace-unready: nothing is written or tombstoned, and a purge, a seal check and the recall log answer `trace_pepper_mismatch` (503) instead of reporting success on rows they cannot find or showing rows they cannot scrub. There is one pepper for the whole fleet, so a mismatch on any project is an ops incident: `/health` reports `trace_ready: false` and drops the trace capabilities for that worker until the mismatched projects are gone (`trace_pepper_mismatch_projects` counts the projects found mismatched; a project leaves the set when it is purged, or when its store is reopened and matches, for instance after an eviction) or the worker is restarted with the right pepper.
  - **The purge ledger (two phases).** A purge records the key's digest (never its name) in the per-project `trace_purged` table before it removes anything, as a *pending* row (`committed_at` NULL): every writer checks that table before inserting trace rows, pending or committed, so a row still in flight in another worker is stored already tombstoned (that scrub only hides names). When the key's removal and the history purge have both succeeded, the row is *committed* (one UPDATE, `committed_at`), and only then are stored trace rows rewritten: the seal-time tombstone, `finish_purge` and the background sweep all act on committed rows only. A purge that fails while the key is still alive therefore never rewrites its history. Every stored-row tombstone (seal, `finish_purge`, sweep) is one backend call that reads the ledger row inside its own UPDATE (committed, and rows older than `rewritten_at`), never from a value a caller read earlier, so a worker that stamps the key between a caller's ledger read and the UPDATE keeps the name in the rows it writes afterwards. The row stays once the purge has happened. Writing the key again (a commit, a revise, a confirm, or a key a rollback re-creates) stamps it (`rewritten_at`), BEFORE the durable write and under the project's exclusion, and from then on only rows older than the stamp are scrubbed, so the key's new rows keep its name while stragglers built before the purge never get it back; a new purge clears the stamp and the commit. The ledger row also carries `cleaned_at`, NULL until the tombstone of the rows written before the purge has finished. The purge's own event is stamped with the ledger row's `purged_at`, and the rewrite stamp is `max(the clock, purged_at + 1 ms)`, so the event stays older than the stamp whatever the clocks of the workers say. On Postgres both `purged_at` and `rewritten_at` come from the database's clock (`date_part('epoch', clock_timestamp())`), one clock for every worker; on SQLite (one host) from the process's. The runtime chooses a purge's `purged_at` itself before it writes (the store's clock, and always later than the row it found for the key) and the mark writes exactly that value.
  - **The stamp comes before the write.** A stamp made after a write could fail or be cancelled with the key already stored, and a seal would then tombstone the live key's new rows. So commit, revise, confirm and rollback (each key it restores) stamp first. If the stamp fails while the store has a usable salt, the write is refused with the retryable `audit_store_unavailable` (503) and nothing is written; the failure is counted in `trace_ledger_failure_total` (`/health`). If the write then fails after a successful stamp, the stamp stays: the key is absent (or unchanged), so no trace row can name it, rows built before the stamp stay scrubbed, and the retry's stamp is a no-op. A rollback that fails part way leaves stamps on keys, never an unstamped restored key. A store with no usable salt (no pepper, or one that does not match the store) cannot compute the stamp: the write goes ahead and the miss is counted, so a write served while the pepper is missing or mismatched can let a later seal tombstone that key's new rows (the key then needs one more write after the pepper is fixed). That is why a fleet must not serve traffic with `trace_ready` false.
  - **One exclusion.** A purge's whole sequence (ledger mark, removal, audit and snapshot purge, trace tombstone) and every other durable mutation of the same project (commit, revise, forget, snapshots, rollback) are mutually exclusive: the runtime's per-project lock, plus on Postgres a session-level advisory lock that every worker on the database takes (every wait is bounded at 30 s: on Postgres the open of the project's plane, which happens before the project's lock is taken, and the schema-migration lock it may wait for; the in-process lock, the advisory lock, and the pool connection that holds it; past it the mutation answers the retryable `audit_store_unavailable`, 503, and changes nothing). So no other writer can create the key again while a purge is running. The background sweep takes the same exclusion in try mode and never waits for it: it finishes committed ledger rows only while no mutation of the project is running or queued (in this process or, on Postgres, in another worker; a mutation that was woken but has not run yet counts as queued) and otherwise skips the round and stays armed. Every wait it makes while it holds the exclusion is short and bounded, because the project's mutations queue behind it: the trace lane (2 s), and on Postgres the pool connection that holds the advisory lock, the connection for the seal lock and for each ledger or tombstone statement (2 s each); when one runs out it gives the exclusion back and the round is skipped. It therefore can neither overtake a purge in flight, nor race the undo of one, nor hold up mutations for longer than those bounds. A round that could not look (exclusion busy, seal lock held by another worker, an error) re-arms itself.
  - **A failed purge** is settled under that exclusion. Before it writes anything the runtime reads the key's current ledger row (the *previous* row, if any) and chooses the `purged_at` it will write. If the mark itself fails or is cancelled (its outcome is unknown), the settle acts only on a row whose `purged_at` is that value, i.e. this call's own, and puts the previous row back exactly (every column: `purged_at`, `rewritten_at`, `committed_at`, `cleaned_at`) or deletes it when there was none; a row with any other `purged_at` (an earlier purge's pending row, a committed one the mark never reached, a purge another worker recorded since) is left untouched. The mark comes before the removal, so nothing was removed by that call, the key alive or not. If the mark succeeded and a later step fails: the key is alive: nothing was removed, so the ledger row goes back exactly as it was (or is removed when there was none). The guarantee: **a key whose purge fails while it is still present keeps its stored trace history** (no seal, sweep or tombstone rewrites it while the row is pending); the only residual is that trace rows inserted during the failed attempt may stay scrubbed (names hidden, never shown). The key is absent: the purge stays in force and its ledger row is kept *pending* (a crash or a failure after the removal, before the commit). The ledger holds no key name, so the sweep cannot check whether the key is still alive and leaves a pending row alone: the next purge of that key (the 503 is retryable, and a purge of an already-forgotten key is accepted) commits it and finishes the tombstone. Until then new trace rows for that name stay scrubbed (until the key is written again) and rows already stored keep the name. If the commit itself fails the call answers `trace_cleanup_incomplete`: the data is gone, the row stays pending, and the retry commits it.
  - **`trace_cleanup_incomplete`** (HTTP 503, retryable) means the data is removed but the trace tombstone could not finish in time: repeating the call finishes it (also when no stored row names the key any more: its ledger row is the evidence that it was purged), and until then writers already scrub the name from new rows (for a committed row, seals scrub unsealed stored rows too). Every seal round first finishes up to 20 committed ledger rows with an unfinished tombstone on its own (`cleaned_at` NULL), so a 503 that is never retried, a re-created key or a restart still ends with no stored row naming the purged key, once the purge is committed. A 503 from the commit step (or a crash between the removal and the commit) leaves the row pending instead: stored rows keep the name until the purge is retried, because neither a seal nor the sweep rewrites rows for a pending row; a store that opens with such a row starts the sweep without waiting for a write, a `finish_purge` that is cancelled or runs out of time arms a round, and a failed sweep item is counted in `trace_purge_sweep_failure_total` on `/health` and retried. The drain and the trace lane share one budget in `finish_purge`, and the lane always gets at least 2 s even if the drain used the whole budget, so the tombstone is still attempted in that call.
  - **What is not guaranteed.** While a purge is in flight (from its mark until it commits), only the writers scrub: a trace row inserted for the key in that window is stored with the name already hidden, as write-time protection. Seals never touch stored rows for a pending purge (only a committed ledger row lets a stored row be rewritten). If that purge then fails with the key still alive, only the rows the writers scrubbed on insert during the failed attempt stay scrubbed; that only hides names, and every row stored before the attempt keeps its name. The settle of a mark whose outcome is unknown can itself fail (it is best effort, and logs the exception type): the row then stays as the mark left it, pending, which only hides names and is finished by the next purge of the key. A row is timed (`at`) by the worker's clock when it is built, and keeps a purged name only if that time is later than the key's `rewritten_at`, which on Postgres is the database's clock. A recall row is timed before the recall reads; a write event is timed when it is built. So a worker whose clock runs ahead of the database by more than the gap between the moment a row of the old life was timed and the rewrite can still store that row (a recall that read the old life, or a write event of it) with the purged name. Keep worker clocks synchronised (NTP) to well under that gap; the other direction (a worker clock behind) only scrubs more.
  - Rows are found by derived digest columns (`key_digest`, `result_key_digests`: keyed digests only, not part of the event hash), so a purge and the sweep never need the name.
- **Workspace purge**: the runtime's `DELETE /v1/projects/{project_id}` (control plane only) removes a workspace's schema or database, snapshots and files. It is refused unless `BILINC_PURGE_ENABLED` is on, and `?dry_run=true` reports what would be removed without removing it. On Postgres it takes the project's cross-process mutation lock (keyed on the schema name, the same key every worker's mutations use) before it drops the schema, so a mutation in flight on another worker finishes first; the wait for the lock is bounded at 30 s and the `DROP SCHEMA` at 10 s, and either running out answers the retryable `audit_store_unavailable` (503) and drops nothing. Operational rule (not enforced in code): another worker that still caches a plane for the dropped project keeps a stale one, and nothing evicts it across processes. Its statements fail on the missing tables (and its audit session refuses to reconnect) only while the schema is gone: schema and tables are only created when a plane is opened (`init`), so a project opened again after its purge, by any worker, is a new, empty one, and from then on a stale plane on another worker works against that new schema with its old in-memory state (cached beliefs). So after a whole-project purge, do not use that project id again until every other worker that served it has evicted the plane (idle timeout or plane cap) or been restarted, and do not write to a workspace while it is being purged. The same goes for reads on another worker: a recall there that overlaps the purge can queue its trace row (which may name keys of the purged project) against its stale plane, and the row lands in the project if it is opened again; a recall on the purging worker itself checks that its plane is still the open one and logs nothing otherwise.

## Recommendations

1. **Always validate keys**: Use `InputValidator.validate_key()` for user-provided keys.
2. **Enable audit in production**: `enable_audit=True` for compliance.
3. **Set appropriate API keys**: Rotate `BILINC_MCP_AUTH_TOKEN` periodically for HTTP deployments.
4. **Monitor health and metrics**: Use HTTP `/health` and `/metrics`, or `plane.health.readiness()` / `plane.metrics.export_prometheus()` in-process.
5. **Backup database**: Regular SQLite/PostgreSQL backups for persistent storage.
