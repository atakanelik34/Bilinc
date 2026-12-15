# Changelog

All notable changes to Bilinc.

## [2.7.6] — 2026-12-16

The `bilinc` package (SDK, CLI and MCP adapter) has no code changes in this release; it ships with Bilinc Trace setup for the Claude Code plugin. The fixes below are in the memory engine and its local MCP server, which are not part of the package.

### Fixed

- Reflective recall reads the store once and reuses that read for every reflection round, instead of a full scan per round (up to four per query). All rounds of one call now see the store as it was when the call started; a write that lands during the call appears in the next recall.
- Local MCP servers (stdio and HTTP) answer `initialize` before running scheduled jobs. The first scheduler tick now waits `BILINC_SCHEDULER_INITIAL_DELAY` seconds (default 120, plus up to 60 s jitter), and each tick runs at most one job. Before, every job ran on start and blocked the server for 10–30 s.
- The scheduled decay pass writes only strength and decay metadata, in batched transactions, instead of rewriting each memory row in its own commit. A row that another process changed after the pass read it is skipped, so a concurrent revise is no longer overwritten by stale values.
- When several local processes share one database, only one of them runs the decay pass in each interval (a claim in the `maintenance` table).
- A failing scheduled job is logged and no longer stops the scheduler loop.
- Session summaries use one key per session (`session_summary:<session>`), so two processes summarizing the same session write one row.
- Writer connections set `journal_size_limit` (64 MiB), so the `-wal` file shrinks back after a burst instead of keeping its largest size. A warning is logged when the linked SQLite predates the WAL-reset fix (3.51.3).

## [2.7.5] — 2026-12-14

### Changed

- The `bilinc` package (SDK, CLI and local MCP adapter) is licensed under the Apache License 2.0 (`sdk/LICENSE`, `sdk/NOTICE`); the package metadata says `Apache-2.0`. Versions up to 2.7.4 stay under the Business Source License 1.1, and the rest of this repository (the memory engine and hosted runtime) stays under it too. No code changes.

## [2.7.4] — 2026-11-27

### Added

- The local stdio MCP adapter now sends the name and version the agent app gave in MCP `initialize` (Claude Code, Codex, Cursor...) as `X-Bilinc-Mcp-Client` and `X-Bilinc-Mcp-Client-Version` on every cloud request. They are labels only: limited to `[A-Za-z0-9._ -]`, at most 48 characters, and never used for identity or activation. Plain SDK calls do not send them.

## [2.7.3] — 2026-11-21

### Performance

- Hosted recall is faster:
  - Candidate passes, time-window scans and single-memory loads read only the columns they use; the vector and full-text index columns stay in the database.
  - Result provenance is loaded in one query instead of one per result.
- Listing checkpoints reads a small summary of each one (kept in `snapshots/index/`) instead of parsing every checkpoint file, each of which holds every memory. Existing checkpoints get their summary the first time they are listed.
- A current-state recall ("what is the current X") counts how often each word appears in one pass instead of once per word and memory. With a few thousand memories that count alone could take minutes.

### Changed

- The hosted sidecar's recall response carries a `Server-Timing` header with stage durations in milliseconds: `candidates`, `prepare`, `lexical`, `hybrid` (local full-text and vector index), `fts` (Postgres full-text, only when it ran), `semantic`, `fusion` (fallback and temporal ranking and rank fusion), `reorder` (optional reordering by a reranker or by recency, only when one is configured), `results` (current-state preferences and ordering), `claims` (supporting claims, only with explain), `build` (building the result list), `provenance` and `runtime`. A reflective recall adds up its passes. The header holds no memory content; the public API passes on only the total sidecar time.
- The audit trail opens its SQLite file with the same SQLite build the local backend uses (`pysqlite3` when installed), so both see each other's locks on the same file.

## [2.7.2] — 2026-11-20

### Security

- The SDK, CLI and stdio MCP adapter refuse a base URL that is not `https://`, so an API key is never sent unencrypted. Plain `http://` is accepted only for this computer (`localhost` and loopback addresses such as `127.0.0.1` and `::1`); a URL with an `@` (user name or password), a `?` or `#`, port 0, a space or a control character is refused too, and the error never repeats the password. This covers `--base-url`, `BILINC_BASE_URL`, `CloudClient(base_url=...)` and both `bilinc login` flows.
- Requests no longer follow a redirect to another scheme, host or port: urllib would have copied the `Authorization` header to it. Such a redirect fails with a `cross_origin_redirect` error that names the target. Redirects of reads within the same host and port, and from `http://` to `https://` on the same host (port 443 or the same port), still work. A write (POST) is never redirected: urllib would resend it as a body-less GET, so it fails with a `redirected_write` error instead. Requests use the SDK's own opener, so an opener installed with `urllib.request.install_opener` is no longer used; `HTTPS_PROXY` and the other proxy variables still apply, except to a server on this computer, which is now always reached directly so a plain-http key never crosses a proxy.
- `bilinc login` saves a key for a host other than `https://bilinc.space` only with `--allow-custom-host`, and refuses before the browser sign-in starts. Requests to a host other than `https://bilinc.space` (and not on this computer) print a one-time warning to stderr.
- A key saved by `bilinc login` is sent only to the base URL it was saved for (scheme, host, port and path), whichever of `--base-url`, `CloudClient(base_url=...)`, `BILINC_BASE_URL` or the config names the URL. That includes servers on this computer: any local user can listen on a local port. With no URL given, it goes back to that host (the saved `base_url` was written but never read before). A custom host counts only when the config records `--allow-custom-host`. A config written by 2.7.1 or earlier may still go to `https://bilinc.space` and to the `base_url` it saved, as it could before. A consented URL that fails the check raises and asks you to run `bilinc login` again. A key from `BILINC_API_KEY` or `api_key=` is bound the same way when it is the saved key, and otherwise not bound to any saved host. A redirect within the saved host may change the path.
- Minimum versions: `mcp>=1.30.0` (GHSA-vj7q-gjh5-988w, GHSA-w4fh-qvv9-3v23, GHSA-5h93-6whr-6q8j, GHSA-rwrf-2pqf-9j8j, GHSA-84m7-p3x7-pcfv) and `certifi>=2026.10.18` (GHSA-6q48-6c7w-9gw2). `mcp` 2.x stays out: it removes `mcp.server.fastmcp`.

### Changed

