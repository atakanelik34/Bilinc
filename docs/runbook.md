# Internal Runtime Operator Runbook

> Source-only/internal runtime. Public PyPI users should follow the Cloud quickstart
> instead of this document.

This runbook covers the supported Bilinc deployment surfaces in the current production gate.

## Deployment Modes

- **stdio MCP**: trusted local process boundary, no request-level auth
- **HTTP MCP**: production-facing transport with bearer auth and rate limiting
- **SQLite**: small deployment / local durability path
- **PostgreSQL**: validated in CI when installed with the `postgres` extra

## Required Runtime Inputs

### HTTP auth

Set either:

- `BILINC_MCP_AUTH_TOKEN`
- or pass `auth_token=...` when creating the HTTP app

### Persistence

- SQLite/PostgreSQL configuration is supplied by the internal runtime launcher;
  the public `bilinc` CLI has no local `--db` mode.

### Trace pepper (hosted runtime, required for trace)

The trace log commits to key names through `HMAC-SHA256(salt, key)`. The per-project salt is derived,
never stored: `salt = HMAC-SHA256(pepper, "bilinc-trace-salt:" + <project schema>)`.

| Variable | Format | Purpose |
|---|---|---|
| `BILINC_TRACE_PEPPER` | hex, 64 or more characters (at least 32 bytes), e.g. `openssl rand -hex 32` | Server secret behind every project's trace salt |

**The pepper must never rotate.** Keep it in the secret store, identical on every worker, and back it up apart
from the database. Every stored key digest, every purge-ledger row and every sealed event hash was made with it;
there is no re-keying procedure, so changing it (or losing it) makes existing trace rows unverifiable and purges
unable to find them. Treat it like a database encryption key: a new pepper is a new, empty trace log.

With no valid pepper the runtime fails closed: recall and writes keep working, but trace rows are not written
(counted in `trace_drop_total`), `forget` with `purge` and seal verification answer `trace_pepper_unavailable` (503).

