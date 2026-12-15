"""
SQLite storage backend for Bilinc.

Local-first, zero-setup persistence for Bilinc memory.
Supports all 5 brain-mimetic memory types with typed tables.
"""
from __future__ import annotations

import asyncio
import json
import logging
try:
    import pysqlite3 as sqlite3  # macOS: has SQLITE_ENABLE_LOAD_EXTENSION
except ImportError:
    import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core.event_ledger import MemoryEvent, create_memory_event, event_from_dict, stable_json
from bilinc.core.statements import STATEMENT_COLUMNS, Decision, Statement
from bilinc.core.trace import (
    PEPPER_CHECK_NAME,
    PEPPER_ENV,
    derive_trace_salt,
    pepper_fingerprint,
    pepper_verdict,
    trace_pepper,
)
from bilinc.storage.backend import StorageBackend

# Cap for the -wal file after a checkpoint resets it (SQLite keeps the high-water size otherwise).
JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024
# The WAL-reset race (sqlite.org/wal.html, "WAL-reset bug") is fixed in SQLite 3.51.3.
WAL_RESET_FIX_VERSION = (3, 51, 3)
_wal_reset_warned = False


def warn_if_sqlite_lacks_wal_reset_fix() -> None:
    """Log once when the linked SQLite predates the WAL-reset fix; several processes share one file."""
    global _wal_reset_warned
    if _wal_reset_warned or sqlite3.sqlite_version_info >= WAL_RESET_FIX_VERSION:
        return
    _wal_reset_warned = True
    logger.warning(
        "SQLite %s predates the WAL-reset fix (3.51.3); run Bilinc on an interpreter with a newer SQLite "
        "when several processes share one database.",
        sqlite3.sqlite_version,
    )

logger = logging.getLogger(__name__)

PURGED_EVENT_PAYLOAD = stable_json({"purged": True})
FTS_V2_TABLE = "mem_fts_v2"
# Porter keeps English inflections together (``running`` finds ``run``); it
# runs after unicode61 has folded case and diacritics. Turkish suffixes are
# handled at query time with prefix terms (see ``HybridSearch.keyword_search``).
FTS_V2_TOKENIZER = "porter unicode61 remove_diacritics 2"


def FTS_V2_TEXT_SQL(column: str) -> str:
    """SQL for the text ``mem_fts_v2`` indexes from a ``memories.value`` column.

    Values are stored as ``json.dumps`` output, which escapes every non-ASCII
    character (``girişimci`` is stored as ``giri\\u015fimci``), so indexing the
    raw column made Turkish words unsearchable. This decodes the JSON in SQL:
    every string and number in the value, in document order. A value that is
    not JSON is indexed as it is. The fold lives in SQL rather than in Python
    so rows written by older code, or by tools that write the table directly,
    are indexed the same way. ``unicode61 remove_diacritics 2`` then ignores
    case and diacritics; the dotless ``ı`` has no decomposition, so it is
    replaced here (see ``bilinc.core.text_fold``).
    """
    decoded = (
        f"CASE WHEN json_valid({column}) THEN "
        f"(SELECT group_concat(atom, ' ') FROM json_tree({column}) WHERE type IN ('text', 'integer', 'real')) "
        f"ELSE COALESCE({column}, '') END"
    )
    return f"replace(replace(COALESCE({decoded}, ''), 'ı', 'i'), 'İ', 'i')"


def FTS_V2_KEY_SQL(column: str) -> str:
    return f"replace(replace(COALESCE({column}, ''), 'ı', 'i'), 'İ', 'i')"