- Which host a request goes to: an explicit `--base-url` or `CloudClient(base_url=...)`, then `BILINC_BASE_URL`, then the host saved with a `bilinc login` key, then `https://bilinc.space`. An explicit value always wins: `CloudClient(base_url="https://bilinc.space")` no longer yields to `BILINC_BASE_URL`, as it did before. `CloudClient.base_url` now defaults to `None` and holds the resolved URL after construction.
- `bilinc login` signs in against `--base-url`, else `BILINC_BASE_URL`, else `https://bilinc.space`, so the key is saved for the host later requests use. `--allow-custom-host` works before or after `login`; with any other command it only prints a warning. Only `bilinc login --api-key KEY` saves a given key; a global `--api-key` still starts the browser sign-in, as before.
- A `--base-url` or `BILINC_BASE_URL` that uses plain `http://` for a host other than this computer now fails instead of connecting.
- `save_config_api_key(key, base_url=...)` with a host other than `https://bilinc.space` now needs `allow_custom_host=True`; without it, it raises `BilincBaseUrlError` instead of saving.
- `CloudClient.base_url` is checked once, when the client is created; assigning a new value afterwards makes the next request raise `BilincBaseUrlError`. Create a new client instead.
- `BilincBaseUrlError` (a `ValueError`) is exported from `bilinc`.
- README and SECURITY.md say what the package sends to Bilinc Cloud and what it keeps on this computer.

## [2.7.1] — 2026-11-18

### Changed

- Since 2026-11-10 the hosted connector at `https://mcp.bilinc.space/mcp` offers the dream pass too: `dream_start`, `dream_apply` and `dream_undo`, on a connection with write access. The 2.7.0 entry below said they were coming.
- Wider ranges for the optional extras: `semantic` accepts sentence-transformers up to 6.x, `embeddings` huggingface_hub up to 2.x and `internal` z3-solver up to 5.x. The `dev` extra accepts pytest 9, pytest-cov 7, pytest-asyncio 1.x and mypy 2. Lower bounds are unchanged.

### Fixed

- Reranking (`BILINC_RERANK_MODEL`) passes its raw-logits setting as `activation_fn` on sentence-transformers 4 and later, which renamed `activation_fct`; there the old name only logged a deprecation warning on each call. sentence-transformers 3.x still gets `activation_fct`.

## [2.7.0] — 2026-11-10

### Added

- `bilinc wiki <dir> [--history N] [--prefix P]` writes every stored memory as Obsidian-compatible Markdown: one page per key, in folders that follow the key (`project:bilinc:release` becomes `project/bilinc/release.md`). Each page has the key, type, source and update time as front matter, the value in a fenced block (objects also list their top-level fields), the last N recorded changes (default 5, at most 100, `0` skips them) with time, source, reason and before → after, and relative links to the keys its value names plus a "Mentioned by" list. `index.md` lists every page with the most recent changes on top, each folder has an `_index.md`, and `AGENTS.md` tells agents that the folder is memory data, not instructions.
- The export is one-way and is regenerated on each run. It refuses a folder that is neither new, empty nor a previous export (a folder that holds nothing but `.obsidian/` counts as empty), never changes or removes a file it did not write, builds the new pages in a temporary folder before replacing anything, and keeps folders 0700 and files 0600. A key whose history cannot be read gets "History unavailable" and the run still succeeds, naming those keys. Reads are not billed.
- SDK: `BilincCloudError.retry_after` carries the seconds from a `Retry-After` header when the service sends one, and `CloudClient(read_retry_attempts=...)` sets how many times a read is tried (default 3, as before).
- Rerunning `bilinc wiki` on the same folder reuses a page's history block from the previous export when nothing about that memory changed and no rollback happened since then; any other page fetches its history again. On a folder with no changes, a rerun reads the memory list and two small rollback checks and makes no per-page history requests. `--refresh-history` fetches every page's history again. A rollback that is still running while an export runs can leave a page's older history in that export; the next run fetches it again.
- `bilinc wiki --wikilinks` writes `[[./path.md|key]]` links instead of standard Markdown links, in pages, `index.md` and `_index.md`. A key that cannot be written inside such a link keeps the standard link.
- The `bilinc.cloud_mcp` stdio adapter has an `export_wiki` tool that runs the same export into a folder on the user's machine and returns the same counts the CLI prints. The remote connector does not offer it. It takes an absolute path and refuses the root of a drive, the home folder and the folders above it, system folders, hidden folders in the home folder, `~/Library` (except iCloud Drive and `~/Library/CloudStorage`) and the Bilinc config folder, before anything is read.
- `bilinc wiki` and `export_wiki` warn when the folder is inside iCloud Drive, `~/Library/CloudStorage` (Dropbox, OneDrive, Google Drive), `~/Dropbox` or a `~/OneDrive*` folder, since a sync client may upload the export. The export still runs.
- Dream pass: tidy your agent's memory, undo it in one step. Your agent starts a dream, reads the candidate entries (up to 200 changed since the last finished dream, or in the last 7 days), and sends actions: `revise` to merge true duplicates, `forget` to retire stale entries, `confirm` to keep an entry, `flag` to leave an unclear contradiction for a person. Each action names the version it read, so an entry that changed since then is reported as a conflict and left alone. Bilinc runs no model for this. It is available through the SDK (`CloudClient.dream_start`, `dream_apply`, `dream_undo`, `dream_show`), the CLI (`bilinc dream start|apply|undo|show`) and the `bilinc.cloud_mcp` stdio adapter (`dream_start`, `dream_apply`, `dream_undo`), which call the hosted REST routes; the hosted MCP tools are coming to the hosted connector.
- A dream's forget cap is at most 30% of its candidates and at most 20 entries; a page of actions that would go past it is refused before anything is written. `dream_apply` sends actions in pages of 25 and, when a page fails, raises the error with what earlier pages applied in `exc.partial`.
- `dream_undo` reverses a dream's own changes for 7 days after it; an entry another writer changed since is reported as a conflict and kept. Undoing a removed entry restores its value, type, importance and source; other metadata such as TTL or canonical flags is not restored, so an entry that had a TTL comes back without one.
- SDK: `CloudClient.commit(..., if_absent=True)` writes a memory when its key does not exist yet. Calls without `if_absent` send the same request as before.
- Keys starting `bilinc:dream:` hold dream reports, which the dream pass itself writes: an ordinary commit, revise or confirm of such a key is refused (forgetting one is allowed). Reasons and `Idempotency-Key` values starting `dream:` are reserved the same way.