A pepper that is set but is not the one the data was written with, or a store that was moved to another scope, is
caught when a project's store opens. Each store keeps a one-way fingerprint of its derived salt
(`HMAC-SHA256(salt, "bilinc-trace-pepper-check:v1")` in a one-row `trace_meta` table; never the pepper or the salt).
The salt is `HMAC-SHA256(pepper, "bilinc-trace-salt:" + <project schema>)` (SQLite without a project schema: the
database file's resolved path), so the fingerprint commits to the pepper **and** to the schema or path: the right
pepper on a store that was copied into another schema or moved to another path is a mismatch too. It is written the
first time a store opens with a valid pepper, and compared on every open:

- A stored fingerprint must equal the current one, else it is a mismatch. While the store has stored key digests, one
  is also recomputed from its name with the current salt; one that does not match is a mismatch even when the
  fingerprints are equal.
- A store with trace rows (events or purge-ledger rows) and no fingerprint cannot be verified and fails closed with a
  mismatch. No production store is in this state (the trace tables are new, and the fingerprint is written when they
  are created); it can only come from a development build. Restoring the right pepper does not lift it: recreate
  that project's trace tables (or the project) rather than editing the database.
- A store with neither is fresh: it gets the fingerprint. Several workers opening a fresh store together insert it if
  absent and read it back, so the first one decides and a worker with another pepper fails closed.
- Digests are written with every trace row, so there is no digest backfill and no migration step at open.

**A mismatch is global.** On a mismatch that project's store is trace-unready: no trace rows are written or
tombstoned, the purge sweep is idle for it, and `forget` with `purge`, seal verification and the recall log answer
`trace_pepper_mismatch` (503) before anything is removed or shown. There is one pepper for the whole fleet, so a
mismatch on any project almost always means this worker has the wrong pepper (every project with older data would be
found mismatched as it is opened) and is an ops incident, not a tenant problem. That is why one mismatched project
turns trace off for the whole worker: `GET /health` reports `trace_ready: false` and drops the trace capabilities
until the mismatched projects are gone: a project leaves the set when it is purged or when its store is reopened (after
an eviction, say) and matches, otherwise only a restart with the right pepper clears it. Alert on `trace_ready` going
false. `trace_pepper_mismatch_projects` counts the projects currently found mismatched, as extra information for
diagnosis. The log line names the project scope and never a key or a digest.
The fix is to restore the original pepper and restart; nothing in the data is changed by the check.

**Alert on `trace_ledger_failure_total` > 0** (`GET /health`). It counts rewrite stamps that could not be made. The stamp (the
ledger's `rewritten_at`, which lets a purged key keep its name in rows built after it is written again) is made BEFORE the
durable write of commit, revise, confirm and rollback, under the project's exclusion. Two cases:

- The store has a usable salt and the stamp fails (a database error): the write is refused with the retryable
  `audit_store_unavailable` (503) and nothing is written; the warning line `trace purge ledger stamp before a write could not
  be made (<ExceptionType>; trace_ledger_failure_total=N)` names the exception type only. Clients retry; look at the
  database if it keeps happening.
- The store has no usable salt (no pepper, or one that does not match the store): the stamp cannot be computed, the write
  goes ahead, and each such write is counted and logged (the same line, with `; no usable salt, the write goes ahead
  unstamped`, next to `trace_drop_total`). Such a write can let a later seal tombstone the new trace rows of a key that was
  purged earlier (its ledger row stays unstamped), which is why a fleet must not serve traffic while `trace_ready` is
  false: take the worker out of rotation (or fix the pepper) rather than run on. After the pepper is fixed, a key that
  was purged and then written during that time is stamped by its next write (commit, revise, confirm, or a rollback that
  re-creates it); to re-stamp without waiting, write the key once, for example `revise` it with its current value.

### Project mutation lock (Postgres, several workers)

Every durable mutation of a project (commit, revise, confirm, forget, snapshot, rollback) takes the project's
in-process lock and, on Postgres, a session-level advisory lock, so several worker processes on one database never
mutate a project at the same time, and a purge's whole sequence runs without another writer re-creating the key.
The lock key is `hashtextextended('bilinc_project_mutation:' || <schema name>, 0)`, computed from the tenant schema
name (not from `current_schema()`, so `purge_project`, which has no tenant connection, takes the very same key), held on one pooled
connection (the tenant pool has five) for the length of the mutation. Every wait of a mutation is bounded at 30 s: the
in-process lock, the advisory lock, the pool connection that holds it and, on Postgres, the open of the project's plane (opened
before the project's lock is taken, so a slow open, another project's open holding the worker-wide lock or a schema migration
in progress never holds up this project's other mutations; the migration lock wait has its own 30 s bound and a failed open caches
nothing). A mutation that cannot get them in time
answers the retryable `audit_store_unavailable` (503) and has changed nothing; if that shows up under normal load,
a mutation (a long purge, say) in this process or on another worker is stuck, so look at `pg_locks` for an advisory
lock held by a long-idle session. The background purge sweep never waits for the in-process lock (it skips when the
lock is held or has waiters) and only tries the advisory lock, with a 2 s bound on getting a pool connection for it; while it
holds the exclusion every other wait is bounded as well (2 s for the trace lane, for the seal lock's connection and for each
ledger or tombstone statement). It skips its round when the project is busy and re-arms itself. A whole-project purge
(`DELETE /v1/projects/{project_id}`) waits for the same advisory lock for up to 30 s and bounds its `DROP SCHEMA` at 10 s;
it answers `audit_store_unavailable` (503) when either runs out. Other workers' cached planes for the dropped project are
stale until evicted or restarted, and are not evicted across processes: recycle them, or do not reuse the project id
(see docs/security.md). SQLite runs one process and needs only the in-process
lock.

A purge is two-phase in the `trace_purged` ledger: the row is pending until the removal and the history purge have
succeeded, and only a committed row lets stored trace rows be rewritten. A purge that fails while its key is still
present leaves the key's trace history untouched. A purge that died after removing the key, before committing, leaves
a pending row that the sweep does not finish (the ledger has no key name to check): repeat the purge of that key
(the request is retryable and accepted for an absent key) and it commits and finishes. `trace_purged.committed_at` is
NULL for such rows.

### Recall options (optional)

These are internal runtime features; they are not in the PyPI package and are
off unless configured.

- **Distilled facts.** `bilinc.integrations.distill.commit_distilled(plane, key, text, extract)`
  stores the exchange as an episodic source and each fact `extract` returns as a
  semantic memory pointing back to it, with the same timestamp.
  `recall_reflective(..., memory_types=[MemoryType.SEMANTIC], expand_sources=True)`
  searches the facts and returns each fact's source with it.
- **Recency tie-breaking.** With `BILINC_RECALL_RECENCY_FUSION=1`, a recall that
  carries a `query_timestamp` orders near-equal matches newest first, so it
  returns the value that was current then; clearly better matches keep their place.
- **Cross-encoder rerank.** `BILINC_RERANK_MODEL` names a local Sentence
  Transformers cross-encoder (needs the `semantic` extra); the top
  `BILINC_RERANK_DEPTH` results, and no more than five per requested result, are
  rescored against the query. Recall keeps the fused order if the model does not
  load; the first recall after start waits for the model to load.

| Variable | Default | Purpose |
|---|---|---|
| `BILINC_RECALL_RECENCY_FUSION` | off | As-of recall orders near-equal matches newest first |
| `BILINC_RERANK_MODEL` | unset | Cross-encoder model name; setting it enables rerank |
| `BILINC_RERANK_DEPTH` | `100` | Most results rescored per recall (also capped at 5 × limit, min 20) |
| `BILINC_RERANK_DEVICE` | `cpu` | Torch device for the cross-encoder |
| `BILINC_RERANK_MODEL_REVISION` | unset | Pinned model revision |

## HTTP Deployment

Minimal example:

```python
from bilinc.core.stateplane import StatePlane
from bilinc.mcp_server.server_v2 import create_mcp_http_app

plane = StatePlane(enable_verification=False, enable_audit=False)
plane.init_agm()
plane.init_knowledge_graph()

app = create_mcp_http_app(plane=plane, auth_token="your-auth-token")
```

Run with:

```bash
uvicorn yourmodule:app --host 0.0.0.0 --port 8000
```

## Probes and Metrics

- `GET /health`
  - exposes `liveness`
  - exposes `readiness`
  - returns `200` for healthy/degraded
  - returns `503` for failed readiness
- `GET /metrics`
  - Prometheus-compatible text
  - `bilinc_` prefix

## Expected States

### Healthy

- backend reachable
- audit integrity valid when audit is enabled
- authenticated HTTP is active for production deployments
- no blocking issues in readiness

### Degraded

- in-memory / ephemeral operation where expected
- HTTP dev mode with `allow_unauthenticated=True`
- non-blocking component limitations

### Failed

- persistent backend unavailable or uninitialized
- schema/version mismatch
- audit required but unavailable
- integrity failure

## First Troubleshooting Steps

1. Check `/health` and inspect `issues`.
2. Check `/metrics` for:
   - `bilinc_auth_failures_total`
   - `bilinc_rate_limit_hits_total`
   - `bilinc_backend_errors_total`
3. Verify backend configuration:
   - SQLite path exists and is writable
   - PostgreSQL DSN is reachable
4. Re-run local smoke:

```bash
python -m bilinc.mcp_server.hermes_stdio
```

5. If PostgreSQL is failing, validate the service independently and then re-run the targeted integration tests with:

```bash
BILINC_TEST_POSTGRES_DSN=postgresql://... PYTHONPATH=src pytest -q tests/test_postgres_integration.py
```