class SQLiteBackend(StorageBackend):
    """
    SQLite-backed persistent storage.
    - Single 'memories' table with JSON column for values
    - Indexed by key, memory_type, importance, current_strength
    - WAL mode for concurrent reads
    - Schema versioning with automatic migrations
    """

    SCHEMA_VERSION = 2
    # A full sweep leaves recently saved or relinked entities alone (by updated_at):
    # another process may be about to link a mention to one.
    ORPHAN_SWEEP_MIN_AGE_SECONDS = 3600.0

    def __init__(self, db_path: str = "bilinc.db", trace_scope: Optional[str] = None):
        self.db_path = Path(db_path).expanduser()
        self._conn = None
        #: What the trace salt is derived for: the project's tenant schema name in the hosted runtime,
        #: else the database file's resolved path. Never stored in the database.
        self.trace_scope = trace_scope
        #: Per-database salt for trace key commitments, derived from the server pepper at init(); never stored,
        #: never returned by any API. None when no pepper is configured (trace digests then fail closed).
        self.trace_salt: Optional[bytes] = None
        #: True when the stored digests were made with another pepper than the current one (see `_check_trace_pepper`):
        #: the salt is then withheld (`trace_salt` stays None) so no trace row is written and no purge is attempted.
        self.trace_pepper_mismatch: bool = False
        #: `pepper_fingerprint` of the store's derived salt, so of pepper and scope (see `_check_trace_pepper`); None without a pepper.
        self._trace_fingerprint: Optional[str] = None

    @property
    def audit_db_path(self) -> str:
        """Audit trail should live in the same SQLite file for exact state recovery."""
        return str(self.db_path)
    
    def _get_conn(self):
        if self._conn is None:
            raise RuntimeError("Backend not initialized. Call .init() first.")
        return self._conn
    
    def _derive_trace_salt(self) -> None:
        pepper = trace_pepper()
        scope = self.trace_scope or str(self.db_path.resolve())
        self.trace_salt = derive_trace_salt(pepper, scope) if pepper else None
        self._trace_fingerprint = pepper_fingerprint(self.trace_salt) if self.trace_salt else None
        if pepper is None and self.trace_scope is not None:
            # Only a hosted store (the runtime sets a scope) is meant to trace; local MCP/CLI use is not a misconfiguration.
            logger.warning("%s is not set or invalid: trace rows will not be written and purges are refused", PEPPER_ENV)

    def _check_trace_pepper(self) -> None:
        """Decide whether the current pepper and scope are the ones this store's trace data was made with; on a mismatch withhold the salt.

        A rotated or wrong `BILINC_TRACE_PEPPER` (or a store moved to another scope) gives another salt, so every
        stored digest would silently miss: a purge would find nothing and report success. The store keeps a fingerprint
        of its derived salt (`pepper_fingerprint`, one `trace_meta` row, never the pepper or the salt) and compares it
        when it opens; while digest rows exist one of them is recomputed as well. A store with trace rows but no
        fingerprint cannot be verified and fails closed; a fresh one gets the fingerprint (see `pepper_verdict`). On a
        mismatch the store is trace-unready: `trace_salt` is None (no rows are written, tombstones refuse) and
        `trace_pepper_mismatch` is True (a purge answers `trace_pepper_mismatch`).
        """
        self.trace_pepper_mismatch = False
        if self.trace_salt is None or self._trace_fingerprint is None:
            return
        c = self._get_conn()
        found = c.execute("SELECT value FROM trace_meta WHERE name = ?", (PEPPER_CHECK_NAME,)).fetchone()
        stored = found[0] if found else None
        row_matches = self._stored_digest_matches_salt() if stored is not None else None
        has_rows = False
        if stored is None:
            has_rows = (
                c.execute("SELECT EXISTS (SELECT 1 FROM trace_events) OR EXISTS (SELECT 1 FROM trace_purged)").fetchone()[0]
                == 1
            )
        ok, write = pepper_verdict(
            stored=stored, current=self._trace_fingerprint, row_matches=row_matches, has_rows=has_rows
        )
        if write:
            c.execute("INSERT OR IGNORE INTO trace_meta (name, value) VALUES (?, ?)", (PEPPER_CHECK_NAME, self._trace_fingerprint))
            c.commit()
            # Another process may have written its own first: the stored value decides, whoever got there first.
            winner = c.execute("SELECT value FROM trace_meta WHERE name = ?", (PEPPER_CHECK_NAME,)).fetchone()
            ok = winner is not None and winner[0] == self._trace_fingerprint
        if not ok:
            self.trace_pepper_mismatch = True
            self.trace_salt = None
            logger.warning(
                "%s does not match this trace log (a rotated or wrong pepper, a store moved to another scope, or a "
                "store whose pepper cannot be verified): trace is disabled for this store until the original pepper "
                "is restored (scope %s)",
                PEPPER_ENV,
                self.trace_scope or "local",
            )

    def _stored_digest_matches_salt(self) -> Optional[bool]:
        """Whether one stored key digest recomputes from its name under the current salt; None when no row can tell."""
        from bilinc.core.trace import stored_digest_matches_salt

        c = self._get_conn()
        row = c.execute("SELECT payload, key_digest, result_key_digests FROM trace_events WHERE key_digest IS NOT NULL LIMIT 1").fetchone()
        if row is None:
            row = c.execute(
                "SELECT payload, key_digest, result_key_digests FROM trace_events WHERE result_key_digests IS NOT NULL LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        results = json.loads(row["result_key_digests"]) if row["result_key_digests"] else None
        return stored_digest_matches_salt(json.loads(row["payload"] or "{}"), row["key_digest"], results, self.trace_salt)

    async def init(self) -> None:
        self._derive_trace_salt()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # FastAPI/TestClient can serve consecutive requests from a worker thread
        # different from the initializer thread. The backend is shared per
        # project runtime, so allow that hand-off instead of failing recall with
        # SQLite's thread-affinity guard.
        self._conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Without a limit the -wal file keeps its high-water size forever after one burst.
        self._conn.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}")
        warn_if_sqlite_lacks_wal_reset_fix()
        # Overwrite deleted content instead of leaving it in free space, so a
        # forgotten or purged value does not survive in the file's pages.
        self._conn.execute("PRAGMA secure_delete=ON")

        # No extension is loaded and extension loading stays off: the old sqlite-vec vector table
        # (vec_bilinc) is no longer read or written, and SQL must not be able to call load_extension().

        # Schema versioning table
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER PRIMARY KEY,
                applied_at REAL NOT NULL
            )
        """)

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                key TEXT UNIQUE NOT NULL,
                memory_type TEXT NOT NULL,
                value TEXT,
                metadata TEXT DEFAULT '{}',
                ccs_dimensions TEXT DEFAULT '{}',
                source TEXT DEFAULT '',
                session_id TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_accessed REAL DEFAULT 0.0,
                access_count INTEGER DEFAULT 0,
                valid_at REAL,
                invalid_at REAL,
                ttl REAL,
                is_verified INTEGER DEFAULT 0,
                verification_score REAL DEFAULT 0.0,
                verification_method TEXT DEFAULT '',
                importance REAL DEFAULT 1.0,
                decay_rate REAL DEFAULT 0.01,
                current_strength REAL DEFAULT 1.0,
                conflict_id TEXT,
                superseded_by TEXT
            )
        """)
        
        for idx_name, col in [
            ("idx_type", "memory_type"), ("idx_key", "key"),
            ("idx_strength", "current_strength"), ("idx_importance", "importance"),
            ("idx_updated_at", "updated_at"),
        ]:
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON memories ({col})")

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS eval_candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                schema_version INTEGER NOT NULL DEFAULT 1,
                tool_name TEXT NOT NULL,
                query TEXT NOT NULL,
                retrieved_keys TEXT NOT NULL DEFAULT '[]',
                retrieved_scores TEXT NOT NULL DEFAULT '[]',
                memory_types TEXT NOT NULL DEFAULT '[]',
                latency_ms INTEGER NOT NULL DEFAULT 0,
                detail TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_candidates_created_at ON eval_candidates (created_at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_candidates_tool ON eval_candidates (tool_name)")

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_events (
                id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                specversion TEXT NOT NULL,
                type TEXT NOT NULL,
                source TEXT NOT NULL,
                subject TEXT NOT NULL,
                time REAL NOT NULL,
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
                payload_json TEXT NOT NULL DEFAULT '{}',
                audit_log_id INTEGER,
                prev_event_hash TEXT,
                event_hash TEXT NOT NULL,
                checkpoint_root TEXT,
                datacontenttype TEXT NOT NULL DEFAULT 'application/json'
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_events_time ON memory_events (time, id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_events_operation ON memory_events (operation)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_events_memory_key ON memory_events (memory_key)")

        # Append-only trace log (spec 5.1): inserts, reads and the sealed_by stamp; nothing else.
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
                prompt_id TEXT,
                tool_use_id TEXT,
                ref_id TEXT,
                payload TEXT NOT NULL DEFAULT '{}',
                sealed_by TEXT,
                event_hash TEXT NOT NULL,
                key_digest TEXT,
                result_key_digests TEXT
            )
        """)
        # Derived lookup columns (keyed digests only, never names, and not part of `event_hash`): a purge finds the
        # rows naming a key by its digest. `result_key_digests` is a JSON array aligned with `payload.results`. They
        # are written with every row, so there is nothing to backfill.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trace_events_key_digest ON trace_events (key_digest) WHERE key_digest IS NOT NULL"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_prompt ON trace_events (session_id, prompt_id, at)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_ref ON trace_events (ref_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_trace_events_kind_at ON trace_events (kind, at)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trace_events_unsealed ON trace_events (at, id) WHERE sealed_by IS NULL"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trace_events_sealed_by ON trace_events (sealed_by) WHERE sealed_by IS NOT NULL"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_trace_events_idem ON trace_events (session_id, tool_use_id, kind) "
            "WHERE tool_use_id IS NOT NULL"
        )
        self._conn.commit()

        # Keys purged from the trace log, by keyed digest only (spec 12): every writer and every seal checks it. A row
        # stays once a purge has happened (only removed to undo a mark whose purge failed with the key alive);
        # `rewritten_at` is stamped when the key is written again (NULL while the purge is the last word),
        # `committed_at` once the purge's removal and history purge have succeeded (NULL = pending: the row only hides
        # names, no stored row is rewritten for it), `cleaned_at` once the tombstone of the rows written before the
        # purge has finished (NULL until then).
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS trace_purged ("
            "digest TEXT PRIMARY KEY, purged_at REAL NOT NULL, rewritten_at REAL, cleaned_at REAL, committed_at REAL)"
        )
        # The pepper fingerprint (never the pepper or a salt): see `_check_trace_pepper`.
        self._conn.execute("CREATE TABLE IF NOT EXISTS trace_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        # Idempotent cloud writes (contract v2): one claim row per request id, inserted right before the write's first
        # store write. `result` (JSON) stays NULL until the write has completed; a key purge sets `memory_key` and
        # `result` of that key's rows to NULL. Rows are never deleted.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS write_requests ("
            "request_id TEXT PRIMARY KEY, route TEXT NOT NULL, memory_key TEXT, result TEXT, "
            "claimed_at REAL NOT NULL, completed_at REAL)"
        )
        # What memories say about one attribute of one subject, and people's answers about it (see the Postgres backend).
        for statement in (
            "CREATE TABLE IF NOT EXISTS statements ("
            "id TEXT PRIMARY KEY, slot TEXT NOT NULL, memory_key TEXT NOT NULL, subject TEXT NOT NULL, "
            "attribute TEXT NOT NULL, value TEXT NOT NULL, observed_at REAL NOT NULL, written_at REAL NOT NULL, "
            "source TEXT NOT NULL, source_ref TEXT NOT NULL, evidence TEXT NOT NULL, live INTEGER NOT NULL, seen_at REAL NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_statements_slot ON statements(slot)",
            "CREATE INDEX IF NOT EXISTS idx_statements_memory_key ON statements(memory_key)",
            "CREATE TABLE IF NOT EXISTS statement_decisions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, statement_id TEXT NOT NULL, slot TEXT NOT NULL, memory_key TEXT NOT NULL, "
            "decision TEXT NOT NULL, actor_id_hash TEXT NOT NULL, at REAL NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_statement_decisions_slot ON statement_decisions(slot)",
            "CREATE INDEX IF NOT EXISTS idx_statement_decisions_memory_key ON statement_decisions(memory_key)",
        ):
            self._conn.execute(statement)
        self._conn.commit()
        self._check_trace_pepper()

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS claims (
                id TEXT PRIMARY KEY,
                memory_key TEXT NOT NULL,
                holder TEXT NOT NULL,
                subject TEXT NOT NULL,
                claim TEXT NOT NULL,
                kind TEXT NOT NULL,
                confidence REAL NOT NULL DEFAULT 0.5,
                valid_at REAL,
                invalid_at REAL,
                source TEXT DEFAULT '',
                provenance_id TEXT DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                superseded_by TEXT,
                metadata TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        for idx_name, col in [
            ("idx_claims_memory_key", "memory_key"),
            ("idx_claims_holder_active", "holder, active"),
            ("idx_claims_subject_active", "subject, active"),
            ("idx_claims_kind_active", "kind, active"),
        ]:
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON claims ({col})")

        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS entities (
                id TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                entity_type TEXT NOT NULL DEFAULT 'unknown',
                aliases TEXT NOT NULL DEFAULT '[]',
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entities_canonical_name ON entities (canonical_name)")
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS entity_mentions (
                id TEXT PRIMARY KEY,
                entity_id TEXT NOT NULL,
                memory_key TEXT NOT NULL,
                mention_text TEXT NOT NULL,
                source TEXT DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0.5,
                created_at REAL NOT NULL
            )
        """)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_mentions_entity_id ON entity_mentions (entity_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_entity_mentions_memory_key ON entity_mentions (memory_key)")

        # FTS5 full-text search (insert trigger only - simple and reliable)
        try:
            self._conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts
                USING fts5(key, value_text, tokenize='porter unicode61')
            """)
            self._conn.execute("""
                CREATE TRIGGER IF NOT EXISTS mem_fts_insert AFTER INSERT ON memories BEGIN
                    INSERT OR REPLACE INTO mem_fts(rowid, key, value_text)
                    VALUES (new.rowid, new.key, COALESCE(new.value, ''));
                END
            """)
            self._conn.execute("""
                CREATE TRIGGER IF NOT EXISTS mem_fts_update AFTER UPDATE ON memories BEGIN
                    DELETE FROM mem_fts WHERE rowid = old.rowid;
                    INSERT INTO mem_fts(rowid, key, value_text)
                    VALUES (new.rowid, new.key, COALESCE(new.value, ''));
                END
            """)
            self._conn.execute("""
                CREATE TRIGGER IF NOT EXISTS mem_fts_delete AFTER DELETE ON memories BEGIN
                    DELETE FROM mem_fts WHERE rowid = old.rowid;
                END
            """)

        except Exception:
            pass  # FTS5 not available
        # Version 2 is the Turkish-aware index; a database without it stays at 1
        # and the next open tries again.
        target_version = self.SCHEMA_VERSION if self._ensure_fts_v2() else 1

        # Record schema version if not already present
        current = self._conn.execute("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1").fetchone()
        if current is None or current["version"] < target_version:
            self._conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                (target_version, time.time())
            )

        # Writes prune only the entities they touch. Orphans left by older versions
        # are swept once per database, not on every open: many short-lived processes
        # share one file, and a full sweep on each open would contend for the lock.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS maintenance (name TEXT PRIMARY KEY, done_at REAL NOT NULL)"
        )
        if self._conn.execute("SELECT 1 FROM maintenance WHERE name = 'orphan_entity_sweep'").fetchone() is None:
            self._prune_orphan_entities(self._conn, older_than=self.ORPHAN_SWEEP_MIN_AGE_SECONDS)
            self._conn.execute(
                "INSERT OR IGNORE INTO maintenance (name, done_at) VALUES ('orphan_entity_sweep', ?)", (time.time(),)
            )
        self._conn.commit()

    def _ensure_fts_v2(self) -> bool:
        """Create and fill the Turkish-aware full-text index once per database.

        Many processes open the same file, so the check and the one-time fill
        run inside one write transaction: a second process waits, then finds
        the table and only re-asserts the triggers. The legacy ``mem_fts``
        table stays in place for processes still running older code.

        Returns whether the index and its triggers are in place. Recall falls
        back to the legacy index when they are not.
        """
        c = self._conn
        c.commit()
        try:
            c.execute("BEGIN IMMEDIATE")
            exists = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (FTS_V2_TABLE,)
            ).fetchone()
            if exists is None:
                c.execute(
                    f"CREATE VIRTUAL TABLE {FTS_V2_TABLE} "
                    f"USING fts5(key, body, tokenize='{FTS_V2_TOKENIZER}')"
                )
                c.execute(
                    f"INSERT INTO {FTS_V2_TABLE}(rowid, key, body) "
                    f"SELECT rowid, {FTS_V2_KEY_SQL('memories.key')}, {FTS_V2_TEXT_SQL('memories.value')} FROM memories"
                )
            c.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {FTS_V2_TABLE}_insert AFTER INSERT ON memories BEGIN
                    INSERT INTO {FTS_V2_TABLE}(rowid, key, body)
                    VALUES (new.rowid, {FTS_V2_KEY_SQL('new.key')}, {FTS_V2_TEXT_SQL('new.value')});
                END
            """)
            # Only key and value feed the index; decay passes rewrite strength
            # columns often and must not re-index the row each time.
            c.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {FTS_V2_TABLE}_update AFTER UPDATE OF key, value ON memories BEGIN
                    DELETE FROM {FTS_V2_TABLE} WHERE rowid = old.rowid;
                    INSERT INTO {FTS_V2_TABLE}(rowid, key, body)
                    VALUES (new.rowid, {FTS_V2_KEY_SQL('new.key')}, {FTS_V2_TEXT_SQL('new.value')});
                END
            """)
            c.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {FTS_V2_TABLE}_delete AFTER DELETE ON memories BEGIN
                    DELETE FROM {FTS_V2_TABLE} WHERE rowid = old.rowid;
                END
            """)
            c.commit()
            return True
        except sqlite3.OperationalError as exc:
            c.rollback()
            reason = str(exc).lower()
            if "locked" in reason or "busy" in reason:
                logger.warning("Turkish-aware index not built, database busy; retrying on the next open: %s", exc)
            else:
                logger.warning("Turkish-aware index unavailable (FTS5 or JSON functions missing): %s", exc)
            return False
        except Exception as exc:
            c.rollback()
            logger.warning("Turkish-aware index not built: %s", exc)
            return False

    async def save(self, entry: MemoryEntry) -> bool:
        entry.last_accessed = time.time()
        entry.access_count += 1
        entry.updated_at = time.time()
        return await self.restore(entry)

    async def restore(self, entry: MemoryEntry) -> bool:
        """Store an entry exactly as provided, without mutating timestamps or counters."""
        c = self._get_conn()
        c.execute("""
            INSERT INTO memories (id, key, memory_type, value, metadata, ccs_dimensions,
                source, session_id, created_at, updated_at,
                last_accessed, access_count, valid_at, invalid_at, ttl,
                is_verified, verification_score, verification_method,
                importance, decay_rate, current_strength, conflict_id, superseded_by)
            VALUES (:id, :key, :memory_type, :value, :metadata, :ccs,
                :source, :session_id, :created_at, :updated_at,
                :last_accessed, :access_count, :valid_at, :invalid_at, :ttl,
                :is_verified, :verification_score, :verification_method,
                :importance, :decay_rate, :current_strength, :conflict_id, :superseded_by)
            ON CONFLICT(key) DO UPDATE SET
                memory_type=:memory_type, value=:value, metadata=:metadata, ccs_dimensions=:ccs,
                source=:source, session_id=:session_id,
                valid_at=:valid_at, invalid_at=:invalid_at, ttl=:ttl,
                updated_at=:updated_at, last_accessed=:last_accessed,
                access_count=:access_count,
                is_verified=:is_verified, verification_score=:verification_score,
                verification_method=:verification_method,
                importance=:importance, decay_rate=:decay_rate,
                current_strength=:current_strength,
                conflict_id=:conflict_id, superseded_by=:superseded_by
        """, {
            "id": entry.id, "key": entry.key, "memory_type": entry.memory_type.value,
            "value": json.dumps(entry.value) if entry.value is not None else None,
            "metadata": json.dumps(entry.metadata), "ccs": json.dumps(entry.ccs_dimensions),
            "source": entry.source, "session_id": entry.session_id,
            "created_at": entry.created_at, "updated_at": entry.updated_at,
            "last_accessed": entry.last_accessed, "access_count": entry.access_count,
            "valid_at": entry.valid_at, "invalid_at": entry.invalid_at, "ttl": entry.ttl,
            "is_verified": int(entry.is_verified),
            "verification_score": entry.verification_score,
            "verification_method": entry.verification_method,
            "importance": entry.importance, "decay_rate": entry.decay_rate,
            "current_strength": entry.current_strength,
            "conflict_id": entry.conflict_id, "superseded_by": entry.superseded_by,
        })
        c.commit()
        return True
    
    async def claim_maintenance(self, name: str, interval_seconds: float, now: Optional[float] = None) -> bool:
        """Claim a periodic job across every process sharing this file; True for exactly one claimant per interval."""
        now = time.time() if now is None else float(now)
        c = self._get_conn()
        cur = c.execute(
            """
            INSERT INTO maintenance (name, done_at) VALUES (?, ?)
            ON CONFLICT(name) DO UPDATE SET done_at = excluded.done_at
            WHERE maintenance.done_at <= ?
            """,
            (name, now, now - float(interval_seconds)),
        )
        c.commit()
        return cur.rowcount == 1

    async def apply_strength_updates(self, updates: List[Dict[str, Any]], chunk_size: int = 500) -> int:
        """Write decayed strength and decay metadata only, in a few transactions.

        Each update names the row's key with the updated_at and access_count it was read with.
        A row changed since that read is left alone, so a concurrent revise is never overwritten.
        """
        c = self._get_conn()
        written = 0
        for start in range(0, len(updates), max(1, int(chunk_size))):
            chunk = updates[start:start + max(1, int(chunk_size))]
            if not c.in_transaction:
                c.execute("BEGIN IMMEDIATE")
            try:
                for update in chunk:
                    row = c.execute(
                        "SELECT updated_at, access_count FROM memories WHERE key = ?", (update["key"],)
                    ).fetchone()
                    if row is None:
                        continue
                    if (self._epoch(row["updated_at"]) or 0.0) != update["updated_at"]:
                        continue
                    if row["access_count"] != update["access_count"]:
                        continue
                    cur = c.execute(
                        """
                        UPDATE memories SET current_strength = ?,
                            metadata = json_set(
                                CASE WHEN json_valid(metadata) AND json_type(metadata) = 'object'
                                     THEN metadata ELSE '{}' END,
                                '$.decay', json(?))
                        WHERE key = ?
                        """,
                        (update["current_strength"], json.dumps(update["decay"]), update["key"]),
                    )
                    written += cur.rowcount
                c.commit()
            except Exception:
                c.rollback()
                raise
            await asyncio.sleep(0)
        return written

    async def load(self, key: str) -> Optional[MemoryEntry]:
        row = self._get_conn().execute("SELECT * FROM memories WHERE key = ?", (key,)).fetchone()
        return self._row_to_entry(row) if row else None
    
    async def load_by_type(self, memory_type: MemoryType, limit: int = 100) -> List[MemoryEntry]:
        rows = self._get_conn().execute(
            "SELECT * FROM memories WHERE memory_type = ? ORDER BY importance DESC LIMIT ?",
            (memory_type.value, limit)
        ).fetchall()
        return [self._row_to_entry(r) for r in rows]
    
    async def load_high_priority(self, limit: int = 50) -> List[MemoryEntry]:
        rows = self._get_conn().execute("""
            SELECT * FROM memories WHERE (invalid_at IS NULL OR invalid_at > ?)
              AND current_strength > 0.1
            ORDER BY importance * current_strength DESC LIMIT ?
        """, (time.time(), limit)).fetchall()
        return [self._row_to_entry(r) for r in rows]
    

    async def load_stale(self):
        import time
        now = time.time()
        rows = self._get_conn().execute("""
            SELECT * FROM memories WHERE invalid_at IS NOT NULL AND invalid_at < ? OR current_strength < 0.1
            ORDER BY current_strength ASC
        """, (now,)).fetchall()
        return [self._row_to_entry(r) for r in rows]

    async def delete(self, key: str) -> bool:
        conn = self._get_conn()
        # Several statements, one transaction: a failure part way (the connection is shared) must not leave the
        # earlier DELETEs open for the next commit on this connection to make permanent.
        try:
            conn.execute("DELETE FROM claims WHERE memory_key = ?", (key,))
            conn.execute("DELETE FROM statements WHERE memory_key = ?", (key,))
            touched = self._entity_ids_for_memory_key(conn, key)
            conn.execute("DELETE FROM entity_mentions WHERE memory_key = ?", (key,))
            self._prune_orphan_entities(conn, touched)
            # Vectors are derived from the value; they go with it, not on the daemon's next pass.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_embeddings'").fetchone():
                conn.execute("DELETE FROM memory_embeddings WHERE memory_key = ?", (key,))
            r = conn.execute("DELETE FROM memories WHERE key = ?", (key,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return r.rowcount > 0

    def discard_open_transaction(self) -> bool:
        """Roll back a transaction that a failed call left open on the shared connection; returns whether there was one.

        A defensive call for failure handling, so that the next commit on this connection cannot make half of a
        failed change permanent.
        """
        conn = self._get_conn()
        if not conn.in_transaction:
            return False
        conn.rollback()
        return True

    async def delete_entity_mentions_for_memory_key(self, memory_key: str, prune: bool = True) -> int:
        """Delete a memory's mentions; ``prune=False`` leaves orphaned entities for the caller.

        With ``prune=False`` the entities lose their last mention while the caller
        re-adds it, so they are marked as just updated: the age-guarded full sweep
        leaves them alone in the meantime.
        """
        conn = self._get_conn()
        touched = self._entity_ids_for_memory_key(conn, memory_key)
        cursor = conn.execute("DELETE FROM entity_mentions WHERE memory_key = ?", (memory_key,))
        if prune:
            self._prune_orphan_entities(conn, touched)
        else:
            now = time.time()
            for start in range(0, len(touched), 500):
                chunk = touched[start:start + 500]
                conn.execute(
                    f"UPDATE entities SET updated_at = ? WHERE id IN ({','.join('?' * len(chunk))})", [now, *chunk]
                )
        conn.commit()
        return cursor.rowcount

    async def entity_ids_for_memory_key(self, memory_key: str) -> list:
        return self._entity_ids_for_memory_key(self._get_conn(), memory_key)

    async def prune_orphan_entities(self, entity_ids) -> int:
        """Delete those of ``entity_ids`` that no longer have any mention."""
        conn = self._get_conn()
        removed = self._prune_orphan_entities(conn, entity_ids)
        conn.commit()
        return removed

    @staticmethod
    def _entity_ids_for_memory_key(conn, memory_key: str) -> list:
        return [row[0] for row in conn.execute(
            "SELECT DISTINCT entity_id FROM entity_mentions WHERE memory_key = ?", (memory_key,)
        )]

    async def sweep_orphan_entities(self, older_than: Optional[float] = None, dry_run: bool = False) -> int:
        """Maintenance: delete every entity with no mentions (one full scan).

        Normal writes prune only the entities they touched, and ``init`` sweeps a
        database once; run this to clear orphans left by interrupted writes since.
        Entities saved or relinked within ``older_than`` seconds (default
        ORPHAN_SWEEP_MIN_AGE_SECONDS) are kept, since another process may be
        about to link them. With ``dry_run`` nothing is deleted and the count is returned.
        """
        conn = self._get_conn()
        age = self.ORPHAN_SWEEP_MIN_AGE_SECONDS if older_than is None else older_than
        if dry_run:
            return conn.execute(
                """
                SELECT COUNT(*) FROM entities
                WHERE updated_at < ?
                  AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = entities.id)
                """,
                (time.time() - age,),
            ).fetchone()[0]
        removed = self._prune_orphan_entities(conn, older_than=age)
        conn.commit()
        return removed

    async def purge_eval_candidates(self, memory_key: str) -> int:
        """Delete the capture rows that name ``memory_key`` (as a retrieved key, the query or ``detail.key``).

        The stored form of a key is ``scrub_query(key)``, so both spellings are matched. A row whose
        query only quotes a purged value, without naming the key, is not found (documented limit).
        """
        from bilinc.eval.capture import scrub_query

        keys = list(dict.fromkeys([memory_key, scrub_query(memory_key)]))
        marks = ",".join("?" * len(keys))
        conn = self._get_conn()
        cursor = conn.execute(
            f"""
            DELETE FROM eval_candidates
            WHERE query IN ({marks})
               OR (json_valid(retrieved_keys)
                   AND EXISTS (SELECT 1 FROM json_each(eval_candidates.retrieved_keys) WHERE value IN ({marks})))
               OR (json_valid(detail) AND json_extract(detail, '$.key') IN ({marks}))
            """,
            keys * 3,
        )
        conn.commit()
        return cursor.rowcount

    def _prune_orphan_entities(self, conn, entity_ids=None, older_than: float = 0.0) -> int:
        """Delete entities with no remaining mentions.

        With ``entity_ids`` only those candidates are checked (indexed lookups),
        which keeps a write O(mentions of that memory) instead of a scan of every
        entity and mention; without it the whole table is swept, skipping entities
        saved or relinked in the last ``older_than`` seconds.
        """
        if entity_ids is None:
            cursor = conn.execute(
                """
                DELETE FROM entities
                WHERE updated_at < ?
                  AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = entities.id)
                """,
                (time.time() - older_than,),
            )
            return cursor.rowcount
        removed = 0
        ids = list(dict.fromkeys(entity_ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            cursor = conn.execute(
                f"""
                DELETE FROM entities
                WHERE id IN ({marks})
                  AND NOT EXISTS (SELECT 1 FROM entity_mentions m WHERE m.entity_id = entities.id)
                """,
                chunk,
            )
            removed += cursor.rowcount
        return removed

    async def save_entity(self, entity) -> bool:
        from bilinc.core.entities import Entity

        if not isinstance(entity, Entity):
            raise TypeError("entity must be Entity")
        entity.updated_at = time.time()
        conn = self._get_conn()
        existing = conn.execute("SELECT aliases FROM entities WHERE id = ?", (entity.id,)).fetchone()
        aliases = list(entity.aliases)
        if existing:
            try:
                aliases.extend(json.loads(existing["aliases"] or "[]"))
            except Exception:
                pass
        deduped_aliases = []
        seen = set()
        for alias in aliases:
            key = " ".join(str(alias).strip().lower().split())
            if key and key not in seen:
                seen.add(key)
                deduped_aliases.append(str(alias).strip())
        conn.execute(
            """
            INSERT INTO entities (id, canonical_name, entity_type, aliases, metadata, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                canonical_name=excluded.canonical_name,
                entity_type=excluded.entity_type,
                aliases=excluded.aliases,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
                entity.id,
                entity.canonical_name,
                entity.entity_type,
                json.dumps(deduped_aliases),
                json.dumps(entity.metadata),
                entity.created_at,
                entity.updated_at,
            ),
        )
        conn.commit()
        return True

    async def add_entity_alias(self, entity_id: str, alias: str) -> bool:
        entity = await self.find_entity_by_id(entity_id)
        if entity is None:
            return False
        entity.aliases.append(alias)
        await self.save_entity(entity)
        return True

    async def save_entity_mention(self, mention) -> bool:
        from bilinc.core.entities import EntityMention

        if not isinstance(mention, EntityMention):
            raise TypeError("mention must be EntityMention")
        conn = self._get_conn()
        previous = conn.execute("SELECT entity_id FROM entity_mentions WHERE id = ?", (mention.id,)).fetchone()
        conn.execute(
            """
            INSERT INTO entity_mentions (id, entity_id, memory_key, mention_text, source, confidence, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                entity_id=excluded.entity_id,
                memory_key=excluded.memory_key,
                mention_text=excluded.mention_text,
                source=excluded.source,
                confidence=excluded.confidence
            """,
            (mention.id, mention.entity_id, mention.memory_key, mention.mention_text, mention.source, mention.confidence, mention.created_at),
        )
        if previous is not None and previous[0] != mention.entity_id:
            self._prune_orphan_entities(conn, [previous[0]])  # the mention moved; its old entity may be orphaned
        conn.commit()
        return True

    async def find_entity_by_id(self, entity_id: str):
        row = self._get_conn().execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
        return self._row_to_entity(row) if row else None

    async def find_entity(self, name: str):
        normalized = " ".join(str(name).strip().lower().split())
        rows = self._get_conn().execute("SELECT * FROM entities").fetchall()
        for row in rows:
            entity = self._row_to_entity(row)
            names = [entity.canonical_name, *entity.aliases]
            if any(" ".join(candidate.strip().lower().split()) == normalized for candidate in names):
                return entity
        return None

    async def list_entity_mentions(self, entity_id: str | None = None, memory_key: str | None = None, limit: int = 100):
        sql = "SELECT * FROM entity_mentions WHERE 1=1"
        params: list[object] = []
        if entity_id is not None:
            sql += " AND entity_id = ?"
            params.append(entity_id)
        if memory_key is not None:
            sql += " AND memory_key = ?"
            params.append(memory_key)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        rows = self._get_conn().execute(sql, tuple(params)).fetchall()
        return [self._row_to_entity_mention(row) for row in rows]

    async def list_memories_for_entity(self, name: str, limit: int = 100) -> list[str]:
        entity = await self.find_entity(name)
        if entity is None:
            return []
        rows = self._get_conn().execute(
            "SELECT DISTINCT memory_key FROM entity_mentions WHERE entity_id = ? ORDER BY created_at DESC LIMIT ?",
            (entity.id, int(limit)),
        ).fetchall()
        return [row["memory_key"] for row in rows]

    def _row_to_entity(self, row):
        from bilinc.core.entities import Entity

        return Entity.from_dict({
            "id": row["id"],
            "canonical_name": row["canonical_name"],
            "entity_type": row["entity_type"],
            "aliases": json.loads(row["aliases"] or "[]"),
            "metadata": json.loads(row["metadata"] or "{}"),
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

    async def delete_claims_for_memory_key(self, memory_key: str) -> int:
        conn = self._get_conn()
        cursor = conn.execute("DELETE FROM claims WHERE memory_key = ?", (memory_key,))
        conn.commit()
        return cursor.rowcount

    async def deactivate_claims_for_memory_key(self, memory_key: str, keep_ids: list[str] | None = None) -> int:
        conn = self._get_conn()
        keep_ids = keep_ids or []
        if keep_ids:
            placeholders = ",".join("?" for _ in keep_ids)
            cursor = conn.execute(
                f"UPDATE claims SET active = 0, updated_at = ? WHERE memory_key = ? AND id NOT IN ({placeholders})",
                (time.time(), memory_key, *keep_ids),
            )
        else:
            cursor = conn.execute(
                "UPDATE claims SET active = 0, updated_at = ? WHERE memory_key = ?",
                (time.time(), memory_key),
            )
        conn.commit()
        return cursor.rowcount

    async def save_claim(self, claim) -> bool:
        from bilinc.core.models import Claim

        if not isinstance(claim, Claim):
            raise TypeError("claim must be Claim")
        conn = self._get_conn()
        claim.updated_at = time.time()
        conn.execute(
            """
            INSERT INTO claims (
                id, memory_key, holder, subject, claim, kind, confidence,
                valid_at, invalid_at, source, provenance_id, active, superseded_by,
                metadata, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                memory_key=excluded.memory_key,
                holder=excluded.holder,
                subject=excluded.subject,
                claim=excluded.claim,
                kind=excluded.kind,
                confidence=excluded.confidence,
                valid_at=excluded.valid_at,
                invalid_at=excluded.invalid_at,
                source=excluded.source,
                provenance_id=excluded.provenance_id,
                active=excluded.active,
                superseded_by=excluded.superseded_by,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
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
                int(claim.active),
                claim.superseded_by,
                json.dumps(claim.metadata),
                claim.created_at,
                claim.updated_at,
            ),
        )
        conn.commit()
        return True

    async def list_claims(
        self,
        holder: str | None = None,
        subject: str | None = None,
        kind: str | None = None,
        active: bool | None = True,
        limit: int = 100,
    ):
        sql = "SELECT * FROM claims WHERE 1=1"
        params: list[object] = []
        if holder is not None:
            sql += " AND holder = ?"
            params.append(holder)
        if subject is not None:
            sql += " AND subject = ?"
            params.append(subject)
        if kind is not None:
            sql += " AND kind = ?"
            params.append(getattr(kind, "value", str(kind)))
        if active is not None:
            sql += " AND active = ?"
            params.append(int(active))
            if active:
                sql += " AND (valid_at IS NULL OR valid_at <= ?) AND (invalid_at IS NULL OR invalid_at > ?)"
                now = time.time()
                params.extend([now, now])
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))
        rows = self._get_conn().execute(sql, tuple(params)).fetchall()
        return [self._row_to_claim(row) for row in rows]

    async def list_claims_for_memory_keys(self, memory_keys: list[str], active: bool | None = True, limit: int | None = None):
        keys = [str(key) for key in memory_keys if key is not None]
        if not keys:
            return []
        placeholders = ",".join("?" for _ in keys)
        sql = f"SELECT * FROM claims WHERE memory_key IN ({placeholders})"
        params: list[object] = list(keys)
        if active is not None:
            sql += " AND active = ?"
            params.append(int(active))
            if active:
                now = time.time()
                sql += " AND (valid_at IS NULL OR valid_at <= ?) AND (invalid_at IS NULL OR invalid_at > ?)"
                params.extend([now, now])
        sql += " ORDER BY updated_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._get_conn().execute(sql, tuple(params)).fetchall()
        return [self._row_to_claim(row) for row in rows]

    async def list_claims_for_subjects(self, subjects: list[str], active: bool | None = True, limit: int | None = None):
        names = sorted({str(subject) for subject in subjects if subject is not None})
        if not names:
            return []
        placeholders = ",".join("?" for _ in names)
        sql = f"SELECT * FROM claims WHERE subject IN ({placeholders})"
        params: list[object] = list(names)
        if active is not None:
            sql += " AND active = ?"
            params.append(int(active))
            if active:
                now = time.time()
                sql += " AND (valid_at IS NULL OR valid_at <= ?) AND (invalid_at IS NULL OR invalid_at > ?)"
                params.extend([now, now])
        sql += " ORDER BY updated_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._get_conn().execute(sql, tuple(params)).fetchall()
        return [self._row_to_claim(row) for row in rows]

    async def search_claims(self, query: str, limit: int = 10):
        needle = f"%{query}%"
        now = time.time()
        rows = self._get_conn().execute(
            """
            SELECT * FROM claims
            WHERE active = 1
              AND (valid_at IS NULL OR valid_at <= ?)
              AND (invalid_at IS NULL OR invalid_at > ?)
              AND (claim LIKE ? OR subject LIKE ? OR holder LIKE ?)
            ORDER BY updated_at DESC LIMIT ?
            """,
            (now, now, needle, needle, needle, int(limit)),
        ).fetchall()
        return [self._row_to_claim(row) for row in rows]

    async def supersede_claim(self, old_id: str, new_claim) -> bool:
        await self.save_claim(new_claim)
        conn = self._get_conn()
        conn.execute(
            "UPDATE claims SET active = 0, superseded_by = ?, updated_at = ? WHERE id = ?",
            (new_claim.id, time.time(), old_id),
        )
        conn.commit()
        return True

    def _row_to_claim(self, row):
        from bilinc.core.models import Claim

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
            "metadata": json.loads(row["metadata"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })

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
        """Append one semantic memory event with SQLite write serialization."""
        conn = self._get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT event_hash FROM memory_events ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            prev_event_hash = previous["event_hash"] if previous else None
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
                prev_event_hash=prev_event_hash,
                checkpoint_root=checkpoint_root,
            )
            conn.execute(
                """
                INSERT INTO memory_events (
                    id, schema_version, specversion, type, source, subject, time,
                    operation, memory_key, memory_type, project_id, org_id,
                    actor_type, actor_id_hash, request_id, before_hash, after_hash,
                    payload_ref, payload_json, audit_log_id, prev_event_hash,
                    event_hash, checkpoint_root, datacontenttype
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.schema_version,
                    event.specversion,
                    event.type,
                    event.source,
                    event.subject,
                    event.time,
                    event.operation,
                    event.memory_key,
                    event.memory_type,
                    event.project_id,
                    event.org_id,
                    event.actor_type,
                    event.actor_id_hash,
                    event.request_id,
                    event.before_hash,
                    event.after_hash,
                    event.payload_ref,
                    stable_json(event.payload_json),
                    event.audit_log_id,
                    event.prev_event_hash,
                    event.event_hash,
                    event.checkpoint_root,
                    event.datacontenttype,
                ),
            )
            conn.commit()
            return event
        except Exception:
            conn.rollback()
            raise

    async def compact_search_index(self) -> bool:
        """Merge full-text segments so deleted rows leave no terms behind.

        FTS5 keeps the words of a deleted row in its index blocks until the
        segments are merged; a purge calls this so a purged value's words do
        not stay in the file.
        """
        c = self._get_conn()
        for table in (FTS_V2_TABLE, "mem_fts"):
            exists = c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
            if exists is not None:
                c.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
        c.commit()
        # The write-ahead log still holds the old page images until a
        # checkpoint copies it back and truncates it. Best effort: a reader
        # in another process can keep the log from being truncated.
        try:
            busy, _, _ = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except Exception:
            return False
        return not busy

    async def has_unpurged_memory_events(self, memory_key: str) -> bool:
        """Whether any event, or idempotent write request, for the key still carries its payload (a purge left unfinished)."""
        row = self._get_conn().execute(
            "SELECT 1 FROM memory_events WHERE memory_key = ? AND payload_json != ? LIMIT 1",
            (memory_key, PURGED_EVENT_PAYLOAD),
        ).fetchone()
        if row is not None:
            return True
        return any(
            self._get_conn().execute(f"SELECT 1 FROM {table} WHERE memory_key = ? LIMIT 1", (memory_key,)).fetchone()
            for table in ("write_requests", "statements", "statement_decisions")
        )

    async def get_write_request(self, request_id: str) -> Optional[dict]:
        """The claim row of an idempotent write: `{request_id, route, memory_key, result}`, or None.

        `result` is the stored response (a dict) once the write completed, else None; `memory_key` is None after a purge
        of the key.
        """
        row = self._get_conn().execute(
            "SELECT request_id, route, memory_key, result FROM write_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "request_id": row["request_id"],
            "route": row["route"],
            "memory_key": row["memory_key"],
            "result": json.loads(row["result"]) if row["result"] is not None else None,
        }

    async def claim_write_request(self, request_id: str, route: str, memory_key: str) -> bool:
        """Insert the claim row; True when it was inserted, False when the id already has a row. Errors raise."""
        c = self._get_conn()
        try:
            cursor = c.execute(
                "INSERT INTO write_requests (request_id, route, memory_key, result, claimed_at, completed_at) "
                "VALUES (?, ?, ?, NULL, ?, NULL) ON CONFLICT(request_id) DO NOTHING",
                (request_id, route, memory_key, time.time()),
            )
            c.commit()
        except BaseException:
            c.rollback()
            raise
        return cursor.rowcount == 1

    async def store_write_result(self, request_id: str, result: dict) -> bool:
        """Record the completed write's response on its claim row; False when the row is gone or was purged. Errors raise."""
        c = self._get_conn()
        try:
            cursor = c.execute(
                "UPDATE write_requests SET result = ?, completed_at = ? "
                "WHERE request_id = ? AND memory_key IS NOT NULL AND result IS NULL",
                (json.dumps(result, sort_keys=True), time.time(), request_id),
            )
            c.commit()
        except BaseException:
            c.rollback()
            raise
        return cursor.rowcount == 1

    async def purge_write_requests(self, memory_key: str) -> int:
        """Set `memory_key` and `result` to NULL on every write request of a key (the key purge's step; the rows stay)."""
        c = self._get_conn()
        try:
            cursor = c.execute(
                "UPDATE write_requests SET memory_key = NULL, result = NULL WHERE memory_key = ?", (memory_key,)
            )
            c.commit()
        except BaseException:
            c.rollback()
            raise
        return int(cursor.rowcount or 0)

    async def replace_statements(self, memory_key: str, statements: list[Statement]) -> None:
        """Make ``statements`` what the memory says now; what it said before stays as rows that are not live.

        A statement the memory already makes keeps its first dates. All or nothing; errors raise.
        """
        c = self._get_conn()
        ids = [row.id for row in statements]
        try:
            c.execute(
                "UPDATE statements SET live = 0 WHERE memory_key = ? AND live "
                f"AND id NOT IN ({','.join('?' * len(ids))})",
                (memory_key, *ids),
            )
            for row in statements:
                c.execute(
                    f"INSERT INTO statements ({STATEMENT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    # Back after it had left: a new run of the value. Still live: only a newer observation moves.
                    "ON CONFLICT(id) DO UPDATE SET "
                    "value = CASE WHEN statements.live THEN statements.value ELSE excluded.value END, "
                    "observed_at = CASE WHEN statements.live THEN statements.observed_at ELSE excluded.observed_at END, "
                    "written_at = CASE WHEN statements.live THEN statements.written_at ELSE excluded.written_at END, "
                    "source = CASE WHEN statements.live THEN statements.source ELSE excluded.source END, "
                    "source_ref = CASE WHEN statements.live THEN statements.source_ref ELSE excluded.source_ref END, "
                    "evidence = CASE WHEN statements.live THEN statements.evidence ELSE excluded.evidence END, "
                    "seen_at = CASE WHEN statements.live THEN max(statements.seen_at, excluded.seen_at) ELSE excluded.seen_at END, "
                    "live = 1",
                    (row.id, row.slot, row.memory_key, row.subject, row.attribute, row.value, row.observed_at,
                     row.written_at, row.source, row.source_ref, row.evidence, int(row.live), row.seen_at),
                )
            c.commit()
        except BaseException:
            c.rollback()
            raise

    async def load_statement_slots(self, memory_keys: list[str]) -> tuple[list[Statement], list[Decision]]:
        """Every row of every slot these memories have a row in, whoever wrote it, and the decisions about those rows."""
        if not memory_keys:
            return [], []
        marks = ",".join("?" * len(memory_keys))
        return self._statement_slots(f"SELECT slot FROM statements WHERE memory_key IN ({marks})", list(memory_keys))

    async def load_approved_slots(self) -> tuple[list[Statement], list[Decision]]:
        """The rows and decisions of every slot that holds a row a person has approved."""
        return self._statement_slots(
            "SELECT slot FROM statement_decisions WHERE decision = 'approve'", []
        )

    def _statement_slots(self, slots_sql: str, params: list[str]) -> tuple[list[Statement], list[Decision]]:
        c = self._get_conn()
        of_slots = f"FROM statements WHERE slot IN ({slots_sql})"
        rows = c.execute(f"SELECT {STATEMENT_COLUMNS} {of_slots} ORDER BY id", params).fetchall()
        decisions = c.execute(
            f"SELECT statement_id, decision, at, slot FROM statement_decisions WHERE slot IN (SELECT slot {of_slots}) ORDER BY id",
            params,
        ).fetchall() if rows else []
        return [Statement(**{**dict(row), "live": bool(row["live"])}) for row in rows], [Decision(**dict(row)) for row in decisions]

    async def live_statement_ids(self) -> dict[str, set[str]]:
        """The ids of the live rows of every memory that has any row (an empty set: only rows that are not live)."""
        found: dict[str, set[str]] = {}
        for key, row_id, live in self._get_conn().execute("SELECT memory_key, id, live FROM statements"):
            found.setdefault(key, set()).update([row_id] if live else [])
        return found

    async def has_statements(self) -> bool:
        return self._get_conn().execute("SELECT 1 FROM statements LIMIT 1").fetchone() is not None

    async def add_statement_decision(self, statement_id: str, decision: str, actor_id_hash: str, at: float) -> bool:
        """Record a person's answer about a stored statement; False when there is no such row. Errors raise."""
        c = self._get_conn()
        try:
            cursor = c.execute(
                "INSERT INTO statement_decisions (statement_id, slot, memory_key, decision, actor_id_hash, at) "
                "SELECT id, slot, memory_key, ?, ?, ? FROM statements WHERE id = ?",
                (decision, actor_id_hash, at, statement_id),
            )
            c.commit()
        except BaseException:
            c.rollback()
            raise
        return cursor.rowcount == 1

    async def purge_statements(self, memory_key: str) -> int:
        """The key purge's step: delete the key's statements, and cut its decisions loose from it (the slot they hold stays
        held, with no statement id, key or person left). Returns the rows changed."""
        c = self._get_conn()
        try:
            rows = c.execute("DELETE FROM statements WHERE memory_key = ?", (memory_key,)).rowcount
            rows += c.execute(
                "UPDATE statement_decisions SET statement_id = '', memory_key = '', actor_id_hash = '' WHERE memory_key = ?",
                (memory_key,),
            ).rowcount
            c.commit()
        except BaseException:
            c.rollback()
            raise
        return rows

    async def delete_statement_rows(self, memory_key: str) -> None:
        """Only the key's statement rows: what a forget removes, for rows a release that did not know them left behind."""
        c = self._get_conn()
        try:
            c.execute("DELETE FROM statements WHERE memory_key = ?", (memory_key,))
            c.commit()
        except BaseException:
            c.rollback()
            raise

    async def keys_with_bound_statements(self) -> list[str]:
        """Memories whose metadata carries statements (they may lack rows if a process stopped right after the save)."""
        rows = self._get_conn().execute(
            "SELECT key FROM memories WHERE json_valid(metadata) AND json_type(metadata, '$.statements') IS NOT NULL"
        )
        return [row[0] for row in rows]

    async def purge_memory_event_payloads(self, memory_key: str) -> int:
        """Replace the payload of every event for a key with a purge marker.

        Payloads carry the entry's metadata and source. Each event keeps its
        stored hash, which commits to the payload it had, as purged audit rows
        keep their data hash.
        """
        c = self._get_conn()
        cursor = c.execute(
            "UPDATE memory_events SET payload_json = ? WHERE memory_key = ? AND payload_json != ?",
            (PURGED_EVENT_PAYLOAD, memory_key, PURGED_EVENT_PAYLOAD),
        )
        c.commit()
        return int(cursor.rowcount or 0)

    _TRACE_COLUMNS = (
        "id", "kind", "trust", "at", "received_at", "actor_id_hash", "connection", "source",
        "session_id", "prompt_id", "tool_use_id", "ref_id", "payload", "sealed_by", "event_hash",
    )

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
        values.append(json.dumps(results) if results is not None and any(d is not None for d in results) else None)
        return values

    async def append_trace_event(self, row: dict) -> bool:
        """Insert one trace event; False when its id or (session_id, tool_use_id, kind) is already stored."""
        c = self._get_conn()
        cursor = c.execute(
            f"INSERT OR IGNORE INTO trace_events ({', '.join(self._TRACE_INSERT_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in self._TRACE_INSERT_COLUMNS)})",
            self._trace_insert_values(row),
        )
        c.commit()
        return bool(cursor.rowcount)

    async def append_trace_events(self, rows: List[dict]) -> int:
        """Insert trace events in one transaction; returns how many were stored (rows already present are skipped)."""
        if not rows:
            return 0
        c = self._get_conn()
        batch = [self._trace_insert_values(row) for row in rows]
        before = c.total_changes
        try:
            c.executemany(
                f"INSERT OR IGNORE INTO trace_events ({', '.join(self._TRACE_INSERT_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in self._TRACE_INSERT_COLUMNS)})",
                batch,
            )
            c.commit()
        except Exception:
            c.rollback()
            raise
        return c.total_changes - before

    async def trace_event_connection(self, session_id: str, tool_use_id: str, kind: str) -> Optional[str]:
        """The stored connection (keyed) of the event with this (session_id, tool_use_id, kind), or None."""
        row = self._get_conn().execute(
            "SELECT connection FROM trace_events WHERE session_id = ? AND tool_use_id = ? AND kind = ? LIMIT 1",
            (session_id, tool_use_id, kind),
        ).fetchone()
        return row[0] if row else None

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
        clauses: list[str] = []
        params: list[object] = []
        if ids is not None:
            clauses.append(f"id IN ({', '.join('?' for _ in ids)})")
            params.extend(ids)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if unsealed_only:
            clauses.append("sealed_by IS NULL")
        if sealed_by is not None:
            clauses.append("sealed_by = ?")
            params.append(sealed_by)
        if before is not None and before_id is not None:
            # (at, id) cursor: rows sharing the page's last `at` are not skipped. Parenthesised: the clauses are ANDed.
            clauses.append("(at < ? OR (at = ? AND id < ?))")
            params.extend([before, before, before_id])
        elif before is not None:
            clauses.append("at < ?")
            params.append(before)
        if since_at is not None:
            clauses.append("at >= ?")
            params.append(since_at)
        if until_at is not None:
            clauses.append("at <= ?")
            params.append(until_at)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT {', '.join(self._TRACE_COLUMNS)} FROM trace_events{where} ORDER BY at {order}, id {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._get_conn().execute(sql, params).fetchall()
        return [{**dict(row), "payload": json.loads(row["payload"] or "{}")} for row in rows]

    #: Ids per `IN (...)` list: well under SQLite's 999-variable limit on older builds.
    _TRACE_STAMP_CHUNK = 500

    async def mark_trace_sealed(self, ids: List[str], seal_id: str) -> int:
        """Stamp unsealed rows with the seal that covers them; already sealed rows are left alone.

        The ids go in chunks of at most 500 bound variables, all in one transaction: all stamped or none.
        """
        if not ids:
            return 0
        c = self._get_conn()
        marked = 0
        try:
            for start in range(0, len(ids), self._TRACE_STAMP_CHUNK):
                chunk = ids[start : start + self._TRACE_STAMP_CHUNK]
                cursor = c.execute(
                    "UPDATE trace_events SET sealed_by = ? WHERE sealed_by IS NULL "
                    f"AND id IN ({', '.join('?' for _ in chunk)})",
                    [seal_id, *chunk],
                )
                marked += int(cursor.rowcount or 0)
            c.commit()
        except Exception:
            c.rollback()
            raise
        return marked

    async def list_trace_seal_batches(self, older_than: float, limit: int = 200) -> List[dict]:
        """Sealed batches whose every row is older than `older_than` (oldest first): `[{seal_id, count}]`.

        A batch with even one newer row is not listed, and unsealed rows are never part of one.
        """
        rows = self._get_conn().execute(
            "SELECT sealed_by AS seal_id, count(*) AS count FROM trace_events WHERE sealed_by IS NOT NULL "
            "GROUP BY sealed_by HAVING max(at) < ? ORDER BY min(at), sealed_by LIMIT ?",
            (float(older_than), int(limit)),
        ).fetchall()
        return [{"seal_id": row["seal_id"], "count": int(row["count"])} for row in rows]

    async def delete_trace_batches(self, seal_ids: List[str], older_than: float) -> int:
        """Delete whole sealed batches in one transaction; a batch that still holds a row at or after `older_than` is left alone."""
        if not seal_ids:
            return 0
        c = self._get_conn()
        deleted = 0
        try:
            for start in range(0, len(seal_ids), self._TRACE_STAMP_CHUNK):
                chunk = seal_ids[start : start + self._TRACE_STAMP_CHUNK]
                marks = ", ".join("?" for _ in chunk)
                cursor = c.execute(
                    f"DELETE FROM trace_events WHERE sealed_by IN ({marks}) AND NOT EXISTS ("
                    "SELECT 1 FROM trace_events n WHERE n.sealed_by = trace_events.sealed_by AND n.at >= ?)",
                    [*chunk, float(older_than)],
                )
                deleted += int(cursor.rowcount or 0)
            c.commit()
        except Exception:
            c.rollback()
            raise
        return deleted

    async def tombstone_trace_key(self, key: str) -> int:
        """Rewrite every stored row naming `key`, whatever the ledger says (direct use and tests); see `_tombstone`."""
        from bilinc.core.trace import key_digest

        if self.trace_salt is None:
            raise ValueError("trace_pepper_unavailable")
        return await self._tombstone(key_digest(self.trace_salt, key), ledger=False)

    async def tombstone_trace_digest(self, digest: str) -> int:
        """Replace a purged key's name in the stored rows the purge ledger says are due; stored event hashes stay.

        The one path every stored-row tombstone takes (the seal's, `finish_purge`, the sweep). The ledger row is read
        by the same statement that selects the rows, not by the caller: only a COMMITTED row counts, and only trace
        rows older than its `rewritten_at` are rewritten (any age while it is NULL), so a key written again since the
        caller looked keeps its name in the rows built after the stamp. A digest with no committed row rewrites nothing.
        """
        return await self._tombstone(digest, ledger=True)

    async def _tombstone(self, digest: str, *, ledger: bool) -> int:
        """Replace a key's name in recall results and write events, found by the key's digest; stored event hashes stay.

        The name is never needed: rows are found through the derived `key_digest` / `result_key_digests` columns and the
        name is read from each row (and checked against the digest). Returns the number of rows rewritten. Write rows
        also get their `ref_id` (`key@version`) replaced, and a rewritten row loses the digest from both columns, so a
        repeated tombstone finds nothing left to do. `ledger` applies the ledger gate of `tombstone_trace_digest`.
        """
        from bilinc.core.trace import digest_marker, tombstone_payload_by_digest

        salt = self.trace_salt
        if salt is None:
            raise ValueError("trace_pepper_unavailable")
        c = self._get_conn()
        marker = digest_marker(digest)
        updates: list[tuple] = []
        for row in self._rows_naming_trace_digest(digest, ledger=ledger):
            payload = json.loads(row["payload"] or "{}")
            updated, hit = tombstone_payload_by_digest(payload, digest, salt)
            if not hit:
                continue
            ref_id = marker if row["kind"] == "write" and updated.get("key") == marker else None
            own = None if row["key_digest"] == digest else row["key_digest"]
            results = json.loads(row["result_key_digests"]) if row["result_key_digests"] else None
            if results is not None:
                results = [None if item == digest else item for item in results]
                results = results if any(item is not None for item in results) else None
            updates.append(
                (json.dumps(updated, sort_keys=True), ref_id, own, json.dumps(results) if results is not None else None, row["id"])
            )
        # One transaction, one statement (a prepared statement run over the matched rows).
        try:
            if updates:
                c.executemany(
                    "UPDATE trace_events SET payload = ?, ref_id = COALESCE(?, ref_id), key_digest = ?, "
                    "result_key_digests = ? WHERE id = ?",
                    updates,
                )
            c.commit()
        except Exception:
            c.rollback()
            raise
        return len(updates)

    def _rows_naming_trace_digest(self, digest: str, *, ledger: bool = False) -> list:
        """Rows whose derived digest columns hold `digest`; with `ledger`, only those the purge ledger says are due.

        The ledger gate is part of the SELECT (a COMMITTED row for the digest, and the trace row older than its
        `rewritten_at`, any age while NULL), so the cutoff is the ledger's as of this read. The write rows come through
        the `key_digest` index; recall rows through a LIKE on the JSON array (a digest is hex, so it has nothing to
        escape). The exact match is made on the parsed payload afterwards.
        """
        sql = (
            "SELECT id, kind, payload, key_digest, result_key_digests FROM trace_events "
            "WHERE (key_digest = ? OR result_key_digests LIKE ?)"
        )
        params: list = [digest, f'%"{digest}"%']
        if ledger:
            sql += (
                " AND EXISTS (SELECT 1 FROM trace_purged p WHERE p.digest = ? AND p.committed_at IS NOT NULL "
                "AND (p.rewritten_at IS NULL OR trace_events.at < p.rewritten_at))"
            )
            params.append(digest)
        return self._get_conn().execute(sql, params).fetchall()

    async def has_trace_key(self, key: str) -> bool:
        """Whether any stored trace row still names `key` (read-only; tombstoned rows do not count)."""
        from bilinc.core.trace import key_digest, tombstone_payload_by_digest

        salt = self.trace_salt
        if salt is None:
            raise ValueError("trace_pepper_unavailable")
        digest = key_digest(salt, key)
        return any(
            tombstone_payload_by_digest(json.loads(row["payload"] or "{}"), digest, salt)[1]
            for row in self._rows_naming_trace_digest(digest)
        )

    async def trace_clock(self) -> float:
        """The clock the ledger's times come from (epoch seconds). SQLite is one host, so it is this process's clock."""
        return time.time()

    async def mark_trace_purged(self, key: str, purged_at: Optional[float] = None) -> float:
        """Record that `key` is being purged from the trace log (its digest only); returns the `purged_at` it wrote.

        The row is written pending (`committed_at` NULL): writers scrub the name from the rows they insert, but no stored row (a seal's included) is
        rewritten for it until `commit_trace_purge` says the purge happened. A repeated purge refreshes the time and
        clears `rewritten_at`, `committed_at` and `cleaned_at`: the purge is the last word again, pending again, and its
        tombstone is unfinished.

        `purged_at` is written exactly as given (the runtime chooses it, so a settle after an unknown outcome can tell its
        own row from another purge's); without it the store's clock is used.
        """
        from bilinc.core.trace import key_digest

        if self.trace_salt is None:
            raise ValueError("trace_pepper_unavailable")
        c = self._get_conn()
        purged_at = time.time() if purged_at is None else float(purged_at)
        c.execute(
            "INSERT INTO trace_purged (digest, purged_at, rewritten_at, cleaned_at, committed_at) "
            "VALUES (?, ?, NULL, NULL, NULL) "
            "ON CONFLICT(digest) DO UPDATE SET purged_at = excluded.purged_at, rewritten_at = NULL, cleaned_at = NULL, "
            "committed_at = NULL",
            (key_digest(self.trace_salt, key), purged_at),
        )
        c.commit()
        return purged_at

    async def commit_trace_purge(self, digest: str, purged_at: float) -> bool:
        """The purge this mark recorded has happened: `committed_at = now`. One UPDATE; returns whether the row was stamped.

        Compare-and-set on the `purged_at` the mark wrote, so a purge another worker recorded since is never committed
        by this one. Only a committed row lets a stored trace row be rewritten (a seal, `finish_purge`, the sweep).
        """
        c = self._get_conn()
        count = c.execute(
            "UPDATE trace_purged SET committed_at = ? WHERE digest = ? AND purged_at = ?",
            (time.time(), digest, float(purged_at)),
        ).rowcount
        c.commit()
        return bool(count)

    async def restore_trace_purged(self, digest: str, previous: Optional[dict], purged_at: float) -> bool:
        """Undo a `mark_trace_purged` whose purge did not happen: put the ledger row back the way it was.

        `previous` is the row as `trace_purge_rows` returned it before the mark (None when there was none: the row is
        deleted). Compare-and-set on the `purged_at` the mark wrote, so a purge another worker recorded since is never
        undone. Returns whether the row was restored.
        """
        c = self._get_conn()
        if previous is None:
            count = c.execute("DELETE FROM trace_purged WHERE digest = ? AND purged_at = ?", (digest, float(purged_at))).rowcount
        else:
            count = c.execute(
                "UPDATE trace_purged SET purged_at = ?, rewritten_at = ?, cleaned_at = ?, committed_at = ? "
                "WHERE digest = ? AND purged_at = ?",
                (
                    previous["purged_at"],
                    previous["rewritten_at"],
                    previous["cleaned_at"],
                    previous.get("committed_at"),
                    digest,
                    float(purged_at),
                ),
            ).rowcount
        c.commit()
        return bool(count)

    async def mark_trace_rewritten(self, key: str) -> int:
        """The key was written again: rows written from now on keep its name. Returns the ledger rows stamped.

        One UPDATE. Only the first write after a purge stamps (a later one must not move the stamp forward, or it
        would scrub this life's earlier rows); a key that was never purged has no row and nothing happens; a row is
        never deleted. The stamp is this host's clock, but never earlier than 1 ms after the row's `purged_at`: a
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
        c = self._get_conn()
        count = c.execute(
            "UPDATE trace_purged SET rewritten_at = max(?, purged_at + 0.001) WHERE digest = ? AND rewritten_at IS NULL",
            (time.time(), key_digest(self.trace_salt, key)),
        ).rowcount
        c.commit()
        return int(count or 0)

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
        clauses: list[str] = []
        params: list = []
        if digests is not None:
            if not digests:
                return []
            clauses.append(f"digest IN ({', '.join('?' for _ in digests)})")
            params.extend(digests)
        if committed_only or unfinished_only:
            clauses.append("committed_at IS NOT NULL")
        if unfinished_only:
            clauses.append("cleaned_at IS NULL")
        sql = "SELECT digest, purged_at, rewritten_at, cleaned_at, committed_at FROM trace_purged"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY purged_at, digest"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self._get_conn().execute(sql, params).fetchall()]

    async def mark_trace_cleaned(self, digest: str, purged_at: float, rewritten_at: Optional[float]) -> bool:
        """Say the tombstone of the rows written before the purge has finished: `cleaned_at = now`.

        Compare-and-set on the ledger state the tombstone ran against (`purged_at` and `rewritten_at` as read, and the
        row committed): a new purge or a rewrite since then leaves the row pending for another pass. Returns whether the
        row was stamped.
        """
        c = self._get_conn()
        count = c.execute(
            "UPDATE trace_purged SET cleaned_at = ? WHERE digest = ? AND purged_at = ? AND rewritten_at IS ? "
            "AND committed_at IS NOT NULL",
            (time.time(), digest, float(purged_at), rewritten_at),
        ).rowcount
        c.commit()
        return bool(count)

    async def trace_purged_digests(self, digests: List[str], *, committed_only: bool = False) -> Dict[str, Optional[float]]:
        """The ledger rows for these key digests as `{digest: rewritten_at or None}` (chunked under SQLite's variable limit).

        Pending and committed rows both count (the scrub that hides names applies to both); `committed_only` keeps the
        committed ones (what a stored row may be rewritten for).
        """
        found: Dict[str, Optional[float]] = {}
        wanted = list(digests)
        c = self._get_conn()
        extra = " AND committed_at IS NOT NULL" if committed_only else ""
        for start in range(0, len(wanted), self._TRACE_STAMP_CHUNK):
            chunk = wanted[start : start + self._TRACE_STAMP_CHUNK]
            marks = ", ".join("?" for _ in chunk)
            found.update(
                (row[0], row[1])
                for row in c.execute(
                    f"SELECT digest, rewritten_at FROM trace_purged WHERE digest IN ({marks}){extra}", chunk
                )
            )
        return found

    async def list_memory_events(
        self,
        *,
        operation: Optional[str] = None,
        memory_key: Optional[str] = None,
        ids: Optional[List[str]] = None,
        limit: Optional[int] = None,
        newest_first: bool = False,
    ) -> List[MemoryEvent]:
        """Return semantic memory events ordered oldest-first (newest-first with `newest_first`)."""
        params: list[object] = []
        clauses: list[str] = []
        if operation is not None:
            clauses.append("operation = ?")
            params.append(operation)
        if memory_key is not None:
            clauses.append("memory_key = ?")
            params.append(memory_key)
        if ids is not None:
            ids_l = [str(item) for item in ids]
            if not ids_l:
                return []
            clauses.append("id IN (" + ",".join("?" for _ in ids_l) + ")")
            params.extend(ids_l)
        sql = "SELECT * FROM memory_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY rowid DESC" if newest_first else " ORDER BY rowid ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._get_conn().execute(sql, tuple(params)).fetchall()
        events = [self._row_to_memory_event(row) for row in rows]
        if ids is not None:
            order = {str(event_id): idx for idx, event_id in enumerate(ids)}
            events.sort(key=lambda event: order.get(event.id, len(order)))
        return events

    def _row_to_memory_event(self, row) -> MemoryEvent:
        return event_from_dict({
            "id": row["id"],
            "schema_version": row["schema_version"],
            "specversion": row["specversion"],
            "type": row["type"],
            "source": row["source"],
            "subject": row["subject"],
            "time": row["time"],
            "operation": row["operation"],
            "memory_key": row["memory_key"],
            "memory_type": row["memory_type"],
            "project_id": row["project_id"],
            "org_id": row["org_id"],
            "actor_type": row["actor_type"],
            "actor_id_hash": row["actor_id_hash"],
            "request_id": row["request_id"],
            "before_hash": row["before_hash"],
            "after_hash": row["after_hash"],
            "payload_ref": row["payload_ref"],
            "payload_json": json.loads(row["payload_json"] or "{}"),
            "audit_log_id": row["audit_log_id"],
            "prev_event_hash": row["prev_event_hash"],
            "event_hash": row["event_hash"],
            "checkpoint_root": row["checkpoint_root"],
            "datacontenttype": row["datacontenttype"],
        })

    async def record_eval_candidate(self, row) -> bool:
        """Persist one opt-in retrieval eval candidate row."""
        from bilinc.eval.capture import EvalCaptureRow, dedupe_preserve_order

        if not isinstance(row, EvalCaptureRow):
            raise TypeError("row must be EvalCaptureRow")
        conn = self._get_conn()
        retrieved_keys = dedupe_preserve_order(row.retrieved_keys)
        conn.execute(
            """
            INSERT INTO eval_candidates (
                schema_version, tool_name, query, retrieved_keys, retrieved_scores,
                memory_types, latency_ms, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row.schema_version,
                row.tool_name,
                row.query,
                json.dumps(retrieved_keys),
                json.dumps(row.retrieved_scores[:len(retrieved_keys)]),
                json.dumps(row.memory_types[:len(retrieved_keys)]),
                row.latency_ms,
                json.dumps(row.detail),
                row.created_at,
            ),
        )
        conn.commit()
        return True

    async def list_eval_candidates(self, since: float | None = None, limit: int | None = None):
        """Return captured retrieval eval rows ordered oldest-first."""
        params: list[object] = []
        sql = "SELECT * FROM eval_candidates"
        if since is not None:
            sql += " WHERE created_at >= ?"
            params.append(float(since))
        sql += " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._get_conn().execute(sql, tuple(params)).fetchall()
        return [self._eval_row_to_capture(row) for row in rows]

    def _eval_row_to_capture(self, row):
        from bilinc.eval.capture import EvalCaptureRow

        return EvalCaptureRow(
            schema_version=int(row["schema_version"]),
            tool_name=row["tool_name"],
            query=row["query"],
            retrieved_keys=[str(value) for value in json.loads(row["retrieved_keys"] or "[]")],
            retrieved_scores=[float(value) for value in json.loads(row["retrieved_scores"] or "[]")],
            memory_types=[str(value) for value in json.loads(row["memory_types"] or "[]")],
            latency_ms=int(row["latency_ms"]),
            created_at=float(row["created_at"]),
            detail=dict(json.loads(row["detail"] or "{}")),
        )
    
    async def list_all(self) -> List[MemoryEntry]:
        rows = self._get_conn().execute("SELECT * FROM memories ORDER BY created_at DESC").fetchall()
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
        if prefix:
            # substr() instead of LIKE: no wildcard escaping, and `_`/`%` in
            # dotted keys stay literal.
            clauses.append("substr(key, 1, ?) = ?")
            params.extend([len(prefix), prefix])
        if memory_type:
            clauses.append("memory_type = ?")
            params.append(memory_type)
        if updated_after is not None:
            clauses.append("updated_at > ?")
            params.append(float(updated_after))
        if updated_before is not None:
            clauses.append("updated_at < ?")
            params.append(float(updated_before))
        if sources is not None:
            # The effective source mirrors what the hosted list returns:
            # the source column, else a string metadata.source, else none
            # (''), so the token '' selects entries with no source at all.
            # Metadata written with NaN or Infinity is not valid SQLite JSON, so
            # such a row counts as having no metadata source here while the list
            # reports it. Local SQLite only; hosted projects run on PostgreSQL.
            clauses.append(
                "COALESCE(NULLIF(source, ''), CASE WHEN json_valid(metadata) "
                "AND json_type(metadata, '$.source') = 'text' "
                "THEN NULLIF(json_extract(metadata, '$.source'), '') END, '') "
                f"IN ({', '.join('?' for _ in sources)})"
            )
            params.extend(sources)
        if exclude_sources:
            # Same effective source; rows with no source compare as '' and stay.
            clauses.append(
                "COALESCE(NULLIF(source, ''), CASE WHEN json_valid(metadata) "
                "AND json_type(metadata, '$.source') = 'text' "
                "THEN NULLIF(json_extract(metadata, '$.source'), '') END, '') "
                f"NOT IN ({', '.join('?' for _ in exclude_sources)})"
            )
            params.extend(exclude_sources)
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
        """Return one page of entries, ordered by key (default) or by update time.

        Ordered by key so a cursor (the last key seen) stays stable while other
        writes land: new keys appear in their sorted place, never shift a page.
        ``order="newest"`` / ``"oldest"`` sort by ``updated_at`` (missing = 0),
        then key; the cursor is then the last entry's ``(updated_at, key)``
        passed as ``after_updated`` and ``after_key``.
        ``sources`` keeps only entries whose effective source (the source
        column, else metadata.source, else '') is one of the given strings;
        ``exclude_sources`` drops those whose effective source is one of them.
        """
        clauses, params = self._page_filters(prefix, memory_type, updated_after, updated_before, sources, exclude_sources)
        if order == "key":
            if after_key is not None:
                clauses.append("key > ?")
                params.append(after_key)
            order_by = "key ASC"
            stamp_sql = ""
        elif order in ("newest", "oldest"):
            # Keyset paging on (updated time, key): stable while other writes land.
            # Some writers stored ISO-8601 text; read it as epoch seconds (as
            # ``_epoch`` does) so text and numbers sort together and match the cursor.
            stamp_sql = (
                "(CASE WHEN updated_at IS NULL THEN 0 "
                "WHEN typeof(updated_at) IN ('integer', 'real') THEN updated_at "
                "WHEN julianday(updated_at) IS NOT NULL AND updated_at GLOB '*[^0-9.]*' "
                "THEN (julianday(updated_at) - 2440587.5) * 86400.0 "
                "ELSE COALESCE(CAST(updated_at AS REAL), 0) END)"
            )
            before, direction = ("<", "DESC") if order == "newest" else (">", "ASC")
            if after_key is not None:
                stamp = float(after_updated or 0.0)
                clauses.append(f"({stamp_sql} {before} ? OR ({stamp_sql} = ? AND key > ?))")
                params.extend([stamp, stamp, after_key])
            order_by = f"{stamp_sql} {direction}, key ASC"
        else:
            raise ValueError(f"unknown list order: {order}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        stamp_column = f", {stamp_sql} AS list_stamp" if order != "key" else ""
        rows = self._get_conn().execute(
            f"SELECT *{stamp_column} FROM memories {where} ORDER BY {order_by} LIMIT ?",
            (*params, max(1, int(limit))),
        ).fetchall()
        entries = [self._row_to_entry(r) for r in rows]
        if order != "key":
            # The cursor must carry the value the query sorted on, which for a
            # text timestamp can differ from how it is read back.
            for entry, row in zip(entries, rows):
                entry.list_stamp = float(row["list_stamp"])
        return entries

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
        clauses, params = self._page_filters(prefix, memory_type, updated_after, updated_before, sources, exclude_sources)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self._get_conn().execute(f"SELECT COUNT(*) AS cnt FROM memories {where}", params).fetchone()
        return int(row["cnt"])

    async def count_by_type(self) -> Dict[str, int]:
        rows = self._get_conn().execute("SELECT memory_type, COUNT(*) as cnt FROM memories GROUP BY memory_type")
        return {r["memory_type"]: r["cnt"] for r in rows}
    
    def _has_fts_v2(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (FTS_V2_TABLE,)
        ).fetchone()
        return row is not None

    def fts_rebuild(self):
        """Rebuild the full-text indexes from the memories table. Call during consolidation.

        Rebuilds the Turkish-aware index when the database has it, and the
        legacy ``mem_fts`` index that older processes and schema-v1 databases use.
        """
        c = self._conn
        try:
            c.commit()
            c.execute("BEGIN IMMEDIATE")
            if self._has_fts_v2():
                c.execute(f"DELETE FROM {FTS_V2_TABLE}")
                c.execute(
                    f"INSERT INTO {FTS_V2_TABLE}(rowid, key, body) "
                    f"SELECT rowid, {FTS_V2_KEY_SQL('memories.key')}, {FTS_V2_TEXT_SQL('memories.value')} FROM memories"
                )
            if c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mem_fts'").fetchone():
                c.execute("INSERT INTO mem_fts(mem_fts) VALUES('rebuild')")
            c.commit()
            return True
        except Exception:
            c.rollback()
            return False

    def fts_search(self, query: str, limit: int = 10):
        """Direct full-text search. Returns (rowid, key, rank) tuples.

        Uses the Turkish-aware index when the database has it, otherwise the
        legacy index, as ``HybridSearch.keyword_search`` does.
        """
        from bilinc.core.text_fold import search_terms

        try:
            if not self._has_fts_v2():
                fts_query = " OR ".join(query.split())
                return self._conn.execute("""
                    SELECT rowid, key, rank FROM mem_fts
                    WHERE mem_fts MATCH ?
                    ORDER BY rank LIMIT ?
                """, (fts_query, limit)).fetchall()
            fts_query = " OR ".join(f'"{term}"' for term in dict.fromkeys(search_terms(query)))
            if not fts_query:
                return []
            return self._conn.execute(f"""
                SELECT m.rowid, m.key, f.rank FROM {FTS_V2_TABLE} f JOIN memories m ON m.rowid = f.rowid
                WHERE {FTS_V2_TABLE} MATCH ?
                ORDER BY f.rank LIMIT ?
            """, (fts_query, limit)).fetchall()
        except Exception:
            return []

    async def stats(self) -> Dict:
        c = self._get_conn()
        total = c.execute("SELECT COUNT(*) as cnt FROM memories").fetchone()["cnt"]
        by_type = await self.count_by_type()
        db_size = self.db_path.stat().st_size if self.db_path.exists() else 0

        # Get schema version
        ver_row = c.execute("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1").fetchone()
        schema_version = ver_row["version"] if ver_row else 0

        return {
            "total_entries": total,
            "by_type": by_type,
            "db_size_bytes": db_size,
            "db_path": str(self.db_path),
            "schema_version": schema_version,
        }
    
    async def close(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None
    
    @staticmethod
    def _decode_value(raw: Optional[str]):
        """Decode stored JSON values, accepting legacy raw text rows as strings."""
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw

    @staticmethod
    def _epoch(value: Any) -> Optional[float]:
        """A stored timestamp as epoch seconds; some writers stored ISO-8601 text."""
        if value is None or isinstance(value, (int, float)):
            return value
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    def _row_to_entry(self, row: sqlite3.Row) -> MemoryEntry:
        epoch = self._epoch
        return MemoryEntry(
            id=row["id"], memory_type=MemoryType(row["memory_type"]),
            key=row["key"], value=self._decode_value(row["value"]),
            metadata=json.loads(row["metadata"]) if row["metadata"] else {},
            ccs_dimensions=json.loads(row["ccs_dimensions"]) if row["ccs_dimensions"] else {},
            source=row["source"] or "", session_id=row["session_id"] or "",
            created_at=epoch(row["created_at"]) or 0.0, updated_at=epoch(row["updated_at"]) or 0.0,
            last_accessed=epoch(row["last_accessed"]) or 0.0, access_count=row["access_count"],
            valid_at=epoch(row["valid_at"]), invalid_at=epoch(row["invalid_at"]), ttl=row["ttl"],
            is_verified=bool(row["is_verified"]), verification_score=row["verification_score"],
            verification_method=row["verification_method"] or "",
            importance=row["importance"], decay_rate=row["decay_rate"],
            current_strength=row["current_strength"],
            conflict_id=row["conflict_id"], superseded_by=row["superseded_by"],
        )