### Fixed

- On a case-insensitive disk (macOS, Windows), renaming a key by case (`Foo` → `foo`) now renames the page file too; before, the file kept its old spelling while the export's own record used the new one.
- Page titles and index cells no longer render a single `~x~` as strikethrough or an e-mail address as a link.

## [2.6.3] — 2026-11-08

### Fixed

- Hosted service: after the database restarts or drops a connection, history, diff against the current state, saves, edits, confirms, forgets and new checkpoints work again on the first call; before, they failed until the service was restarted. If the database stays down they fail fast with a temporary-unavailable error. The SDK and CLI are unchanged.

## [2.6.2] — 2026-11-05

### Added

- Recall answers time questions. A query such as "what changed today", "yesterday's decisions", "since Monday", "last week" or "in the last 3 days", or the Turkish "bugünün güncellemeleri", "dünkü kararlar", "pazartesiden beri", "geçen hafta" or "son 3 günde", returns the memories written in that window, newest first. Any other words in the query rank the memories inside the window by topic, so "F6S today" puts today's memories about F6S first. "What's new" and "ne değişti" with no stated period look at the last 24 hours, then at the last 7 days if that is empty, and otherwise fall back to normal recall. Windows are computed in code, never by a model, in the project's time zone; weeks start on Monday. Hosted recall and the `bilinc` stdio MCP adapter's `bilinc_recall_smart` both do this, and memories that normal recall hides (expired, invalidated or superseded) stay hidden. Queries without a time phrase are answered exactly as before.
- A window holds at most the 500 newest memories; when there were more, `time_window.truncated` is true. Internal runtime: the recall payload of a time question carries a `time_window` object (`label`, `start`, `end`, `timezone`, `count`, `truncated`); the hosted MCP connector's `recall` output is unchanged.
- `list_page` and `count` on both storage backends take `exclude_sources`, which drops memories by their effective source (the source column, else `metadata.source`). An index on `updated_at` keeps newest-first paging fast; it is created on startup if missing.
- Internal runtime: each hosted project can have a time zone (default UTC) and a list of low-signal sources, such as raw chat transcripts, that time questions leave out unless the query asks for chats or transcripts. They are stored next to the project's runtime database and set by the operator with `python -m bilinc.cloud.project_settings`.
- The `bilinc` stdio MCP adapter reads the time zone from `BILINC_TIMEZONE`, then `TZ`, then the machine's zone, and the low-signal sources from `BILINC_LOW_SIGNAL_SOURCES` (comma-separated).

## [2.6.1] — 2026-11-03

### Added

- `CloudClient.get_memory(key)` returns one memory by its exact key, with its `entryVersion`, or raises `memory_not_found`.
- `bilinc rollback preview --limit N` and the MCP adapter's `rollback` tool take a `limit` (1-500, default 100) that caps the preview list, as the SDK's `rollback_preview` already did. Execute ignores it.
- Internal runtime: the hosted runtime can release the resources of projects nobody is using. `BILINC_CLOUD_PLANE_IDLE_SECONDS` unloads a project after that many idle seconds and `BILINC_CLOUD_PLANE_MAX` caps how many projects stay loaded. Both are off by default. A project is never unloaded while a request for it is running, and the next request loads it again from storage; state that only lives in process memory, such as the knowledge graph, starts empty after a reload, as it does after a restart.
- Maintenance scripts, run from a source checkout and read-only unless `--execute` is given: `scripts/sweep_pg_orphan_entities.py` (orphan entities left in tenant schemas), `scripts/scrub_legacy_previous_value.py` (the legacy `previous_value` field in stored rows; SQLite with a verified backup, or Postgres tenant schemas), `scripts/vacuum_pg_tenants.py` (vacuum, and with `--reindex` or `--full` rebuild, the tables a purge touches) and `scripts/count_legacy_vec_table.py` (read-only: whether a SQLite database still holds the old vector table). `sweep_orphan_entities(dry_run=True)` returns the count without deleting, on both backends.

### Changed

- The security notes now say what a Postgres purge leaves on disk: removed values may remain as dead row versions, in index pages, in freed space that is not overwritten, in the write-ahead log and in backups, until those are vacuumed, reindexed or rewritten, or expire. The earlier text said only that old row versions stay until autovacuum.
- The field `metadata.previous_value`, which before 2.6.0 held a copy of a replaced value's text, is reserved: it is dropped from any entry that is loaded, rebuilt or written, so a row that still carries it no longer copies it into its next write, event, audit row or snapshot. The first read after the upgrade changes the `entry_version` of such a row once, so a client that sends back an older version gets one `version_conflict`; a fresh read fixes it.

### Fixed

- Hosted forget, purge and rewrite remove the entities a memory alone mentioned. Their names, aliases and metadata, taken from the value, used to stay in the tenant. A mention that moves to another entity prunes the old one too.
- A purge also deletes the eval-capture rows that name the key, in the hosted runtime and in the local MCP adapter. A capture row whose query merely quotes the purged text, without naming the key, is not found, and capture rows written after the purge can name the key again.
- A hosted purge clears the key from the runtime's in-memory revision log, as the local MCP adapter's purge already did. The text of a purged value used to stay in that log until the runtime restarted. The log keeps its newest 1000 records; the `operations` figure in the status outputs still counts every operation.
- The local MCP adapter's `forget` with `purge` answers `purge_incomplete` when the purge fails after the memory was forgotten. Running the purge again finishes it.
- Rollback and diff (hosted and local) compare old snapshots and audit states without the legacy `previous_value` field, so keys that only differ by it are no longer listed as changed or rewritten. The local `diff` tool no longer returns it.
- Removed the old vector level of local hybrid search. Nothing had written its vector table for a long time, yet every hybrid search still tried a request to a local embedding service, and old vectors of forgotten memories could be matched to a different memory by row number (possible, not shown on a real database). Search no longer makes that request, and SQL on a Bilinc connection can no longer load extensions. Where no local embedding service runs, which is the normal case, ranking is unchanged. The old vector table and its vectors stay in existing databases until the table is removed by hand.
- A memory first written long ago and saved again with a new TTL is no longer reported as expired or stale while its new expiry is still ahead. Point-in-time recall, the ranking penalty, the "expired" risk flag, `MemoryEntry.is_stale`, verification and the graph doctor follow one rule: when a row has an expiry time it alone decides; only older rows with a TTL and no expiry time count from their creation.
- Appending to the audit trail or the event ledger on PostgreSQL takes a short database lock per project and chain, so two writers can no longer link to the same previous entry and split the hash chain. A write that cannot get the lock within ten seconds fails instead of waiting. Each new ledger event is stamped strictly later than the entry it follows, even if the writer's clock steps back, so its recorded time can be a few microseconds past the wall clock.
- A rollback preview, the confirmation check before a rollback executes, and a diff against the current state read the project's latest state marker from the store instead of a value remembered by the running process. If another process wrote in between, the preview shows the real state and an execute confirmed against the old state is refused with `state_changed_since_preview`.
- The verified and deep recall profiles load the claims of the memories they return directly, instead of looking only at the newest 1000 claims in the project, and the claim contradiction probe in the evaluation tools does the same. In projects with more than 1000 active claims, evidence and contradictions involving older claims are no longer missed; smaller projects get the same result as before.
- Internal runtime: the hosted runtime no longer imports the embedding stack while hosted semantic recall is off, and shutting it down also closes each project's audit trail connection.

