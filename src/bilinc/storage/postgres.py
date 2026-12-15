"""
PostgreSQL + pgvector storage backend.

Uses pgvector for semantic similarity search
and JSONB for structured metadata storage.

Schema:
- entries: id, key, memory_type, value (JSONB), source, session_id
- ccs_dimensions: JSONB (8-dim state)
- lifecycle: created_at, updated_at, last_accessed, valid_at, invalid_at, ttl
- verification: is_verified, verification_score
- importance/decay: importance, decay_rate, current_strength
- conflict: conflict_id, superseded_by
- vector embedding: embedding (vector(384))
"""
from __future__ import annotations
import asyncio
import json
import re
import time
import logging
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
try:
    import asyncpg
except ImportError:
    asyncpg = None
try:
    from pgvector.asyncpg import register_vector
except ImportError:
    register_vector = None
from bilinc.core.text_fold import fold_text
from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core import postgres_chain_lock
from bilinc.core.event_ledger import MemoryEvent, create_memory_event, event_from_dict
from bilinc.core.statements import STATEMENT_COLUMNS, Decision, Statement
from bilinc.observability.health import _redact_dsn
from bilinc.storage.backend import StorageBackend
from bilinc.core.trace import (
    PEPPER_CHECK_NAME,
    PEPPER_ENV,
    derive_trace_salt,
    pepper_fingerprint,
    pepper_verdict,
    trace_pepper,
)
from bilinc.storage.postgres_tenancy import TENANT_TABLES, quoted, search_path_setting, validate_schema_name
logger = logging.getLogger(__name__)

#: The pool-acquire bound in force for this task (None: wait as long as the pool takes); see `PostgresBackend.bounded_pool_waits`.
_POOL_WAIT: ContextVar[Optional[float]] = ContextVar("bilinc_pg_pool_wait", default=None)

# Full-text search document. It is built in Python from the decoded value,
# because ``value`` is stored as JSON text with ``\uXXXX`` escapes for every
# non-ASCII character: a tsvector computed in SQL would index ``u015fimci``
# instead of ``girişimci``. The metadata allowlist matches
# StatePlane.LEXICAL_RECALL_METADATA_FIELDS, so arbitrary metadata never
# becomes searchable by accident.
FTS_METADATA_FIELDS = (
    "source_timestamp",
    "source_date_time",
    "event_timestamp",
    "occurred_at",
    "timestamp",
)
FTS_DOCUMENT_MAX_CHARS = 65536
FTS_MAX_QUERY_TERMS = 64
FTS_BACKFILL_BATCH = 500
_FTS_TERM = re.compile(r"[^\W_]+", flags=re.UNICODE)


def _fts_strings(value: Any) -> Iterable[str]:
    if value is None:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item_key, item in value.items():
            yield str(item_key)
            yield from _fts_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _fts_strings(item)
    else:
        yield str(value)


def fts_document(key: str, value: Any, metadata: Optional[Dict[str, Any]]) -> str:
    """Plain text that the ``tsv`` column indexes: key, value and allowlisted metadata.

    Folded like every recall path (``bilinc.core.text_fold``): case, Turkish
    I variants and diacritics are ignored, so ``girisimci`` finds ``Girişimci``.
    """
    parts = [str(key or "")]
    parts.extend(_fts_strings(value))
    if isinstance(metadata, dict):
        for field in FTS_METADATA_FIELDS:
            item = metadata.get(field)
            if item is not None and not isinstance(item, (dict, list, tuple, set)):
                parts.append(str(item))
    return fold_text(" ".join(parts)[:FTS_DOCUMENT_MAX_CHARS])


def fts_or_query(query: str) -> str:
    """OR every distinct folded term, like the local FTS5 path; terms carry no tsquery syntax."""
    terms = list(dict.fromkeys(_FTS_TERM.findall(fold_text(query))))
    return " | ".join(terms[:FTS_MAX_QUERY_TERMS])


def _vector_literal(vector: Sequence[float]) -> str:
    """pgvector's text form; works whether or not the connection registered the codec."""
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