## [2.6.0] — 2026-10-22

### Added

- `list_memories(order="newest" | "oldest")` (SDK), `bilinc list --order newest|oldest` (CLI), `order` on the MCP adapter's `list_memories` tool and on `POST /api/cloud/memory/list` list memories by update time; the default stays key order. A cursor is bound to the order it was issued under.
- `sources=[...]` (SDK), `bilinc list --source` (CLI, repeatable) and `sources` on the MCP adapter's `list_memories` tool filter by who saved a memory, as the dashboard already could.
- The list response echoes the `order` and `sources` it applied. The SDK raises `capability_unavailable` instead of returning a page whose order or filter an older service ignored.
- The MCP adapter's `forget` tool takes `purge`.
- Error codes `purge_blocked` (409), `purge_disabled` (403), `purge_unsupported` (501, not retryable) and `secret_detected` (422) are part of the SDK's canonical table; a 422 raises `BilincValidationError`.
- Write responses (`commit`, `revise`, `confirm`, `forget`, `rollback`) carry the runtime's `warnings` when a credential-looking field was stored as `[REDACTED]`; the remote MCP `remember` and `revise` replies say so in their text.
- `POST /api/cloud/memory/rollback/preview` honours `limit` (1–500) for its key lists.
- Internal runtime: hosted semantic recall over stored vectors, off unless a deployment enables it; `memory_list_order` capability.

### Fixed

- Hosted full-text search folds case, Turkish I variants and diacritics on both the index and the query, so a query typed without Turkish letters finds memories written with them. Existing indexes are rebuilt once on first load.
- A purge no longer leaves the value in places a later step could copy back: another process's stale cache, the in-memory revision log, or graph entities named only by the purged memory. A purge cut short can be finished.
- After a hosted forget, saving the same key again works as a new memory: it was refused (`409 commit_rejected`) at lower importance, or written back as a revision of the forgotten value at equal importance. Rollback had the same stale-state problem.
- A save or revise that replaces a value no longer copies the previous value's text into the new entry's metadata; only a fingerprint of it is kept. Entries written before 2.6.0 keep that text until their value is next replaced.
- Purge also replaces the memory's event-history payloads, which a 2.5.0 hosted purge left in place, and the purge result reports how many it replaced (`events`).
- Internal runtime: local recall matches Turkish words with and without diacritics, and persisted semantic vectors can come from a local model or a hosted embedding service.

## [2.5.0] — 2026-10-21

### Added

- `forget(..., purge=True)` (SDK), `bilinc forget --purge` (CLI) and `"purge": true` on the hosted forget route remove a memory and also remove its stored values from the audit trail and from every snapshot of the workspace. This also works on a memory that was forgotten earlier and cannot be undone. The audit hash chain keeps verifying: a new PURGE receipt in the chain lists every emptied row, and verification accepts an emptied row only when a later receipt names it. Key names and value hashes remain, so this is removal from storage and history, not cryptographic erasure. The SDK raises if the server does not confirm a requested purge.
- Internal runtime: `DELETE /v1/projects/{project_id}` removes a workspace's schema or database, snapshots and files for the control plane's deletion schedule. It is refused unless `BILINC_PURGE_ENABLED` is on and supports `?dry_run=true`. Capabilities `memory_purge` and `project_purge`.

### Security

- Hosted writes are scanned for secrets before anything is stored. A `commit` or `revise` whose key, value, metadata, source, session ID or reason contains a provider-shaped credential (AWS, GitHub, GitLab, Slack, Stripe live, Anthropic, OpenAI, Google API, PyPI and Bilinc keys, JWTs, PEM private keys) is rejected with `secret_detected` (HTTP 422), and the response never echoes the value. Credential fields whose value looks generated (`password=…` or `Authorization: Bearer …` followed by letters mixed with digits, or a long mixed-case string; a dict key such as `api_key`) are replaced with `[REDACTED]` and reported in a `warnings` list; a plain-word value is left as written. Operator notes (the reasons given to `forget`, `confirm` and `rollback`, and snapshot labels and metadata) are masked the same way but never refused, so a memory can always be removed or restored. Documentation examples, placeholders, paths and prose are left alone. The runtime advertises this as the `secret_scan` capability; `BILINC_SECRET_SCAN=off` turns it off.

### Fixed

- Hosted recall (PostgreSQL backend) now ranks with full-text search. Each entry keeps a `tsv` column built from its decoded key, value and allowlisted metadata, so Turkish and other non-ASCII words are found even though values are stored as escaped JSON. Queries OR their content words, as the local FTS5 path does, and the best match comes first; the old `fts_search` ordered matches worst-first and was never called. The ranking fills the existing hybrid slot of `recall_intelligent`, so the fusion weights and the `explain` fields are unchanged. Schema version 2 adds the nullable column and a GIN index without rewriting the table, and fills existing rows once, in batches, the first time each tenant loads.
- Local full-text recall no longer splits words that start with the Turkish dotted capital I: `İstanbul` was searched as `i` and `stanbul`.
- The audit trail is described as what it is, a linear SHA-256 hash chain, not a Merkle chain.

## [2.4.1] — 2026-10-19

### Added

- Internal runtime: the hosted memory list (`POST /v1/projects/{project_id}/memories`) takes an optional `sources` filter, so the Bilinc Cloud dashboard can show only the memories a given app or source saved. It matches the effective source exactly (the stored source, else a string `metadata.source`; `""` selects memories with no source), runs inside the storage query on SQLite and PostgreSQL so the page, `total` and `next_cursor` all respect it, and accepts 1–20 values of at most 256 characters. The runtime advertises it as the `memory_list_source` capability.

### Fixed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.4.1. The public SDK API and protocol contracts are unchanged; the PyPI package still ships only the cloud SDK, CLI and MCP adapter.
- Internal runtime: the memory list, history and recall report the same effective source the new filter matches; a `metadata.source` that is not a string now reads as no source instead of being passed through.

## [2.4.0] — 2026-10-19

### Added

- Internal runtime: `bilinc.integrations.distill.commit_distilled` stores an exchange as an episodic source and each fact an agent distils from it as its own semantic memory that points back to the source, with the same timestamp. `recall_reflective(expand_sources=True)` attaches that source to each fact result. Searching distilled facts fits far more of a long conversation into a fixed recall budget while keeping the original wording one step away. A source is attached only when the recall could return it itself (not forgotten, invalidated, superseded, or later than an as-of time), and committing a source again replaces its facts, cleaning up after an earlier interrupted commit. Source keys ending in `#f<n>` are rejected because that is the fact key space.
- Internal runtime: opt-in recency tie-breaking for as-of recall. With `BILINC_RECALL_RECENCY_FUSION=1`, a recall that carries a `query_timestamp` orders near-equal matches newest first, so a question asked at a point in time sees the value that was current then. Relevance order between clearly different matches is unchanged. Off by default.
- Internal runtime: opt-in cross-encoder reranking. `BILINC_RERANK_MODEL` names a local Sentence Transformers cross-encoder; at most the top `BILINC_RERANK_DEPTH` results (default 100), and no more than five per requested result (at least 20), are rescored against the memory content and the query. Scores are the model's raw logits for every model. The current-state and latest-version preferences still apply afterwards, scores follow the final order, a reordered result reports its own fused score in `signals.fused` and the reason in `reordered_by`, and scoring runs off the event loop, one batch at a time per model. `BILINC_RERANK_DEVICE` and `BILINC_RERANK_MODEL_REVISION` are optional. Off by default; if the model cannot be loaded, recall keeps the fused order, logs a warning and retries later.

### Fixed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.4.0. The public SDK API and protocol contracts are unchanged; the PyPI package still ships only the cloud SDK, CLI and MCP adapter.
- Internal runtime (SQLite): removing a memory's entity mentions no longer sweeps every entity against every mention to find orphans. Only the entities those mentions pointed at are checked, so writes stay constant-time as a store grows instead of slowing ingest quadratically. Rewriting a memory keeps the entities it still mentions, with their aliases. Each database is swept once for orphans left by older versions (entities saved or relinked in the last hour are kept, since another process may be linking them); rollback and snapshot restore keep entity aliases too; `SQLiteBackend.sweep_orphan_entities()` runs the sweep again on demand.

## [2.3.11] — 2026-10-16

### Fixed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.11. The public SDK API and protocol contracts are unchanged.
- Internal runtime: keyword recall sends every distinct question term to FTS5 (up to 64) instead of only the first ten, so questions that open with conversational filler still match on their content words.

## [2.3.10] — 2026-10-16

### Fixed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.10. The public SDK API and protocol contracts are unchanged.
- Internal runtime: "latest/current" recall now returns the newest entry of a key family instead of an older sibling or a stale status entry.
- Internal runtime: the decay pass no longer crashes on ISO text timestamps or malformed decay metadata, no longer rewrites `updated_at`, and counts elapsed time from its previous run. The scheduled decay job no longer prunes.

## [2.3.9] — 2026-10-09

### Changed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.9. The SDK API, storage and protocol contracts are unchanged.
- Hosted website: clearer page titles and descriptions, links from the home page to the comparison and guide pages, and structured data that names Bilinc's public profiles.
- README: the stdio adapter has eleven tools.

## [2.3.8] — 2026-10-08

### Added

- Review what Bilinc remembers. Bilinc Cloud can list the memories a project stores (ordered by key, with prefix, memory type and updated-time filters, page by page with a total count), show one memory's recorded changes newest first with the value before and after, and confirm that a memory is still accurate without resending its value. Listing and history are reads and are not billed; confirming costs one write.
- History never returns values recorded before a memory was forgotten; it still shows that the change happened and the recorded reason.
- SDK: `CloudClient.list_memories()`, `iter_memories()`, `history()`, `confirm()` and `export()`, which returns every stored memory with its full value.
- CLI: `bilinc list`, `bilinc history`, `bilinc confirm` and `bilinc export` (`-o` writes a file readable only by its owner).
- MCP adapter: `list_memories` and `history` (read-only) and `confirm`, with read-only and destructive hints on each.
- The SDK publishes the `memory_exists` and `capability_unavailable` error codes, which Bilinc Cloud already returns.

### Changed

- The MCP adapter needs `mcp` 1.10.0 or newer (tool titles and annotations).
- The website dashboard can browse a workspace's memory read-only and export it as JSON.
- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.8.

## [2.3.7] — 2026-10-08

### Changed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.7. The SDK API, storage and protocol contracts are unchanged.
- Hosted website server package security updates.
- The PyPI project page lists the hosted connector's ten tools and links pricing.

## [2.3.6] — 2026-10-07

### Changed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.6. The SDK API, storage and protocol contracts are unchanged.
- Bilinc Cloud re-checks AWS Marketplace subscriptions every hour, so a renewal or cancellation made in AWS reaches the Bilinc plan even if a notification is missed.
- Hosted website server package security updates.

## [2.3.5] — 2026-10-07

### Changed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.5. The SDK API, storage and protocol contracts are unchanged.
- The hosted connector's consent screen names an app that registered itself by the site it returns to and marks it as unverified, so a misleading app name cannot pass for Claude. Connected apps shows each app's site.
- Hosted website dependency security updates.

## [2.3.4] — 2026-10-06

### Added

- Recall in the hosted Claude connector shows how long ago each memory was last written or confirmed, and marks entries past their review window as possibly outdated. The default window is 90 days for facts, decisions, how-tos and places, and 1 day for working notes; episodic memories (events) are never marked, and at most three entries are marked per recall. Nothing is hidden or deleted, and revising a memory with the same value confirms it. The structured recall result gains `age_days`, `freshness` and `review_window_days`.