def _decode_json_text(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def orphan_entities_statement(prefix: str = "", *, count: bool = False) -> str:
    """SQL that deletes (or counts) entities no memory mentions any more, older than ``$1``.

    ``prefix`` is an already quoted ``"schema".`` for callers on a plain connection
    (``scripts/sweep_pg_orphan_entities.py``); the backend leaves it empty because its
    connections resolve names through the tenant schema.
    """
    where = (
        f"updated_at < $1 AND NOT EXISTS (SELECT 1 FROM {prefix}entity_mentions m WHERE m.entity_id = {prefix}entities.id)"
    )
    if count:
        return f"SELECT COUNT(*) FROM {prefix}entities WHERE {where}"
    return f"DELETE FROM {prefix}entities WHERE {where}"


#: The columns ``PostgresBackend._row_to_entry`` reads (everything except embedding, tsv, tsv_at, created_ts).
_ENTRY_COLUMNS = ", ".join((
    "id", "key", "memory_type", "value", "metadata", "ccs_dimensions", "source", "session_id",
    "created_at", "updated_at", "last_accessed", "access_count", "valid_at", "invalid_at", "ttl",
    "is_verified", "verification_score", "verification_method", "importance", "decay_rate",
    "current_strength", "conflict_id", "superseded_by",
))


class PostgresBackend(StorageBackend):
    # v3: the ``tsv`` text is folded (see fts_document); v2 rows are rebuilt once.
    SCHEMA_VERSION = 3
    # The full sweep keeps entities saved or relinked this recently (another writer may be linking them).
    ORPHAN_SWEEP_MIN_AGE_SECONDS = 3600.0

    def __init__(
        self,
        dsn: str = "postgresql://localhost/bilinc",
        vector_dim: int = 384,
        schema: Optional[str] = None,
    ):
        self.dsn = dsn
        self.vector_dim = vector_dim
        # With a schema, this backend serves exactly one tenant: every pooled
        # connection pins search_path to it (see postgres_tenancy).
        self.schema = validate_schema_name(schema) if schema is not None else None
        self.pool = None
        self._initialized = False
        #: Per-schema salt for trace key commitments, derived from the server pepper at init(); never stored,
        #: never returned by any API. None when no pepper is configured (trace digests then fail closed).
        self.trace_salt: Optional[bytes] = None
        #: True when the stored digests were made with another pepper than the current one (see `_check_trace_pepper`):
        #: the salt is then withheld (`trace_salt` stays None) so no trace row is written and no purge is attempted.
        self.trace_pepper_mismatch: bool = False
        #: `pepper_fingerprint` of the store's derived salt, so of pepper and schema (see `_check_trace_pepper`); None without a pepper.
        self._trace_fingerprint: Optional[str] = None

    async def _check_trace_pepper(self, conn) -> None:
        """Decide whether the current pepper and schema are the ones this store's trace data was made with; on a mismatch withhold the salt.

        A rotated or wrong `BILINC_TRACE_PEPPER` (or a store copied into another schema) gives another salt, so every
        stored digest would silently miss: a purge would find nothing and report success. The schema keeps a
        fingerprint of its derived salt (`pepper_fingerprint`, one `trace_meta` row, never the pepper or the salt) and
        compares it when a store opens; while digest rows exist one of them is recomputed as well. A schema with trace
        rows but no fingerprint cannot be verified and fails closed; a fresh one gets the fingerprint, and of several
        workers opening a fresh schema together the first one to insert decides (see `pepper_verdict`). On a mismatch
        the store is trace-unready: `trace_salt` is None (no rows are written, tombstones refuse) and
        `trace_pepper_mismatch` is True (a purge answers `trace_pepper_mismatch`).
        """
        self.trace_pepper_mismatch = False
        if self.trace_salt is None or self._trace_fingerprint is None:
            return
        stored = await conn.fetchval("SELECT value FROM trace_meta WHERE name = $1", PEPPER_CHECK_NAME)
        row_matches = await self._stored_digest_matches_salt(conn) if stored is not None else None
        has_rows = False
        if stored is None:
            has_rows = bool(
                await conn.fetchval("SELECT EXISTS (SELECT 1 FROM trace_events) OR EXISTS (SELECT 1 FROM trace_purged)")
            )
        ok, write = pepper_verdict(
            stored=stored, current=self._trace_fingerprint, row_matches=row_matches, has_rows=has_rows
        )
        if write:
            await conn.execute(
                "INSERT INTO trace_meta (name, value) VALUES ($1, $2) ON CONFLICT (name) DO NOTHING",
                PEPPER_CHECK_NAME,
                self._trace_fingerprint,
            )
            # Another worker may have written its own first: the stored value decides, whoever got there first.
            ok = await conn.fetchval("SELECT value FROM trace_meta WHERE name = $1", PEPPER_CHECK_NAME) == self._trace_fingerprint
        if not ok:
            self.trace_pepper_mismatch = True
            self.trace_salt = None
            logger.warning(
                "%s does not match this trace log (a rotated or wrong pepper, a store moved to another schema, or a "
                "store whose pepper cannot be verified): trace is disabled for this store until the original pepper "
                "is restored (scope %s)",
                PEPPER_ENV,
                self.schema or "public",
            )

    async def _stored_digest_matches_salt(self, conn) -> Optional[bool]:
        """Whether one stored key digest recomputes from its name under the current salt; None when no row can tell."""
        from bilinc.core.trace import stored_digest_matches_salt

        columns = "payload::text AS payload, key_digest, result_key_digests"
        record = await conn.fetchrow(f"SELECT {columns} FROM trace_events WHERE key_digest IS NOT NULL LIMIT 1")
        if record is None:
            record = await conn.fetchrow(f"SELECT {columns} FROM trace_events WHERE result_key_digests IS NOT NULL LIMIT 1")
        if record is None:
            return None
        results = list(record["result_key_digests"]) if record["result_key_digests"] is not None else None
        return stored_digest_matches_salt(json.loads(record["payload"] or "{}"), record["key_digest"], results, self.trace_salt)

    def _derive_trace_salt(self) -> None:
        pepper = trace_pepper()
        self.trace_salt = derive_trace_salt(pepper, self.schema or "public") if pepper else None
        self._trace_fingerprint = pepper_fingerprint(self.trace_salt) if self.trace_salt else None
        if pepper is None:
            logger.warning("%s is not set or invalid: trace rows will not be written and purges are refused", PEPPER_ENV)

    async def init(self) -> None:
        """Open the pool, create or migrate the schema and check the pepper.

        A failed or cancelled open (a held migration lock timing out included) leaves nothing behind: the pool it
        created is terminated and the backend stays uninitialised, so a caller that caches planes never caches one
        that is half open.
        """
        try:
            await self._init()
        except BaseException:
            pool, self.pool = self.pool, None
            self._initialized = False
            if pool is not None:
                try:
                    pool.terminate()
                except Exception as error:
                    logger.warning("Terminating the pool of a failed open raised %s", type(error).__name__)
            raise

    async def _init(self) -> None:
        if asyncpg is None:
            raise ImportError("asyncpg is required for PostgreSQL backend: pip install asyncpg")
        self._derive_trace_salt()
        if self.schema:
            # The schema must exist before any pooled connection pins its
            # search_path to it; otherwise tables would silently land in public.
            bootstrap = await asyncpg.connect(dsn=self.dsn)
            try:
                await bootstrap.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
                await bootstrap.execute(f"CREATE SCHEMA IF NOT EXISTS {quoted(self.schema)}")
            finally:
                await bootstrap.close()
            # Small, self-draining pool: one per active project, not ten.
            self.pool = await asyncpg.create_pool(
                dsn=self.dsn,
                min_size=0,
                max_size=5,
                max_inactive_connection_lifetime=60.0,
                server_settings={"search_path": search_path_setting(self.schema)},
            )
        else:
            self.pool = await asyncpg.create_pool(dsn=self.dsn, max_size=10)
        async with self.pool.acquire() as conn:
            if self.schema and await conn.fetchval("SELECT current_schema()") != self.schema:
                raise RuntimeError("tenant_schema_not_active")
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            if register_vector:
                try:
                    await register_vector(conn)
                except Exception:
                    pass
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_version (
                    version INTEGER PRIMARY KEY,
                    applied_at DOUBLE PRECISION NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bilinc_entries (
                    id TEXT PRIMARY KEY,
                    key TEXT UNIQUE NOT NULL,
                    memory_type TEXT NOT NULL DEFAULT 'episodic',
                    value TEXT,
                    metadata JSONB DEFAULT '{}',
                    ccs_dimensions JSONB DEFAULT '{}',
                    source TEXT DEFAULT '',
                    session_id TEXT DEFAULT '',
                    created_at DOUBLE PRECISION DEFAULT EXTRACT(EPOCH FROM NOW()),
                    updated_at DOUBLE PRECISION DEFAULT EXTRACT(EPOCH FROM NOW()),
                    last_accessed DOUBLE PRECISION DEFAULT 0,
                    access_count INT DEFAULT 0,
                    valid_at DOUBLE PRECISION,
                    invalid_at DOUBLE PRECISION,
                    ttl DOUBLE PRECISION,
                    is_verified BOOLEAN DEFAULT false,
                    verification_score DOUBLE PRECISION DEFAULT 0,
                    verification_method TEXT DEFAULT '',
                    importance DOUBLE PRECISION DEFAULT 1.0,
                    decay_rate DOUBLE PRECISION DEFAULT 0.01,
                    current_strength DOUBLE PRECISION DEFAULT 1.0,
                    conflict_id TEXT,
                    superseded_by TEXT,
                    embedding vector(384),
                    created_ts TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_bilinc_key ON bilinc_entries(key);
                CREATE INDEX IF NOT EXISTS idx_bilinc_type ON bilinc_entries(memory_type);
                CREATE INDEX IF NOT EXISTS idx_bilinc_strength ON bilinc_entries(current_strength);
                CREATE INDEX IF NOT EXISTS idx_bilinc_updated_at ON bilinc_entries(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bilinc_verified ON bilinc_entries(is_verified) WHERE is_verified = true;
                CREATE INDEX IF NOT EXISTS idx_bilinc_embedding ON bilinc_entries USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);
                CREATE INDEX IF NOT EXISTS idx_bilinc_gin_metadata ON bilinc_entries USING GIN (metadata);
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS eval_candidates (
                    id BIGSERIAL PRIMARY KEY,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    tool_name TEXT NOT NULL,
                    query TEXT NOT NULL,
                    retrieved_keys JSONB NOT NULL DEFAULT '[]',
                    retrieved_scores JSONB NOT NULL DEFAULT '[]',
                    memory_types JSONB NOT NULL DEFAULT '[]',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    detail JSONB NOT NULL DEFAULT '{}',
                    created_at DOUBLE PRECISION NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_eval_candidates_created_at ON eval_candidates(created_at);
                CREATE INDEX IF NOT EXISTS idx_eval_candidates_tool ON eval_candidates(tool_name);
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bilinc_claims (
                    id TEXT PRIMARY KEY,
                    memory_key TEXT NOT NULL,
                    holder TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    claim TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    confidence DOUBLE PRECISION NOT NULL DEFAULT 0.5,
                    valid_at DOUBLE PRECISION,
                    invalid_at DOUBLE PRECISION,
                    source TEXT DEFAULT '',
                    provenance_id TEXT DEFAULT '',
                    active BOOLEAN NOT NULL DEFAULT true,
                    superseded_by TEXT,
                    metadata JSONB DEFAULT '{}',
                    created_at DOUBLE PRECISION NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bilinc_claims_memory_key ON bilinc_claims(memory_key);
                CREATE INDEX IF NOT EXISTS idx_bilinc_claims_holder_active ON bilinc_claims(holder, active);
                CREATE INDEX IF NOT EXISTS idx_bilinc_claims_subject_active ON bilinc_claims(subject, active);
                CREATE INDEX IF NOT EXISTS idx_bilinc_claims_kind_active ON bilinc_claims(kind, active);
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS entities (
                    id TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL DEFAULT 'unknown',
                    aliases JSONB NOT NULL DEFAULT '[]',
                    metadata JSONB NOT NULL DEFAULT '{}',
                    created_at DOUBLE PRECISION NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_entities_canonical_name ON entities(canonical_name);
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS entity_mentions (
                    id TEXT PRIMARY KEY,
                    entity_id TEXT NOT NULL,
                    memory_key TEXT NOT NULL,
                    mention_text TEXT NOT NULL,
                    source TEXT DEFAULT '',
                    confidence DOUBLE PRECISION NOT NULL DEFAULT 0.5,
                    created_at DOUBLE PRECISION NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_entity_mentions_entity_id ON entity_mentions(entity_id);
                CREATE INDEX IF NOT EXISTS idx_entity_mentions_memory_key ON entity_mentions(memory_key);
            """)
            # Persisted memory vectors (see bilinc.embeddings). The column has no
            # fixed dimension so the model can change; ``dim`` keeps rows of one
            # model comparable. ``updated_at`` is the entry's ``updated_at`` the
            # vectors were built from (like ``tsv_at``): any other value, newer
            # or older (a rollback), means they must be checked again. Only the
            # hosted indexer writes it.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_embeddings (
                    memory_key TEXT NOT NULL,
                    model TEXT NOT NULL,
                    chunk INTEGER NOT NULL,
                    text_sha TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vector vector NOT NULL,
                    updated_at DOUBLE PRECISION,
                    PRIMARY KEY (memory_key, model, chunk)
                );
                CREATE INDEX IF NOT EXISTS idx_memory_embeddings_model ON memory_embeddings(model);
            """)
            # Tables from an early build declared it NOT NULL. Altering takes an
            # exclusive lock, so only when needed (concurrent inits would deadlock).
            if await conn.fetchval(
                "SELECT is_nullable = 'NO' FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'memory_embeddings' "
                "AND column_name = 'updated_at'"
            ):
                await conn.execute("ALTER TABLE memory_embeddings ALTER COLUMN updated_at DROP NOT NULL")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS memory_events (
                    id TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL,
                    specversion TEXT NOT NULL,
                    type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    time DOUBLE PRECISION NOT NULL,
                    operation TEXT NOT NULL,
                    memory_key TEXT,
                    memory_type TEXT,
                    project_id TEXT,
                    org_id TEXT,
                    actor_type TEXT NOT NULL DEFAULT 'unknown',
                    actor_id_hash TEXT,
                    request_id TEXT,
                    before_hash TEXT,
                    after_hash TEXT,
                    payload_ref TEXT,
                    payload_json JSONB NOT NULL DEFAULT '{}',
                    audit_log_id BIGINT,
                    prev_event_hash TEXT,
                    event_hash TEXT NOT NULL,
                    checkpoint_root TEXT,
                    datacontenttype TEXT NOT NULL DEFAULT 'application/json'
                );
                CREATE INDEX IF NOT EXISTS idx_memory_events_operation ON memory_events(operation);
                CREATE INDEX IF NOT EXISTS idx_memory_events_memory_key ON memory_events(memory_key);
                CREATE INDEX IF NOT EXISTS idx_memory_events_time ON memory_events(time);
            """)
            # Append-only trace log (spec 5.1): inserts, reads and the sealed_by stamp; nothing else.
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
                    prompt_id TEXT,
                    tool_use_id TEXT,
                    ref_id TEXT,
                    payload JSONB NOT NULL DEFAULT '{}',
                    sealed_by TEXT,
                    event_hash TEXT NOT NULL,
                    key_digest TEXT,
                    result_key_digests TEXT[]
                );
                CREATE INDEX IF NOT EXISTS idx_trace_events_prompt ON trace_events(session_id, prompt_id, at);
                CREATE INDEX IF NOT EXISTS idx_trace_events_ref ON trace_events(ref_id);
                CREATE INDEX IF NOT EXISTS idx_trace_events_kind_at ON trace_events(kind, at);
                CREATE INDEX IF NOT EXISTS idx_trace_events_unsealed ON trace_events(at, id) WHERE sealed_by IS NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_trace_events_idem
                    ON trace_events(session_id, tool_use_id, kind) WHERE tool_use_id IS NOT NULL;
                -- Purge tombstoning finds the rows naming a key by its keyed digest, without scanning the table
                -- and without the name: write rows by key_digest, recall rows by containment in
                -- result_key_digests (aligned with payload->'results'). Neither column is part of event_hash.
                CREATE INDEX IF NOT EXISTS idx_trace_events_sealed_by
                    ON trace_events(sealed_by) WHERE sealed_by IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_trace_events_key_digest
                    ON trace_events(key_digest) WHERE key_digest IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_trace_events_result_key_digests
                    ON trace_events USING GIN (result_key_digests);
            """)
            # Keys purged from the trace log, by keyed digest only (spec 12): every worker's writer and every seal
            # checks it, so no key name has to be remembered in memory. A row stays once a purge has happened (it is
            # only removed to undo a mark whose purge failed with the key alive); `rewritten_at` is stamped when the
            # key is written again (NULL while the purge is the last word); `committed_at` is stamped once the purge's
            # removal and history purge have succeeded (NULL = pending: the row only hides names, no stored row is
            # rewritten for it); `cleaned_at` is stamped once the tombstone of the rows written before the purge has
            # finished (NULL until then).
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS trace_purged (
                    digest TEXT PRIMARY KEY,
                    purged_at DOUBLE PRECISION NOT NULL,
                    rewritten_at DOUBLE PRECISION,
                    cleaned_at DOUBLE PRECISION,
                    committed_at DOUBLE PRECISION
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trace_purged_pending ON trace_purged(purged_at) "
                "WHERE cleaned_at IS NULL AND committed_at IS NOT NULL"
            )
            # The pepper fingerprint (never the pepper or a salt): see `_check_trace_pepper`.
            await conn.execute("CREATE TABLE IF NOT EXISTS trace_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            # Idempotent cloud writes (contract v2): one claim row per request id, inserted right before the write's first
            # store write. `result` stays NULL until the write has completed; a key purge sets `memory_key` and `result`
            # of that key's rows to NULL. Rows are never deleted.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS write_requests (
                    request_id TEXT PRIMARY KEY,
                    route TEXT NOT NULL,
                    memory_key TEXT,
                    result JSONB,
                    claimed_at DOUBLE PRECISION NOT NULL,
                    completed_at DOUBLE PRECISION
                )
            """)
            # What memories say about one attribute of one subject (core/statements.py), and people's answers about it.
            # `live`: the memory's present version says it. No status is stored: which value is current is worked out on
            # read. A decision keeps ids only, and outlives a forget so that a rollback brings an approval back; a purge
            # deletes it.
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS statements (
                    id TEXT PRIMARY KEY,
                    slot TEXT NOT NULL,
                    memory_key TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    attribute TEXT NOT NULL,
                    value TEXT NOT NULL,
                    observed_at DOUBLE PRECISION NOT NULL,
                    written_at DOUBLE PRECISION NOT NULL,
                    source TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    live BOOLEAN NOT NULL,
                    seen_at DOUBLE PRECISION NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_statements_slot ON statements(slot);
                CREATE INDEX IF NOT EXISTS idx_statements_memory_key ON statements(memory_key);
                CREATE TABLE IF NOT EXISTS statement_decisions (
                    id BIGSERIAL PRIMARY KEY,
                    statement_id TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    memory_key TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    actor_id_hash TEXT NOT NULL,
                    at DOUBLE PRECISION NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_statement_decisions_slot ON statement_decisions(slot);
                CREATE INDEX IF NOT EXISTS idx_statement_decisions_memory_key ON statement_decisions(memory_key);
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id BIGSERIAL PRIMARY KEY,
                    timestamp DOUBLE PRECISION NOT NULL,
                    op_type TEXT NOT NULL,
                    key TEXT NOT NULL,
                    before_value TEXT,
                    after_value TEXT,
                    data_hash TEXT NOT NULL,
                    prev_root TEXT NOT NULL,
                    root_hash TEXT NOT NULL,
                    metadata JSONB NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_audit_log_key ON audit_log(key);
                CREATE INDEX IF NOT EXISTS idx_audit_log_timestamp ON audit_log(timestamp);
                CREATE INDEX IF NOT EXISTS idx_audit_log_op ON audit_log(op_type);
            """)
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_bilinc_entries_fts
                ON bilinc_entries
                USING GIN (to_tsvector('simple',
                    COALESCE(key, '') || ' ' ||
                    COALESCE(value::text, '') || ' ' ||
                    COALESCE(metadata::text, '')
                ))
            """)
            # Schema v2: an app-maintained tsvector. Nullable columns without a
            # default are catalog-only changes, so existing tenants are not
            # rewritten. ``tsv_at`` records the ``updated_at`` that ``tsv`` was
            # built from: a row saved by an older runtime (after a rollback)
            # has a newer ``updated_at`` and is rebuilt by the backfill.
            await conn.execute("""
                ALTER TABLE bilinc_entries ADD COLUMN IF NOT EXISTS tsv tsvector;
                ALTER TABLE bilinc_entries ADD COLUMN IF NOT EXISTS tsv_at DOUBLE PRECISION;
                CREATE INDEX IF NOT EXISTS idx_bilinc_tsv ON bilinc_entries USING GIN (tsv);
            """)
            # One process migrates a tenant at a time (prewarm and live traffic
            # can open the same schema together); the others wait here and then
            # find the version already recorded. A session lock, so backfill
            # batches still commit one by one and saves are not blocked.
            lock = "SELECT {}(hashtext('bilinc_schema_migration:' || current_schema()))"
            # Bounded like the project mutation lock: a migration another process holds for longer than the bound fails
            # this open (the retryable `audit_store_unavailable`; `init` leaves nothing behind) instead of waiting for ever.
            await conn.execute("SELECT set_config('lock_timeout', $1, false)", postgres_chain_lock.SCHEMA_MIGRATION_LOCK_TIMEOUT)
            try:
                await conn.execute(lock.format("pg_advisory_lock"))
            except asyncpg.exceptions.LockNotAvailableError as error:
                raise ValueError("audit_store_unavailable") from error
            await conn.execute("RESET lock_timeout")  # the backfill below runs under the lock, not under its bound
            try:
                current = await conn.fetchrow("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1")
                if current is not None and current["version"] < 3:
                    # Built from unfolded text before v3: let the backfill rebuild them.
                    await conn.execute("UPDATE bilinc_entries SET tsv_at = NULL WHERE tsv IS NOT NULL")
                await self._backfill_fts(conn)
                if current is None or current["version"] < self.SCHEMA_VERSION:
                    await conn.execute(
                        "INSERT INTO schema_version (version, applied_at) VALUES ($1, $2) "
                        "ON CONFLICT (version) DO NOTHING",
                        self.SCHEMA_VERSION,
                        time.time(),
                    )
            finally:
                try:
                    await conn.execute(lock.format("pg_advisory_unlock"))
                except Exception:
                    pass  # the pool's reset query releases it; keep the first error
            await self._check_trace_pepper(conn)
            if self.schema:
                # Fail closed: every table must resolve inside the tenant schema,
                # so no query can fall through to a shared table in public.
                present = {
                    row["table_name"]
                    for row in await conn.fetch(
                        "SELECT table_name FROM information_schema.tables WHERE table_schema = $1",
                        self.schema,
                    )
                }
                missing = [table for table in TENANT_TABLES if table not in present]
                if missing:
                    raise RuntimeError("tenant_schema_incomplete:" + ",".join(missing))
        self._initialized = True
        logger.info("PostgreSQL backend initialized with pgvector")

    async def append_memory_event(
        self,
        *,
        operation: str,
        subject: str,
        source: str = "bilinc.core.stateplane",
        memory_key: Optional[str] = None,
        memory_type: Optional[str] = None,
        payload_json: Optional[dict] = None,
        before_value=None,
        after_value=None,
        project_id: Optional[str] = None,
        org_id: Optional[str] = None,
        actor_type: str = "unknown",
        actor_id: Optional[str] = None,
        request_id: Optional[str] = None,
        payload_ref: Optional[str] = None,
        audit_log_id: Optional[int] = None,
        checkpoint_root: Optional[str] = None,
    ) -> MemoryEvent:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(postgres_chain_lock.lock_timeout_sql())
                await conn.execute(postgres_chain_lock.lock_sql("memory_events"))
                previous = await conn.fetchrow(
                    "SELECT event_hash, time FROM memory_events ORDER BY time DESC, id DESC LIMIT 1"
                )
                # The head is the row with the greatest time, so every new event must be later than it,
                # whatever this writer's clock says (a second writer's clock can differ, or step back).
                created_at = max(time.time(), previous["time"] + 1e-6) if previous else None
                event = create_memory_event(
                    operation=operation,
                    subject=subject,
                    source=source,
                    memory_key=memory_key,
                    memory_type=memory_type,
                    payload_json=payload_json,
                    before_value=before_value,
                    after_value=after_value,
                    project_id=project_id,
                    org_id=org_id,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    request_id=request_id,
                    payload_ref=payload_ref,
                    audit_log_id=audit_log_id,
                    prev_event_hash=previous["event_hash"] if previous else None,
                    checkpoint_root=checkpoint_root,
                    created_at=created_at,
                )
                await conn.execute(
                    """
                    INSERT INTO memory_events (
                        id, schema_version, specversion, type, source, subject, time,
                        operation, memory_key, memory_type, project_id, org_id,
                        actor_type, actor_id_hash, request_id, before_hash, after_hash,
                        payload_ref, payload_json, audit_log_id, prev_event_hash,
                        event_hash, checkpoint_root, datacontenttype
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                              $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $23, $24)
                    """,
                    event.id, event.schema_version, event.specversion, event.type,
                    event.source, event.subject, event.time, event.operation,
                    event.memory_key, event.memory_type, event.project_id, event.org_id,
                    event.actor_type, event.actor_id_hash, event.request_id,
                    event.before_hash, event.after_hash, event.payload_ref,
                    json.dumps(event.payload_json or {}), event.audit_log_id,
                    event.prev_event_hash, event.event_hash, event.checkpoint_root,
                    event.datacontenttype,
                )
                return event

    async def list_memory_events(
        self,
        *,
        operation: Optional[str] = None,
        memory_key: Optional[str] = None,
        ids: Optional[List[str]] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
    ) -> List[MemoryEvent]:
        if not self._initialized:
            await self.init()
        clauses: list[str] = []
        params: list[Any] = []
        if operation is not None:
            params.append(operation)
            clauses.append(f"operation = ${len(params)}")
        if memory_key is not None:
            params.append(memory_key)
            clauses.append(f"memory_key = ${len(params)}")
        if ids is not None:
            values = [str(item) for item in ids]
            if not values:
                return []
            params.append(values)
            clauses.append(f"id = ANY(${len(params)}::text[])")
        sql = "SELECT * FROM memory_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY time DESC, id DESC" if newest_first else " ORDER BY time ASC, id ASC"
        if limit is not None:
            params.append(int(limit))
            sql += f" LIMIT ${len(params)}"
        rows = await self.pool.fetch(sql, *params)
        events = []
        for row in rows:
            payload = row["payload_json"]
            if isinstance(payload, str):
                payload = json.loads(payload or "{}")
            events.append(event_from_dict({
                "id": row["id"], "schema_version": row["schema_version"],
                "specversion": row["specversion"], "type": row["type"],
                "source": row["source"], "subject": row["subject"],
                "time": row["time"], "operation": row["operation"],
                "memory_key": row["memory_key"], "memory_type": row["memory_type"],
                "project_id": row["project_id"], "org_id": row["org_id"],
                "actor_type": row["actor_type"], "actor_id_hash": row["actor_id_hash"],
                "request_id": row["request_id"], "before_hash": row["before_hash"],
                "after_hash": row["after_hash"], "payload_ref": row["payload_ref"],
                "payload_json": payload or {}, "audit_log_id": row["audit_log_id"],
                "prev_event_hash": row["prev_event_hash"], "event_hash": row["event_hash"],
                "checkpoint_root": row["checkpoint_root"],
                "datacontenttype": row["datacontenttype"],
            }))
        if ids is not None:
            order = {str(event_id): index for index, event_id in enumerate(ids)}
            events.sort(key=lambda event: order.get(event.id, len(order)))
        return events

    async def save_entity(self, entity) -> bool:
        from bilinc.core.entities import Entity
        if not isinstance(entity, Entity):
            raise TypeError("entity must be Entity")
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO entities (
                    id, canonical_name, entity_type, aliases, metadata, created_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT(id) DO UPDATE SET
                    canonical_name=EXCLUDED.canonical_name,
                    entity_type=EXCLUDED.entity_type,
                    aliases=EXCLUDED.aliases,
                    metadata=EXCLUDED.metadata,
                    updated_at=EXCLUDED.updated_at
                """,
                entity.id,
                entity.canonical_name,
                entity.entity_type,
                json.dumps(entity.aliases or []),
                json.dumps(entity.metadata or {}),
                entity.created_at,
                entity.updated_at,
            )
        return True

    async def add_entity_alias(self, entity_id: str, alias: str) -> bool:
        entity = await self.find_entity_by_id(entity_id)
        if entity is None:
            return False
        if alias not in entity.aliases:
            entity.aliases.append(alias)
        return await self.save_entity(entity)

    async def save_entity_mention(self, mention) -> bool:
        from bilinc.core.entities import EntityMention
        if not isinstance(mention, EntityMention):
            raise TypeError("mention must be EntityMention")
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                previous = await conn.fetchval("SELECT entity_id FROM entity_mentions WHERE id=$1", mention.id)
                await conn.execute(
                    """
                    INSERT INTO entity_mentions (
                        id, entity_id, memory_key, mention_text, source, confidence, created_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT(id) DO UPDATE SET
                        entity_id=EXCLUDED.entity_id,
                        memory_key=EXCLUDED.memory_key,
                        mention_text=EXCLUDED.mention_text,
                        source=EXCLUDED.source,
                        confidence=EXCLUDED.confidence
                    """,
                    mention.id,
                    mention.entity_id,
                    mention.memory_key,
                    mention.mention_text,
                    mention.source,
                    mention.confidence,
                    mention.created_at,
                )
                if previous is not None and previous != mention.entity_id:
                    # the mention moved; its old entity may be orphaned
                    await self._prune_orphans(conn, [previous])
        return True

    async def find_entity_by_id(self, entity_id: str):
        if not self._initialized:
            await self.init()
        row = await self.pool.fetchrow("SELECT * FROM entities WHERE id=$1", entity_id)
        return self._row_to_entity(row) if row else None

    async def find_entity(self, name: str):
        if not self._initialized:
            await self.init()
        normalized = " ".join(str(name).strip().lower().split())
        rows = await self.pool.fetch("SELECT * FROM entities ORDER BY created_at ASC")
        for row in rows:
            entity = self._row_to_entity(row)
            names = [entity.canonical_name, *(entity.aliases or [])]
            if any(" ".join(str(candidate).strip().lower().split()) == normalized for candidate in names):
                return entity
        return None

    async def list_entity_mentions(
        self,
        entity_id: str | None = None,
        memory_key: str | None = None,
        limit: int = 100,
    ):
        if not self._initialized:
            await self.init()
        clauses = []
        params: list[Any] = []
        if entity_id is not None:
            params.append(entity_id)
            clauses.append(f"entity_id = ${len(params)}")
        if memory_key is not None:
            params.append(memory_key)
            clauses.append(f"memory_key = ${len(params)}")
        params.append(int(limit))
        sql = "SELECT * FROM entity_mentions"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += f" ORDER BY created_at DESC LIMIT ${len(params)}"
        rows = await self.pool.fetch(sql, *params)
        return [self._row_to_entity_mention(row) for row in rows]

    async def list_memories_for_entity(self, name: str, limit: int = 100) -> list[str]:
        entity = await self.find_entity(name)
        if entity is None:
            return []
        rows = await self.pool.fetch(
            "SELECT memory_key FROM entity_mentions WHERE entity_id=$1 GROUP BY memory_key ORDER BY MAX(created_at) DESC LIMIT $2",
            entity.id,
            int(limit),
        )
        return [row["memory_key"] for row in rows]

    async def delete_entity_mentions_for_memory_key(self, memory_key: str, prune: bool = True) -> int:
        """Delete a memory's mentions; ``prune=False`` leaves orphaned entities for the caller.

        With ``prune=False`` the entities lose their last mention while the caller
        re-adds it, so they are marked as just updated: the age-guarded full sweep
        leaves them alone in the meantime. The lookup, the delete and the prune (or
        the mark) run in one transaction.
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                touched = await self._entity_ids(conn, memory_key)
                result = await conn.execute("DELETE FROM entity_mentions WHERE memory_key=$1", memory_key)
                if prune:
                    await self._prune_orphans(conn, touched)
                elif touched:
                    await conn.execute(
                        "UPDATE entities SET updated_at=$2 WHERE id = ANY($1::text[])",
                        touched,
                        time.time(),
                    )
        return int(result.split()[-1])

    async def entity_ids_for_memory_key(self, memory_key: str) -> list:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            return await self._entity_ids(conn, memory_key)

    async def prune_orphan_entities(self, entity_ids) -> int:
        """Delete those of ``entity_ids`` that no longer have any mention."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            return await self._prune_orphans(conn, list(entity_ids))

    async def sweep_orphan_entities(self, older_than: Optional[float] = None, dry_run: bool = False) -> int:
        """Maintenance: delete every entity with no mentions (one full scan), or count them with ``dry_run``.

        Entities saved or relinked within ``older_than`` seconds (default
        ORPHAN_SWEEP_MIN_AGE_SECONDS) are kept, since a writer may be about to link them.
        Never called from ``init``: sweeping existing tenants is an explicit, owner-run step.
        """
        if not self._initialized:
            await self.init()
        age = self.ORPHAN_SWEEP_MIN_AGE_SECONDS if older_than is None else older_than
        cutoff = time.time() - age
        async with self.pool.acquire() as conn:
            if dry_run:
                return int(await conn.fetchval(orphan_entities_statement(count=True), cutoff))
            result = await conn.execute(orphan_entities_statement(), cutoff)
        return int(result.split()[-1])

    @staticmethod
    async def _entity_ids(conn, memory_key: str) -> list:
        rows = await conn.fetch("SELECT DISTINCT entity_id FROM entity_mentions WHERE memory_key=$1", memory_key)
        return [row["entity_id"] for row in rows]

    @staticmethod
    async def _prune_orphans(conn, entity_ids) -> int:
        """Delete the given entities that have no mention left.

        No recency guard: a write prunes right after it saved its own mentions, and the hosted
        runtime serializes mutations per project, which is what keeps a concurrent writer from
        having its fresh entity pruned before its mention exists. A second worker process is
        outside that guarantee (as for the audit chain head).
        """
        ids = list(dict.fromkeys(entity_ids))
        if not ids:
            return 0
        result = await conn.execute(
            "DELETE FROM entities WHERE id = ANY($1::text[]) "
            "AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = entities.id)",
            ids,
        )
        return int(result.split()[-1])

    async def purge_eval_candidates(self, memory_key: str) -> int:
        """Delete the capture rows that name ``memory_key`` (as a retrieved key, the query or ``detail.key``).

        The stored form of a key is ``scrub_query(key)``, so both spellings are matched. A row whose
        query only quotes a purged value, without naming the key, is not found (documented limit).
        There is no index on these columns, so this scans the capture table; purges are rare.
        """
        from bilinc.eval.capture import scrub_query

        if not self._initialized:
            await self.init()
        scrubbed = scrub_query(memory_key)
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM eval_candidates
                WHERE retrieved_keys @> to_jsonb($1::text) OR retrieved_keys @> to_jsonb($2::text)
                   OR query IN ($1, $2) OR detail->>'key' IN ($1, $2)
                """,
                memory_key,
                scrubbed,
            )
        return int(result.split()[-1])

    def _row_to_entity(self, row):
        from bilinc.core.entities import Entity
        if row is None:
            return None
        aliases = row["aliases"]
        metadata = row["metadata"]
        if isinstance(aliases, str):
            aliases = json.loads(aliases or "[]")
        if isinstance(metadata, str):
            metadata = json.loads(metadata or "{}")
        return Entity.from_dict({
            "id": row["id"],
            "canonical_name": row["canonical_name"],
            "entity_type": row["entity_type"],
            "aliases": aliases or [],
            "metadata": metadata or {},
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })

    def _row_to_entity_mention(self, row):
        from bilinc.core.entities import EntityMention
        return EntityMention.from_dict({
            "id": row["id"],
            "entity_id": row["entity_id"],
            "memory_key": row["memory_key"],
            "mention_text": row["mention_text"],
            "source": row["source"],
            "confidence": row["confidence"],
            "created_at": row["created_at"],
        })

    async def _backfill_fts(self, conn) -> int:
        """Build ``tsv`` for rows without a current one (pre-v2 or saved by an older runtime), in batches."""
        started = time.perf_counter()
        filled = 0
        while True:
            rows = await conn.fetch(
                "SELECT key, value, metadata, updated_at FROM bilinc_entries "
                "WHERE tsv IS NULL OR tsv_at IS DISTINCT FROM updated_at LIMIT $1",
                FTS_BACKFILL_BATCH,
            )
            if not rows:
                break
            await conn.executemany(
                # A save that lands after the SELECT keeps its own, newer vector.
                "UPDATE bilinc_entries SET tsv = to_tsvector('simple', $2), tsv_at = $3 "
                "WHERE key = $1 AND updated_at IS NOT DISTINCT FROM $3",
                [
                    (
                        row["key"],
                        fts_document(row["key"], _decode_json_text(row["value"]), _decode_json_text(row["metadata"])),
                        row["updated_at"],
                    )
                    for row in rows
                ],
            )
            filled += len(rows)
        if filled:
            logger.info(
                "Backfilled full-text search for %d entries in %s (%.0f ms)",
                filled,
                self.schema or "public",
                (time.perf_counter() - started) * 1000,
            )
        return filled

    def fts_rebuild(self):
        """PostgreSQL keeps ``tsv`` current on every save; rebuild is a no-op."""
        return True

    async def fts_search(self, query: str, limit: int = 10, allowed_keys: Optional[Iterable[str]] = None):
        """Rank entries by full-text match, best first: ``[(id, key, rank), ...]``."""
        if not self._initialized:
            await self.init()
        tsquery = fts_or_query(query)
        if not tsquery:
            return []
        sql = (
            "SELECT id, key, ts_rank(tsv, q) AS rank "
            "FROM bilinc_entries, to_tsquery('simple', $1) AS q WHERE tsv @@ q"
        )
        params: list[Any] = [tsquery, int(limit)]
        if allowed_keys is not None:
            sql += " AND key = ANY($3::text[])"
            params.append(list(allowed_keys))
        sql += " ORDER BY rank DESC, key LIMIT $2"
        rows = await self.pool.fetch(sql, *params)
        return [(row["id"], row["key"], float(row["rank"])) for row in rows]

    async def save(self, entry: MemoryEntry) -> bool:
        if not self._initialized:
            await self.init()
        value_json = json.dumps(entry.value) if entry.value is not None else None
        ccs_json = json.dumps({
            (k.value if hasattr(k, 'value') else k): v
            for k, v in entry.ccs_dimensions.items()
        })
        try:
            async with self.pool.acquire() as conn:
                await conn.execute("""
                    INSERT INTO bilinc_entries (
                        id, key, memory_type, value, metadata, ccs_dimensions,
                        source, session_id, created_at, updated_at,
                        last_accessed, access_count, valid_at, invalid_at, ttl,
                        is_verified, verification_score, verification_method,
                        importance, decay_rate, current_strength,
                        conflict_id, superseded_by, tsv, tsv_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                              $11, $12, $13, $14, $15, $16, $17, $18,
                              $19, $20, $21, $22, $23, to_tsvector('simple', $24), $10)
                    ON CONFLICT (key) DO UPDATE SET
                        id = EXCLUDED.id,
                        memory_type = EXCLUDED.memory_type,
                        value = EXCLUDED.value,
                        metadata = EXCLUDED.metadata,
                        ccs_dimensions = EXCLUDED.ccs_dimensions,
                        source = EXCLUDED.source,
                        session_id = EXCLUDED.session_id,
                        updated_at = EXCLUDED.updated_at,
                        valid_at = EXCLUDED.valid_at,
                        invalid_at = EXCLUDED.invalid_at,
                        ttl = EXCLUDED.ttl,
                        is_verified = EXCLUDED.is_verified,
                        verification_score = EXCLUDED.verification_score,
                        verification_method = EXCLUDED.verification_method,
                        importance = EXCLUDED.importance,
                        decay_rate = EXCLUDED.decay_rate,
                        current_strength = EXCLUDED.current_strength,
                        conflict_id = EXCLUDED.conflict_id,
                        superseded_by = EXCLUDED.superseded_by,
                        tsv = EXCLUDED.tsv,
                        tsv_at = EXCLUDED.tsv_at
                """,
                    entry.id, entry.key, entry.memory_type.value,
                    value_json, json.dumps(entry.metadata or {}), ccs_json,
                    entry.source, entry.session_id, entry.created_at, entry.updated_at,
                    entry.last_accessed, entry.access_count, entry.valid_at, entry.invalid_at, entry.ttl,
                    entry.is_verified, entry.verification_score, entry.verification_method,
                    entry.importance, entry.decay_rate, entry.current_strength,
                    entry.conflict_id, entry.superseded_by,
                    fts_document(entry.key, entry.value, entry.metadata),
                )
                return True
        except Exception as e:
            logger.error(f"Failed to save entry {entry.key}: {e}")
            return False
    async def restore(self, entry: MemoryEntry) -> bool:
        """PostgreSQL save path already preserves the provided fields."""
        return await self.save(entry)

    async def save_claim(self, claim) -> bool:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO bilinc_claims (
                    id, memory_key, holder, subject, claim, kind, confidence,
                    valid_at, invalid_at, source, provenance_id, active,
                    superseded_by, metadata, created_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8,
                          $9, $10, $11, $12, $13, $14, $15, $16)
                ON CONFLICT (id) DO UPDATE SET
                    memory_key = EXCLUDED.memory_key,
                    holder = EXCLUDED.holder,
                    subject = EXCLUDED.subject,
                    claim = EXCLUDED.claim,
                    kind = EXCLUDED.kind,
                    confidence = EXCLUDED.confidence,
                    valid_at = EXCLUDED.valid_at,
                    invalid_at = EXCLUDED.invalid_at,
                    source = EXCLUDED.source,
                    provenance_id = EXCLUDED.provenance_id,
                    active = EXCLUDED.active,
                    superseded_by = EXCLUDED.superseded_by,
                    metadata = EXCLUDED.metadata,
                    updated_at = EXCLUDED.updated_at
            """,
                claim.id,
                claim.memory_key,
                claim.holder,
                claim.subject,
                claim.claim,
                claim.kind.value,
                claim.confidence,
                claim.valid_at,
                claim.invalid_at,
                claim.source,
                claim.provenance_id,
                claim.active,
                claim.superseded_by,
                json.dumps(claim.metadata or {}),
                claim.created_at,
                claim.updated_at,
            )
        return True

    async def list_claims(
        self,
        holder: str | None = None,
        subject: str | None = None,
        kind: str | None = None,
        active: bool | None = True,
        limit: int = 100,
    ):
        if not self._initialized:
            await self.init()
        sql = "SELECT * FROM bilinc_claims WHERE 1=1"
        params: list[Any] = []
        if holder is not None:
            params.append(holder)
            sql += f" AND holder = ${len(params)}"
        if subject is not None:
            params.append(subject)
            sql += f" AND subject = ${len(params)}"
        if kind is not None:
            params.append(getattr(kind, "value", str(kind)))
            sql += f" AND kind = ${len(params)}"
        if active is not None:
            params.append(bool(active))
            sql += f" AND active = ${len(params)}"
            if active:
                now = time.time()
                params.append(now)
                sql += f" AND (valid_at IS NULL OR valid_at <= ${len(params)})"
                params.append(now)
                sql += f" AND (invalid_at IS NULL OR invalid_at > ${len(params)})"
        params.append(int(limit))
        sql += f" ORDER BY updated_at DESC LIMIT ${len(params)}"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._row_to_claim(row) for row in rows]

    async def list_claims_for_memory_keys(self, memory_keys: list[str], active: bool | None = True, limit: int | None = None):
        if not self._initialized:
            await self.init()
        keys = [str(key) for key in memory_keys if key is not None]
        if not keys:
            return []
        sql = "SELECT * FROM bilinc_claims WHERE memory_key = ANY($1::text[])"
        params: list[Any] = [keys]
        if active is not None:
            params.append(bool(active))
            sql += f" AND active = ${len(params)}"
            if active:
                now = time.time()
                params.append(now)
                sql += f" AND (valid_at IS NULL OR valid_at <= ${len(params)})"
                params.append(now)
                sql += f" AND (invalid_at IS NULL OR invalid_at > ${len(params)})"
        sql += " ORDER BY updated_at DESC"
        if limit is not None:
            params.append(int(limit))
            sql += f" LIMIT ${len(params)}"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._row_to_claim(row) for row in rows]

    async def list_claims_for_subjects(self, subjects: list[str], active: bool | None = True, limit: int | None = None):
        if not self._initialized:
            await self.init()
        names = sorted({str(subject) for subject in subjects if subject is not None})
        if not names:
            return []
        sql = "SELECT * FROM bilinc_claims WHERE subject = ANY($1::text[])"
        params: list[Any] = [names]
        if active is not None:
            params.append(bool(active))
            sql += f" AND active = ${len(params)}"
            if active:
                now = time.time()
                params.append(now)
                sql += f" AND (valid_at IS NULL OR valid_at <= ${len(params)})"
                params.append(now)
                sql += f" AND (invalid_at IS NULL OR invalid_at > ${len(params)})"
        sql += " ORDER BY updated_at DESC"
        if limit is not None:
            params.append(int(limit))
            sql += f" LIMIT ${len(params)}"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._row_to_claim(row) for row in rows]

    async def search_claims(self, query: str, limit: int = 10):
        if not self._initialized:
            await self.init()
        needle = f"%{query}%"
        now = time.time()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM bilinc_claims
                WHERE active = true
                  AND (valid_at IS NULL OR valid_at <= $1)
                  AND (invalid_at IS NULL OR invalid_at > $2)
                  AND (claim ILIKE $3 OR subject ILIKE $3 OR holder ILIKE $3)
                ORDER BY updated_at DESC LIMIT $4
                """,
                now,
                now,
                needle,
                int(limit),
            )
        return [self._row_to_claim(row) for row in rows]

    async def supersede_claim(self, old_id: str, new_claim) -> bool:
        await self.save_claim(new_claim)
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE bilinc_claims SET active = false, superseded_by = $1, updated_at = $2 WHERE id = $3",
                new_claim.id,
                time.time(),
                old_id,
            )
        return True

    def _row_to_claim(self, row):
        from bilinc.core.models import Claim

        metadata = row.get("metadata") if hasattr(row, "get") else row["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata or "{}")
        return Claim.from_dict({
            "id": row["id"],
            "memory_key": row["memory_key"],
            "holder": row["holder"],
            "subject": row["subject"],
            "claim": row["claim"],
            "kind": row["kind"],
            "confidence": row["confidence"],
            "valid_at": row["valid_at"],
            "invalid_at": row["invalid_at"],
            "source": row["source"],
            "provenance_id": row["provenance_id"],
            "active": bool(row["active"]),
            "superseded_by": row["superseded_by"],
            "metadata": metadata or {},
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })

    async def record_eval_candidate(self, row) -> bool:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO eval_candidates (
                    schema_version, tool_name, query, retrieved_keys, retrieved_scores,
                    memory_types, latency_ms, detail, created_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                row.schema_version,
                row.tool_name,
                row.query,
                json.dumps(row.retrieved_keys),
                json.dumps(row.retrieved_scores),
                json.dumps(row.memory_types),
                row.latency_ms,
                json.dumps(row.detail),
                row.created_at,
            )
        return True

    async def list_eval_candidates(self, since: float | None = None, limit: int | None = None):
        if not self._initialized:
            await self.init()
        params: list[Any] = []
        sql = "SELECT * FROM eval_candidates"
        if since is not None:
            params.append(float(since))
            sql += f" WHERE created_at >= ${len(params)}"
        sql += " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            params.append(int(limit))
            sql += f" LIMIT ${len(params)}"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [self._eval_row_to_capture(row) for row in rows]

    def _eval_row_to_capture(self, row):
        from bilinc.eval.capture import EvalCaptureRow

        def as_list(value):
            if isinstance(value, str):
                return json.loads(value or "[]")
            return list(value or [])

        detail = row["detail"]
        if isinstance(detail, str):
            detail = json.loads(detail or "{}")
        return EvalCaptureRow(
            schema_version=int(row["schema_version"]),
            tool_name=row["tool_name"],
            query=row["query"],
            retrieved_keys=[str(value) for value in as_list(row["retrieved_keys"])],
            retrieved_scores=[float(value) for value in as_list(row["retrieved_scores"])],
            memory_types=[str(value) for value in as_list(row["memory_types"])],
            latency_ms=int(row["latency_ms"]),
            created_at=float(row["created_at"]),
            detail=dict(detail or {}),
        )

    async def load(self, key: str) -> Optional[MemoryEntry]:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_ENTRY_COLUMNS} FROM bilinc_entries WHERE key = $1", key
            )
            if not row:
                return None
            return self._row_to_entry(row)

    async def load_many(self, keys: List[str]) -> Dict[str, MemoryEntry]:
        """One round trip for several keys (recall provenance loads ``limit`` entries)."""
        wanted = list(dict.fromkeys(k for k in keys if isinstance(k, str)))
        if not wanted:
            return {}
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(f"SELECT {_ENTRY_COLUMNS} FROM bilinc_entries WHERE key = ANY($1::text[])", wanted)
        return {row["key"]: self._row_to_entry(row) for row in rows}

    async def search_by_intent(self, intent: str, top_k: int = 10, memory_types: Optional[List[str]] = None) -> List[Dict]:
        """Search by semantic intent using BM25 (tsvector) as MVP approach."""
        if not self._initialized:
            await self.init()
        type_filter = ""
        if memory_types:
            placeholders = ','.join([f"${j}" for j in range(3, 3 + len(memory_types))])
            type_filter = f" AND memory_type IN ({placeholders})"
        sql = f"""
            SELECT *, ts_rank(
                to_tsvector('simple', COALESCE(key, '') || ' ' || COALESCE(value, '') || ' ' || COALESCE(metadata::text, '')),
                plainto_tsquery('simple', $1)) AS rank
            FROM bilinc_entries
            WHERE current_strength > 0.1 {type_filter}
            ORDER BY rank DESC, current_strength DESC
            LIMIT $2
        """
        async with self.pool.acquire() as conn:
            params = [intent, top_k]
            if memory_types:
                params.extend(memory_types)
            rows = await conn.fetch(sql, *params)
            return [{"row": self._row_to_entry(r), "rank": float(r["rank"]) if r["rank"] else 0} for r in rows]
    async def delete(self, key: str) -> bool:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # Lock the entry first, in the same order as the embedding writer, so a
                # forget and a concurrent re-embed of the key cannot deadlock.
                await conn.execute("SELECT 1 FROM bilinc_entries WHERE key = $1 FOR UPDATE", key)
                await conn.execute("DELETE FROM bilinc_claims WHERE memory_key = $1", key)
                await conn.execute("DELETE FROM statements WHERE memory_key = $1", key)
                # A forgotten memory must not keep entity links, as in the SQLite backend.
                touched = await self._entity_ids(conn, key)
                await conn.execute("DELETE FROM entity_mentions WHERE memory_key = $1", key)
                await self._prune_orphans(conn, touched)
                await conn.execute("DELETE FROM memory_embeddings WHERE memory_key = $1", key)
                result = await conn.execute("DELETE FROM bilinc_entries WHERE key = $1", key)
            return result == "DELETE 1"

    # ------------------------------------------------------------ embeddings

    async def embedding_candidates(
        self, model: str, limit: int, exclude_prefixes: Sequence[str] = ()
    ) -> List[Tuple[str, Any, Optional[float], Optional[str]]]:
        """Entries the indexer must look at: never embedded for ``model``, or saved since (or restored to an older version).

        ``(key, decoded value, updated_at, indexed text_sha or None)``. An entry
        whose text did not change is confirmed with ``touch_embeddings``.
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT e.key, e.value, e.updated_at, m.text_sha FROM bilinc_entries e "
                "LEFT JOIN memory_embeddings m ON m.memory_key = e.key AND m.model = $1 AND m.chunk = 0 "
                "WHERE (m.memory_key IS NULL OR e.updated_at IS DISTINCT FROM m.updated_at) "
                "AND NOT EXISTS (SELECT 1 FROM unnest($3::text[]) p WHERE starts_with(e.key, p)) "
                "ORDER BY e.updated_at DESC NULLS LAST LIMIT $2",
                model,
                int(limit),
                list(exclude_prefixes),
            )
        return [(row["key"], _decode_json_text(row["value"]), row["updated_at"], row["text_sha"]) for row in rows]

    async def touch_embeddings(self, key: str, model: str, updated_at: Optional[float]) -> bool:
        """Mark a key's vectors current when its text is unchanged (only if the entry still is)."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE memory_embeddings SET updated_at = $3 WHERE memory_key = $1 AND model = $2 "
                "AND EXISTS (SELECT 1 FROM bilinc_entries WHERE key = $1 AND updated_at IS NOT DISTINCT FROM $3)",
                key,
                model,
                updated_at,
            )
        return int(result.split()[-1]) > 0

    async def write_embeddings(
        self, key: str, model: str, sha: str, vectors: Sequence[Sequence[float]], updated_at: Optional[float]
    ) -> bool:
        """Replace a key's vectors, only if the entry is unchanged since it was read.

        A forget or an edit made while the text was being embedded wins: the
        vectors of a value that is gone or has changed are never written.
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                current = await conn.fetchval(
                    "SELECT 1 FROM bilinc_entries WHERE key = $1 AND updated_at IS NOT DISTINCT FROM $2 FOR SHARE",
                    key,
                    updated_at,
                )
                if current is None:
                    return False
                await conn.execute("DELETE FROM memory_embeddings WHERE memory_key = $1 AND model = $2", key, model)
                await conn.executemany(
                    "INSERT INTO memory_embeddings (memory_key, model, chunk, text_sha, dim, vector, updated_at) "
                    "VALUES ($1, $2, $3, $4, $5, $6::text::vector, $7)",
                    [
                        (key, model, chunk, sha, len(vector), _vector_literal(vector), updated_at)
                        for chunk, vector in enumerate(vectors)
                    ],
                )
        return True

    async def prune_embeddings(self, keep_model: str, exclude_prefixes: Sequence[str] = ()) -> int:
        """Remove vectors of other models, of keys no longer stored, and of keys out of scope."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM memory_embeddings m WHERE m.model <> $1 "
                "OR NOT EXISTS (SELECT 1 FROM bilinc_entries e WHERE e.key = m.memory_key) "
                "OR EXISTS (SELECT 1 FROM unnest($2::text[]) p WHERE starts_with(m.memory_key, p))",
                keep_model,
                list(exclude_prefixes),
            )
        return int(result.split()[-1])

    async def semantic_search(
        self,
        vector: Sequence[float],
        model: str,
        limit: int = 50,
        allowed_keys: Optional[Iterable[str]] = None,
    ) -> List[Tuple[str, float]]:
        """``[(key, cosine), ...]`` best first; a memory scores as its best chunk."""
        if not self._initialized:
            await self.init()
        params: List[Any] = [_vector_literal(vector), model, len(vector)]
        scope = ""
        if allowed_keys is not None:
            allowed = list(allowed_keys)
            if not allowed:
                return []
            params.append(allowed)
            scope = "AND memory_key = ANY($4::text[])"
        params.append(int(limit))
        sql = (
            "SELECT memory_key, max(1 - (vector <=> $1::text::vector)) AS score FROM memory_embeddings "
            f"WHERE model = $2 AND dim = $3 {scope} GROUP BY memory_key ORDER BY score DESC LIMIT ${len(params)}"
        )
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
        return [(row["memory_key"], float(row["score"])) for row in rows]

    async def has_unpurged_memory_events(self, memory_key: str) -> bool:
        """Whether any event, or idempotent write request, for the key still carries its payload (a purge left unfinished)."""
        if not self._initialized:
            await self.init()
        return bool(
            await self.pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM memory_events WHERE memory_key = $1 AND payload_json <> $2::jsonb) "
                "OR EXISTS (SELECT 1 FROM write_requests WHERE memory_key = $1) "
                "OR EXISTS (SELECT 1 FROM statements WHERE memory_key = $1) "
                "OR EXISTS (SELECT 1 FROM statement_decisions WHERE memory_key = $1)",
                memory_key,
                json.dumps({"purged": True}),
            )
        )

    async def get_write_request(self, request_id: str) -> Optional[dict]:
        """The claim row of an idempotent write: `{request_id, route, memory_key, result}`, or None.

        `result` is the stored response (a dict) once the write completed, else None; `memory_key` is None after a purge
        of the key.
        """
        if not self._initialized:
            await self.init()
        row = await self.pool.fetchrow(
            "SELECT request_id, route, memory_key, result FROM write_requests WHERE request_id = $1", request_id
        )
        if row is None:
            return None
        result = row["result"]
        if isinstance(result, str):
            result = json.loads(result)
        return {
            "request_id": row["request_id"],
            "route": row["route"],
            "memory_key": row["memory_key"],
            "result": result,
        }

    async def claim_write_request(self, request_id: str, route: str, memory_key: str) -> bool:
        """Insert the claim row; True when it was inserted, False when the id already has a row. Errors raise."""
        if not self._initialized:
            await self.init()
        status = await self.pool.execute(
            "INSERT INTO write_requests (request_id, route, memory_key, result, claimed_at, completed_at) "
            "VALUES ($1, $2, $3, NULL, $4, NULL) ON CONFLICT (request_id) DO NOTHING",
            request_id,
            route,
            memory_key,
            time.time(),
        )
        return status.split()[-1] == "1"

    async def store_write_result(self, request_id: str, result: dict) -> bool:
        """Record the completed write's response on its claim row; False when the row is gone or was purged. Errors raise."""
        if not self._initialized:
            await self.init()
        status = await self.pool.execute(
            "UPDATE write_requests SET result = $2::jsonb, completed_at = $3 "
            "WHERE request_id = $1 AND memory_key IS NOT NULL AND result IS NULL",
            request_id,
            json.dumps(result, sort_keys=True),
            time.time(),
        )
        return status.split()[-1] == "1"

    async def purge_write_requests(self, memory_key: str) -> int:
        """Set `memory_key` and `result` to NULL on every write request of a key (the key purge's step; the rows stay)."""
        if not self._initialized:
            await self.init()
        status = await self.pool.execute(
            "UPDATE write_requests SET memory_key = NULL, result = NULL WHERE memory_key = $1", memory_key
        )
        return int(status.split()[-1])

    async def replace_statements(self, memory_key: str, statements: Sequence[Statement]) -> None:
        """Make ``statements`` what the memory says now; what it said before stays as rows that are not live.

        A statement the memory already makes keeps its first dates. All or nothing; errors raise.
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "UPDATE statements SET live = false WHERE memory_key = $1 AND live AND NOT (id = ANY($2::text[]))",
                memory_key, [row.id for row in statements],
            )
            for row in statements:
                await conn.execute(
                    f"INSERT INTO statements ({STATEMENT_COLUMNS}) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) ON CONFLICT (id) DO UPDATE SET "
                    # Back after it had left: a new run of the value. Still live: only a newer observation moves.
                    "value = CASE WHEN statements.live THEN statements.value ELSE EXCLUDED.value END, "
                    "observed_at = CASE WHEN statements.live THEN statements.observed_at ELSE EXCLUDED.observed_at END, "
                    "written_at = CASE WHEN statements.live THEN statements.written_at ELSE EXCLUDED.written_at END, "
                    "source = CASE WHEN statements.live THEN statements.source ELSE EXCLUDED.source END, "
                    "source_ref = CASE WHEN statements.live THEN statements.source_ref ELSE EXCLUDED.source_ref END, "
                    "evidence = CASE WHEN statements.live THEN statements.evidence ELSE EXCLUDED.evidence END, "
                    "seen_at = CASE WHEN statements.live THEN GREATEST(statements.seen_at, EXCLUDED.seen_at) ELSE EXCLUDED.seen_at END, "
                    "live = true",
                    row.id, row.slot, row.memory_key, row.subject, row.attribute, row.value, row.observed_at,
                    row.written_at, row.source, row.source_ref, row.evidence, row.live, row.seen_at,
                )

    async def load_statement_slots(self, memory_keys: Sequence[str]) -> Tuple[List[Statement], List[Decision]]:
        """Every row of every slot these memories have a row in, whoever wrote it, and the decisions about those rows."""
        if not memory_keys:
            return [], []
        return await self._statement_slots("SELECT slot FROM statements WHERE memory_key = ANY($1::text[])", list(memory_keys))

    async def load_approved_slots(self) -> Tuple[List[Statement], List[Decision]]:
        """The rows and decisions of every slot that holds a row a person has approved."""
        return await self._statement_slots(
            "SELECT slot FROM statement_decisions WHERE decision = 'approve'"
        )

    async def _statement_slots(self, slots_sql: str, *params: Any) -> Tuple[List[Statement], List[Decision]]:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {STATEMENT_COLUMNS} FROM statements WHERE slot IN ({slots_sql}) ORDER BY id", *params
            )
            if not rows:
                return [], []
            decisions = await conn.fetch(
                "SELECT statement_id, decision, at, slot FROM statement_decisions WHERE slot = ANY($1::text[]) ORDER BY id",
                sorted({row["slot"] for row in rows}),
            )
        return [Statement(**dict(row)) for row in rows], [Decision(**dict(row)) for row in decisions]

    async def live_statement_ids(self) -> Dict[str, set[str]]:
        """The ids of the live rows of every memory that has any row (an empty set: only rows that are not live)."""
        if not self._initialized:
            await self.init()
        found: Dict[str, set[str]] = {}
        for row in await self.pool.fetch("SELECT memory_key, id, live FROM statements"):
            found.setdefault(row["memory_key"], set()).update([row["id"]] if row["live"] else [])
        return found

    async def has_statements(self) -> bool:
        if not self._initialized:
            await self.init()
        return bool(await self.pool.fetchval("SELECT EXISTS (SELECT 1 FROM statements)"))

    async def add_statement_decision(self, statement_id: str, decision: str, actor_id_hash: str, at: float) -> bool:
        """Record a person's answer about a stored statement; False when there is no such row. Errors raise."""
        if not self._initialized:
            await self.init()
        status = await self.pool.execute(
            "INSERT INTO statement_decisions (statement_id, slot, memory_key, decision, actor_id_hash, at) "
            "SELECT id, slot, memory_key, $2, $3, $4 FROM statements WHERE id = $1",
            statement_id, decision, actor_id_hash, at,
        )
        return status.split()[-1] == "1"

    async def purge_statements(self, memory_key: str) -> int:
        """The key purge's step: delete the key's statements, and cut its decisions loose from it (the slot they hold stays
        held, with no statement id, key or person left). Returns the rows changed."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.execute("DELETE FROM statements WHERE memory_key = $1", memory_key)
            decisions = await conn.execute(
                "UPDATE statement_decisions SET statement_id = '', memory_key = '', actor_id_hash = '' WHERE memory_key = $1",
                memory_key,
            )
        return int(rows.split()[-1]) + int(decisions.split()[-1])

    async def delete_statement_rows(self, memory_key: str) -> None:
        """Only the key's statement rows: what a forget removes, for rows a release that did not know them left behind."""
        if not self._initialized:
            await self.init()
        await self.pool.execute("DELETE FROM statements WHERE memory_key = $1", memory_key)

    async def keys_with_bound_statements(self) -> List[str]:
        """Memories whose metadata carries statements (they may lack rows if a process stopped right after the save)."""
        if not self._initialized:
            await self.init()
        return [row["key"] for row in await self.pool.fetch("SELECT key FROM bilinc_entries WHERE metadata ? 'statements'")]

    async def purge_memory_event_payloads(self, memory_key: str) -> int:
        """Replace the payload of every event for a key with a purge marker (see the SQLite backend)."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE memory_events SET payload_json = $2::jsonb WHERE memory_key = $1 AND payload_json <> $2::jsonb",
                memory_key,
                json.dumps({"purged": True}),
            )
        return int(result.split()[-1])

    _TRACE_COLUMNS = (
        "id", "kind", "trust", "at", "received_at", "actor_id_hash", "connection", "source",
        "session_id", "prompt_id", "tool_use_id", "ref_id", "payload", "sealed_by", "event_hash",
    )

    @staticmethod
    def _trace_row(record) -> dict:
        row = dict(record)
        payload = row.get("payload")
        row["payload"] = json.loads(payload) if isinstance(payload, str) else (payload or {})
        return row

    #: Columns written on insert: the row's own plus the two derived digest columns (never read back into a row).
    _TRACE_INSERT_COLUMNS = _TRACE_COLUMNS + ("key_digest", "result_key_digests")

    def _trace_insert_values(self, row: dict) -> list:
        """The row's values for `_TRACE_INSERT_COLUMNS`: the payload as JSON text plus the digests derived from its key names."""
        from bilinc.core.trace import row_key_digests

        values = [row.get(column) for column in self._TRACE_COLUMNS]
        payload = row.get("payload") or {}
        values[self._TRACE_COLUMNS.index("payload")] = json.dumps(payload, sort_keys=True)
        own, results = row_key_digests(payload, self.trace_salt) if self.trace_salt is not None else (None, None)
        values.append(own)
        values.append(results if results is not None and any(d is not None for d in results) else None)
        return values

    @staticmethod
    def _trace_placeholder(column: str, position: int) -> str:
        if column == "payload":
            return f"${position}::jsonb"
        if column == "result_key_digests":
            return f"${position}::text[]"
        return f"${position}"

    async def append_trace_event(self, row: dict) -> bool:
        """Insert one trace event; False when its id or (session_id, tool_use_id, kind) is already stored."""
        if not self._initialized:
            await self.init()
        placeholders = ", ".join(self._trace_placeholder(column, i) for i, column in enumerate(self._TRACE_INSERT_COLUMNS, start=1))
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                f"INSERT INTO trace_events ({', '.join(self._TRACE_INSERT_COLUMNS)}) VALUES ({placeholders}) ON CONFLICT DO NOTHING",
                *self._trace_insert_values(row),
            )
        return result.split()[-1] == "1"

    async def append_trace_events(self, rows: List[dict]) -> int:
        """Insert trace events in one statement; returns how many were stored (rows already present are skipped).

        All or nothing: one bad row fails the statement, and the caller retries row by row.
        """
        if not rows:
            return 0
        if not self._initialized:
            await self.init()
        width = len(self._TRACE_INSERT_COLUMNS)
        groups: list[str] = []
        values: list = []
        for index, row in enumerate(rows):
            offset = index * width
            groups.append(
                "("
                + ", ".join(
                    self._trace_placeholder(column, offset + i) for i, column in enumerate(self._TRACE_INSERT_COLUMNS, start=1)
                )
                + ")"
            )
            values.extend(self._trace_insert_values(row))
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                f"INSERT INTO trace_events ({', '.join(self._TRACE_INSERT_COLUMNS)}) VALUES {', '.join(groups)} "
                "ON CONFLICT DO NOTHING",
                *values,
            )
        return int(result.split()[-1])

    async def trace_event_connection(self, session_id: str, tool_use_id: str, kind: str) -> Optional[str]:
        """The stored connection (keyed) of the event with this (session_id, tool_use_id, kind), or None."""
        if not self._initialized:
            await self.init()
        return await self.pool.fetchval(
            "SELECT connection FROM trace_events WHERE session_id = $1 AND tool_use_id = $2 AND kind = $3 LIMIT 1",
            session_id, tool_use_id, kind,
        )

    async def list_trace_events(
        self,
        *,
        kind: Optional[str] = None,
        unsealed_only: bool = False,
        sealed_by: Optional[str] = None,
        before: Optional[float] = None,
        since_at: Optional[float] = None,
        until_at: Optional[float] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
        ids: Optional[List[str]] = None,
        before_id: Optional[str] = None,
    ) -> List[dict]:
        if ids is not None and not ids:
            return []
        if not self._initialized:
            await self.init()
        clauses: list[str] = []
        params: list[object] = []
        if ids is not None:
            params.append(list(ids))
            clauses.append(f"id = ANY(${len(params)}::text[])")
        if kind is not None:
            params.append(kind)
            clauses.append(f"kind = ${len(params)}")
        if unsealed_only:
            clauses.append("sealed_by IS NULL")
        if sealed_by is not None:
            params.append(sealed_by)
            clauses.append(f"sealed_by = ${len(params)}")
        if before is not None and before_id is not None:
            # (at, id) cursor: rows sharing the page's last `at` are not skipped. Parenthesised: the clauses are ANDed.
            params.append(before)
            params.append(before_id)
            clauses.append(f"(at < ${len(params) - 1} OR (at = ${len(params) - 1} AND id < ${len(params)}))")
        elif before is not None:
            params.append(before)
            clauses.append(f"at < ${len(params)}")
        if since_at is not None:
            params.append(since_at)
            clauses.append(f"at >= ${len(params)}")
        if until_at is not None:
            params.append(until_at)
            clauses.append(f"at <= ${len(params)}")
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
        """Stamp unsealed rows with the seal that covers them; already sealed rows are left alone."""
        if not ids:
            return 0
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE trace_events SET sealed_by = $1 WHERE sealed_by IS NULL AND id = ANY($2::text[])", seal_id, ids
            )
        return int(result.split()[-1])

    #: Seconds a pool acquire waits inside `bounded_pool_waits(...)` when the caller names no bound (the purge sweep's).
    SWEEP_POOL_ACQUIRE_WAIT = 2.0

    @contextmanager
    def bounded_pool_waits(self, timeout: Optional[float] = None):
        """For the calls made inside the block (by this task and the tasks it starts): every pool acquire of the trace
        guard and ledger methods (`trace_seal_guard`, `trace_purge_rows`, `tombstone_trace_digest`, `mark_trace_cleaned`)
        waits at most `timeout` seconds (default `SWEEP_POOL_ACQUIRE_WAIT`), so a caller that holds the project's
        mutation exclusion never waits on an exhausted pool for longer than that. `trace_seal_guard` then yields False
        (the round is skipped); the other methods raise `asyncio.TimeoutError`.
        """
        token = _POOL_WAIT.set(self.SWEEP_POOL_ACQUIRE_WAIT if timeout is None else float(timeout))
        try:
            yield
        finally:
            _POOL_WAIT.reset(token)

    @asynccontextmanager
    async def _trace_conn(self, *, none_on_timeout: bool = False):
        """A pooled connection, waiting for one at most as long as `bounded_pool_waits` says (unbounded outside it).

        When the bound runs out this raises `asyncio.TimeoutError`, or yields None with `none_on_timeout`.
        """
        timeout = _POOL_WAIT.get()
        if timeout is None:
            async with self.pool.acquire() as conn:
                yield conn
            return
        conn = None
        try:
            conn = await self.pool.acquire(timeout=timeout)
        except asyncio.TimeoutError:
            if not none_on_timeout:
                raise
        if conn is None:
            yield None
            return
        try:
            yield conn
        finally:
            await self.pool.release(conn)

    @asynccontextmanager
    async def trace_seal_guard(self):
        """Hold the per-schema trace seal lock for the length of the block; yields False when another worker holds it.

        The lock is transaction-scoped on a connection kept for the whole block, so it is released on exit,
        on error and when the connection drops. The seal's own ledger append and row stamps use other pooled
        connections. Inside `bounded_pool_waits` a pool with no free connection yields False after the bound.
        """
        if not self._initialized:
            await self.init()
        async with self._trace_conn(none_on_timeout=True) as conn:
            if conn is None:
                yield False
                return
            async with conn.transaction():
                yield bool(await conn.fetchval(postgres_chain_lock.trace_seal_try_lock_sql()))

    #: Seconds a durable mutation waits for the cross-process project lock (and for a pool connection to hold it on).
    PROJECT_MUTATION_LOCK_WAIT = 30.0
    #: Seconds the sweep's try-guard waits for a pool connection before it gives the round up.
    PROJECT_TRY_GUARD_ACQUIRE_WAIT = 2.0

    def _project_lock_schema(self) -> str:
        """The schema name the project's advisory lock is keyed on (`postgres_chain_lock.PROJECT_MUTATION_LOCK_KEY_SQL`):
        the tenant schema, or `public` for a backend without one. `purge_project` derives the same key from the same name."""
        return self.schema or "public"

    @asynccontextmanager
    async def project_mutation_guard(self):
        """Hold the project's cross-process mutation lock for the length of the block, waiting for it for up to 30 s.

        The runtime wraps every durable mutation of the project (commit, revise, forget, snapshots, ...) in this, after
        its own in-process lock, so two workers never mutate one project at once; that is what lets a purge's whole
        sequence run without another writer re-creating the key. The lock is a session-level advisory lock (key:
        `postgres_chain_lock.project_mutation_lock_sql`) taken on a dedicated pooled connection that stays checked out
        for the whole block; every statement the mutation itself runs uses other connections, so it never asks for
        this lock again. A wait longer than `PROJECT_MUTATION_LOCK_WAIT` (the server's `lock_timeout` on the lock
        statement, or no free pool connection) raises the retryable `audit_store_unavailable`. The lock is always
        released in `finally`; when that fails the connection is discarded (closing the session drops the lock too),
        and returning a connection to the pool also runs asyncpg's `pg_advisory_unlock_all()`.
        """
        if not self._initialized:
            await self.init()
        try:
            conn = await self.pool.acquire(timeout=self.PROJECT_MUTATION_LOCK_WAIT)
        except asyncio.TimeoutError as error:
            raise ValueError("audit_store_unavailable") from error
        locked = False
        try:
            await conn.execute(
                "SELECT set_config('lock_timeout', $1, false)", postgres_chain_lock.PROJECT_MUTATION_LOCK_TIMEOUT
            )
            try:
                await conn.execute(postgres_chain_lock.project_mutation_lock_sql(wait=True), self._project_lock_schema())
            except asyncpg.exceptions.LockNotAvailableError as error:
                raise ValueError("audit_store_unavailable") from error
            locked = True
            await conn.execute("RESET lock_timeout")
            yield
        finally:
            await self._release_project_lock(conn, locked)

    @asynccontextmanager
    async def project_mutation_try_guard(self):
        """`project_mutation_guard` without waiting: yields True with the lock held, False when another worker holds it.

        For the background purge sweep, which must never finish a ledger row while a mutation of the project is in
        progress and so skips its round instead of waiting. That includes the wait for a pool connection to hold the
        lock on: the caller holds the project's in-process lock meanwhile, so it is bounded by
        `PROJECT_TRY_GUARD_ACQUIRE_WAIT` and a pool with no free connection yields False (the round is skipped).
        """
        if not self._initialized:
            await self.init()
        try:
            conn = await self.pool.acquire(timeout=self.PROJECT_TRY_GUARD_ACQUIRE_WAIT)
        except asyncio.TimeoutError:
            yield False
            return
        locked = False
        try:
            locked = bool(
                await conn.fetchval(postgres_chain_lock.project_mutation_lock_sql(wait=False), self._project_lock_schema())
            )
            yield locked
        finally:
            await self._release_project_lock(conn, locked)

    async def _release_project_lock(self, conn, locked: bool) -> None:
        """Unlock and give the connection back; a connection that cannot be unlocked is terminated, never reused."""
        try:
            if locked:
                await conn.execute(postgres_chain_lock.project_mutation_unlock_sql(), self._project_lock_schema())
        except Exception as error:
            # The exception type only. The session ends with its locks, and the pool opens a fresh connection when needed.
            logger.warning("project mutation lock could not be released (%s); its connection is discarded", type(error).__name__)
            conn.terminate()
        except BaseException:
            conn.terminate()
            raise
        finally:
            await self.pool.release(conn)

    async def list_trace_seal_batches(self, older_than: float, limit: int = 200) -> List[dict]:
        """Sealed batches whose every row is older than `older_than` (oldest first): `[{seal_id, count}]`.

        A batch with even one newer row is not listed, and unsealed rows are never part of one.
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            records = await conn.fetch(
                "SELECT sealed_by AS seal_id, count(*) AS count FROM trace_events WHERE sealed_by IS NOT NULL "
                "GROUP BY sealed_by HAVING max(at) < $1 ORDER BY min(at), sealed_by LIMIT $2",
                float(older_than),
                int(limit),
            )
        return [{"seal_id": r["seal_id"], "count": int(r["count"])} for r in records]

    async def delete_trace_batches(self, seal_ids: List[str], older_than: float) -> int:
        """Delete whole sealed batches; a batch that still holds a row at or after `older_than` is left alone."""
        if not seal_ids:
            return 0
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM trace_events t WHERE t.sealed_by = ANY($1::text[]) AND NOT EXISTS ("
                "SELECT 1 FROM trace_events n WHERE n.sealed_by = t.sealed_by AND n.at >= $2)",
                seal_ids,
                float(older_than),
            )
        return int(result.split()[-1])

    #: The ledger gate every stored-row tombstone shares: `$3` true skips it (the direct, ungated `tombstone_trace_key`);
    #: otherwise a row is rewritten only when the key's ledger row is COMMITTED and the row is older than its
    #: `rewritten_at` (any age while NULL). The cutoff is read here, inside the UPDATE, from the ledger row as it is now,
    #: never from a value a caller read earlier: a worker that stamps the key between a caller's read and this statement
    #: still keeps the name in the rows it writes afterwards.
    _TOMBSTONE_GATE_SQL = (
        "($3::boolean OR EXISTS (SELECT 1 FROM trace_purged p WHERE p.digest = $1::text AND p.committed_at IS NOT NULL "
        "AND (p.rewritten_at IS NULL OR t.at < p.rewritten_at)))"
    )
    #: Write rows found by `key_digest` (index): the key name becomes the marker (and `ref_id` too), `purged` is set.
    _TOMBSTONE_WRITES_SQL = (
        "UPDATE trace_events AS t SET "
        "payload = jsonb_set(jsonb_set(t.payload, '{key}', to_jsonb($2::text)), '{purged}', 'true'::jsonb), "
        "ref_id = CASE WHEN t.kind = 'write' THEN $2::text ELSE t.ref_id END, "
        "key_digest = NULL "
        "WHERE t.key_digest = $1::text AND " + _TOMBSTONE_GATE_SQL + " RETURNING t.id"
    )
    #: Recall rows found by containment in `result_key_digests` (GIN index), which is aligned with `payload->'results'`:
    #: the items at the matching positions get the marker and `purged`, the others are carried over in order, and the
    #: digest is cleared from its position.
    _TOMBSTONE_RECALLS_SQL = (
        "UPDATE trace_events AS t SET payload = jsonb_set(t.payload, '{results}', ("
        "SELECT jsonb_agg(CASE WHEN t.result_key_digests[position] = $1::text "
        "THEN item || jsonb_build_object('key', $2::text, 'purged', true) ELSE item END ORDER BY position) "
        "FROM jsonb_array_elements(t.payload->'results') WITH ORDINALITY AS results(item, position))), "
        "result_key_digests = array_replace(t.result_key_digests, $1::text, NULL) "
        "WHERE t.result_key_digests @> ARRAY[$1::text] AND " + _TOMBSTONE_GATE_SQL + " RETURNING t.id"
    )
    #: Whether any row still names the key (the same two index paths as the tombstone, read-only).
    _NAMES_KEY_SQL = (
        "SELECT EXISTS (SELECT 1 FROM trace_events WHERE key_digest = $1::text) "
        "OR EXISTS (SELECT 1 FROM trace_events WHERE result_key_digests @> ARRAY[$1::text])"
    )

    async def tombstone_trace_key(self, key: str) -> int:
        """Rewrite every stored row naming `key`, whatever the ledger says (direct use and tests); see `_tombstone`."""
        from bilinc.core.trace import key_digest

        if self.trace_salt is None:
            raise ValueError("trace_pepper_unavailable")
        return await self._tombstone(key_digest(self.trace_salt, key), ledger=False)

    async def tombstone_trace_digest(self, digest: str) -> int:
        """Replace a purged key's name in the stored rows the purge ledger says are due; stored event hashes stay.

        The one path every stored-row tombstone takes (the seal's, `finish_purge`, the sweep). The ledger row is read
        inside the UPDATEs, not by the caller: only a COMMITTED row counts, and only trace rows older than its
        `rewritten_at` are rewritten (any age while it is NULL), so a key written again since the caller looked keeps
        its name in the rows built after the stamp. A digest with no committed row rewrites nothing.
        """
        return await self._tombstone(digest, ledger=True)

    async def _tombstone(self, digest: str, *, ledger: bool) -> int:
        """Replace a key's name in recall results and write events, found by the key's digest; returns the rows rewritten.

        Write rows also get their `ref_id` (`key@version`) replaced, and a rewritten row loses the digest from both
        derived columns. Two set-based UPDATEs in one transaction, both found through an index: the cost does not grow
        with the number of rows that do not name the key, there is no per-row round trip, and the name is not needed.
        `ledger` applies the ledger gate (`_TOMBSTONE_GATE_SQL`).
        """
        from bilinc.core.trace import digest_marker

        if not self._initialized:
            await self.init()
        if self.trace_salt is None:
            raise ValueError("trace_pepper_unavailable")
        marker = digest_marker(digest)
        async with self._trace_conn() as conn:
            async with conn.transaction():
                writes = await conn.fetch(self._TOMBSTONE_WRITES_SQL, digest, marker, not ledger)
                recalls = await conn.fetch(self._TOMBSTONE_RECALLS_SQL, digest, marker, not ledger)
        # A row can name the key in both slots and be touched by both statements: count distinct rows.
        return len({record["id"] for record in (*writes, *recalls)})

    async def has_trace_key(self, key: str) -> bool:
        """Whether any stored trace row still names `key` (read-only; tombstoned rows do not count)."""
        from bilinc.core.trace import key_digest

        if not self._initialized:
            await self.init()
        if self.trace_salt is None:
            raise ValueError("trace_pepper_unavailable")
        async with self.pool.acquire() as conn:
            return bool(await conn.fetchval(self._NAMES_KEY_SQL, key_digest(self.trace_salt, key)))

    #: The database's clock as epoch seconds (double precision). The ledger's `purged_at` and `rewritten_at` come from it
    #: (not from a worker's), so they agree whichever worker writes them.
    _DB_EPOCH_SQL = "date_part('epoch', clock_timestamp())"

    async def trace_clock(self) -> float:
        """The clock the ledger's times come from (epoch seconds): the database's, shared by every worker."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            return float(await conn.fetchval(f"SELECT {self._DB_EPOCH_SQL}"))

    async def mark_trace_purged(self, key: str, purged_at: Optional[float] = None) -> float:
        """Record that `key` is being purged from the trace log (its digest only); returns the `purged_at` it wrote.

        The row is written pending (`committed_at` NULL): writers scrub the name from the rows they insert, but no stored row (a seal's included) is
        rewritten for it until `commit_trace_purge` says the purge happened. A repeated purge refreshes the time and
        clears `rewritten_at`, `committed_at` and `cleaned_at`: the purge is the last word again, pending again, and its
        tombstone is unfinished.

        `purged_at` is written exactly as given (the runtime chooses it, so a settle after an unknown outcome can tell its
        own row from another purge's); without it the database's clock is used.
        """
        from bilinc.core.trace import key_digest

        if not self._initialized:
            await self.init()
        if self.trace_salt is None:
            raise ValueError("trace_pepper_unavailable")
        async with self.pool.acquire() as conn:
            written = await conn.fetchval(
                "INSERT INTO trace_purged (digest, purged_at, rewritten_at, cleaned_at, committed_at) "
                f"VALUES ($1, COALESCE($2::double precision, {self._DB_EPOCH_SQL}), NULL, NULL, NULL) "
                "ON CONFLICT (digest) DO UPDATE SET purged_at = EXCLUDED.purged_at, rewritten_at = NULL, "
                "cleaned_at = NULL, committed_at = NULL RETURNING purged_at",
                key_digest(self.trace_salt, key),
                None if purged_at is None else float(purged_at),
            )
        return float(written)

    async def commit_trace_purge(self, digest: str, purged_at: float) -> bool:
        """The purge this mark recorded has happened: `committed_at = now`. One UPDATE; returns whether the row was stamped.

        Compare-and-set on the `purged_at` the mark wrote, so a purge another worker recorded since is never committed
        by this one. Only a committed row lets a stored trace row be rewritten (a seal, `finish_purge`, the sweep).
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE trace_purged SET committed_at = $3 WHERE digest = $1 AND purged_at = $2",
                digest,
                float(purged_at),
                time.time(),
            )
        return int(result.split()[-1]) > 0

    async def restore_trace_purged(self, digest: str, previous: Optional[dict], purged_at: float) -> bool:
        """Undo a `mark_trace_purged` whose purge did not happen: put the ledger row back the way it was.

        `previous` is the row as `trace_purge_rows` returned it before the mark (None when there was none: the row is
        deleted). Compare-and-set on the `purged_at` the mark wrote, so a purge another worker recorded since is never
        undone. Returns whether the row was restored.
        """
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            if previous is None:
                result = await conn.execute(
                    "DELETE FROM trace_purged WHERE digest = $1 AND purged_at = $2", digest, float(purged_at)
                )
            else:
                result = await conn.execute(
                    "UPDATE trace_purged SET purged_at = $3, rewritten_at = $4, cleaned_at = $5, committed_at = $6 "
                    "WHERE digest = $1 AND purged_at = $2",
                    digest,
                    float(purged_at),
                    previous["purged_at"],
                    previous["rewritten_at"],
                    previous["cleaned_at"],
                    previous.get("committed_at"),
                )
        return int(result.split()[-1]) > 0

    async def mark_trace_rewritten(self, key: str) -> int:
        """The key was written again: rows written from now on keep its name. Returns the ledger rows stamped.

        One UPDATE. Only the first write after a purge stamps (a later one must not move the stamp forward, or it
        would scrub this life's earlier rows); a key that was never purged has no row and nothing happens; a row is
        never deleted. The stamp is the database's clock (`date_part('epoch', clock_timestamp())`, one clock for every worker), but never earlier than 1 ms after the row's `purged_at`: a
        purge's own event carries `purged_at` as its time, so it is always older than the stamp and is scrubbed whatever
        the clocks say.

        Raises `trace_pepper_unavailable` when the store has no usable salt; the runtime stamps BEFORE the durable write
        (`ProjectRuntimeManager._stamp_trace_before_write`), refuses the write when a store that has a salt fails here,
        and counts the stamp it could not make when there is no salt.
        """
        from bilinc.core.trace import key_digest

        if self.trace_salt is None:
            # No usable salt (no pepper, or one that does not match the store): the stamp cannot be made. Raised, not
            # returned as 0, so the caller counts and logs a stamp that was lost instead of dropping it silently.
            raise ValueError("trace_pepper_unavailable")
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute(
                f"UPDATE trace_purged SET rewritten_at = GREATEST({self._DB_EPOCH_SQL}, purged_at + 0.001) "
                "WHERE digest = $1 AND rewritten_at IS NULL",
                key_digest(self.trace_salt, key),
            )
        return int(result.split()[-1])

    async def trace_purge_rows(
        self,
        *,
        digests: Optional[List[str]] = None,
        unfinished_only: bool = False,
        committed_only: bool = False,
        limit: Optional[int] = None,
    ) -> List[dict]:
        """Ledger rows as `[{digest, purged_at, rewritten_at, cleaned_at, committed_at}]`, oldest purge first.

        `digests` narrows to those keys; `committed_only` keeps the rows whose purge is committed; `unfinished_only`
        keeps the committed rows whose tombstone is unfinished (`cleaned_at` NULL); `limit` caps the count. A pending
        row (`committed_at` NULL) is returned only when neither flag is set.
        """
        if digests is not None and not digests:
            return []
        if not self._initialized:
            await self.init()
        clauses: list[str] = []
        params: list = []
        if digests is not None:
            params.append(list(digests))
            clauses.append(f"digest = ANY(${len(params)}::text[])")
        if committed_only or unfinished_only:
            clauses.append("committed_at IS NOT NULL")
        if unfinished_only:
            clauses.append("cleaned_at IS NULL")
        sql = "SELECT digest, purged_at, rewritten_at, cleaned_at, committed_at FROM trace_purged"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY purged_at, digest"
        if limit is not None:
            params.append(int(limit))
            sql += f" LIMIT ${len(params)}"
        async with self._trace_conn() as conn:
            records = await conn.fetch(sql, *params)
        return [dict(record) for record in records]

    async def mark_trace_cleaned(self, digest: str, purged_at: float, rewritten_at: Optional[float]) -> bool:
        """Say the tombstone of the rows written before the purge has finished: `cleaned_at = now`.

        Compare-and-set on the ledger state the tombstone ran against (`purged_at` and `rewritten_at` as read, and the
        row committed): a new purge or a rewrite since then leaves the row pending for another pass. Returns whether the
        row was stamped.
        """
        if not self._initialized:
            await self.init()
        async with self._trace_conn() as conn:
            result = await conn.execute(
                "UPDATE trace_purged SET cleaned_at = $4 WHERE digest = $1 AND purged_at = $2 "
                "AND rewritten_at IS NOT DISTINCT FROM $3::double precision AND committed_at IS NOT NULL",
                digest,
                float(purged_at),
                rewritten_at,
                time.time(),
            )
        return int(result.split()[-1]) > 0

    async def trace_purged_digests(self, digests: List[str], *, committed_only: bool = False) -> Dict[str, Optional[float]]:
        """The ledger rows for these key digests as `{digest: rewritten_at or None}`: one query for the whole list.

        Pending and committed rows both count (the scrub that hides names applies to both); `committed_only` keeps the
        committed ones (what a stored row may be rewritten for).
        """
        if not digests:
            return {}
        if not self._initialized:
            await self.init()
        extra = " AND committed_at IS NOT NULL" if committed_only else ""
        async with self.pool.acquire() as conn:
            records = await conn.fetch(
                f"SELECT digest, rewritten_at FROM trace_purged WHERE digest = ANY($1::text[]){extra}", list(digests)
            )
        return {record["digest"]: record["rewritten_at"] for record in records}

    async def delete_claims_for_memory_key(self, memory_key: str) -> int:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            result = await conn.execute("DELETE FROM bilinc_claims WHERE memory_key = $1", memory_key)
        return int(result.split()[-1])

    async def deactivate_claims_for_memory_key(self, memory_key: str, keep_ids: list[str] | None = None) -> int:
        if not self._initialized:
            await self.init()
        keep_ids = keep_ids or []
        async with self.pool.acquire() as conn:
            if keep_ids:
                result = await conn.execute(
                    """
                    UPDATE bilinc_claims
                    SET active = false, updated_at = $1
                    WHERE memory_key = $2 AND NOT (id = ANY($3::text[]))
                    """,
                    time.time(),
                    memory_key,
                    keep_ids,
                )
            else:
                result = await conn.execute(
                    "UPDATE bilinc_claims SET active = false, updated_at = $1 WHERE memory_key = $2",
                    time.time(),
                    memory_key,
                )
        return int(result.split()[-1])

    async def list_all(self) -> List[MemoryEntry]:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            # Only what _row_to_entry reads: recall calls this per pass, and the embedding and tsv
            # columns were most of the bytes on the wire.
            rows = await conn.fetch(
                f"SELECT {_ENTRY_COLUMNS} FROM bilinc_entries ORDER BY importance DESC, created_at DESC"
            )
            return [self._row_to_entry(r) for r in rows]

    @staticmethod
    def _page_filters(
        prefix: Optional[str],
        memory_type: Optional[str],
        updated_after: Optional[float],
        updated_before: Optional[float],
        sources: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
    ) -> tuple[list[str], list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        def bind(value: Any) -> str:
            params.append(value)
            return f"${len(params)}"

        if prefix:
            # left() instead of LIKE: no wildcard escaping, `_`/`%` stay literal.
            clauses.append(f"left(key, {bind(len(prefix))}) = {bind(prefix)}")
        if memory_type:
            clauses.append(f"memory_type = {bind(memory_type)}")
        if updated_after is not None:
            clauses.append(f"updated_at > {bind(float(updated_after))}")
        if updated_before is not None:
            clauses.append(f"updated_at < {bind(float(updated_before))}")
        if sources is not None:
            # Same effective source as SQLiteBackend._page_filters: the source
            # column, else a string metadata.source, else '' (no source).
            clauses.append(
                "COALESCE(NULLIF(source, ''), CASE WHEN jsonb_typeof(metadata -> 'source') = 'string' "
                "THEN NULLIF(metadata ->> 'source', '') END, '') "
                f"= ANY({bind(list(sources))}::text[])"
            )
        if exclude_sources:
            # Rows with no source compare as '' and stay.
            clauses.append(
                "COALESCE(NULLIF(source, ''), CASE WHEN jsonb_typeof(metadata -> 'source') = 'string' "
                "THEN NULLIF(metadata ->> 'source', '') END, '') "
                f"<> ALL({bind(list(exclude_sources))}::text[])"
            )
        return clauses, params

    async def list_page(
        self,
        *,
        prefix: Optional[str] = None,
        memory_type: Optional[str] = None,
        updated_after: Optional[float] = None,
        updated_before: Optional[float] = None,
        sources: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
        after_key: Optional[str] = None,
        after_updated: Optional[float] = None,
        order: str = "key",
        limit: int = 50,
    ) -> List[MemoryEntry]:
        """Return one page of entries, by key or update time (see SQLiteBackend.list_page)."""
        if not self._initialized:
            await self.init()
        clauses, params = self._page_filters(prefix, memory_type, updated_after, updated_before, sources, exclude_sources)
        # COLLATE "C" (byte order) on both the cursor comparison and ORDER BY,
        # so paging agrees with SQLite regardless of the database's locale.
        if order == "key":
            if after_key is not None:
                params.append(after_key)
                clauses.append(f'key COLLATE "C" > ${len(params)}')
            order_by = 'key COLLATE "C" ASC'
        elif order in ("newest", "oldest"):
            before, direction = ("<", "DESC") if order == "newest" else (">", "ASC")
            if after_key is not None:
                params.extend([float(after_updated or 0.0), after_key])
                stamp, key_at = f"${len(params) - 1}", f"${len(params)}"
                clauses.append(
                    f"(COALESCE(updated_at, 0) {before} {stamp} "
                    f'OR (COALESCE(updated_at, 0) = {stamp} AND key COLLATE "C" > {key_at}))'
                )
            order_by = f'COALESCE(updated_at, 0) {direction}, key COLLATE "C" ASC'
        else:
            raise ValueError(f"unknown list order: {order}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        sql = f"SELECT {_ENTRY_COLUMNS} FROM bilinc_entries {where} ORDER BY {order_by} LIMIT ${len(params)}"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
            return [self._row_to_entry(r) for r in rows]

    async def count_filtered(
        self,
        *,
        prefix: Optional[str] = None,
        memory_type: Optional[str] = None,
        updated_after: Optional[float] = None,
        updated_before: Optional[float] = None,
        sources: Optional[List[str]] = None,
        exclude_sources: Optional[List[str]] = None,
    ) -> int:
        if not self._initialized:
            await self.init()
        clauses, params = self._page_filters(prefix, memory_type, updated_after, updated_before, sources, exclude_sources)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self.pool.acquire() as conn:
            return int(await conn.fetchval(f"SELECT COUNT(*) FROM bilinc_entries {where}", *params))

    async def load_by_type(self, memory_type: Any, limit: int = 100) -> List[MemoryEntry]:
        """Load entries by memory type."""
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_ENTRY_COLUMNS} FROM bilinc_entries WHERE memory_type = $1 ORDER BY importance DESC, created_at DESC LIMIT $2",
                memory_type.value if hasattr(memory_type, 'value') else str(memory_type),
                limit
            )
            return [self._row_to_entry(r) for r in rows]
    async def stats(self) -> Dict[str, Any]:
        if not self._initialized:
            await self.init()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT 
                    COUNT(*) as total,
                    COUNT(*) FILTER (WHERE is_verified) as verified,
                    COUNT(*) FILTER (WHERE current_strength < 0.3) as stale,
                    COUNT(*) FILTER (WHERE conflict_id IS NOT NULL) as conflicts
                FROM bilinc_entries
            """)
            by_type_rows = await conn.fetch(
                "SELECT memory_type, COUNT(*) AS cnt FROM bilinc_entries GROUP BY memory_type"
            )
            version_row = await conn.fetchrow(
                "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
            )
            stats = dict(row) if row else {}
            return {
                "total_entries": stats.get("total", 0),
                "verified_entries": stats.get("verified", 0),
                "stale_entries": stats.get("stale", 0),
                "conflicts": stats.get("conflicts", 0),
                "by_type": {r["memory_type"]: r["cnt"] for r in by_type_rows},
                "schema_version": version_row["version"] if version_row else 0,
                "dsn": _redact_dsn(self.dsn),
            }
    @staticmethod
    def _decode_value(raw):
        """Decode stored JSON values, accepting legacy raw text rows as strings."""
        if raw is None:
            return None
        import json
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    def _row_to_entry(self, row) -> MemoryEntry:
        """Convert database row to MemoryEntry."""
        import json
        value = self._decode_value(row["value"])
        metadata = json.loads(row.get("metadata", "{}")) if row.get("metadata") else {}
        ccs_json = json.loads(row.get("ccs_dimensions", "{}")) if row.get("ccs_dimensions") else {}
        return MemoryEntry(
            id=row["id"],
            key=row["key"],
            memory_type=MemoryType(row["memory_type"]),
            value=value,
            metadata=metadata,
            ccs_dimensions={k: v for k, v in ccs_json.items()},
            source=row.get("source", ""),
            session_id=row.get("session_id", ""),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            last_accessed=float(row.get("last_accessed", 0)),
            access_count=row.get("access_count", 0),
            valid_at=float(row["valid_at"]) if row.get("valid_at") else None,
            invalid_at=float(row["invalid_at"]) if row.get("invalid_at") else None,
            ttl=float(row["ttl"]) if row.get("ttl") else None,
            is_verified=row.get("is_verified", False),
            verification_score=float(row.get("verification_score", 0)),
            verification_method=row.get("verification_method", ""),
            importance=float(row.get("importance", 1.0)),
            decay_rate=float(row.get("decay_rate", 0.01)),
            current_strength=float(row.get("current_strength", 1.0)),
            conflict_id=row.get("conflict_id"),
            superseded_by=row.get("superseded_by"),
        )
    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