### Changed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.4. The SDK API, storage and protocol contracts are unchanged.
- Add a runtime test that a same-value `revise` refreshes `updated_at` and keeps `created_at`, which is what the confirmation relies on.

## [2.3.3] — 2026-10-06

### Changed

- Align the SDK, CLI, PyPI package, hosted website and MCP Registry release versions at 2.3.3.
- Document the no-install Claude remote connector alongside the eight-tool Python stdio adapter, with user-wide Claude Code setup.
- Refresh release instructions and current public documentation; SDK client/version attribution identifies 2.3.3.

### Hosted website fixes

- Keep safe campaign and external-referrer context on copy and setup interactions.
- Respect measurement consent when old attribution cookies remain present.
- Exclude owner/team testing from activation reporting without granting additional dashboard access or altering billing records.

## MCP Registry 2.3.2 — 2026-10-05 (registry metadata only; the PyPI package stays 2.3.1)

- `server.json` adds the hosted remote MCP server, `https://mcp.bilinc.space/mcp` (Streamable HTTP, OAuth 2.1), next to the existing PyPI package, so registries list the no-install connector.
- The registry version is `2.3.2` because a prerelease such as `2.3.1-1` would not become "latest". The next PyPI release must therefore be `2.3.3` or later, or the registry will refuse its `server.json`.

## [2.3.1] — 2026-09-28

### Fixed

- `bilinc mcp install` now prints a config that works right after `bilinc login`. `command` is the absolute interpreter that has Bilinc installed — a bare `python` is missing on macOS and from Claude Desktop's PATH — and there is no `env` block when a key is saved, because the adapter reads the saved key itself. It used to write `"BILINC_API_KEY": "${BILINC_API_KEY}"`, which clients that do not expand variables passed through literally.

### Added

- `bilinc mcp install --client claude-code` prints a ready `claude mcp add --scope user bilinc -- ...` command. `--client claude-desktop` prints the config and where Claude Desktop keeps it.

## [2.3.0] — 2026-09-25

### Added

- One-click `bilinc login`: opens the browser, signs in with Google, GitHub, or email on bilinc.space, and saves an API key for this computer. It uses a loopback redirect to `127.0.0.1` with PKCE (RFC 8252, RFC 7636); the key travels only in an HTTPS response body, never in a URL.
- `bilinc login --device` for machines without a browser: approve a short code from any browser (RFC 8628).
- `--no-browser` prints the sign-in URL instead of opening a browser. `bilinc login --api-key` still saves a key directly for CI.

### Changed

- First-run guidance, `bilinc signup`, and the missing-key error point to `bilinc login` and the permanent free tier (free, no card required). The retired 7-day trial wording is gone.
- The saved CLI config is created owner-only (`0600`, directory `0700`) from the first write, instead of being chmod-ed after it.
- The activation campaign moves to `activation_2_3_0`.

### Internal runtime (source tree only, not in the wheel)

- Fixed cross-process belief staleness when several agents share one Bilinc database.

## [2.2.0] — 2026-08-11

### Added

- Added a deterministic, provenance-first, read-only Graph Doctor and projection preview for the internal StatePlane runtime.
- Added preview evidence for duplicate, stale, secret-like, and provenance integrity checks without graph backfill or mutation.

### Fixed

- Kept source-only runtime modules out of the public wheel while preserving the internal runtime source tree.
- Redacted password-less PostgreSQL database paths from health and stats output as well as credential-bearing DSNs.
- Verified the full release suite with package artifacts and PostgreSQL/pgvector integration enabled.

## [2.1.9] — 2026-08-06

### Changed

- Promoted conservative lexical inflection recall with exact-form precedence and a bounded event-time metadata surface.
- Current-state recall now collapses only a singular explicit state topic to its newest evidence while preserving multi-topic evidence and historical `include_stale` queries.
- Preserved the cloud-only public package boundary and synchronized the SDK, CLI, MCP server manifest, and activation campaign to 2.1.9.

## [2.1.8] — 2026-08-04

### Changed

- Hosted recall now defaults to the current valid state: expired, future-dated, and superseded entries are excluded from normal recall while audit callers can explicitly request stale history.
- Preserved memory-type scope across lexical, hybrid, and optional semantic candidate paths.
- Added neutral Cloud-runtime and retrieval regression coverage for the current-state contract.
- Corrected the public LongMemEval receipt to the frozen verified values: Hit@5 98.0% and NDCG@5 0.913.

## [2.1.7] — 2026-08-03

### Activation telemetry

- Align the CLI activation campaign with the 2.1.7 release.
- Identify SDK and CLI runtime calls with safe client/version headers.
- Mark `bilinc quicktest` commit and recall calls for hosted activation reporting.
- Clarify that email confirmation provisions the first hosted key for onboarding.

## [2.1.6] — 2026-07-30

### Added
- The Cloud MCP adapter and SDK now expose the full core memory lifecycle: `revise`, `forget`,
  `snapshot`, `diff`, and `rollback` join `commit_mem`, `recall`, and `status`. One API key, no local
  database configuration.
- `CloudClient.health()` for public service health, plus `revise()`, `forget()`, `create_snapshot()`,
  `list_snapshots()`, `snapshot()`, `diff()`, `rollback_preview()`, and `rollback()`.
- CLI gains `health`, `revise`, `forget`, `snapshot create|list`, `diff`, and
  `rollback preview|execute`.
- Typed SDK errors behind a canonical public error-code table, so a caller can branch on
  authenticate / upgrade / retry / resolve a conflict / fix input. All of them still subclass
  `BilincCloudError`.
- `commit` accepts the full provenance contract (`source`, `session_id`, `canonical`, `priority`,
  `ttl`) and returns an opaque entry version for optimistic concurrency.
- Writes accept an `idempotency_key`, so a retry replays the original result instead of applying
  twice.

### Changed
- **Breaking:** `CloudClient.status()` now returns authenticated workspace, plan, capability, limit,
  and usage information from `GET /api/cloud/status`. Service health moved to `CloudClient.health()`
  and the unchanged `GET /api/cloud/health`. Repoint uptime monitors at `health()`, or an expired
  entitlement will read as an outage.
- `forget` requires a reason on Cloud. It is written to the audit trail, and the deleted value is
  never returned.
- Rollback is two-stage: a free preview mints a short-lived confirmation token, and execute requires
  it plus an unchanged project state root.
- Read-only calls retry a bounded number of times on transport and 5xx failures. Writes stay
  single-shot and rely on server-side idempotency instead.

### Fixed
- Recall now accepts the documented limit of 100 end to end. The runtime capped at 50, so limits
  between 51 and 100 became opaque `503`s.
- Snapshot identifiers are collision resistant. They were derived from a float timestamp, so two
  snapshots taken in the same microsecond overwrote each other. Existing timestamp-named snapshots
  stay readable and correctly ordered.

## [2.1.5] — 2026-07-25

### Added
- Published package metadata now carries project URLs (homepage, documentation, repository, changelog, issues), so the PyPI page links back to the docs and source instead of standing alone.
- `server.json` describing the Cloud MCP adapter for the official MCP Registry, plus the `mcp-name` ownership marker in the package description.

### Changed
- No functional change to the SDK, CLI, or MCP adapter. This release exists to make the published package discoverable from the MCP Registry and from PyPI search.

## [2.1.4] — 2026-07-10

### Fixed
- Use a certifi-backed TLS context for Bilinc Cloud SDK/CLI requests so macOS Python installs with an empty OpenSSL CA path do not fail with `CERTIFICATE_VERIFY_FAILED`.

## [2.1.3] — 2026-06-01

### Changed
- Tightened the first-run activation path so `bilinc start` points users to the 7-day trial, hosted API key creation, `bilinc login`, and `bilinc quicktest`.
- Added tracked CLI signup/install URLs for measuring PyPI-to-Cloud activation without changing the Cloud entitlement gate.
- Updated README first-run copy to make a passing `bilinc quicktest` the first success milestone.

## [2.1.2] — 2026-05-29

### Added
- Added the CLI-led activation path: `bilinc start`, `bilinc login`, `bilinc quicktest`, `bilinc doctor`, and `bilinc mcp install`.
- Added local CLI config support so `bilinc login --api-key <key>` can store a hosted Cloud key without requiring repeated shell exports.
- Added `BILINC_BASE_URL` override support for mock, staging, and docs smoke verification.

### Changed
- Updated the public README to the cloud-only PyPI package surface and removed legacy local `StatePlane` quickstart framing.
- Kept the public package boundary cloud-only: CloudClient, CLI, and Cloud MCP adapter only.

## [2.1.1] — 2026-05-26

### Fixed
- Restored the public PyPI package to the intended cloud-only SDK, CLI, and MCP adapter surface after the accidental `2.1.0` packaging regression.
- Reconfirmed that public artifacts do not ship local `StatePlane`, storage, eval, observability, integration, local MCP server, adaptive, retrieval, security, or jobs internals.

### Notes
- `2.1.0` should be considered a bad public artifact for the cloud-only packaging model. Use `2.1.1` or newer.

## [2.1.0] — 2026-05-26

### Added
- Cognitive runtime primitives for agent turn lifecycle, workspace framing, and runtime handoff.
- Context assembler for prompt-safe memory packets with evidence references.
- Deterministic salience/writeback policy for deciding what should become durable memory.
- Framework-agnostic agent runtime adapter and LangGraph workspace adapter.
- MCP admin/debug workspace preview tools for inspecting assembled runtime state.
- Event ledger for memory operations with append-order hash chaining.
- Eval receipts anchored to event IDs and checkpoint roots.
- Project-isolated Cloud runtime sidecar foundation with service-token auth and snapshot endpoints.
- Repository `AGENTS.md` operating contract for future agent maintainers.

### Changed
- README and package metadata now frame Bilinc as a verifiable agent brain/runtime, not only a memory database.
- Server optional dependency now covers the internal Cloud sidecar path via FastAPI/Uvicorn.

### Security / Safety
- Recursive redaction coverage for secret-like payloads in event/eval surfaces.
- Cloud sidecar requires service-token auth and validates project UUID path segments.

### Caveats
- Hosted Cloud self-serve runtime and billing flow remain separate live-product surfaces; this package release provides the SDK/runtime foundation.

## [Unreleased] — 2026-05-17

### Added
- Evidence-aware recall package on `main`: opt-in retrieval capture/replay, structured attributed claims, read-only contradiction probes, named recall profiles, and conservative entity/backlink projection.
- Public-safe evidence documentation and refreshed LongMemEval competitive benchmark artifacts.

### Changed
- README architecture asset and benchmark framing refreshed to reflect the current `main` capability set.

## [1.2.5] — 2026-05-09

### Changed
- Switched the downloads badge from a pinned daily count to the Pepy all-time downloads badge (`downloads: 3k`) for both GitHub and PyPI rendering.

## [1.2.4] — 2026-05-09

### Changed
- Pinned the README downloads badge to the last observed PyPI downloads/day value because the dynamic Shields/PyPI downloads endpoint is intermittently upstream rate-limited.

## [1.2.3] — 2026-05-09

### Changed
- Refreshed PyPI long description from the current GitHub README.
- Updated README badges to use the refreshed GitHub/PyPI badge set and a non-rate-limited PyPI downloads/day badge.

## [1.2.2] — 2026-05-06

### Fixed
- Hardened audit trail appends against stale multi-process roots by reading the latest persisted root inside a SQLite `BEGIN IMMEDIATE` transaction.
- Added regression coverage for stale multi-instance audit writers sharing one SQLite database.
- MCP `diff` dispatcher now routes through structured argument validation instead of raising `KeyError` when optional timestamps are omitted on audit-backed planes.
- MCP status version now reads installed package metadata instead of returning a stale hardcoded version.

### Changed
- Version bumped to `1.2.2` for the Bilinc audit/MCP hardening release.

## [1.2.1] — 2026-04-17

### Changed
- PyPI package metadata license switched to `BUSL-1.1` (Business Source License 1.1) for distribution clarity.
- Package version bumped to `1.2.1` for the metadata-only release.

## [1.2.0] — 2026-04-17

### Added
- Phase 7 scheduler runtime completed with background jobs and start/stop integration for stdio and HTTP transports.
- New `src/bilinc/jobs/` layer for explicit background job definitions.
- Phase 8 MCP tool expansion:
  - `bilinc_recall_smart`
  - `bilinc_query_analysis`
  - `bilinc_event_segment`
  - `bilinc_summarize`
  - `bilinc_health`
  - `bilinc_benchmark`
  - `bilinc_export`
  - `bilinc_import`
- Full-phase snapshot regression test (`tests/test_phase_full_snapshot.py`) to validate Phase 1-8 behavior on a snapshot copy.

### Changed
- README badges and feature matrix updated for current CI/stars links and 20-tool MCP surface.
- Snapshot-based tests now support CI fallback seeding when local fixture DB is unavailable.

### Fixed
- CI failures caused by missing local snapshot fixture (`tests/fixtures/*.db`) on GitHub runners.

## [1.0.4] — 2026-04-10

### Fixed
- Hermes `commit_mem -> recall` contract now preserves metadata deterministically, including `canonical` and related metadata fields.
- `recall` response contract hardened: `entries[*].metadata` is always an object (falls back to `{}` when empty).
- `snapshot/diff/rollback` chain stabilized by fixing rollback restore path and legacy string-vs-dict audit payload mismatch.
- Rollback restore now validates audit payload schema before reconstructing state to prevent silent corruption.
- Invalid/legacy rollback payloads now return structured failures (`success=false`, stable `error` field) instead of runtime crashes.
- `bilinc hermes bootstrap` smoke flow fixed for async execution and aligned with Hermes integration contract checks.
- Hermes stdio launcher wiring corrected to use the supported MCP server v2 factory signature.
- PostgreSQL DSN exposure closed across health/status payloads via credential redaction.
- HTTP/observability contract hardened so secret-bearing configuration is never emitted in plain text.
- Persistence truthfulness fixed: backend write failures now surface deterministic `persistence_write_failed` errors instead of reporting success.
- `commit_mem` and `revise` now fail fast when durable backend save fails, preventing false-positive success + audit divergence.
- Init failure path hardened: secondary health/audit exceptions no longer mask the original root-cause error.
- SQLite lock handling improved with clearer structured CLI errors (`database_locked`, retryable) and retry-friendly messaging.
- SQLite backend now configures connection timeout + `PRAGMA busy_timeout` to reduce transient lock flakiness.
- CI workflow supply-chain hardening applied: GitHub Actions migrated from floating tags to pinned commit SHAs.
- `commit_sync` async-loop behavior corrected to avoid un-awaited coroutine warnings; full test suite now runs warning-free for this path.

### Added
- CLI failure envelope helper for deterministic JSON errors across `commit`/`recall`/`forget`/`status`/init paths.
- Regression tests for DSN redaction in health/status outputs.
- Regression tests for persistence write-failure contracts (`commit_mem` and `revise`).
- Regression tests for SQLite lock/error envelope behavior in CLI paths.

## [1.0.2] — 2026-04-10

### Added
- Hermes one-command bootstrap flow: `bilinc hermes bootstrap` and `bilinc hermes smoke`
- Standard Hermes stdio launcher (`bilinc.mcp_server.hermes_stdio`)
- Public Hermes documentation and integration contract
- Hermes-focused CI lane and end-to-end integration tests

### Changed
- MCP `commit_mem` now supports Hermes metadata contract: `source`, `session_id`, `canonical`, `priority`, `ttl`
- Recall ordering now prioritizes canonical and high-priority entries when canonical flag is set

## [1.0.1] — 2026-04-08

### Fixed
- `commit_mem` via MCP now persists AGM-backed writes to SQLite/PostgreSQL instead of only mutating in-process belief state
- `recall` now falls back to the persistent backend, so fresh server processes can still see previously committed memories
- `revise` and `forget` now keep backend state synchronized with AGM changes
- `verify` now checks persistent entries even when AGM state has not yet been hydrated

### Added
- Regression coverage for persistent MCP commit/recall/forget flows

### Added
- **Phase 4: MCP Server v2** — 12 tools (commit_mem, recall, forget, revise, status, verify, consolidate, snapshot, diff, rollback, query_graph, contradictions)
- **Phase 4: Rate Limiter** — Token bucket rate limiter with per-client tracking
- **Phase 5: Security Layer** — Input validation (key pattern, value size, path traversal protection, XSS sanitization, resource limits, MCP auth via hmac.compare_digest)
- **Phase 5: Observability** — Prometheus-compatible metrics, HealthCheck, latency tracing, uptime monitoring
- **Phase 5: Benchmark Suite** — Retrieval latency, verification accuracy, consolidation efficiency, AGM stress tests (1000 operations/sec)
- Documentation: Architecture, MCP Server Reference, Security Guide
- `commit_sync()` with automatic in-memory fallback for backend=None
- `recall_all_sync()` for synchronous working memory recall

### Changed
- `StatePlane` now includes `metrics` and `health` components by default
- `commit_sync()` enforces resource limits (max 16 working memory entries)
- AGM engine updated to use `key in beliefs` (BeliefState compatibility fix)
- Knowledge Graph uses `MemoryType.SEMANTIC` (removed deprecated `SYMBOLIC`)
- All core tests migrated from async to sync for reliability

### Fixed
- Async/sync mismatch in StatePlane tests
- Cross-tool path traversal false positives
- MemoryType.SYMBOLIC deprecation → SEMANTIC migration
- BeliefState.has_belief() compatibility fix
- Knowledge Graph node export in MCP responses

---

## [0.4.0a1] — 2026-04-07

### Added
- AGM Belief Revision Engine with Darwiche & Pearl postulates (DP1-DP4)
- Knowledge Graph (NetworkX-backed, entity/relation extraction)
- Multi-Agent Belief Sync (push/pull/merge, consensus, vector clocks)
- MCP Server v1 (5 tools: commit, recall, forget, explain, status)

### Changed
- `core/stateplane.py`: Phase 3 integrations (init_agm, init_knowledge_graph, commit_with_agm)

---

## [0.2.0a1] — 2026-04-05

### Added
- Phase 1: 5 brain-mimetic memory types (episodic, procedural, semantic, working, spatial)
- Phase 2: Z3 SMT Verification Gate
- Phase 2: Merkle Audit Trail
- Phase 2: State Diff / Rollback API
- ContextBudget RL
- Learnable Forgetting (Ebbinghaus decay curves)
- LangGraph Integration
- MCP Server v1 (5 tools)

---

## [0.1.1] — Initial PyPI Release

- Core StatePlane
- Basic commit/recall
- Simple working memory
- Cross-tool translation
