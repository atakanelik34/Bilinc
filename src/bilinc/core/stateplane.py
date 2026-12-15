"""
StatePlane: Context-Independent Typed State Storage — Phase 2 (v0.2.0)

Integrates:
- 5 brain-mimetic memory types
- SQLite + PostgreSQL backends
- Working memory buffer (8 slots)
- Sleep consolidation engine
- System 1/2 dual process
- Z3 SMT verification
- Cryptographic audit trail (Merkle chain)
- State diff + rollback API
"""
from __future__ import annotations

import asyncio
from copy import copy
import logging
import math
import os
import re
import json
import time
from collections import Counter, OrderedDict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple
from bilinc.core.models import MemoryEntry, MemoryType, strip_reserved_metadata, ttl_expired
from bilinc.core.event_ledger import EventOperation
from bilinc.core.statements import Decision, Statement, statements_of
from bilinc.core.working_memory import WorkingMemory
from bilinc.core.confidence import ConfidenceEstimator
from bilinc.core.dual_process import System1Engine, System2Engine, Arbiter
from bilinc.core.verifier import StateVerifier
from bilinc.core.audit import AuditTrail, OpType
from bilinc.core.decay import compute_new_strength, should_prune
from bilinc.core.rerank import rerank_config, rerank_keys
from bilinc.core.time_intent import TimeIntent
from bilinc.core.text_fold import TURKISH_STOPWORDS, fold_text, folded_terms, query_stopwords, search_terms
from bilinc.core.temporal import (
    classify_temporal_query,
    entry_event_timestamp,
    parse_temporal_timestamp,
    temporal_query_constraints,
)
from bilinc.observability.metrics import MetricsCollector
from bilinc.observability.health import HealthCheck
from bilinc.observability.logging import log_event
from bilinc.observability.stage_timing import Stopwatch


logger = logging.getLogger(__name__)


class PersistenceWriteError(RuntimeError):
    """Raised when a logical memory operation cannot be durably persisted."""


def entry_epoch(value: Any) -> Optional[float]:
    """Convert a stored timestamp (epoch number or ISO text) to epoch seconds.

    Imported or synced rows may carry ISO-8601 text in REAL columns. Empty,
    zero, and unparseable values are treated as absent.
    """
    parsed = parse_temporal_timestamp(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _entry_recency(entry: MemoryEntry) -> float:
    """Return the newest known write time of an entry, or 0.0."""
    stamps = [entry_epoch(entry.updated_at), entry_epoch(entry.created_at)]
    return max((stamp for stamp in stamps if stamp is not None), default=0.0)


class StatePlane:
    """Phase 2: Full brain-inspired agent memory with verification."""
    AUTO_RECALL_IMPORTANCE_THRESHOLD = 0.7
    AUTO_RECALL_ACCESS_COUNT_THRESHOLD = 3
    AUTO_RECALL_MAX_SLOTS = 5
    AUTO_CONSOLIDATE_CAPACITY_THRESHOLD = 0.8
    AUTO_CONSOLIDATE_HEAT_THRESHOLD = 0.7
    AUTO_CONSOLIDATE_MIN_HOT_ENTRIES = 1
    SESSION_SUMMARY_MIN_EPISODES = 6
    SESSION_SUMMARY_MIN_TOKENS = 120
    SESSION_SUMMARY_MAX_HIGHLIGHTS = 5
    INTELLIGENT_RECALL_RRF_K = 60
    INTELLIGENT_RECALL_LEXICAL_WEIGHT = 0.25
    INTELLIGENT_RECALL_HYBRID_WEIGHT = 0.55
    # Entity continuity is a tie-breaker, not a replacement for lexical or
    # hybrid evidence. Inferred episodic entities can be frequent participant
    # names, so keep their RRF and direct contributions deliberately small.
    INTELLIGENT_RECALL_ENTITY_WEIGHT = 0.05
    # Directional temporal evidence is deliberately small: it resolves ties
    # among otherwise relevant memories without allowing chronology to outrank
    # lexical, hybrid, semantic, or entity relevance.
    INTELLIGENT_RECALL_TEMPORAL_WEIGHT = 0.1
    # Only explicit, non-secret event-time fields participate in lexical
    # recall. Arbitrary metadata is intentionally excluded because
    # integrations may place credentials, ACLs, or private context alongside
    # a memory.
    LEXICAL_RECALL_METADATA_FIELDS = (
        "source_timestamp",
        "source_date_time",
        "event_timestamp",
        "occurred_at",
        "timestamp",
    )
    # Explicitly enabled local semantic retrieval is a small additive signal;
    # the default path remains unchanged when no semantic model is configured.
    INTELLIGENT_RECALL_SEMANTIC_WEIGHT = 0.05
    # Optional semantic gating prevents an embedding-only signal from
    # perturbing queries that already have strong lexical coverage.  It is
    # enabled only by an explicit deployment flag and is otherwise inert.
    INTELLIGENT_RECALL_ADAPTIVE_SEMANTIC_WEIGHT = 0.12
    # Weight of the semantic signal when it comes from persisted vectors kept by
    # the embedding daemon (bilinc.embeddings, multilingual-e5-small). Chosen on
    # LongMemEval dev (2026-10-22): 0.25 and 0.35 both improved R_all@5 and
    # nDCG@5 with paired confidence intervals above zero; 0.35 was the best.
    # BILINC_SEMANTIC_RRF_WEIGHT overrides it, as for the in-process path.
    INTELLIGENT_RECALL_INDEXED_SEMANTIC_WEIGHT = 0.35
    INTELLIGENT_RECALL_SEMANTIC_LEXICAL_COVERAGE_THRESHOLD = 0.5
    # Graph continuity can recover a memory that does not mention the query
    # entity directly, but only through a bounded bridge path. Keep this a
    # small secondary signal so graph expansion cannot swamp lexical/current
    # evidence or common conversational participants.
    GRAPH_ENTITY_MAX_SEEDS = 8
    GRAPH_ENTITY_MAX_BRIDGE_ENTITIES = 8
    GRAPH_ENTITY_MAX_NEIGHBORS_PER_BRIDGE = 32
    GRAPH_ENTITY_BRIDGE_WEIGHT = 0.06
    # A bounded surface-overlap escape hatch keeps small, sparse stores
    # searchable when FTS/vector channels have no candidate. It is deliberately
    # low priority and disabled for dense corpora so weak fragments cannot
    # displace stronger evidence.
    SURFACE_FALLBACK_MAX_CANDIDATES = 128
    # Small stores often represent a complete context packet rather than a
    # search corpus. When a broad query produces fewer than ``limit`` primary
    # candidates, fill the remaining bounded surface with a very low-weight
    # salience signal. Dense corpora never enter this path.
    SPARSE_COMPLETION_MAX_CANDIDATES = 32
    INTELLIGENT_RECALL_SPARSE_COMPLETION_WEIGHT = 0.01
    # Function words are useful for query intent, but they are weak lexical
    # evidence for memory relevance. Keep this filter scoped to lexical
    # ranking so temporal/current-state intent and entity extraction retain
    # the complete query token stream.
    LEXICAL_NORMALIZED_MATCH_WEIGHT = 0.10
    LEXICAL_NORMALIZED_SPECIFICITY_WEIGHT = 0.05
    CURRENT_STATE_QUERY_MARKERS = frozenset(
        {
            "current",
            "currently",
            "now",
            "latest",
            "newest",
            "present",
            "presently",
            "active",
            # ASCII-folded Turkish "guncel" (current). Turkish "son" is left out on purpose: it is
            # also the English word "son" and would collapse unrelated family entries.
            "guncel",
        }
    )
    CURRENT_STATE_QUERY_PREDICATES = frozenset(
        {
            "be",
            "do",
            "does",
            "did",
            "have",
            "has",
            "use",
            "uses",
            "used",
            "using",
            "run",
            "runs",
            "running",
            "work",
            "works",
            "deploy",
            "deployed",
            "prefer",
            "prefers",
        }
    )
    # Time-window recall: recallable rows kept, rows per storage page, rows read before giving up.
    TIME_WINDOW_CAP = 500
    TIME_WINDOW_PAGE = 100
    TIME_WINDOW_SCAN_MAX = 5000

    LEXICAL_QUERY_STOPWORDS = frozenset(
        {
            "a",
            "an",
            "and",
            "also",
            "as",
            "at",
            "about",
            "be",
            "been",
            "being",
            "but",
            "by",
            "can",
            "could",
            "did",
            "do",
            "does",
            "for",
            "from",
            "had",
            "has",
            "have",
            "he",
            "her",
            "his",
            "how",
            "i",
            "if",
            "in",
            "is",
            "it",
            "its",
            "may",
            "might",
            "of",
            "on",
            "or",
            "our",
            "she",
            "than",
            "that",
            "the",
            "their",
            "them",
            "then",
            "these",
            "they",
            "this",
            "those",
            "to",
            "was",
            "we",
            "were",
            "what",
            "when",
            "where",
            "which",
            "who",
            "why",
            "will",
            "with",
            "would",
            "you",
            "your",
            # Possessive/contraction fragments produced by the lightweight
            # tokenizer (for example, ``system's`` -> ``system`` + ``s``).
            "s",
        }
    ) | TURKISH_STOPWORDS
    REFLECTION_DEFAULT_THRESHOLD = 0.55
    REFLECTION_MAX_PASSES = 3
    RECALL_EXPLAIN_SENSITIVE_KEYS = {
        "token",
        "secret",
        "password",
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "credential",
        "private",
    }
    RECALL_EXPLAIN_FIELD_REDACT_KEYS = {"source", "session_id", "provenance_id"}
    RECALL_EXPLAIN_SECRET_PATTERN = re.compile(
        r"(?i)(bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9_-]{20,}|pypi-[a-z0-9_-]{20,}|bil_live_[a-z0-9_-]{12,}|secret-token|token-[a-z0-9_-]{3,})"
    )
    
    def __init__(self, backend=None, working_memory=None, max_working_slots=8,
                 enable_verification=False, enable_audit=False):
        self.backend = backend
        # Hosted runtime: an encoder (bilinc.embeddings.encoder.Encoder) for
        # query vectors, matched against vectors the backend persists.
        self.query_encoder = None
        self.working_memory = working_memory or WorkingMemory(max_slots=max_working_slots)
        self.estimator = ConfidenceEstimator()
        self.s1 = System1Engine(state_plane=self)
        self.s2 = System2Engine(state_plane=self)
        self.arbiter = Arbiter(system1=self.s1, system2=self.s2, estimator=self.estimator)
        
        self.enable_verification = enable_verification
        self.enable_audit = enable_audit
        self.verifier = StateVerifier() if enable_verification else None
        self.audit = self._build_audit_trail() if enable_audit else None
        self._ops_count = 0
        #: Whether the store holds any statement row (None: not looked up yet); a project without any pays no query.
        self.has_statements: Optional[bool] = None
        #: Keys whose statement rows may be behind their entry, with the order they were doubted in (`doubt_statements`).
        self.statement_retry: Dict[str, int] = {}
        self.statement_failure_total = 0
        self._statement_doubts = 0
        # Folded lexical surface per memory key: (fingerprint, folded text, tokens). See _lexical_surface.
        self._lexical_surface_cache: "OrderedDict[str, Tuple[Tuple[int, int], str, frozenset]]" = OrderedDict()
        self._lexical_surface_cache_chars = 0

        # Observability (Phase 4)
        self.metrics = MetricsCollector()
        self.health = HealthCheck(state_plane=self)

    def _build_audit_trail(self) -> AuditTrail:
        """Bind the audit trail to the selected persistence layer."""
        if self.backend and self.backend.__class__.__name__ == "PostgresBackend":
            from bilinc.core.postgres_audit_sync import SyncPostgresAuditTrail
            dsn = getattr(self.backend, "dsn", None)
            if dsn:
                return SyncPostgresAuditTrail(dsn, schema=getattr(self.backend, "schema", None))
        if self.backend and hasattr(self.backend, "audit_db_path"):
            return AuditTrail(db_path=self.backend.audit_db_path)
        return AuditTrail()

    @staticmethod
    def _entry_to_state(entry: MemoryEntry) -> Dict[str, Any]:
        return entry.to_dict()

    @staticmethod
    def _clean_audit_entry(state: Any) -> Any:
        """An audit state entry without the reserved metadata field; the audit row itself is untouched."""
        if isinstance(state, dict) and isinstance(state.get("metadata"), dict):
            cleaned = strip_reserved_metadata(state["metadata"])
            if cleaned is not state["metadata"]:
                return dict(state, metadata=cleaned)
        return state

    @classmethod
    def _normalized_audit_state(cls, states: Dict[str, Any]) -> Dict[str, Any]:
        """Audit states as the entry model now builds them, so they compare equal to stored entries.

        A rollback target taken from an old audit row can hold the reserved legacy field; compared
        raw, every such key would look changed and be rewritten. An entry that cannot be rebuilt
        is left as it is and fails later, as before.
        """
        normalized: Dict[str, Any] = {}
        for key, raw in states.items():
            try:
                normalized[key] = cls._entry_to_state(cls._coerce_audit_state_entry(key, raw))
            except (TypeError, ValueError, KeyError):
                normalized[key] = raw
        return normalized

    @staticmethod
    def _coerce_audit_state_entry(key: str, raw_state: Any) -> MemoryEntry:
        """
        Convert an audit state payload into a MemoryEntry.
        Raises ValueError for malformed/legacy payloads that are not reconstructable.
        """
        if not isinstance(raw_state, dict):
            raise ValueError(f"invalid audit payload for key '{key}': expected object")
        state = dict(raw_state)
        state.setdefault("key", key)
        if "memory_type" not in state:
            raise ValueError(f"invalid audit payload for key '{key}': missing memory_type")
        return MemoryEntry.from_dict(state)

    async def _restore_backend_entry(self, entry: MemoryEntry) -> bool:
        if self.backend and hasattr(self.backend, "restore"):
            return await self.backend.restore(entry)
        return await self.backend.save(entry)

    async def _persistent_state(self) -> Dict[str, Dict[str, Any]]:
        if not self.backend:
            return {}
        entries = await self.backend.list_all()
        return {entry.key: self._entry_to_state(entry) for entry in entries}

    def _backend_name(self) -> str:
        if self.backend is None:
            return "in_memory"
        name = self.backend.__class__.__name__
        return name[:-7].lower() if name.endswith("Backend") else name.lower()

    def _apply_entry_verification(self, entry: MemoryEntry) -> MemoryEntry:
        """Apply the current verification policy to an entry in-place.

        The result is a fixed value, not a graded confidence: ``verification_score`` is 0.8 when
        every invariant passes and 0.0 when one fails (and stays 0.0 with verification off).
        """
        if not self.enable_verification or not self.verifier or entry.value is None:
            return entry

        entries_data = [{
            "key": entry.key,
            "value": entry.value,
            "memory_type": entry.memory_type.value,
            "importance": entry.importance,
            "is_verified": False,
            "current_strength": entry.current_strength,
            "verification_score": 0.0,
        }]
        results = self.verifier.verify_state(entries_data)
        failed = [r for r in results if not r.valid]
        if failed:
            entry.is_verified = False
            entry.verification_score = 0.0
            entry.verification_method = ""
            entry.metadata["verification_failed"] = [r.rule_name for r in failed]
        else:
            entry.is_verified = True
            entry.verification_score = 0.8
            entry.verification_method = "state_verifier"
            entry.metadata.pop("verification_failed", None)
        return entry

    def _record_success(self, operation: str, start_time: float, **fields: Any) -> None:
        elapsed = (time.perf_counter() - start_time) * 1000
        self.metrics.record_operation(operation, elapsed)
        self.health.update_gauge_on_metrics(self.metrics)
        log_event(
            logger,
            "info",
            "stateplane_operation",
            operation=operation,
            status="success",
            backend=self._backend_name(),
            latency_ms=round(elapsed, 3),
            **fields,
        )

    def _record_failure(self, operation: str, start_time: float, error: Exception, **fields: Any) -> None:
        elapsed = (time.perf_counter() - start_time) * 1000
        self.metrics.increment("backend_errors_total")
        self.metrics.increment(f"{operation}_failures_total")
        self.metrics.record_latency(f"{operation}_latency_ms", elapsed)
        try:
            self.health.update_gauge_on_metrics(self.metrics)
        except Exception as health_exc:
            log_event(
                logger,
                "warning",
                "health_update_failed",
                operation=operation,
                error_type=type(health_exc).__name__,
                error=str(health_exc),
            )
        log_event(
            logger,
            "error",
            "stateplane_operation",
            operation=operation,
            status="failed",
            backend=self._backend_name(),
            latency_ms=round(elapsed, 3),
            error_type=type(error).__name__,
            error=str(error),
            **fields,
        )
    
    async def init(self):
        """Initialize persistent backend. Required only when using SQLite/PostgreSQL."""
        start_time = time.perf_counter()
        try:
            if self.backend:
                await self.backend.init()
                await self._hydrate_working_memory_from_backend()
                await self._auto_recall_semantic_to_working()
            if self.enable_audit and self.audit:
                await self.audit.init()
            self._record_success("init", start_time)
        except Exception as exc:
            self._record_failure("init", start_time, exc)
            raise

    async def _hydrate_working_memory_from_backend(self) -> None:
        """Restore persisted working memory entries into the in-process buffer."""
        if not self.backend:
            return
        entries = await self.backend.load_by_type(MemoryType.WORKING, limit=self.working_memory.max_slots)
        for entry in entries:
            if self.working_memory.count >= self.working_memory.max_slots:
                break
            if self.working_memory.get(entry.key):
                continue
            self.working_memory.put(entry)

    async def _auto_recall_semantic_to_working(self) -> int:
        """
        Warm up working memory from high-signal semantic memories.
        Rule: importance > 0.7 AND access_count > 3, capped at 5 slots.
        """
        if not self.backend or self.working_memory.count >= self.working_memory.max_slots:
            return 0

        semantic_entries = await self.backend.load_by_type(MemoryType.SEMANTIC, limit=200)
        candidates = [
            entry for entry in semantic_entries
            if entry.importance > self.AUTO_RECALL_IMPORTANCE_THRESHOLD
            and entry.access_count > self.AUTO_RECALL_ACCESS_COUNT_THRESHOLD
        ]
        candidates = sorted(
            candidates,
            key=lambda e: (e.importance, e.last_accessed, e.access_count),
            reverse=True,
        )

        loaded = 0
        slots_available = self.working_memory.max_slots - self.working_memory.count
        max_to_load = min(self.AUTO_RECALL_MAX_SLOTS, slots_available)
        for entry in candidates[:max_to_load]:
            if self.working_memory.get(entry.key):
                continue
            self.working_memory.put(entry)
            loaded += 1
        return loaded
    
    async def commit(self, key: str, value: Any, memory_type: MemoryType = MemoryType.EPISODIC,
                     verify: bool = False, importance: float = 1.0, metadata: Optional[Dict[str, Any]] = None) -> MemoryEntry:
        start_time = time.perf_counter()
        entry = MemoryEntry(key=key, value=value, memory_type=memory_type,
                           importance=importance, metadata=metadata or {})
        entry.decay_rate = memory_type.default_decay_rate
        previous_entry = None

        try:
            # Verification pre-check
            self._apply_entry_verification(entry)

            # Store entry
            if memory_type == MemoryType.WORKING:
                previous_entry = self.working_memory.get(key)
                evicted = self.working_memory.put(entry)
                if self.backend:
                    saved = await self.backend.save(entry)
                    if not saved:
                        raise PersistenceWriteError(
                            f"persistence_write_failed: backend save returned false for key '{key}'"
                        )
                if evicted and self.backend:
                    evicted.memory_type = MemoryType.SEMANTIC
                    saved = await self.backend.save(evicted)
                    if not saved:
                        raise PersistenceWriteError(
                            f"persistence_write_failed: backend save returned false for evicted key '{evicted.key}'"
                        )
                    if self.enable_audit and self.audit:
                        self.audit.log(OpType.CONSOLIDATE, evicted.key,
                                       before_value=evicted.to_dict(), metadata={"auto_evicted": True})
                    await self._append_memory_event(
                        operation=EventOperation.CONSOLIDATE.value,
                        subject=evicted.key,
                        memory_key=evicted.key,
                        memory_type=evicted.memory_type.value if hasattr(evicted.memory_type, "value") else str(evicted.memory_type),
                        after_value=evicted.to_dict(),
                        payload_json={"auto_evicted": True},
                    )
                if self._should_auto_consolidate_working():
                    await self.consolidate()
            else:
                if self.backend:
                    previous_entry = await self.backend.load(key)
                    saved = await self.backend.save(entry)
                    if not saved:
                        raise PersistenceWriteError(
                            f"persistence_write_failed: backend save returned false for key '{key}'"
                        )

            # Audit log
            if self.enable_audit and self.audit:
                op_type = OpType.UPDATE if previous_entry else OpType.CREATE
                self.audit.log(
                    op_type,
                    key,
                    before_value=previous_entry.to_dict() if previous_entry else None,
                    after_value=entry.to_dict(),
                )

            self._ops_count += 1
            await self._project_claims_for_entry(entry)
            await self._project_entities_for_entry(entry)
            ledger_operation = EventOperation.REVISE.value if previous_entry else EventOperation.COMMIT.value
            await self._append_memory_event(
                operation=ledger_operation,
                subject=key,
                memory_key=key,
                memory_type=memory_type.value if hasattr(memory_type, "value") else str(memory_type),
                before_value=previous_entry.to_dict() if previous_entry else None,
                after_value=entry.to_dict(),
                payload_json={
                    "metadata": entry.metadata,
                    "source": entry.source,
                    "session_id": entry.session_id,
                    "request_id": (entry.metadata or {}).get("request_id") if isinstance(entry.metadata, dict) else None,
                },
            )
            self._record_success(
                "commit",
                start_time,
                key=key,
                memory_type=memory_type.value if hasattr(memory_type, "value") else str(memory_type),
            )
            return entry
        except Exception as exc:
            self._record_failure(
                "commit",
                start_time,
                exc,
                key=key,
                memory_type=memory_type.value if hasattr(memory_type, "value") else str(memory_type),
            )
            raise
    
    def commit_sync(self, key, value, memory_type=MemoryType.EPISODIC,
                    verify=False, importance=1.0, metadata=None):
        """Synchronous wrapper for commit with input validation."""
        from bilinc.security.validator import InputValidator
        from bilinc.security.resource_limits import ResourceLimits
        
        # 1. Validate Input
        key = InputValidator.validate_key(key)
        value = InputValidator.validate_value(value)
        
        # 2. Check Resource Limits
        if memory_type == MemoryType.WORKING:
            if hasattr(self, 'working_memory'):
                if not ResourceLimits.check_entry_capacity(memory_type, self.working_memory.count):
                    raise ValueError("Working memory is full.")

        # 3. Execute
        effective_memory_type = memory_type
        if self.backend is None and memory_type != MemoryType.WORKING:
            effective_memory_type = MemoryType.WORKING
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(
                self.commit(key, value, effective_memory_type, verify, importance, metadata)
            )
        raise RuntimeError(
            "commit_sync cannot be used while an event loop is running; use `await commit(...)` instead."
        )
    
    def recall_all_sync(self):
        """Synchronous recall of all entries from working memory. For in-memory/test use."""
        return self.working_memory.get_all()

    async def _append_memory_event(self, **kwargs) -> None:
        """Best-effort semantic event ledger append; never breaks existing runtime operations."""
        if not self.backend or not hasattr(self.backend, "append_memory_event"):
            return
        try:
            await self.backend.append_memory_event(**kwargs)
        except Exception:
            logger.debug("memory event ledger append failed", exc_info=True)

    async def _record_eval_capture(
        self,
        *,
        tool_name: str,
        query: str,
        results: List[Any],
        started_at: float,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Best-effort opt-in retrieval capture. Never breaks recall."""
        if not self.backend or not hasattr(self.backend, "record_eval_candidate"):
            return
        try:
            from bilinc.eval.capture import capture_enabled, row_from_results

            if not capture_enabled():
                return
            if getattr(self, "_suppress_eval_capture", False):
                return
            row = row_from_results(
                tool_name=tool_name,
                query=query,
                results=results,
                latency_ms=int((time.perf_counter() - started_at) * 1000),
                detail=detail,
            )
            await self.backend.record_eval_candidate(row)
        except Exception:
            logger.debug("eval capture failed", exc_info=True)

    def doubt_statements(self, key: str) -> None:
        """The key's entry may have changed without its statement rows: a write of it failed and may still have landed."""
        self._statement_doubts += 1
        self.statement_retry[key] = self._statement_doubts

    async def _project_statements_for_entry(self, entry: MemoryEntry, *, retry: bool = True) -> None:
        """Make the stored statement rows match what the entry says. Never breaks the write that called it.

        A key whose rows could not be written is doubted. The next write tries it again (writes are serialized, reads are
        not); until that works ``statement_slots`` answers None and no statement line is shown.
        """
        if not self.backend or not hasattr(self.backend, "replace_statements"):
            return
        try:
            rows = statements_of(entry, self.statement_salt)
            if rows or await self.backend.has_statements():
                await self.backend.replace_statements(entry.key, rows)
        except Exception as error:
            self.doubt_statements(entry.key)
            self.statement_failure_total += 1
            logger.warning("statement rows could not be written (%s)", type(error).__name__)  # no key, no text
            return
        self.statement_retry.pop(entry.key, None)
        if rows and self.has_statements is False:
            self.has_statements = True
        if not retry:
            return
        try:
            for key in list(self.statement_retry):
                left = await self.backend.load(key)
                if left is None:
                    await self.backend.delete_statement_rows(key)  # only rows: another writer may re-create the key
                    self.statement_retry.pop(key, None)
                else:
                    await self._project_statements_for_entry(left, retry=False)
        except Exception as error:  # the keys stay doubted; this write has landed and must not fail now
            logger.warning("doubted statement rows could not be checked (%s)", type(error).__name__)

    async def statements_settled(self) -> bool:
        """Whether every doubted key turned out to match its entry. Only reads, so a recall may ask it.

        The first call compares every stored row with its entry once: the process before this one may have stopped
        between an entry and its rows, or have been an older release that changes entries and leaves these rows alone.
        """
        if self.has_statements is False and await self.backend.has_statements():
            self.has_statements = None  # another process wrote the first rows: compare them like at the start
        if self.has_statements is None:
            found = await self.backend.live_statement_ids()
            bound = await self.backend.keys_with_bound_statements()
            keys = sorted(set(found) | set(bound))
            entries = await self.backend.load_many(keys) if keys else {}
            for key in keys:
                entry = entries.get(key)
                if entry is None or found.get(key, set()) != {row.id for row in statements_of(entry, self.statement_salt)}:
                    self.doubt_statements(key)
            if self.has_statements is None:  # a write that landed meanwhile has set it
                self.has_statements = bool(found or bound)
        for key, doubt in list(self.statement_retry.items()):
            entry = await self.backend.load(key)
            rows, _ = await self.backend.load_statement_slots([key])
            own = [row for row in rows if row.memory_key == key]
            if (own and entry is None) or {row.id for row in own if row.live} != {
                row.id for row in (statements_of(entry, self.statement_salt) if entry is not None else [])
            }:
                return False
            if self.statement_retry.get(key) == doubt:  # not doubted again while this looked
                del self.statement_retry[key]
        return True

    async def statement_slots(self, keys: list[str]) -> tuple[list[Statement], list[Decision]] | None:
        """The rows and decisions of every slot these memories have a row in; None when they cannot be trusted now."""
        if not self.backend or not hasattr(self.backend, "load_statement_slots"):
            return None
        if not await self.statements_settled():
            return None
        if not self.has_statements:
            return [], []
        return await self.verified_statement_slots(await self.backend.load_statement_slots(keys))

    @property
    def statement_salt(self) -> Optional[bytes]:
        """The project's salt for slot names (the trace salt), when the store has one."""
        salt = getattr(self.backend, "trace_salt", None)
        return salt if isinstance(salt, bytes) else None

    async def verified_statement_slots(
        self, slots: Tuple[List[Statement], List[Decision]]
    ) -> Tuple[List[Statement], List[Decision]]:
        """Leave out every slot that holds a row its memory no longer matches.

        Doubts are per process; this check is not: a write another process left half done (its entry saved, its rows
        not) silences that slot here too until the rows match again.
        """
        rows, decisions = slots
        keys = sorted({row.memory_key for row in rows})
        entries = await self.backend.load_many(keys) if keys else {}
        bad = set()
        for key in keys:
            entry = entries.get(key)
            said = {row.id for row in statements_of(entry, self.statement_salt)} if entry is not None else set()
            if {row.id for row in rows if row.memory_key == key and row.live} != said:
                bad.update(row.slot for row in rows if row.memory_key == key)
        if not bad:
            return rows, decisions
        return [row for row in rows if row.slot not in bad], [item for item in decisions if item.slot not in bad]

    async def _project_claims_for_entry(self, entry: MemoryEntry) -> None:
        """Best-effort deterministic claim projection. Never breaks commit. Every path that saves an entry calls it."""
        await self._project_statements_for_entry(entry)
        if not self.backend or not hasattr(self.backend, "save_claim"):
            return
        try:
            from bilinc.core.claims import extract_claims_from_entry

            claims = extract_claims_from_entry(entry)
            keep_ids = [claim.id for claim in claims]
            for claim in claims:
                await self.backend.save_claim(claim)
            if hasattr(self.backend, "deactivate_claims_for_memory_key"):
                await self.backend.deactivate_claims_for_memory_key(entry.key, keep_ids=keep_ids)
        except Exception:
            logger.debug("claim projection failed", exc_info=True)

    async def _project_entities_for_entry(self, entry: MemoryEntry) -> None:
        """Best-effort deterministic entity/backlink projection. Never breaks commit."""
        if not self.backend or not hasattr(self.backend, "save_entity"):
            return
        try:
            from bilinc.core.entities import Entity, entity_from_raw, extract_entities_from_entry

            # Prune the entities this memory used to mention only after its new mentions
            # are saved, so rewriting a memory keeps an entity it still mentions (with
            # its aliases and metadata) instead of deleting and recreating it.
            touched: List[str] = []
            deferred_prune = hasattr(self.backend, "prune_orphan_entities")
            if deferred_prune:
                touched = await self.backend.entity_ids_for_memory_key(entry.key)
                await self.backend.delete_entity_mentions_for_memory_key(entry.key, prune=False)
            elif hasattr(self.backend, "delete_entity_mentions_for_memory_key"):
                await self.backend.delete_entity_mentions_for_memory_key(entry.key)

            mentions = extract_entities_from_entry(entry)
            metadata_entities = entry.metadata.get("entities", []) if isinstance(entry.metadata, dict) else []
            raw_entities = metadata_entities if isinstance(metadata_entities, list) else [metadata_entities]
            explicit_by_id = {}
            for raw_entity in raw_entities:
                entity = entity_from_raw(raw_entity)
                if entity:
                    explicit_by_id[entity.id] = entity

            try:
                for mention in mentions:
                    entity = explicit_by_id.get(mention.entity_id) or Entity(canonical_name=mention.mention_text)
                    await self.backend.save_entity(entity)
                    await self.backend.save_entity_mention(mention)
            finally:
                if touched:
                    await self.backend.prune_orphan_entities(touched)
        except Exception:
            logger.debug("entity projection failed", exc_info=True)

    async def recall(self, key: Optional[str] = None, memory_type: Optional[MemoryType] = None, limit: int = 50) -> List[MemoryEntry]:
        start_time = time.perf_counter()
        try:
            results = []
            if key:
                wm = self.working_memory.get(key)
                if wm:
                    results.append(wm)
            if self.backend:
                if key and not results:
                    p = await self.backend.load(key)
                    if p:
                        results.append(p)
                elif memory_type:
                    results.extend(await self.backend.load_by_type(memory_type, limit=limit))
            self._ops_count += 1
            self._record_success(
                "recall",
                start_time,
                key=key,
                memory_type=memory_type.value if hasattr(memory_type, "value") else memory_type,
                result_count=len(results),
            )
            await self._record_eval_capture(
                tool_name="recall",
                query=key or (memory_type.value if hasattr(memory_type, "value") else str(memory_type or "")),
                results=results,
                started_at=start_time,
                detail={"key": key, "memory_type": memory_type.value if hasattr(memory_type, "value") else memory_type, "limit": limit},
            )
            return results
        except Exception as exc:
            self._record_failure(
                "recall",
                start_time,
                exc,
                key=key,
                memory_type=memory_type.value if hasattr(memory_type, "value") else memory_type,
            )
            raise
    
    async def recall_all_working(self):
        return self.working_memory.get_all()

    async def preview_graph_projection(
        self,
        memory_types: Optional[List[MemoryType]] = None,
        limit: int = 1000,
        include_stale: bool = False,
    ) -> Dict[str, Any]:
        """Read-only graph projection preview over backend or working memory entries.

        ``include_stale`` is only for doctor inspection. The default path
        filters stale, future, and superseded records before returning graph
        candidates and never writes to the backend or in-memory graph.
        """
        from bilinc.core.graph_doctor import preview_projection

        limit = max(0, int(limit))
        evaluation_now = time.time()
        source = "backend" if self.backend else "working_memory"
        if self.backend:
            candidates = await self._collect_recall_candidates(
                memory_types=memory_types,
                include_stale=True,
            )
            entries = [candidates[key] for key in sorted(candidates)[:limit]]
        else:
            allowed_types = None
            if memory_types:
                allowed_types = {
                    mt.value if hasattr(mt, "value") else str(mt)
                    for mt in memory_types
                }
            entries = [
                entry
                for entry in self.working_memory.get_all()
                if not allowed_types or entry.memory_type.value in allowed_types
            ]
            entries = sorted(entries, key=lambda entry: (entry.key, entry.id))[:limit]

        preview = preview_projection(
            entries,
            now=evaluation_now,
            include_stale=include_stale,
        )
        preview["read_only"] = True
        preview["source"] = source
        preview["projection_policy"] = {
            "default_filters_stale": True,
            "default_filters_superseded": True,
            "secret_like_values_allowed": False,
            "apply_or_backfill": False,
        }
        return preview

    async def recall_intelligent(
        self,
        query: str,
        limit: int = 10,
        memory_types: Optional[List[MemoryType]] = None,
        explain: bool = False,
        include_stale: bool = False,
        query_timestamp: Optional[str] = None,
        *,
        _backend_snapshot: Optional[List[MemoryEntry]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Multi-path retrieval with lightweight fusion:
        lexical (FTS/token overlap) + hybrid (FTS/vector rerank) + entity overlap.

        Current-state entries are the default retrieval surface. Historical or
        expired entries can be requested explicitly for audit and timeline
        workflows with ``include_stale=True``.
        """
        start_time = time.perf_counter()
        try:
            query = (query or "").strip()
            if not query or limit <= 0:
                return []

            valid_as_of = parse_temporal_timestamp(query_timestamp)
            stopwatch = Stopwatch()
            candidates = await self._collect_recall_candidates(
                memory_types=memory_types,
                include_stale=include_stale or valid_as_of is not None,
                backend_entries=_backend_snapshot,
            )
            stopwatch.lap("candidates")
            candidates = self._filter_candidates_as_of(candidates, query_timestamp)
            candidates = self._project_current_state_candidates(
                candidates,
                include_stale=include_stale,
                query_timestamp=query_timestamp,
            )
            if not include_stale and valid_as_of is None:
                candidates = self._collapse_current_state_candidates(query, candidates)
            stopwatch.lap("prepare")
            if not candidates:
                return []

            lexical_ranked = self._rank_lexical_keys(query, candidates)
            stopwatch.lap("lexical")
            candidate_keys = set(candidates)
            hybrid_ranked = self._rank_hybrid_keys(
                query,
                top_k=max(limit * 3, 10),
                candidate_keys=candidate_keys,
            )
            stopwatch.lap("hybrid")
            if not hybrid_ranked and self._get_hybrid_search() is None:
                # Postgres mode has no local FTS5/vector index; its full-text
                # ranking fills the same RRF slot so weights stay unchanged.
                hybrid_ranked = await self._rank_pg_fts_keys(
                    query,
                    top_k=max(limit * 3, 10),
                    candidate_keys=candidate_keys,
                )
                stopwatch.lap("fts")
            semantic_ranked, semantic_indexed = await self._rank_semantic_signal_async(
                query,
                top_k=max(limit * 10, 50),
                candidate_keys=candidate_keys,
            )
            stopwatch.lap("semantic")
            if (
                len(candidates) <= self.SURFACE_FALLBACK_MAX_CANDIDATES
                and not lexical_ranked
                and not hybrid_ranked
                and not semantic_ranked
            ):
                lexical_ranked = self._rank_surface_fallback_keys(query, candidates)
            sparse_completion_ranked = self._rank_sparse_completion_keys(
                candidates,
                limit=limit,
                primary_ranked=(
                    lexical_ranked[: max(limit * 10, 50)]
                    + hybrid_ranked[: max(limit * 10, 50)]
                    + semantic_ranked[: max(limit * 10, 50)]
                ),
            )
            semantic_weight = self._semantic_recall_weight(
                query,
                candidates,
                lexical_ranked,
                indexed=semantic_indexed,
            )
            temporal_ranked = self._rank_temporal_keys(
                query,
                candidates,
                candidate_keys=set(lexical_ranked[: max(limit * 10, 50)])
                | set(hybrid_ranked[: max(limit * 10, 50)]),
            )
            bridge_protected_keys = (
                set(lexical_ranked[:limit])
                | set(hybrid_ranked[:limit])
                | set(semantic_ranked[:limit])
            )
            entity_boosts = self._compute_entity_boosts(
                query,
                candidates,
                bridge_protected_keys=bridge_protected_keys,
            )
            entity_ranked = [
                key for key, score in sorted(entity_boosts.items(), key=lambda kv: kv[1], reverse=True) if score > 0
            ]

            fused_scores: Dict[str, float] = {}
            signals: Dict[str, Dict[str, float]] = {}
            self._apply_rrf_signal(
                fused_scores,
                signals,
                lexical_ranked,
                weight=self.INTELLIGENT_RECALL_LEXICAL_WEIGHT,
                signal_name="lexical",
            )
            self._apply_rrf_signal(
                fused_scores,
                signals,
                hybrid_ranked,
                weight=self.INTELLIGENT_RECALL_HYBRID_WEIGHT,
                signal_name="hybrid",
            )
            self._apply_rrf_signal(
                fused_scores,
                signals,
                semantic_ranked,
                weight=semantic_weight,
                signal_name="semantic",
            )
            self._apply_rrf_signal(
                fused_scores,
                signals,
                sparse_completion_ranked,
                weight=self.INTELLIGENT_RECALL_SPARSE_COMPLETION_WEIGHT,
                signal_name="sparse",
            )
            self._apply_rrf_signal(
                fused_scores,
                signals,
                temporal_ranked,
                weight=self.INTELLIGENT_RECALL_TEMPORAL_WEIGHT,
                signal_name="temporal",
            )
            self._apply_rrf_signal(
                fused_scores,
                signals,
                entity_ranked,
                weight=self.INTELLIGENT_RECALL_ENTITY_WEIGHT,
                signal_name="entity_rrf",
            )

            # Entity overlap acts as an additional direct relevance signal.
            for key, boost in entity_boosts.items():
                if boost <= 0:
                    continue
                fused_scores[key] = fused_scores.get(key, 0.0) + (0.02 * boost)
                bucket = signals.setdefault(
                    key,
                    {
                        "lexical": 0.0,
                        "hybrid": 0.0,
                        "semantic": 0.0,
                        "sparse": 0.0,
                        "temporal": 0.0,
                        "entity": 0.0,
                        "entity_rrf": 0.0,
                    },
                )
                bucket["entity"] = boost

            stopwatch.lap("fusion")
            use_recency = valid_as_of is not None and self._recency_fusion_enabled()
            rerank_cfg = rerank_config()
            rerank_scores: Dict[str, float] = {}
            relevance_scores: Dict[str, float] = {}
            reordered_by: List[str] = []
            if use_recency or rerank_cfg is not None:
                # Optional reorderings work on the relevance order. If they change it, the
                # fused scores are handed out again in the new order (same values, same
                # gaps), so the current-state and latest-family preferences below keep
                # their usual weight and each result's score matches its place. Results then
                # report their own fused score as signals["fused"] and what moved them in
                # "reordered_by", so the score and its signals can still be audited. If
                # nothing changes (rerank off or failed, no ties), scores stay as they were.
                base_order = [k for k, _ in sorted(fused_scores.items(), key=lambda kv: kv[1], reverse=True)]
                new_order = base_order
                if rerank_cfg is not None:
                    new_order, rerank_scores = await asyncio.to_thread(
                        rerank_keys,
                        query,
                        new_order,
                        lambda key: self._rerank_text(candidates.get(key)),
                        limit,
                        rerank_cfg,
                    )
                if rerank_scores and new_order != base_order:
                    reordered_by.append("rerank")
                if use_recency:
                    before_recency = new_order
                    new_order = self._fuse_recency(new_order, candidates, valid_as_of, fused_scores, rerank_scores)
                    if new_order != before_recency:
                        reordered_by.append("recency")
                if new_order != base_order:
                    relevance_scores = dict(fused_scores)
                    fused_scores = dict(zip(new_order, (fused_scores[key] for key in base_order)))
                stopwatch.lap("reorder")
            self._apply_current_state_boost(query, fused_scores, candidates)
            self._apply_latest_family_order(query, fused_scores, candidates)
            ordered_keys = [k for k, _ in sorted(fused_scores.items(), key=lambda kv: kv[1], reverse=True)]
            ranked_keys = ordered_keys[:limit]
            stopwatch.lap("results")
            claims_by_key = await self._active_claims_by_memory_key(ranked_keys) if explain else {}
            if explain:
                stopwatch.lap("claims")
            results = []
            for key in ranked_keys:
                entry = candidates.get(key)
                if not entry:
                    continue
                entry_signals = signals.get(
                    key,
                    {
                        "lexical": 0.0,
                        "hybrid": 0.0,
                        "semantic": 0.0,
                        "sparse": 0.0,
                        "temporal": 0.0,
                        "entity": 0.0,
                        "entity_rrf": 0.0,
                    },
                )
                result = {
                    "key": entry.key,
                    "value": entry.value,
                    "memory_type": entry.memory_type.value,
                    "importance": entry.importance,
                    "score": round(fused_scores.get(key, 0.0), 6),
                    "signals": {
                        "lexical": round(entry_signals.get("lexical", 0.0), 6),
                        "hybrid": round(entry_signals.get("hybrid", 0.0), 6),
                        "semantic": round(entry_signals.get("semantic", 0.0), 6),
                        "sparse": round(entry_signals.get("sparse", 0.0), 6),
                        "temporal": round(entry_signals.get("temporal", 0.0), 6),
                        "entity": round(entry_signals.get("entity", 0.0), 6),
                    },
                }
                if key in rerank_scores:
                    result["rerank_score"] = round(rerank_scores[key], 6)
                if relevance_scores:
                    result["signals"]["fused"] = round(relevance_scores.get(key, 0.0), 6)
                    result["reordered_by"] = list(reordered_by)
                if isinstance(entry.metadata, dict) and entry.metadata.get("source_key"):
                    result["source_key"] = str(entry.metadata["source_key"])
                if explain:
                    result.update(
                        self._recall_explain_envelope(
                            query=query,
                            entry=entry,
                            score=fused_scores.get(key, 0.0),
                            signals=entry_signals,
                            supporting_claims=claims_by_key.get(key, []),
                        )
                    )
                results.append(result)
            stopwatch.lap("build")

            self._record_success(
                "recall_intelligent",
                start_time,
                query_len=len(query),
                result_count=len(results),
            )
            return results
        except Exception as exc:
            self._record_failure("recall_intelligent", start_time, exc, query_len=len(query or ""))
            raise

    def resolve_recall_profile(self, profile: Optional[str] = None) -> Dict[str, Any]:
        """Resolve named recall quality/cost/safety profiles without changing defaults."""
        profiles: Dict[str, Dict[str, Any]] = {
            "fast": {
                "name": "fast",
                "max_reflections": 0,
                "adequacy_threshold": 0.0,
                "include_claims": False,
                "include_contradictions": False,
            },
            "balanced": {
                "name": "balanced",
                "max_reflections": 2,
                "adequacy_threshold": 0.55,
                "include_claims": False,
                "include_contradictions": False,
            },
            "verified": {
                "name": "verified",
                "max_reflections": 2,
                "adequacy_threshold": 0.7,
                "include_claims": True,
                "include_contradictions": True,
            },
            "deep": {
                "name": "deep",
                "max_reflections": 4,
                "adequacy_threshold": 0.75,
                "include_claims": True,
                "include_contradictions": True,
            },
        }
        name = (profile or "balanced").strip().lower()
        if name not in profiles:
            raise ValueError(f"unknown recall profile: {profile}")
        return dict(profiles[name])

    async def recall_profiled(
        self,
        query: str,
        profile: Optional[str] = None,
        limit: int = 10,
        memory_types: Optional[List[MemoryType]] = None,
        max_reflections: Optional[int] = None,
        adequacy_threshold: Optional[float] = None,
        explain: bool = False,
        query_timestamp: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run recall with a named profile and attach optional read-only evidence metadata."""
        resolved = self.resolve_recall_profile(profile)
        if max_reflections is not None:
            resolved["max_reflections"] = max(0, int(max_reflections))
        if adequacy_threshold is not None:
            resolved["adequacy_threshold"] = max(0.0, min(1.0, float(adequacy_threshold)))
        payload = await self.recall_reflective(
            query,
            limit=limit,
            max_reflections=resolved["max_reflections"],
            adequacy_threshold=resolved["adequacy_threshold"],
            memory_types=memory_types,
            explain=explain,
            query_timestamp=query_timestamp,
        )
        payload["profile"] = resolved["name"]
        payload["recall_profile"] = resolved
        payload["read_only"] = True
        if resolved.get("include_claims"):
            payload["evidence"] = await self._recall_profile_evidence(payload.get("results", []), resolved)
        return payload

    async def _time_window_rows(
        self,
        start: float,
        end: float,
        *,
        memory_types: Optional[List[MemoryType]],
        exclude_sources: Optional[List[str]],
        now: float,
        scan_budget: int,
    ) -> Tuple[List[MemoryEntry], bool, int]:
        """Recallable rows written in ``[start, end)``, newest first, whether the window
        was cut short, and how many rows were read (at most ``scan_budget``, rounded up to a page)."""
        wanted = {mt.value if hasattr(mt, "value") else str(mt) for mt in memory_types} if memory_types else None
        single_type = next(iter(wanted)) if wanted and len(wanted) == 1 else None
        rows: List[MemoryEntry] = []
        read = 0
        after_key: Optional[str] = None
        after_updated: Optional[float] = None
        while True:
            page = await self.backend.list_page(
                # The storage bounds are strict; widen the lower one so a row stamped exactly at ``start`` is inside.
                updated_after=start - 1e-6,
                updated_before=end,
                memory_type=single_type,
                exclude_sources=exclude_sources or None,
                after_key=after_key,
                after_updated=after_updated,
                order="newest",
                limit=self.TIME_WINDOW_PAGE,
            )
            read += len(page)
            for entry in page:
                # Same visibility as normal recall, applied before the cap so hidden rows never take a slot.
                if not self._is_recallable_entry(entry, now):
                    continue
                if wanted is not None and entry.memory_type.value not in wanted:
                    continue
                rows.append(entry)
            if len(rows) > self.TIME_WINDOW_CAP:
                return rows[: self.TIME_WINDOW_CAP], True, read
            if len(page) < self.TIME_WINDOW_PAGE:
                return rows, False, read
            if read >= scan_budget:
                return rows, True, read
            last = page[-1]
            stamp = getattr(last, "list_stamp", None)
            after_key = last.key
            after_updated = float(stamp if stamp is not None else (last.updated_at or 0.0))

    async def recall_time_window(
        self,
        intent: TimeIntent,
        *,
        limit: int = 10,
        memory_types: Optional[List[MemoryType]] = None,
        low_signal_sources: Sequence[str] = (),
        include_low_signal: bool = False,
        query: str = "",
        profile: Optional[str] = None,
        explain: bool = False,
        max_reflections: Optional[int] = None,
        adequacy_threshold: Optional[float] = None,
        time_zone: str = "UTC",
    ) -> Optional[Dict[str, Any]]:
        """Entries written inside ``intent``'s window, newest first (topic matches first).

        Returns ``None`` when there is nothing to route: no backend, or an implicit
        window (no stated period) with no usable rows in 24 h and 7 d, so the caller
        falls back to normal recall. Storage errors propagate.
        """
        if not self.backend or not hasattr(self.backend, "list_page"):
            return None
        start_time = time.perf_counter()
        try:
            exclude = None if include_low_signal else [s for s in low_signal_sources if s]
            now = time.time()
            residual = (intent.residual_query or "").strip()
            stopwords = query_stopwords(residual, self.LEXICAL_QUERY_STOPWORDS)
            has_topic = any(token not in stopwords for token in self._tokenize_query(residual))

            start, end = intent.start.timestamp(), intent.end.timestamp()
            windows = [start]
            if intent.implicit:
                windows.append(end - 7 * 86400)
            candidates: Dict[str, MemoryEntry] = {}
            hits: List[str] = []
            truncated = False
            widened = False
            routed = False
            # One scan budget for the whole call, so widening cannot double the rows read.
            budget = self.TIME_WINDOW_SCAN_MAX
            for index, window_start in enumerate(windows):
                if budget <= 0:
                    break
                widened = index > 0
                rows, truncated, read = await self._time_window_rows(
                    window_start, end, memory_types=memory_types, exclude_sources=exclude, now=now,
                    scan_budget=budget,
                )
                budget -= read
                by_key = {entry.key: entry for entry in rows}
                # Same transforms as normal recall, so a routed value equals the normal one.
                by_key = self._project_current_state_candidates(by_key, include_stale=False, query_timestamp=None)
                if residual:
                    by_key = self._collapse_current_state_candidates(residual, by_key)
                hits = self._rank_lexical_keys(residual, by_key) if has_topic else []
                if not by_key or (intent.implicit and has_topic and not hits):
                    continue
                candidates, routed = by_key, True
                break
            if not routed and intent.implicit:
                return None
            if not routed:
                window_start = windows[0]

            if intent.implicit and has_topic:
                ordered = [candidates[key] for key in hits]
            else:
                seen = set(hits)
                ordered = [candidates[key] for key in hits] + [e for k, e in candidates.items() if k not in seen]
            # Same as normal recall: a non-positive limit returns no results.
            selected = ordered[: max(0, int(limit))]
            hit_score = {key: round(1.0 - (rank / len(hits)), 6) for rank, key in enumerate(hits)}
            results: List[Dict[str, Any]] = []
            for index, entry in enumerate(selected):
                score = round(1.0 - (index / len(selected)), 6)
                result = {
                    "key": entry.key,
                    "value": entry.value,
                    "memory_type": entry.memory_type.value,
                    "importance": entry.importance,
                    "score": score,
                    "signals": {
                        "lexical": hit_score.get(entry.key, 0.0),
                        "hybrid": 0.0,
                        "semantic": 0.0,
                        "sparse": 0.0,
                        "temporal": score,
                        "entity": 0.0,
                    },
                }
                if isinstance(entry.metadata, dict) and entry.metadata.get("source_key"):
                    result["source_key"] = str(entry.metadata["source_key"])
                results.append(result)

            if profile is not None:
                resolved: Optional[Dict[str, Any]] = self.resolve_recall_profile(profile)
                reflections = resolved["max_reflections"]
                threshold = resolved["adequacy_threshold"]
            else:
                # Same defaults as recall_reflective, which a profile-less caller would have used.
                resolved = None
                reflections, threshold = 3, 0.55
            if max_reflections is not None:
                reflections = max(0, int(max_reflections))
            if adequacy_threshold is not None:
                threshold = max(0.0, min(1.0, float(adequacy_threshold)))
            if resolved is not None:
                resolved["max_reflections"] = reflections
                resolved["adequacy_threshold"] = threshold

            payload: Dict[str, Any] = {
                "query": query,
                "final_query": (query or "").strip(),
                "adequacy": round(self._evaluate_recall_adequacy(query, results), 6),
                "adequacy_threshold": threshold,
                "reflections_used": 0,
                "max_reflections": reflections,
                "queries_tried": [query],
                "results": results,
                "routed": "time_window",
                "time_window": {
                    "label": intent.label,
                    "timezone": time_zone,
                    "start": datetime.fromtimestamp(window_start, tz=timezone.utc).isoformat(),
                    "end": intent.end.astimezone(timezone.utc).isoformat(),
                    "count": len(ordered),
                    "truncated": truncated,
                    "widened": widened,
                    "topic_hits": len(hits),
                },
            }
            if resolved is not None:
                payload["profile"] = resolved["name"]
                payload["recall_profile"] = resolved
                payload["read_only"] = True
                if resolved.get("include_claims"):
                    payload["evidence"] = await self._recall_profile_evidence(results, resolved)
            if explain:
                payload["explain_supported"] = False
            self._record_success(
                "recall_time_window",
                start_time,
                query_len=len(query or ""),
                result_count=len(results),
            )
            return payload
        except Exception as exc:
            self._record_failure("recall_time_window", start_time, exc, query_len=len(query or ""))
            raise

    async def _recall_profile_evidence(self, results: List[Dict[str, Any]], profile: Dict[str, Any]) -> Dict[str, Any]:
        evidence: Dict[str, Any] = {"claims": [], "contradictions": {"count": 0, "findings": []}}
        if not self.backend or not hasattr(self.backend, "list_claims"):
            return evidence
        keys = {str(item.get("key")) for item in results if isinstance(item, dict) and item.get("key") is not None}
        if not keys:
            return evidence
        if hasattr(self.backend, "list_claims_for_memory_keys"):
            # Ask for the recalled keys only: a newest-N window silently drops the claims of an older memory.
            claims = await self.backend.list_claims_for_memory_keys(sorted(keys), active=True)
        else:
            claims = await self.backend.list_claims(active=True, limit=1000)
        selected = [claim for claim in claims if claim.memory_key in keys]
        evidence["claims"] = [claim.to_dict() for claim in selected]
        if profile.get("include_contradictions") and selected:
            from bilinc.eval.contradictions import ContradictionReport, detect_claim_contradictions

            findings = detect_claim_contradictions(selected)
            evidence["contradictions"] = ContradictionReport.from_findings(findings).to_dict()
        return evidence

    async def _active_claims_by_memory_key(self, memory_keys: List[str]) -> Dict[str, List[Any]]:
        """Return active claims grouped by memory key without mutating backend state."""
        if not self.backend or not hasattr(self.backend, "list_claims"):
            return {}
        wanted = {str(key) for key in memory_keys}
        if not wanted:
            return {}
        try:
            if hasattr(self.backend, "list_claims_for_memory_keys"):
                claims = await self.backend.list_claims_for_memory_keys(sorted(wanted), active=True)
            else:
                claims = await self.backend.list_claims(active=True, limit=max(1000, len(wanted) * 100))
        except Exception:
            return {}
        grouped: Dict[str, List[Any]] = {}
        for claim in claims:
            if claim.memory_key in wanted:
                grouped.setdefault(claim.memory_key, []).append(claim)
        return grouped

    def _recall_explain_envelope(
        self,
        query: str,
        entry: MemoryEntry,
        score: float,
        signals: Dict[str, float],
        supporting_claims: List[Any],
    ) -> Dict[str, Any]:
        return {
            "why_retrieved": self._why_retrieved(query, entry, score, signals),
            "provenance": self._recall_provenance(entry),
            "risk_flags": self._recall_risk_flags(entry),
            "supporting_claims": [self._safe_claim_dict(claim) for claim in supporting_claims],
            "graph_effect": self._recall_graph_effect(signals),
            "evidence": self._recall_evidence_effect(entry, supporting_claims),
        }

    def _recall_graph_effect(self, signals: Dict[str, float]) -> Dict[str, Any]:
        """Expose the bounded graph/entity contribution without raw graph data."""
        entity_overlap = round(float(signals.get("entity", 0.0)), 6)
        entity_rrf = round(float(signals.get("entity_rrf", 0.0)), 6)
        return {
            "applied": entity_overlap > 0.0 or entity_rrf > 0.0,
            "entity_overlap_score": entity_overlap,
            "entity_rrf_score": entity_rrf,
            "bounded_secondary_signal": True,
        }

    def _recall_evidence_effect(
        self,
        entry: MemoryEntry,
        supporting_claims: List[Any],
    ) -> Dict[str, Any]:
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        explicit_provenance = any(
            metadata.get(field)
            for field in ("provenance_id", "source_hash", "source_ref", "derived_from")
        ) or bool(entry.source)
        return {
            "supporting_claim_count": len(supporting_claims),
            "active_claims_only": True,
            "provenance_reference_present": explicit_provenance,
            "memory_key_fallback": not explicit_provenance,
            "verified_memory": bool(entry.is_verified),
            "authority_present": bool(metadata.get("authority")),
            "temporal_validity_present": any(
                value is not None for value in (entry.valid_at, entry.invalid_at, entry.ttl)
            ),
        }

    def _why_retrieved(
        self,
        query: str,
        entry: MemoryEntry,
        score: float,
        signals: Dict[str, float],
    ) -> List[str]:
        reasons: List[str] = []
        tokens = set(self._tokenize_query(query))
        text = fold_text(f"{entry.key} {entry.value}")
        matching_tokens = sorted(token for token in tokens if token and token in text)
        if signals.get("lexical", 0.0) > 0:
            token_note = f" ({', '.join(matching_tokens[:5])})" if matching_tokens else ""
            reasons.append(f"lexical match{token_note}")
        if signals.get("hybrid", 0.0) > 0:
            # Without the local hybrid index this slot holds Postgres full-text ranking.
            reasons.append("hybrid/vector rerank match" if self._get_hybrid_search() is not None else "full-text match")
        if signals.get("semantic", 0.0) > 0:
            reasons.append("semantic embedding match")
        if signals.get("sparse", 0.0) > 0:
            reasons.append("bounded sparse-context completion")
        if isinstance(entry.metadata, dict) and entry.metadata.get("projection_kind") == "current_state":
            reasons.append("source-linked current-state projection")
        if signals.get("temporal", 0.0) > 0:
            reasons.append("directional temporal evidence")
        if signals.get("entity", 0.0) > 0 or signals.get("entity_rrf", 0.0) > 0:
            reasons.append("graph/entity projection overlap match")
        if entry.importance >= 0.8:
            reasons.append(f"high importance {entry.importance:.2f}")
        if isinstance(entry.metadata, dict) and entry.metadata.get("canonical"):
            reasons.append("canonical memory")
        if not reasons:
            reasons.append(f"fused recall score {score:.6f}")
        return reasons

    def _recall_provenance(self, entry: MemoryEntry) -> Dict[str, Any]:
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        provenance: Dict[str, Any] = {
            "memory_key": entry.key,
            "memory_type": entry.memory_type.value,
            "source": self._redact_recall_explain_value(entry.source, key_hint="source"),
            "session_id": self._redact_recall_explain_value(entry.session_id, key_hint="session_id"),
            "created_at": entry.created_at,
            "updated_at": entry.updated_at,
            "valid_at": entry.valid_at,
            "invalid_at": entry.invalid_at,
            "ttl": entry.ttl,
            "is_verified": entry.is_verified,
            "verification_score": entry.verification_score,
            "verification_method": entry.verification_method,
            "current_strength": entry.current_strength,
            "access_count": entry.access_count,
        }
        for field in (
            "source_hash",
            "provenance_id",
            "authority",
            "sensitivity",
            "derived_from",
            "projection_kind",
        ):
            if field in metadata:
                provenance[field] = self._redact_recall_explain_value(metadata[field], key_hint=field)
        return provenance

    def _recall_risk_flags(self, entry: MemoryEntry) -> List[str]:
        flags: List[str] = []
        now = time.time()
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        if entry.current_strength < 0.25:
            flags.append("low_strength")
        if not entry.is_verified:
            flags.append("unverified")
        if entry.invalid_at is not None:
            try:
                flags.append("expired" if float(entry.invalid_at) <= now else "stale_possible")
            except (TypeError, ValueError):
                flags.append("stale_possible")
        if entry.ttl is not None and entry.invalid_at is None:
            try:
                if entry.created_at is None:
                    flags.append("stale_possible")
                elif ttl_expired(entry.created_at, float(entry.ttl), None, now):
                    flags.append("expired")
            except (TypeError, ValueError):
                flags.append("stale_possible")
        sensitivity = str(metadata.get("sensitivity") or metadata.get("classification") or "").lower()
        if sensitivity in {"internal", "private", "secret", "confidential"}:
            flags.append("sensitive_metadata")
        if metadata.get("private") or metadata.get("secret"):
            flags.append("sensitive_metadata")
        deduped: List[str] = []
        for flag in flags:
            if flag not in deduped:
                deduped.append(flag)
        return deduped

    def _safe_claim_dict(self, claim: Any) -> Dict[str, Any]:
        return {
            "id": claim.id,
            "memory_key": claim.memory_key,
            "holder": claim.holder,
            "subject": claim.subject,
            "claim": claim.claim,
            "kind": claim.kind.value if hasattr(claim.kind, "value") else str(claim.kind),
            "confidence": claim.confidence,
            "source": self._redact_recall_explain_value(claim.source, key_hint="source"),
            "provenance_id": self._redact_recall_explain_value(claim.provenance_id, key_hint="provenance_id"),
            "valid_at": claim.valid_at,
            "invalid_at": claim.invalid_at,
            "active": claim.active,
        }

    def _redact_recall_explain_value(self, value: Any, *, key_hint: str = "") -> Any:
        key_l = key_hint.lower()
        if key_l in self.RECALL_EXPLAIN_FIELD_REDACT_KEYS and value not in (None, ""):
            return "[REDACTED]"
        if any(sensitive in key_l for sensitive in self.RECALL_EXPLAIN_SENSITIVE_KEYS):
            return "[REDACTED]"
        if isinstance(value, str):
            return self.RECALL_EXPLAIN_SECRET_PATTERN.sub("[REDACTED]", value)
        if isinstance(value, list):
            return [self._redact_recall_explain_value(item, key_hint=key_hint) for item in value]
        if isinstance(value, tuple):
            return [self._redact_recall_explain_value(item, key_hint=key_hint) for item in value]
        if isinstance(value, dict):
            return {str(k): self._redact_recall_explain_value(v, key_hint=str(k)) for k, v in value.items()}
        return value

    RECENCY_FUSION_DEPTH = 200
    RECENCY_TIE_TOLERANCE = 0.05  # fused scores within 5% count as an equally good match
    RECENCY_LOGIT_TOLERANCE = 0.5  # cross-encoder logits within 0.5 count as an equally good match

    @staticmethod
    def _recency_fusion_enabled() -> bool:
        """Opt-in (BILINC_RECALL_RECENCY_FUSION=1): as-of recall prefers what was current at that moment."""
        return os.environ.get("BILINC_RECALL_RECENCY_FUSION", "").strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _rerank_text(entry: Any) -> str:
        """The memory's own content for the cross-encoder (no key or metadata noise)."""
        if entry is None:
            return ""
        value = entry.value
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)

    def _fuse_recency(
        self,
        ordered_keys: List[str],
        candidates: Dict[str, Any],
        as_of,
        fused: Optional[Dict[str, float]] = None,
        reranked: Optional[Dict[str, float]] = None,
    ) -> List[str]:
        """Let recency break ties among equally good matches, never override relevance.

        The top RECENCY_FUSION_DEPTH results are split into groups of near-equal
        relevance; groups keep their relevance order. Cross-encoder scores (unbounded
        logits) tie within RECENCY_LOGIT_TOLERANCE of the group's first, fused scores
        within RECENCY_TIE_TOLERANCE of it, and a result never ties across the two
        kinds, so results past the rerank depth keep their fused relevance order.
        Inside a group, results with an event time
        at or before ``as_of`` come newest first, so a question asked at a moment sees
        the value that was current then; results without an event time follow in
        their original order. A weak match can never move above a better one.
        """
        head = ordered_keys[: self.RECENCY_FUSION_DEPTH]
        if not head:
            return ordered_keys
        fused_scores, rerank_scores = fused or {}, reranked or {}

        def tied(first: str, key: str) -> bool:
            if (first in rerank_scores) != (key in rerank_scores):
                return False
            if key in rerank_scores:
                return abs(rerank_scores[first] - rerank_scores[key]) <= self.RECENCY_LOGIT_TOLERANCE
            lead = float(fused_scores.get(first, 0.0))
            return abs(lead - float(fused_scores.get(key, 0.0))) <= self.RECENCY_TIE_TOLERANCE * abs(lead)

        out: List[str] = []
        group: List[str] = []

        def flush() -> None:
            dated, undated = [], []
            for position, key in enumerate(group):
                entry = candidates.get(key)
                event_time = entry_event_timestamp(entry) if entry is not None else None
                if event_time is not None and event_time <= as_of:
                    dated.append((event_time, position, key))
                else:
                    undated.append(key)
            out.extend(key for _, _, key in sorted(dated, key=lambda item: (-item[0], item[1])))
            out.extend(undated)

        for key in head:
            if group and not tied(group[0], key):
                flush()
                group = []
            group.append(key)
        flush()
        return out + ordered_keys[len(head):]

    async def _load_any(self, key: str) -> Optional[MemoryEntry]:
        entry = self.working_memory.get(key)
        if entry is None and self.backend:
            entry = await self.backend.load(key)
        return entry

    async def _attach_sources(self, results: List[Dict[str, Any]], query_timestamp: Optional[str] = None) -> None:
        """Add {"key", "value"} of the memory named by each result's ``source_key``.

        A source is attached only if this recall could have returned it itself: it
        still exists (a forgotten source is gone), is recallable (not invalidated,
        expired or superseded) and, for an as-of recall, is visible at that time.
        Each source is loaded once per call.
        """
        cache: Dict[str, Optional[MemoryEntry]] = {}
        # Same rule as recall: a timestamp that does not parse means a current recall.
        as_of = query_timestamp if parse_temporal_timestamp(query_timestamp) is not None else None

        async def visible(key: str) -> Optional[MemoryEntry]:
            if key not in cache:
                entry = await self._load_any(key)
                if entry is not None and as_of is None and not self._is_recallable_entry(entry):
                    entry = None
                if entry is not None and as_of is not None:
                    entry = self._filter_candidates_as_of({key: entry}, as_of).get(key)
                cache[key] = entry
            return cache[key]

        seen: set[str] = set()
        for result in results:
            source_key = str(result.get("source_key") or "")  # set by recall from the recalled version
            if not source_key or source_key == result.get("key"):
                continue
            source = await visible(source_key)
            if source is None:
                continue
            result["source"] = {"key": source.key, "value": source.value, "repeated": source_key in seen}
            seen.add(source_key)

    async def recall_reflective(
        self,
        query: str,
        limit: int = 10,
        max_reflections: int = 3,
        adequacy_threshold: float = 0.55,
        memory_types: Optional[List[MemoryType]] = None,
        explain: bool = False,
        query_timestamp: Optional[str] = None,
        expand_sources: bool = False,
    ) -> Dict[str, Any]:
        """
        ``expand_sources=True`` attaches the source memory of each result that
        names one in ``metadata["source_key"]`` (for example facts written by
        ``bilinc.integrations.distill``), as ``result["source"]``.

        Reflection loop:
        1) run intelligent recall
        2) evaluate adequacy
        3) if insufficient, expand query and retry (bounded)
        """
        start_time = time.perf_counter()
        try:
            current_query = (query or "").strip()
            max_reflections = max(0, int(max_reflections))
            adequacy_threshold = max(0.0, min(1.0, float(adequacy_threshold)))
            # An explicit singular present-state request has already selected
            # its state slot.  Broadening it with reflective context can
            # reintroduce superseded values, so keep the first constrained
            # retrieval rather than widening the evidence surface.
            if self._is_singular_current_state_query(current_query):
                max_reflections = 0
            queries_tried = [current_query]
            reflections_used = 0
            # Read the store once for every round: recall does not write, so each round
            # would otherwise rescan the same rows (one full scan per reflection). All rounds
            # therefore see the store as of the start of this call; a write that lands while
            # the rounds run shows up in the next recall, not in a later round of this one.
            snapshot = await self.backend.list_all() if self.backend and max_reflections > 0 else None

            results = await self.recall_intelligent(
                current_query,
                limit=limit,
                memory_types=memory_types,
                explain=explain,
                query_timestamp=query_timestamp,
                _backend_snapshot=snapshot,
            )
            adequacy = self._evaluate_recall_adequacy(current_query, results)

            while adequacy < adequacy_threshold and reflections_used < max_reflections:
                expanded_query = self._expand_reflection_query(current_query)
                if not expanded_query:
                    break
                if expanded_query == current_query:
                    expanded_query = f"{current_query} context"
                current_query = expanded_query
                queries_tried.append(current_query)
                reflections_used += 1

                next_results = await self.recall_intelligent(
                    current_query,
                    limit=limit,
                    memory_types=memory_types,
                    explain=explain,
                    query_timestamp=query_timestamp,
                    _backend_snapshot=snapshot,
                )
                next_adequacy = self._evaluate_recall_adequacy(current_query, next_results)

                # Keep the best attempt seen so far.
                if next_adequacy >= adequacy:
                    results = next_results
                    adequacy = next_adequacy

            if expand_sources:
                await self._attach_sources(results, query_timestamp)
            payload = {
                "query": query,
                "final_query": current_query,
                "adequacy": round(adequacy, 6),
                "adequacy_threshold": adequacy_threshold,
                "reflections_used": reflections_used,
                "max_reflections": max_reflections,
                "queries_tried": queries_tried,
                "results": results,
            }
            self._record_success(
                "recall_reflective",
                start_time,
                query_len=len(query or ""),
                result_count=len(results),
                reflections_used=reflections_used,
                adequacy=round(adequacy, 4),
            )
            return payload
        except Exception as exc:
            self._record_failure("recall_reflective", start_time, exc, query_len=len(query or ""))
            raise
    
    async def consolidate(self):
        if not self.backend:
            return 0
        ready = self.working_memory.gate_to_episodic()
        consolidated: List[MemoryEntry] = []
        for e in ready:
            stored = await self.backend.load(e.key)
            if stored is not None and stored.memory_type != MemoryType.WORKING:
                # A long-term memory warmed into the buffer is a copy; its stored
                # type stays as it is instead of being rewritten as episodic.
                continue
            await self.backend.save(e)
            if self.enable_audit and self.audit:
                self.audit.log(OpType.CONSOLIDATE, e.key,
                               before_value={"type": "working"}, after_value=e.to_dict())
            consolidated.append(e)
        await self.summarize_episodic_sessions()
        if consolidated:
            await self._append_memory_event(
                operation=EventOperation.CONSOLIDATE.value,
                subject=f"consolidate:{int(time.time())}",
                payload_json={"consolidated_count": len(consolidated), "memory_keys": [e.key for e in consolidated]},
            )
        return len(consolidated)

    async def apply_decay_pass(self, now: Optional[float] = None, prune: bool = True) -> Dict[str, int]:
        """
        Apply one global decay pass over persisted memories.

        Returns counters for scanned, updated, and pruned entries.
        """
        if not self.backend:
            return {"scanned": 0, "updated": 0, "pruned": 0}

        now = now or time.time()
        entries = await self.backend.list_all()
        scanned = 0
        updated = 0
        pruned = 0
        # Backends that can write strength alone get one batch; the rest keep the per-row rewrite.
        batch_writer = getattr(self.backend, "apply_strength_updates", None)
        batch: List[Dict[str, Any]] = []

        for entry in entries:
            scanned += 1
            last_touch = (
                entry_epoch(entry.last_accessed)
                or entry_epoch(entry.updated_at)
                or entry_epoch(entry.created_at)
            )
            if last_touch is None:
                continue
            # Decay already applied up to the previous run: count only the time since then.
            # The pass never rewrites updated_at, which is the write time recall uses for recency.
            decay_state = entry.metadata.get("decay") if isinstance(entry.metadata, dict) else None
            previous_run = entry_epoch(decay_state.get("last_run")) if isinstance(decay_state, dict) else None
            if previous_run is not None and previous_run > last_touch:
                last_touch = previous_run
            elapsed_days = max(0.0, (now - last_touch) / 86400.0)
            if elapsed_days <= 0:
                continue

            new_strength, decay_meta = compute_new_strength(
                current_strength=entry.current_strength,
                memory_type=entry.memory_type.value,
                days_elapsed=elapsed_days,
                importance=entry.importance,
                verification_score=entry.verification_score,
                access_count=entry.access_count,
            )

            entry.current_strength = new_strength
            if not isinstance(entry.metadata, dict):
                entry.metadata = {}
            entry.metadata["decay"] = {
                "last_run": now,
                "factor": decay_meta.get("factor", 1.0),
                "phase": decay_meta.get("phase", "none"),
                "ltp": decay_meta.get("ltp", "none"),
            }

            if prune and should_prune(new_strength, entry.memory_type.value):
                removed = await self.backend.delete(entry.key)
                if removed:
                    self.working_memory.remove(entry.key)
                    pruned += 1
                continue

            if batch_writer is not None:
                batch.append({
                    "key": entry.key,
                    "updated_at": entry.updated_at,
                    "access_count": entry.access_count,
                    "current_strength": new_strength,
                    "decay": entry.metadata["decay"],
                })
                continue
            if hasattr(self.backend, "restore"):
                await self.backend.restore(entry)
            else:
                await self.backend.save(entry)
            updated += 1

        if batch:
            updated += await batch_writer(batch)
        return {"scanned": scanned, "updated": updated, "pruned": pruned}

    async def run_kg_maintenance(self) -> Dict[str, int]:
        """
        Perform lightweight KG maintenance:
        - prune orphan nodes (degree == 0)
        - strengthen existing edges slightly.
        """
        if not hasattr(self, "knowledge_graph") or not self.knowledge_graph:
            return {"pruned_orphans": 0, "strengthened_edges": 0}

        kg = self.knowledge_graph
        orphan_nodes = [node for node in list(kg.graph.nodes()) if kg.graph.degree(node) == 0]
        for node_name in orphan_nodes:
            kg.remove_entity(node_name)

        strengthened = 0
        for source, target, edge_key, attrs in kg.graph.edges(keys=True, data=True):
            weight = float(attrs.get("weight", 1.0))
            new_weight = min(1.0, weight + 0.05)
            if new_weight != weight:
                kg.graph[source][target][edge_key]["weight"] = new_weight
                strengthened += 1
        for edge in kg._edges:
            edge.weight = min(1.0, edge.weight + 0.05)

        return {"pruned_orphans": len(orphan_nodes), "strengthened_edges": strengthened}

    async def run_entity_linking_backlog(self, limit: int = 500) -> Dict[str, int]:
        """
        Ingest semantic memories into KG when they are not yet entity-linked.
        """
        if not self.backend or not hasattr(self, "knowledge_graph") or not self.knowledge_graph:
            return {"processed": 0, "entities_created": 0, "relations_created": 0}

        semantic_entries = await self.backend.load_by_type(MemoryType.SEMANTIC, limit=limit)
        processed = 0
        entities_created = 0
        relations_created = 0

        for entry in semantic_entries:
            if self.knowledge_graph.memory_entities(entry.key):
                continue
            outcome = self.knowledge_graph.ingest_memory_entry(entry)
            processed += 1
            entities_created += int(outcome.get("entities_created", 0))
            relations_created += int(outcome.get("relations_created", 0))

        return {
            "processed": processed,
            "entities_created": entities_created,
            "relations_created": relations_created,
        }

    async def health_metrics_report(self) -> Dict[str, Any]:
        """Generate a compact health + metrics report payload."""
        readiness = self.health.readiness()
        liveness = self.health.liveness()
        self.health.update_gauges(self.metrics)
        stats = await self.stats()
        return {
            "timestamp": time.time(),
            "readiness": readiness.get("status"),
            "liveness": liveness.get("status"),
            "issues": readiness.get("issues", []),
            "ops_count": stats.get("ops_count", 0),
            "working_memory_usage": stats.get("working_memory", {}).get("capacity_usage", 0.0),
            "backend_total_entries": stats.get("backend", {}).get("total_entries", 0),
        }

    async def summarize_episodic_sessions(
        self,
        min_entries: Optional[int] = None,
        token_threshold: Optional[int] = None,
    ) -> List[MemoryEntry]:
        """
        Summarize episodic memories grouped by session into semantic memories.
        Triggered when group size or token budget threshold is reached.
        """
        if not self.backend:
            return []

        min_entries = int(min_entries or self.SESSION_SUMMARY_MIN_EPISODES)
        token_threshold = int(token_threshold or self.SESSION_SUMMARY_MIN_TOKENS)

        all_entries = await self.backend.list_all()
        episodic_entries = [
            e for e in all_entries
            if e.memory_type == MemoryType.EPISODIC
            and not (isinstance(e.metadata, dict) and e.metadata.get("is_session_summary"))
        ]
        if not episodic_entries:
            return []

        existing_summaries = {
            (e.metadata or {}).get("session_id")
            for e in all_entries
            if e.memory_type == MemoryType.SEMANTIC
            and isinstance(e.metadata, dict)
            and e.metadata.get("is_session_summary")
        }

        grouped: Dict[str, List[MemoryEntry]] = {}
        for entry in episodic_entries:
            session_id = entry.session_id or (entry.metadata or {}).get("session_id") or "__default__"
            grouped.setdefault(session_id, []).append(entry)

        created: List[MemoryEntry] = []
        now = time.time()
        for session_id, entries in grouped.items():
            if session_id in existing_summaries:
                continue

            total_tokens = sum(self._estimate_tokens(e.value) for e in entries)
            if len(entries) < min_entries and total_tokens < token_threshold:
                continue

            entries_sorted = sorted(entries, key=lambda e: (e.importance, e.created_at), reverse=True)
            highlights = self._build_session_highlights(entries_sorted[: self.SESSION_SUMMARY_MAX_HIGHLIGHTS])
            summary_payload = {
                "session_id": session_id,
                "entry_count": len(entries),
                "token_count": total_tokens,
                "highlights": highlights,
            }
            summary_entry = MemoryEntry(
                # One key per session, so processes racing on the same session write one row, not two.
                key=f"session_summary:{session_id}",
                value=summary_payload,
                memory_type=MemoryType.SEMANTIC,
                source="auto_summarizer",
                session_id=session_id if session_id != "__default__" else "",
                importance=min(1.0, 0.5 + (0.05 * min(len(entries), 10))),
                metadata={
                    "is_session_summary": True,
                    "session_id": session_id,
                    "entry_count": len(entries),
                    "token_count": total_tokens,
                    "source_keys": [e.key for e in entries],
                    "generated_at": now,
                },
            )
            if await self.backend.load(summary_entry.key) is not None:
                continue
            self._apply_entry_verification(summary_entry)
            saved = await self.backend.save(summary_entry)
            if not saved:
                raise PersistenceWriteError(
                    f"persistence_write_failed: backend save returned false for summary '{summary_entry.key}'"
                )
            created.append(summary_entry)

            if self.enable_audit and self.audit:
                self.audit.log(
                    OpType.CONSOLIDATE,
                    summary_entry.key,
                    before_value=None,
                    after_value=summary_entry.to_dict(),
                    metadata={"auto_summary": True, "session_id": session_id},
                )
        return created

    def _should_auto_consolidate_working(self) -> bool:
        """Trigger consolidation when working memory is both hot and near capacity."""
        if not self.backend:
            return False
        if self.working_memory.capacity_usage < self.AUTO_CONSOLIDATE_CAPACITY_THRESHOLD:
            return False
        hot_entries = self.working_memory.hot_entries(threshold=self.AUTO_CONSOLIDATE_HEAT_THRESHOLD)
        return len(hot_entries) >= self.AUTO_CONSOLIDATE_MIN_HOT_ENTRIES

    async def _collect_recall_candidates(
        self,
        memory_types: Optional[List[MemoryType]] = None,
        include_stale: bool = False,
        backend_entries: Optional[List[MemoryEntry]] = None,
    ) -> Dict[str, MemoryEntry]:
        """Working memory plus every stored entry; backend_entries reuses a scan the caller already made."""
        allowed_types = None
        if memory_types:
            allowed_types = {
                mt.value if hasattr(mt, "value") else str(mt)
                for mt in memory_types
            }

        candidates: Dict[str, MemoryEntry] = {}
        for entry in self.working_memory.get_all():
            if allowed_types and entry.memory_type.value not in allowed_types:
                continue
            if not include_stale and not self._is_recallable_entry(entry):
                continue
            candidates[entry.key] = entry

        if self.backend:
            stored = backend_entries if backend_entries is not None else await self.backend.list_all()
            for entry in stored:
                if allowed_types and entry.memory_type.value not in allowed_types:
                    continue
                if not include_stale and not self._is_recallable_entry(entry):
                    continue
                candidates[entry.key] = entry
        return candidates

    def _filter_candidates_as_of(
        self,
        candidates: Dict[str, MemoryEntry],
        query_timestamp: Optional[str],
    ) -> Dict[str, MemoryEntry]:
        """Apply explicit point-in-time visibility without changing default recall."""

        cutoff = parse_temporal_timestamp(query_timestamp)
        if cutoff is None:
            return candidates

        filtered: Dict[str, MemoryEntry] = {}
        for key, entry in candidates.items():
            event_timestamp = entry_event_timestamp(entry)
            if event_timestamp is not None and event_timestamp > cutoff:
                continue

            valid_at = parse_temporal_timestamp(entry.valid_at)
            if valid_at is not None and valid_at > cutoff:
                continue
            invalid_at = parse_temporal_timestamp(entry.invalid_at)
            if invalid_at is not None and invalid_at <= cutoff:
                continue
            created_at = parse_temporal_timestamp(entry.created_at)
            ttl = parse_temporal_timestamp(entry.ttl)
            if ttl_expired(created_at, ttl, invalid_at, cutoff):
                continue
            filtered[key] = entry
        return filtered

    def _project_current_state_candidates(
        self,
        candidates: Dict[str, MemoryEntry],
        *,
        include_stale: bool,
        query_timestamp: Optional[str],
    ) -> Dict[str, MemoryEntry]:
        """Expose source-linked current views without mutating stored evidence.

        Explicit historical requests must receive the original evidence.  The
        default view may use a derived projection for generic state-transition
        sentences so obsolete values do not outrank their current replacement.
        """
        if include_stale or query_timestamp is not None:
            return candidates

        projected: Dict[str, MemoryEntry] = {}
        for key, entry in candidates.items():
            projected[key] = self._current_state_projection(entry) or entry
        return projected

    def _current_state_projection(self, entry: MemoryEntry) -> Optional[MemoryEntry]:
        """Derive a current value from a generic transition sentence."""
        if not isinstance(entry.value, str):
            return None

        text = " ".join(entry.value.split()).strip()
        if not text:
            return None

        patterns = (
            re.compile(
                r"\b(?:migrated|moving|moved|switched|switching|transitioned|transitioning)\s+"
                r"(?P<subject>[^.!?]*?)\s+from\s+(?P<old>[^,.!?]+?)\s+to\s+(?P<new>[^.!?]+)",
                re.IGNORECASE,
            ),
            re.compile(
                r"\breplaced\s+(?P<old>[^,.!?]+?)\s+with\s+(?P<new>[^.!?]+)",
                re.IGNORECASE,
            ),
        )
        match = None
        for pattern in patterns:
            match = pattern.search(text)
            if match:
                break
        if match is None:
            return None

        old_value = " ".join(match.group("old").split()).strip(" ,;:")
        new_value = " ".join(match.group("new").split()).strip(" ,;:")
        subject = " ".join((match.groupdict().get("subject") or "").split()).strip(" ,;:")
        if not old_value or not new_value or old_value.casefold() == new_value.casefold():
            return None

        metadata = dict(entry.metadata or {})
        metadata.update(
            {
                "derived_from": entry.key,
                "projection_kind": "current_state",
                "superseded_terms": [old_value],
            }
        )
        projection = copy(entry)
        projection.value = f"Current {subject or 'state'}: {new_value.rstrip('.')}."
        projection.metadata = strip_reserved_metadata(metadata)
        return projection

    def _is_recallable_entry(self, entry: MemoryEntry, now: Optional[float] = None) -> bool:
        """Return whether an entry belongs in the default current-state view."""
        now = time.time() if now is None else float(now)

        if entry.superseded_by:
            return False

        def _timestamp(value: Any) -> Optional[float]:
            try:
                return float(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        valid_at = _timestamp(entry.valid_at)
        if valid_at is not None and valid_at > now:
            return False

        invalid_at = _timestamp(entry.invalid_at)
        if invalid_at is not None and invalid_at <= now:
            return False

        # A TTL is turned into invalid_at when it is written, measured from that
        # write; a TTL set on a later write must not count from the first one.
        ttl = _timestamp(entry.ttl)
        created_at = _timestamp(entry.created_at)
        if ttl_expired(created_at, ttl, invalid_at, now):
            return False

        return True

    def _tokenize_query(self, query: str) -> List[str]:
        """Folded letter/digit terms, so Turkish words stay whole (see ``text_fold``)."""
        return [token for token in search_terms(query) if token]

    @staticmethod
    def _normalize_lexical_token(token: str) -> str:
        """Apply conservative suffix normalization for lexical recall."""
        normalized = str(token or "").casefold()
        if len(normalized) < 4:
            return normalized
        if normalized.endswith("ies") and len(normalized) > 4:
            return normalized[:-3] + "y"
        if normalized.endswith("ied") and len(normalized) > 4:
            return normalized[:-3] + "y"
        if normalized.endswith("ing") and len(normalized) > 5:
            stem = normalized[:-3]
            if len(stem) > 3 and stem[-1] == stem[-2]:
                stem = stem[:-1]
            return stem
        if normalized.endswith("ed") and len(normalized) > 4:
            stem = normalized[:-2]
            if len(stem) > 3 and stem[-1] == stem[-2]:
                stem = stem[:-1]
            return stem
        if normalized.endswith("es") and len(normalized) > 4:
            return normalized[:-2]
        if normalized.endswith("s") and len(normalized) > 3:
            return normalized[:-1]
        return normalized

    # Upper bound on folded characters kept across all cached memories.
    LEXICAL_SURFACE_CACHE_MAX_CHARS = 32_000_000

    def _lexical_surface(self, entry: MemoryEntry) -> Tuple[str, frozenset]:
        """The folded surface text of a memory and its normalized tokens, cached.

        Recall scores every candidate on every pass, and folding is the costly
        step. There is one entry per memory key, checked against a fingerprint
        of the unfolded text, so an edited memory replaces its entry instead of
        reading a stale fold. The cache is bounded by folded characters and
        evicts least recently used memories first.
        """
        surface = self._retrieval_surface_text(entry)
        fingerprint = (len(surface), hash(surface))
        cache = self._lexical_surface_cache
        cached = cache.get(entry.key)
        if cached is not None and cached[0] == fingerprint:
            cache.move_to_end(entry.key)
            return cached[1], cached[2]
        folded = fold_text(surface)
        tokens = frozenset(self._normalize_lexical_token(token) for token in folded_terms(folded) if token)
        if cached is not None:
            self._lexical_surface_cache_chars -= len(cached[1])
        cache[entry.key] = (fingerprint, folded, tokens)
        cache.move_to_end(entry.key)
        self._lexical_surface_cache_chars += len(folded)
        while self._lexical_surface_cache_chars > self.LEXICAL_SURFACE_CACHE_MAX_CHARS and len(cache) > 1:
            _, (_, evicted, _) = cache.popitem(last=False)
            self._lexical_surface_cache_chars -= len(evicted)
        return folded, tokens

    def _normalized_lexical_tokens(self, text: str) -> set[str]:
        return {
            self._normalize_lexical_token(token)
            for token in self._tokenize_query(text)
            if token
        }

    def _is_current_state_query(self, query: str) -> bool:
        """Return whether a query explicitly asks for present state."""
        return bool(
            self._normalized_lexical_tokens(query).intersection(self.CURRENT_STATE_QUERY_MARKERS)
        )

    def _current_state_topic_tokens(self, query: str) -> set[str]:
        """Return content tokens that can identify one mutable state topic."""
        return {
            token
            for token in self._tokenize_query(query)
            if (
                len(token) >= 4
                and token not in self.LEXICAL_QUERY_STOPWORDS
                and token not in self.CURRENT_STATE_QUERY_MARKERS
                and token not in self.CURRENT_STATE_QUERY_PREDICATES
            )
        }

    def _is_singular_current_state_query(self, query: str) -> bool:
        """Return whether current intent names exactly one state topic."""
        return self._is_current_state_query(query) and len(self._current_state_topic_tokens(query)) == 1

    def _collapse_current_state_candidates(
        self,
        query: str,
        candidates: Dict[str, MemoryEntry],
    ) -> Dict[str, MemoryEntry]:
        """Keep the newest evidence for an explicitly singular state topic.

        Current-state questions should not return a stale conflicting value
        merely because it shares more lexical terms with the question.  The
        grouping signal is deliberately narrow: a query topic must occur in
        at least two candidate surfaces, and only the newest member of that
        topic group is retained.  Historical requests bypass this helper.
        """
        if not self._is_current_state_query(query) or len(candidates) < 2:
            return candidates

        query_tokens = self._current_state_topic_tokens(query)
        if not query_tokens:
            return candidates
        # Candidate collapse is intentionally conservative.  Queries with
        # several content terms commonly ask about a person, event, or
        # descriptive passage rather than one mutable state slot.  Removing
        # older candidates there can erase valid evidence, so only collapse a
        # single explicit state topic; recency boosting still applies to more
        # complex current-state queries without deleting evidence.
        if len(query_tokens) != 1:
            return candidates

        surfaces = {
            key: set(self._tokenize_query(self._retrieval_surface_text(entry)))
            for key, entry in candidates.items()
        }
        normalized_surfaces = {
            key: self._normalized_lexical_tokens(self._retrieval_surface_text(entry))
            for key, entry in candidates.items()
        }
        value_tokens = {
            key: self._normalized_lexical_tokens(str(entry.value or ""))
            for key, entry in candidates.items()
        }
        # Number of candidate values containing each token. One pass: the previous
        # comprehension rescanned every value for every token (O(N^2 * T)).
        value_document_frequency: Counter[str] = Counter()
        for tokens in value_tokens.values():
            value_document_frequency.update(tokens)
        collapsed: set[str] = set()

        for token in sorted(query_tokens):
            normalized_token = self._normalize_lexical_token(token)
            group = {
                key
                for key in candidates
                if token in surfaces[key] or normalized_token in normalized_surfaces[key]
            }
            if len(group) < 2:
                continue
            # A later update may omit the subject noun while retaining the
            # changed value (for example, ``moved to Nimbus`` followed by
            # ``upgraded to Nimbus``). Expand only through non-ubiquitous
            # value tokens so unrelated recent memories do not get folded
            # into the state topic.
            expanded = set(group)
            changed = True
            while changed:
                changed = False
                bridge_tokens = set().union(*(value_tokens[key] for key in expanded))
                for key in candidates:
                    if key in expanded:
                        continue
                    if any(
                        token in bridge_tokens
                        and value_document_frequency.get(token, 0) < len(candidates)
                        and len(token) >= 4
                        for token in value_tokens[key]
                    ):
                        expanded.add(key)
                        changed = True
            newest_key = max(expanded, key=lambda key: (_entry_recency(candidates[key]), key))
            collapsed.update(expanded - {newest_key})

        if not collapsed:
            return candidates
        return {key: entry for key, entry in candidates.items() if key not in collapsed}

    def _evaluate_recall_adequacy(self, query: str, results: List[Dict[str, Any]]) -> float:
        tokens = set(self._tokenize_query(query))
        if not tokens or not results:
            return 0.0
        coverage: set[str] = set()
        for result in results:
            text = fold_text(f"{result.get('key', '')} {result.get('value', '')}")
            for token in tokens:
                if token in text:
                    coverage.add(token)
        return len(coverage) / max(len(tokens), 1)

    def _retrieval_surface_text(self, entry: MemoryEntry) -> str:
        """Build the bounded text surface used by lexical recall.

        Memory keys and values remain the primary surface. Explicit event-time
        metadata is appended so date-bearing queries can find memories whose
        payload is relevant but does not repeat the source date. The allowlist
        is deliberately narrow; arbitrary metadata must not become searchable
        by accident.
        """
        parts = [str(entry.key or ""), str(entry.value or "")]
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        for field in self.LEXICAL_RECALL_METADATA_FIELDS:
            value = metadata.get(field)
            if value is None or isinstance(value, (dict, list, tuple, set)):
                continue
            parts.append(str(value))
        return " ".join(parts)

    def _expand_reflection_query(self, query: str) -> str:
        expansions = {
            "k8s": "kubernetes",
            "deploy": "deployment",
            "infra": "infrastructure",
            "db": "database",
            "svc": "service",
            "cfg": "configuration",
            "authn": "authentication",
            "authz": "authorization",
            "perf": "performance",
            "obs": "observability",
        }
        # Keep the words as written: a folded rewrite would lose the Turkish
        # letters that later passes use to read the query as Turkish.
        expanded_tokens: List[str] = []
        for term in re.findall(r"[^\W_]+", query or ""):
            expanded_tokens.append(term)
            mapped = expansions.get(fold_text(term))
            if mapped and mapped not in expanded_tokens:
                expanded_tokens.append(mapped)
        return " ".join(expanded_tokens)

    def _rank_lexical_keys(self, query: str, candidates: Dict[str, MemoryEntry]) -> List[str]:
        stopwords = query_stopwords(query, self.LEXICAL_QUERY_STOPWORDS)
        tokens = {
            token
            for token in self._tokenize_query(query)
            if token not in stopwords
        }
        if not tokens:
            return []
        surfaces = {key: self._lexical_surface(entry) for key, entry in candidates.items()}
        surface_texts = {key: surface[0] for key, surface in surfaces.items()}
        normalized_surfaces = {key: surface[1] for key, surface in surfaces.items()}
        # Use corpus specificity as a bounded tie-breaker. Coverage remains
        # primary, while ubiquitous conversational words no longer decide the
        # order when several memories match the same number of query terms.
        document_frequency = {
            token: sum(
                1
                for text in surface_texts.values()
                if token in text
            )
            for token in tokens
        }
        # Inflectional recovery is only useful when no memory contains the
        # exact query form. If an exact form exists, keeping it authoritative
        # prevents a common normalized variant from displacing a precise hit.
        missing_query_tokens = {
            token for token in tokens if document_frequency[token] == 0
        }
        normalized_tokens = {
            self._normalize_lexical_token(token)
            for token in missing_query_tokens
        }
        normalized_document_frequency = {
            token: sum(
                1
                for surface in normalized_surfaces.values()
                if token in surface
            )
            for token in normalized_tokens
        }
        corpus_size = len(candidates)
        scored: List[tuple[str, float]] = []
        for key, entry in candidates.items():
            text = surface_texts[key]
            matching_tokens = [token for token in tokens if token in text]
            normalized_matches = [
                token
                for token in normalized_tokens
                if token in normalized_surfaces[key]
            ]
            if not matching_tokens and not normalized_matches:
                continue
            specificity = sum(
                math.log((corpus_size + 1) / (document_frequency[token] + 1))
                for token in matching_tokens
            )
            normalized_specificity = sum(
                math.log((corpus_size + 1) / (normalized_document_frequency[token] + 1))
                for token in normalized_matches
            )
            score = (
                len(matching_tokens)
                + (specificity * 0.1)
                + (len(normalized_matches) * self.LEXICAL_NORMALIZED_MATCH_WEIGHT)
                + (normalized_specificity * self.LEXICAL_NORMALIZED_SPECIFICITY_WEIGHT)
                + (entry.importance * 0.1)
            )
            scored.append((key, score))
        scored.sort(key=lambda kv: kv[1], reverse=True)
        return [k for k, _ in scored]

    def _rank_surface_fallback_keys(self, query: str, candidates: Dict[str, MemoryEntry]) -> List[str]:
        """Recover bounded surface overlap when every primary channel is empty."""
        tokens = set(self._tokenize_query(query))
        if not tokens:
            return []
        scored: List[tuple[str, float]] = []
        for key, entry in candidates.items():
            text, normalized_surface = self._lexical_surface(entry)
            matching_tokens = [token for token in tokens if token in text]
            normalized_matches = [
                self._normalize_lexical_token(token)
                for token in tokens
                if self._normalize_lexical_token(token) in normalized_surface and token not in matching_tokens
            ]
            if matching_tokens or normalized_matches:
                scored.append(
                    (
                        key,
                        len(matching_tokens)
                        + (len(normalized_matches) * self.LEXICAL_NORMALIZED_MATCH_WEIGHT)
                        + (entry.importance * 0.1),
                    )
                )
        scored.sort(key=lambda item: item[1], reverse=True)
        return [key for key, _ in scored]

    def _rank_sparse_completion_keys(
        self,
        candidates: Dict[str, MemoryEntry],
        limit: int,
        primary_ranked: List[str],
    ) -> List[str]:
        """Return low-confidence remaining context for a small memory packet.

        This deliberately does not inspect benchmark names or query text. It
        only completes a bounded sparse candidate set when the primary
        retrieval channels have not filled the caller's requested limit.
        Primary-ranked keys are excluded and retain their stronger signals.
        """
        if (
            limit <= 0
            or len(candidates) > self.SPARSE_COMPLETION_MAX_CANDIDATES
            or len(set(primary_ranked)) >= min(limit, len(candidates))
        ):
            return []

        primary_keys = set(primary_ranked)
        remaining = [
            entry
            for key, entry in candidates.items()
            if key not in primary_keys
        ]
        remaining.sort(
            key=lambda entry: (
                -float(entry.importance or 0.0),
                -max(float(entry.updated_at or 0.0), float(entry.created_at or 0.0)),
                entry.key,
            )
        )
        return [entry.key for entry in remaining]

    def _semantic_recall_weight(
        self,
        query: str,
        candidates: Dict[str, MemoryEntry],
        lexical_ranked: List[str],
        indexed: bool = False,
    ) -> float:
        """Return the semantic RRF weight for an explicitly adaptive deployment.

        Strong lexical coverage is already a useful relevance signal, so
        semantic retrieval is gated off in that case.  With weak or absent
        lexical coverage, the semantic signal receives a bounded additive
        weight.  The environment flag keeps this experiment opt-in and
        preserves the existing default path byte-for-byte in behavior.
        """
        base_weight = self._semantic_recall_rrf_weight(indexed=indexed)
        enabled = os.environ.get("BILINC_SEMANTIC_ADAPTIVE_WEIGHT", "").strip().lower()
        if enabled not in {"1", "true", "yes", "on"}:
            return base_weight

        tokens = set(self._tokenize_query(query))
        if not tokens or not lexical_ranked:
            return self.INTELLIGENT_RECALL_ADAPTIVE_SEMANTIC_WEIGHT

        probe_keys = lexical_ranked[: min(10, len(lexical_ranked))]
        best_coverage = 0.0
        for key in probe_keys:
            entry = candidates.get(key)
            if entry is None:
                continue
            text = self._lexical_surface(entry)[0]
            coverage = sum(1 for token in tokens if token in text) / len(tokens)
            best_coverage = max(best_coverage, coverage)

        if best_coverage >= self.INTELLIGENT_RECALL_SEMANTIC_LEXICAL_COVERAGE_THRESHOLD:
            return 0.0
        return self.INTELLIGENT_RECALL_ADAPTIVE_SEMANTIC_WEIGHT

    def _semantic_recall_rrf_weight(self, indexed: bool = False) -> float:
        """Resolve the semantic RRF weight: the env override, else the default for the signal's source."""
        default = self.INTELLIGENT_RECALL_INDEXED_SEMANTIC_WEIGHT if indexed else self.INTELLIGENT_RECALL_SEMANTIC_WEIGHT
        raw = os.environ.get("BILINC_SEMANTIC_RRF_WEIGHT", "").strip()
        if not raw:
            return default
        try:
            weight = float(raw)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(weight):
            return default
        return min(max(weight, 0.0), 1.0)

    def _rank_hybrid_keys(
        self,
        query: str,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> List[str]:
        hybrid = self._get_hybrid_search()
        if hybrid is None:
            return []
        try:
            results = hybrid.search_with_reranking(
                query,
                top_k=top_k,
                allowed_keys=candidate_keys,
            )
            return [meta.get("key") for _, _, meta in results if meta.get("key")]
        except Exception:
            return []

    def _pg_fts_query_text(self, query: str) -> str:
        """Query terms for Postgres full-text ranking, in original case.

        ``fts_or_query`` folds them the same way as the indexed text, so they
        are not lowercased here. ``ts_rank`` has no IDF, so stopwords would
        outweigh content words; they are dropped unless nothing else is left.
        """
        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", query or "", flags=re.UNICODE)))
        stopwords = query_stopwords(query, self.LEXICAL_QUERY_STOPWORDS)
        content = [
            term
            for term in terms
            if fold_text(term) not in stopwords
        ]
        return " ".join(content or terms)

    async def _rank_pg_fts_keys(
        self,
        query: str,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> List[str]:
        """Postgres full-text ranking (best first); ``[]`` on any other backend or error."""
        fts_search = getattr(self.backend, "fts_search", None)
        if fts_search is None or not asyncio.iscoroutinefunction(fts_search):
            return []
        text = self._pg_fts_query_text(query)
        if not text:
            return []
        try:
            rows = await fts_search(text, limit=top_k, allowed_keys=candidate_keys)
        except Exception as exc:
            logger.warning("Postgres full-text recall failed: %s", type(exc).__name__)
            return []
        return [key for _, key, _ in rows if key]

    def _rank_semantic_signal(
        self,
        query: str,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> Tuple[List[str], bool]:
        """Semantic ranking and whether it came from persisted vectors (synchronous form).

        Persisted vectors win when the embedding daemon keeps them for this
        database and answers; otherwise the explicitly configured in-process
        path runs as before.
        """
        encoded = None
        if self._semantic_index_available():
            from bilinc.embeddings import client

            encoded = client.encode_query(query)
        indexed = self._rank_semantic_keys_from_vector(encoded, top_k, candidate_keys)
        if indexed is not None:
            return indexed, True
        return self._rank_semantic_keys(query, top_k, candidate_keys), False

    async def _rank_semantic_signal_async(
        self,
        query: str,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> Tuple[List[str], bool]:
        """As ``_rank_semantic_signal``, with the socket wait off the event loop.

        Only the query encoding (a blocking socket call with a short timeout)
        runs in a thread; database reads stay on the loop's thread, which owns
        the connection.
        """
        backend_ranked = await self._rank_backend_semantic_keys(query, top_k, candidate_keys)
        if backend_ranked is not None:
            return backend_ranked, True
        encoded = None
        if self._semantic_index_available():
            from bilinc.embeddings import client

            encoded = await asyncio.to_thread(client.encode_query, query)
        indexed = self._rank_semantic_keys_from_vector(encoded, top_k, candidate_keys)
        if indexed is not None:
            return indexed, True
        return self._rank_semantic_keys(query, top_k, candidate_keys), False

    async def _rank_backend_semantic_keys(
        self,
        query: str,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> Optional[List[str]]:
        """Semantic ranking by vectors the backend persists; None when there is no such path.

        Used by the hosted runtime (Postgres), where ``query_encoder`` is set.
        Any failure, including a slow or unreachable encoder, means no signal.
        """
        encoder = self.query_encoder
        search = getattr(self.backend, "semantic_search", None)
        if encoder is None or search is None or not asyncio.iscoroutinefunction(search):
            return None
        try:
            from bilinc.embeddings.client import QUERY_TIMEOUT_SECONDS
            from bilinc.embeddings.text import QUERY_PREFIX

            encoded = await asyncio.wait_for(
                asyncio.to_thread(encoder.encode, [QUERY_PREFIX + query]), QUERY_TIMEOUT_SECONDS
            )
            vector = encoded[0]
            rows = await search(vector.tolist(), encoder.model_id, limit=top_k, allowed_keys=candidate_keys)
        except Exception as exc:
            logger.warning("Semantic recall failed: %s", type(exc).__name__)
            return None
        return [key for key, _ in rows] or None

    def _semantic_index_available(self) -> bool:
        conn = self._sqlite_connection()
        if conn is None:
            return False
        try:
            from bilinc.embeddings import store

            return store.table_exists(conn)
        except Exception:
            return False

    def _rank_semantic_keys_from_vector(
        self,
        encoded,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> Optional[List[str]]:
        """Rank memories by their persisted vectors against an encoded query; None when unusable."""
        if encoded is None:
            return None
        conn = self._sqlite_connection()
        if conn is None:
            return None
        try:
            from bilinc.embeddings import store

            model, vector = encoded
            keys, matrix = self._embedding_matrix(conn, model)
            if not keys or matrix.shape[1] != vector.shape[0]:
                return None
            best = store.best_per_key(keys, matrix @ vector)
            ranked = sorted(
                ((key, score) for key, score in best.items() if candidate_keys is None or key in candidate_keys),
                key=lambda item: item[1],
                reverse=True,
            )
            return [key for key, _ in ranked[:top_k]]
        except Exception:
            return None

    def _embedding_matrix(self, conn, model: str):
        """The persisted vectors for a model, reloaded only when the table changed."""
        from bilinc.embeddings import store

        signature = (model, store.signature(conn, model))
        cached = getattr(self, "_embedding_cache", None)
        if cached is None or cached[0] != signature:
            keys, matrix = store.load(conn, model)
            cached = (signature, keys, matrix)
            self._embedding_cache = cached
        return cached[1], cached[2]

    def _rank_semantic_keys(
        self,
        query: str,
        top_k: int,
        candidate_keys: Optional[set[str]] = None,
    ) -> List[str]:
        hybrid = self._get_hybrid_search()
        conn = self._sqlite_connection()
        if hybrid is None or conn is None:
            return []
        try:
            rowids = hybrid.semantic_search(
                query,
                top_k=top_k,
                allowed_keys=candidate_keys,
            )
            keys: List[str] = []
            for rowid, _score in rowids:
                row = conn.execute("SELECT key FROM memories WHERE rowid = ?", (rowid,)).fetchone()
                if row and row[0]:
                    keys.append(str(row[0]))
            return keys
        except Exception:
            return []

    def _rank_temporal_keys(
        self,
        query: str,
        candidates: Dict[str, MemoryEntry],
        candidate_keys: Optional[set[str]] = None,
    ) -> List[str]:
        """Rank relevant memories by explicit event time for directional queries.

        This is a bounded secondary signal. It only activates for queries that
        explicitly express an ordering direction (before/after/ordering), and
        it never substitutes ingestion time for an explicit source/event time.
        Queries such as ``when`` remain governed by lexical and hybrid
        relevance because they do not provide a direction to sort by.
        """
        query_type = classify_temporal_query(query)
        constraints = temporal_query_constraints(query)
        if query_type not in {"before", "after", "ordering"} and not constraints:
            return []

        allowed = set(candidates) if candidate_keys is None else set(candidate_keys)
        timestamped: List[tuple[str, float]] = []
        for key in allowed:
            entry = candidates.get(key)
            if entry is None:
                continue
            timestamp = entry_event_timestamp(entry)
            if timestamp is not None:
                timestamped.append((key, timestamp))
        if len(timestamped) < 2:
            return []

        # Explicit date constraints are a generic relevance signal: prefer
        # entries whose source event falls in the requested year/month/day.
        # Directional queries retain chronological ordering within each match
        # group. Stable key order makes equal timestamps deterministic across
        # SQLite/PostgreSQL backends.
        date_match_active = False
        if constraints:
            from datetime import datetime, timezone

            def match_rank(item: tuple[str, float]) -> tuple[int, float, str]:
                key, timestamp = item
                event = datetime.fromtimestamp(timestamp, timezone.utc)
                matches = 0
                if "year" in constraints:
                    matches += int(constraints["year"] == event.year)
                if "month" in constraints:
                    matches += int(constraints["month"] == event.month)
                if "day" in constraints:
                    matches += int(constraints["day"] == event.day)
                return matches, timestamp, key

            def matches_constraint(item: tuple[str, float]) -> bool:
                _key, timestamp = item
                event = datetime.fromtimestamp(timestamp, timezone.utc)
                return all(
                    getattr(event, field) == expected
                    for field, expected in constraints.items()
                )

            matched = [item for item in timestamped if matches_constraint(item)]
            if matched and len(matched) < len(timestamped):
                timestamped = matched
                date_match_active = True
            elif query_type not in {"before", "after", "ordering"}:
                # A year shared by every candidate is not a useful ranking
                # signal and should not perturb ordinary factual recall.
                return []

        reverse = query_type == "after"
        if date_match_active:
            timestamped.sort(
                key=lambda item: (
                    -match_rank(item)[0],
                    -item[1] if reverse else item[1],
                    item[0],
                )
            )
        else:
            timestamped.sort(key=lambda item: (item[1], item[0]), reverse=reverse)
        return [key for key, _timestamp in timestamped]

    def _apply_current_state_boost(
        self,
        query: str,
        fused_scores: Dict[str, float],
        candidates: Dict[str, MemoryEntry],
    ) -> None:
        """Prefer newer evidence when the query explicitly asks for current state."""
        if not self._is_singular_current_state_query(query):
            return

        timestamps = {
            key: _entry_recency(entry)
            for key, entry in candidates.items()
            if key in fused_scores
        }
        if len(timestamps) < 2:
            return
        oldest = min(timestamps.values())
        newest = max(timestamps.values())
        span = newest - oldest

        def _timestamp(value: Any) -> Optional[float]:
            try:
                return float(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        for key, timestamp in timestamps.items():
            normalized_recency = (timestamp - oldest) / span if span > 0 else 0.0
            fused_scores[key] += 0.02 * normalized_recency

            entry = candidates[key]
            now = time.time()
            invalid_at = _timestamp(entry.invalid_at)
            created_at = _timestamp(entry.created_at) or 0.0
            ttl = _timestamp(entry.ttl)
            ttl_lapsed = ttl_expired(created_at, ttl, invalid_at, now)
            explicitly_stale = (
                entry.superseded_by is not None
                or (invalid_at is not None and float(invalid_at) <= now)
                or ttl_lapsed
            )
            valid_at = _timestamp(entry.valid_at)
            future_dated = valid_at is not None and valid_at > now
            if explicitly_stale or future_dated:
                fused_scores[key] -= 0.04

    def _apply_latest_family_order(
        self,
        query: str,
        fused_scores: Dict[str, float],
        candidates: Dict[str, MemoryEntry],
    ) -> None:
        """Order one key family newest-first for multi-topic "latest" queries.

        Queries such as "X latest live release version" name several topic
        terms, so they skip the singular collapse and the small recency boost.
        Versioned records (``...:release-1.2.0-live`` then
        ``...:release-1.3.0-live``) then rank by lexical overlap and the
        newest one can sink below older siblings. The family is anchored on
        the topic terms found in the best-scoring hit's key; every candidate
        in the full pool whose key and content both match the query, and
        whose surface covers the anchor terms and at least half of the query
        topics, joins it. Scores are permuted inside the family only, so
        other memories keep their positions and no evidence is dropped.
        """
        if not fused_scores or not self._is_current_state_query(query):
            return
        if self._is_singular_current_state_query(query):
            return
        topics = {
            self._normalize_lexical_token(token)
            for token in self._current_state_topic_tokens(query)
        }
        if len(topics) < 2:
            return

        def matched(text: str) -> set[str]:
            return topics & self._normalized_lexical_tokens(text)

        top_key = max(fused_scores, key=lambda key: (fused_scores[key], key))
        top_entry = candidates.get(top_key)
        if top_entry is None:
            return
        anchor = matched(str(top_entry.key or ""))
        if not anchor:
            anchor = matched(self._retrieval_surface_text(top_entry))
        if not anchor:
            return
        min_coverage = max(len(anchor), math.ceil(len(topics) / 2))

        family = []
        for key, entry in candidates.items():
            if not matched(str(entry.key or "")) or not matched(str(entry.value or "")):
                continue
            surface = matched(self._retrieval_surface_text(entry))
            if anchor <= surface and len(surface) >= min_coverage:
                family.append(key)
        if len(family) < 2:
            return

        scores = sorted((fused_scores.get(key, 0.0) for key in family), reverse=True)
        newest_first = sorted(
            family,
            key=lambda key: (_entry_recency(candidates[key]), key),
            reverse=True,
        )
        for key, score in zip(newest_first, scores):
            fused_scores[key] = score

    def _compute_entity_boosts(
        self,
        query: str,
        candidates: Dict[str, MemoryEntry],
        bridge_protected_keys: Optional[set[str]] = None,
    ) -> Dict[str, float]:
        boosts: Dict[str, float] = {key: 0.0 for key in candidates}
        if hasattr(self, "knowledge_graph") and self.knowledge_graph:
            boosts.update(
                self._graph_entity_boosts(
                    query,
                    candidates,
                    bridge_protected_keys=bridge_protected_keys,
                )
            )

        # The graph is authoritative when initialized. The SQLite projection
        # is still used for deployments that do not keep an in-memory graph,
        # but applying both signals would double-count episodic entities.
        projection_boosts = {}
        if not (hasattr(self, "knowledge_graph") and self.knowledge_graph):
            projection_boosts = self._entity_projection_boosts(query, set(candidates.keys()))
        for memory_key, boost in projection_boosts.items():
            boosts[memory_key] = min(1.0, boosts.get(memory_key, 0.0) + boost)
        return boosts

    def _graph_entity_boosts(
        self,
        query: str,
        candidates: Dict[str, MemoryEntry],
        bridge_protected_keys: Optional[set[str]] = None,
    ) -> Dict[str, float]:
        """Score graph entities with bounded inverse-frequency weighting.

        Conversational turns often repeat participant names. Treating a
        ubiquitous participant as a strong relevance signal can swamp lexical
        and temporal evidence, so common entities contribute less while rare
        entities retain a bounded continuity signal.
        """
        graph = getattr(self, "knowledge_graph", None)
        if not graph or not candidates:
            return {}
        try:
            query_entities = {
                str(entity).casefold()
                for entity in graph._extract_entities_from_text(query)
                if str(entity).strip()
            }
        except Exception:
            return {}
        if not query_entities:
            return {}

        memory_entities: Dict[str, set[str]] = {}
        entity_frequency: Dict[str, int] = {}
        for key in candidates:
            try:
                entities = {
                    str(entity).casefold()
                    for entity in graph.memory_entities(key)
                    if str(entity).strip()
                }
            except Exception:
                entities = set()
            memory_entities[key] = entities
            for entity in entities & query_entities:
                entity_frequency[entity] = entity_frequency.get(entity, 0) + 1

        corpus_size = max(len(candidates), 1)
        denominator = math.log(corpus_size + 1.0)

        def inverse_frequency(entity: str) -> float:
            frequency = entity_frequency.get(entity, 0)
            if frequency <= 0:
                return 0.0
            if corpus_size < 20:
                return 1.0 if frequency <= 1 else 0.25
            if frequency >= corpus_size * 0.5:
                return 0.0
            return max(
                0.0,
                min(1.0, math.log((corpus_size + 1.0) / (frequency + 1.0)) / denominator),
            )

        boosts: Dict[str, float] = {}
        for key, entities in memory_entities.items():
            overlap = entities & query_entities
            if not overlap:
                continue
            boosts[key] = min(0.4, sum(0.2 * inverse_frequency(entity) for entity in overlap))

        if not getattr(self, "enable_graph_bridge_recall", False):
            return boosts

        # Bounded two-hop continuity: query entity -> seed memory -> shared
        # bridge entity -> candidate memory. This is intentionally derived
        # from the generic entity-memory index rather than benchmark text or
        # query-specific aliases. It lets a relation spread across multiple
        # memories remain retrievable without making every graph neighbor a
        # high-confidence hit.
        direct_seed_keys = [
            key for key, score in boosts.items() if score > 0
        ]
        direct_seed_keys.sort(key=lambda key: (-boosts[key], key))
        for seed_key in direct_seed_keys[: self.GRAPH_ENTITY_MAX_SEEDS]:
            seed_entities = memory_entities.get(seed_key, set())
            bridge_entities = sorted(seed_entities - query_entities)
            for bridge_entity in bridge_entities[: self.GRAPH_ENTITY_MAX_BRIDGE_ENTITIES]:
                linked_keys = graph.query_memories_by_entity(
                    bridge_entity,
                    limit=self.GRAPH_ENTITY_MAX_NEIGHBORS_PER_BRIDGE,
                )
                frequency = graph.entity_memory_count(bridge_entity)
                if frequency <= 0 or frequency >= corpus_size * 0.5:
                    continue
                bridge_specificity = max(
                    0.0,
                    min(
                        1.0,
                        math.log((corpus_size + 1.0) / (frequency + 1.0)) / denominator,
                    ),
                )
                if bridge_specificity <= 0:
                    continue
                for neighbor_key in linked_keys:
                    if neighbor_key == seed_key or neighbor_key not in candidates:
                        continue
                    if bridge_protected_keys and neighbor_key in bridge_protected_keys:
                        continue
                    neighbor_entities = memory_entities.get(neighbor_key, set())
                    if bridge_entity not in neighbor_entities:
                        continue
                    bridge_boost = self.GRAPH_ENTITY_BRIDGE_WEIGHT * bridge_specificity
                    boosts[neighbor_key] = min(
                        0.16,
                        boosts.get(neighbor_key, 0.0) + bridge_boost,
                    )
        return boosts

    def _entity_projection_boosts(self, query: str, candidate_keys: set[str]) -> Dict[str, float]:
        conn = self._sqlite_connection()
        if conn is None or not query.strip():
            return {}
        normalized_seeds = {" ".join(seed.lower().split()) for seed in self._entity_seed_phrases(query)}
        if not normalized_seeds:
            return {}
        boosts: Dict[str, float] = {}
        try:
            entity_rows = conn.execute("SELECT id, canonical_name, aliases FROM entities").fetchall()
        except Exception:
            return {}
        entity_ids: set[str] = set()
        for row in entity_rows:
            names = [row["canonical_name"]]
            try:
                names.extend(json.loads(row["aliases"] or "[]"))
            except Exception:
                pass
            normalized_names = {" ".join(str(name).lower().split()) for name in names if str(name).strip()}
            if normalized_names & normalized_seeds:
                entity_ids.add(row["id"])
        corpus_size = max(len(candidate_keys), 1)
        denominator = math.log(corpus_size + 1.0)
        for entity_id in sorted(entity_ids)[:5]:
            try:
                frequency_row = conn.execute(
                    "SELECT COUNT(DISTINCT memory_key) AS frequency FROM entity_mentions WHERE entity_id = ? AND source != ?",
                    (entity_id, "proper_noun_projection"),
                ).fetchone()
                frequency = int(frequency_row["frequency"] or 0) if frequency_row else 0
                if frequency <= 0:
                    continue
                if corpus_size < 20:
                    inverse_frequency = 1.0 if frequency <= 1 else 0.25
                else:
                    if frequency >= corpus_size * 0.5:
                        continue
                    inverse_frequency = max(
                        0.0,
                        min(1.0, math.log((corpus_size + 1.0) / (frequency + 1.0)) / denominator),
                    )
                rows = conn.execute(
                    "SELECT DISTINCT memory_key FROM entity_mentions WHERE entity_id = ? AND source != ? LIMIT 200",
                    (entity_id, "proper_noun_projection"),
                ).fetchall()
            except Exception:
                continue
            for row in rows:
                memory_key = row["memory_key"]
                if memory_key in candidate_keys:
                    boosts[memory_key] = min(
                        1.0,
                        boosts.get(memory_key, 0.0) + (0.6 * inverse_frequency),
                    )
        return boosts

    def _entity_seed_phrases(self, query: str) -> List[str]:
        query = (query or "").strip()
        if not query:
            return []
        phrases = [query]
        tokens = self._tokenize_query(query)
        phrases.extend(token for token in tokens if len(token) >= 3)
        seen = set()
        out: List[str] = []
        for phrase in phrases[:10]:
            key = phrase.lower()
            if key not in seen:
                seen.add(key)
                out.append(phrase)
        return out

    def _apply_rrf_signal(
        self,
        fused_scores: Dict[str, float],
        signals: Dict[str, Dict[str, float]],
        ranked_keys: List[str],
        weight: float,
        signal_name: str,
    ) -> None:
        for rank, key in enumerate(ranked_keys):
            contribution = weight / (self.INTELLIGENT_RECALL_RRF_K + rank + 1)
            fused_scores[key] = fused_scores.get(key, 0.0) + contribution
            bucket = signals.setdefault(
                key,
                {
                    "lexical": 0.0,
                    "hybrid": 0.0,
                    "semantic": 0.0,
                    "sparse": 0.0,
                    "temporal": 0.0,
                    "entity": 0.0,
                    "entity_rrf": 0.0,
                },
            )
            bucket[signal_name] = bucket.get(signal_name, 0.0) + contribution

    def _sqlite_connection(self):
        if not self.backend:
            return None
        get_conn = getattr(self.backend, "_get_conn", None)
        if not callable(get_conn):
            return None
        try:
            return get_conn()
        except Exception:
            return None

    _cached_hybrid_search = None

    def _get_hybrid_search(self):
        """Lazy-cached HybridSearch instance to avoid re-creating on every call."""
        if self._cached_hybrid_search is not None:
            return self._cached_hybrid_search
        conn = self._sqlite_connection()
        if conn is None:
            return None
        try:
            from bilinc.core.vector_search import HybridSearch
            self._cached_hybrid_search = HybridSearch(conn)
            self._cached_hybrid_search.query_stopwords = self.LEXICAL_QUERY_STOPWORDS
            return self._cached_hybrid_search
        except Exception:
            return None

    def _estimate_tokens(self, value: Any) -> int:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        tokens = re.findall(r"[a-zA-Z0-9_]+", text)
        return len(tokens)

    def _build_session_highlights(self, entries: List[MemoryEntry]) -> List[str]:
        highlights: List[str] = []
        for entry in entries:
            text = entry.value if isinstance(entry.value, str) else json.dumps(entry.value, ensure_ascii=False)
            compact = " ".join(text.split())
            if len(compact) > 180:
                compact = compact[:177] + "..."
            highlights.append(f"{entry.key}: {compact}")
        return highlights
    
    async def diff(self, timestamp_a: float, timestamp_b: float) -> Dict[str, Any]:
        """Return a reconstructable diff between two timestamps using the audit trail."""
        start_time = time.perf_counter()
        try:
            if not self.enable_audit or not self.audit:
                result = {
                    "timestamp_a": timestamp_a,
                    "timestamp_b": timestamp_b,
                    "added": [],
                    "modified": [],
                    "removed": [],
                    "counts": {"added": 0, "modified": 0, "removed": 0},
                }
                self._record_success("diff", start_time, added=0, modified=0, removed=0)
                return result

            state_a = self.audit.get_state_at(timestamp_a)
            state_b = self.audit.get_state_at(timestamp_b)
            all_keys = set(list(state_a.keys()) + list(state_b.keys()))
            # The audit rows keep what was written; what is returned drops the reserved legacy field.
            added = [
                {"key": key, "after": self._clean_audit_entry(state_b[key])}
                for key in sorted(all_keys) if key in state_b and key not in state_a
            ]
            removed = [
                {"key": key, "before": self._clean_audit_entry(state_a[key])}
                for key in sorted(all_keys) if key in state_a and key not in state_b
            ]
            modified = [
                {
                    "key": key,
                    "before": self._clean_audit_entry(state_a[key]),
                    "after": self._clean_audit_entry(state_b[key]),
                }
                for key in sorted(all_keys)
                if key in state_a and key in state_b and state_a[key] != state_b[key]
            ]
            # A key whose only change was the removal of the legacy field now reads as unchanged.
            modified = [item for item in modified if item["before"] != item["after"]]

            result = {
                "timestamp_a": timestamp_a,
                "timestamp_b": timestamp_b,
                "added": added,
                "modified": modified,
                "removed": removed,
                "counts": {
                    "added": len(added),
                    "modified": len(modified),
                    "removed": len(removed),
                },
            }
            self._record_success(
                "diff",
                start_time,
                added=len(added),
                modified=len(modified),
                removed=len(removed),
            )
            return result
        except Exception as exc:
            self._record_failure("diff", start_time, exc)
            raise

    async def rollback(self, target_timestamp: float) -> Dict[str, Any]:
        """Restore persistent state to the exact state recorded at the target timestamp."""
        start_time = time.perf_counter()
        try:
            if not self.backend or not self.enable_audit or not self.audit:
                raise NotImplementedError("Rollback requires persistent storage with audit trail enabled.")

            target_state = self._normalized_audit_state(self.audit.get_state_at(target_timestamp))
            current_state = await self._persistent_state()

            deleted_keys = []
            created_keys = []
            updated_keys = []

            for key in sorted(set(current_state.keys()) - set(target_state.keys())):

                existing = await self.backend.load(key)
                await self.backend.delete(key)
                self.working_memory.remove(key)
                if self.enable_audit and self.audit:
                    self.audit.log(
                        OpType.DELETE,
                        key,
                        before_value=existing.to_dict() if existing else current_state[key],
                        metadata={"rollback": True, "target_timestamp": target_timestamp},
                    )
                deleted_keys.append(key)

            for key, target_entry_dict in target_state.items():
                existing = await self.backend.load(key)
                if existing and existing.to_dict() == target_entry_dict:
                    continue

                restored_entry = self._coerce_audit_state_entry(key, target_entry_dict)
                await self._restore_backend_entry(restored_entry)
                if hasattr(self.backend, "delete_claims_for_memory_key"):
                    await self.backend.delete_claims_for_memory_key(key)
                await self._project_claims_for_entry(restored_entry)
                await self._project_entities_for_entry(restored_entry)  # replaces the mentions itself
                self.working_memory.remove(key)

                if self.enable_audit and self.audit:
                    op_type = OpType.UPDATE if existing else OpType.CREATE
                    self.audit.log(
                        op_type,
                        key,
                        before_value=existing.to_dict() if existing else None,
                        after_value=restored_entry.to_dict(),
                        metadata={"rollback": True, "target_timestamp": target_timestamp},
                    )

                if existing:
                    updated_keys.append(key)
                else:
                    created_keys.append(key)

            if self.enable_audit and self.audit:
                self.audit.log(
                    OpType.ROLLBACK,
                    "__system",
                    before_value={"target_timestamp": target_timestamp},
                    after_value={
                        "created": created_keys,
                        "updated": updated_keys,
                        "deleted": deleted_keys,
                    },
                    metadata={"target_timestamp": target_timestamp},
                )

            result = {
                "target_timestamp": target_timestamp,
                "created": created_keys,
                "updated": updated_keys,
                "deleted": deleted_keys,
                "counts": {
                    "created": len(created_keys),
                    "updated": len(updated_keys),
                    "deleted": len(deleted_keys),
                },
            }
            self._record_success(
                "rollback",
                start_time,
                created=len(created_keys),
                updated=len(updated_keys),
                deleted=len(deleted_keys),
            )
            return result
        except Exception as exc:
            self._record_failure("rollback", start_time, exc, target_timestamp=target_timestamp)
            raise

    
    async def verify(self, key: str) -> Dict[str, Any]:
        """Full verification of a single entry + audit trail.

        Works, but nothing calls it: the MCP ``verify`` tool reads the stored row itself and
        returns different fields (``is_verified``, ``verification_score``, strength).
        """
        result = {"key": key, "exists": False, "audit_entries": [], "invariant_checks": []}
        
        # Load entry
        entry = await self.recall(key=key)
        if not entry:
            return result
        entry = entry[0] if entry else None
        if not entry:
            return result
        
        result["exists"] = True
        result["value"] = entry.to_dict()
        
        # Audit history
        if self.enable_audit:
            history = self.audit.get_history(key=key, limit=20)
            result["audit_entries"] = [
                {"op": h.op_type, "ts": h.timestamp, "root": h.root_hash}
                for h in history
            ]
        
        # Z3 invariant checks
        if self.enable_verification and self.verifier:
            checks = self.verifier.verify_state([entry.to_dict()])
            result["invariant_checks"] = [
                {"rule": c.rule_name, "valid": c.valid, "reason": c.reason}
                for c in checks
            ]
        
        result["root_hash"] = self.audit.get_root_hash() if self.enable_audit else None
        result["integrity_valid"] = True
        if self.enable_audit:
            integrity = self.audit.verify_integrity()
            result["integrity_valid"] = integrity["valid"]
        
        return result
    
    async def snapshot(self) -> Dict[str, Any]:
        """Create a verifiable snapshot of the current state."""
        start_time = time.perf_counter()
        try:
            total = 0
            by_type = {}
            entries = {}
            if self.backend:
                backend_stats = await self.backend.stats()
                total = backend_stats.get("total_entries", 0) or backend_stats.get("total", 0)
                by_type = backend_stats.get("by_type", {})
                entries = await self._persistent_state()

            result = {
                "timestamp": time.time(),
                "total_entries": total,
                "by_type": by_type,
                "entries": entries,
                "working_memory_count": self.working_memory.count,
                "root_hash": self.audit.get_root_hash() if self.enable_audit else None,
                "integrity": self.audit.verify_integrity() if self.enable_audit else None,
                "ops_count": self._ops_count,
            }
            await self._append_memory_event(
                operation=EventOperation.SNAPSHOT.value,
                subject=f"snapshot:{int(result['timestamp'])}",
                payload_json={"total_entries": total, "by_type": by_type, "ops_count": self._ops_count},
                checkpoint_root=result.get("root_hash"),
            )
            self._record_success("snapshot", start_time, total_entries=total)
            return result
        except Exception as exc:
            self._record_failure("snapshot", start_time, exc)
            raise
    
    def forget_sync(self, key):
        """Synchronous wrapper for forget."""
        import asyncio
        return asyncio.run(self.forget(key))

    def _sync_cached_state(self, key: str, entry: Optional[MemoryEntry]) -> None:
        """Bring the in-process belief set and graph in line with what the backend now holds.

        ``entry`` is the stored state after a change, or None once the key is
        gone. A forgotten belief left in the AGM cache would make the next
        write to the same key count as a revision of the forgotten value.
        """
        agm = getattr(self, "agm_engine", None)
        if agm:
            if entry is None:
                agm.contract(key)
            else:
                agm.belief_state.add_belief(entry)
                agm.set_entrenchment(key, float(entry.importance))
        graph = getattr(self, "knowledge_graph", None)
        if graph is not None:
            graph.forget_memory(key)
            if entry is not None:
                graph.ingest_memory_entry(entry)

    async def _record_revision(
        self,
        key: str,
        previous_state: Optional[Dict[str, Any]],
        entry: MemoryEntry,
        **payload: Any,
    ) -> None:
        """Entity links, graph and ledger entry for a revision saved outside commit_with_agm_async."""
        await self._project_entities_for_entry(entry)
        graph = getattr(self, "knowledge_graph", None)
        if graph is not None:
            graph.forget_memory(key)
            graph.ingest_memory_entry(entry)
        await self._append_memory_event(
            operation=EventOperation.REVISE.value if previous_state else EventOperation.COMMIT.value,
            subject=key,
            memory_key=key,
            memory_type=entry.memory_type.value if hasattr(entry.memory_type, "value") else str(entry.memory_type),
            before_value=previous_state,
            after_value=entry.to_dict(),
            payload_json={"metadata": entry.metadata, "source": entry.source, "session_id": entry.session_id, **payload},
        )

    def _refresh_cached_belief(self, key: str, stored: Optional[MemoryEntry]) -> None:
        """Bring an already cached belief in line with the stored row read just now.

        Other processes write the same file, so a belief cached at startup can
        be older than the row, or name a key that was forgotten elsewhere. Keys
        without a cached belief are left alone: startup deliberately loads only
        some rows as beliefs.
        """
        agm = getattr(self, "agm_engine", None)
        belief = agm.belief_state.get_belief(key) if agm else None
        if belief is None:
            return
        if stored is None:
            self._sync_cached_state(key, None)
        elif belief.value != stored.value or belief.updated_at != stored.updated_at:
            self._sync_cached_state(key, stored)

    async def forget(self, key: str, reason: Optional[str] = None) -> bool:
        start_time = time.perf_counter()
        try:
            wm_entry = self.working_memory.get(key)
            self.working_memory.remove(key)
            result = False
            existing = None
            if self.backend:
                existing = await self.backend.load(key)
                result = await self.backend.delete(key)
            agm = getattr(self, "agm_engine", None)
            existing_belief = agm.belief_state.get_belief(key) if agm else None
            self._sync_cached_state(key, None)
            if self.enable_audit:
                # With a backend, only its row is the stored state. A belief or working
                # copy left in this process after another process forgot (or purged) the
                # key must not write that value back into the audit trail.
                before = existing if self.backend else (existing or wm_entry or existing_belief)
                metadata = {"deleted": result}
                if self.backend and existing is None and (wm_entry or existing_belief):
                    metadata["stale_cache_cleared"] = True
                if reason is not None:
                    metadata["reason"] = reason
                self.audit.log(
                    OpType.FORGET,
                    key,
                    before_value=before.to_dict() if before else None,
                    metadata=metadata,
                )
            await self._append_memory_event(
                operation=EventOperation.FORGET.value,
                subject=key,
                memory_key=key,
                memory_type=(existing.memory_type.value if existing and hasattr(existing.memory_type, "value") else None),
                before_value=existing.to_dict() if existing else (wm_entry.to_dict() if wm_entry else None),
                payload_json={"deleted": result},
            )
            self._record_success("forget", start_time, key=key, removed=result)
            return result
        except Exception as exc:
            self._record_failure("forget", start_time, exc, key=key)
            raise
    
    async def route_query(self, query, entries=None):
        """Route query through System 1/2 arbiter."""
        if entries is None:
            entries = await self.recall_all_working()
        return await self.arbiter.route(query, entries)
    
    async def stats(self):
        wm_stats = self.working_memory.stats()
        backend_stats = await self.backend.stats() if self.backend else {}
        audit_info = {}
        if self.enable_audit:
            audit_info = {
                "root_hash": self.audit.get_root_hash(),
                "integrity": self.audit.verify_integrity(),
            }
        health_readiness = self.health.readiness()
        return {
            "working_memory": wm_stats,
            "backend": backend_stats,
            "audit": audit_info,
            "ops_count": self._ops_count,
            "arbiter": self.arbiter.get_stats(),
            "health": {
                "status": health_readiness["status"],
                "issues": health_readiness["issues"],
            },
        }

    # ── Phase 3 Integrations ─────────────────────────────────
    # Added without modifying existing methods — purely additive.

    def init_agm(self, agm_engine=None):
        """Initialize AGM Belief Engine on this StatePlane."""
        from bilinc.adaptive.agm_engine import AGMEngine
        self.agm_engine = agm_engine or AGMEngine()
        return self.agm_engine

    def init_knowledge_graph(
        self,
        kg=None,
        materialize_cross_memory_links: bool = True,
        enable_graph_bridge_recall: bool = False,
    ):
        """Initialize Knowledge Graph on this StatePlane.

        The entity-memory index remains complete for retrieval. Materializing
        every co-occurrence edge is an optional graph-exploration surface and
        can be disabled explicitly for index-only deployments. The default
        keeps the existing cross-memory edge behavior for API compatibility;
        edge fan-out remains bounded by KnowledgeGraph's caps.
        """
        from bilinc.core.knowledge_graph import KnowledgeGraph
        if kg is None:
            link_limit = 64 if materialize_cross_memory_links else 0
            entry_limit = 128 if materialize_cross_memory_links else 0
            kg = KnowledgeGraph(
                max_cross_memory_links_per_entity=link_limit,
                max_cross_memory_links_per_entry=entry_limit,
            )
        self.knowledge_graph = kg
        self.enable_graph_bridge_recall = bool(enable_graph_bridge_recall)
        return self.knowledge_graph

    def init_belief_sync(self, sync_engine=None):
        """Initialize Multi-Agent Belief Sync on this StatePlane."""
        from bilinc.core.belief_sync import BeliefSyncEngine
        self.belief_sync = sync_engine or BeliefSyncEngine()
        return self.belief_sync

    def commit_with_agm(self, key: str, value: Any, memory_type: str = "semantic",
                        importance: float = 1.0, metadata: Optional[Dict[str, Any]] = None,
                        source: str = "", session_id: str = "", ttl: Optional[float] = None) -> Any:
        """
        Sync wrapper for commit_with_agm. Auto-detects event loop and delegates.
        """
        try:
            asyncio.get_running_loop()
            # We're in an async context - can't use asyncio.run
            # Return a placeholder; callers should use commit_with_agm_async directly
            return {"success": False, "error": "Use commit_with_agm_async in async context", "key": key}
        except RuntimeError:
            return asyncio.run(
                self.commit_with_agm_async(key, value, memory_type=memory_type,
                    importance=importance, metadata=metadata,
                    source=source, session_id=session_id, ttl=ttl)
            )

    async def commit_with_agm_async(self, key: str, value: Any, memory_type: str = "semantic",
                        importance: float = 1.0, metadata: Optional[Dict[str, Any]] = None,
                        source: str = "", session_id: str = "", ttl: Optional[float] = None,
                        on_saving: Optional[Callable[[], Awaitable[None]]] = None) -> Any:
        """
        Async variant of commit_with_agm that keeps backend, verification, AGM,
        knowledge graph, and audit trail synchronized. Supports Hermes metadata.

        `on_saving` is awaited before the belief state or the store is changed; whatever it raises ends the commit with
        both as they were (the cloud runtime records an idempotent write's claim there).
        """
        try:
            entry = MemoryEntry(
                key=key,
                value=value,
                memory_type=MemoryType(memory_type) if isinstance(memory_type, str) else memory_type,
                importance=importance,
            )
            # Verification
            if hasattr(self, "_apply_entry_verification"):
                self._apply_entry_verification(entry)

            # Hermes metadata contract
            if metadata:
                entry.metadata.update(metadata)
                # The merge runs after construction, so the entry's own check did not see it.
                entry.metadata = strip_reserved_metadata(entry.metadata)
            if source:
                entry.source = source
            if session_id:
                entry.session_id = session_id
            if ttl is not None:
                entry.ttl = float(ttl)
                entry.invalid_at = time.time() + float(ttl)

            if hasattr(self, "agm_engine") and self.agm_engine:
                previous_entry = await self.backend.load(key) if self.backend else None

                # Reconcile the in-process AGM cache with the backend before
                # revising. Multiple agent processes (Claude/Codex/Hermes)
                # share one SQLite file but each keeps its own in-memory
                # belief_state loaded once at startup; without this, a
                # process with a stale cache treats another agent's
                # already-persisted write as if no prior belief existed and
                # silently overwrites it with no conflict detected.
                if previous_entry is not None:
                    cached = self.agm_engine.belief_state.get_belief(key)
                    if cached is None or previous_entry.created_at > cached.created_at:
                        self.agm_engine.belief_state.add_belief(previous_entry)

                if self.backend and on_saving is not None:
                    await on_saving()
                result = self.agm_engine.revise(entry)

                if self.backend and result.success:
                    saved = await self.backend.save(entry)
                    if not saved:
                        raise PersistenceWriteError(
                            f"persistence_write_failed: backend save returned false for key '{key}'"
                        )
                    await self._project_claims_for_entry(entry)
                    await self._project_entities_for_entry(entry)
                    await self._append_memory_event(
                        operation=EventOperation.REVISE.value if previous_entry else EventOperation.COMMIT.value,
                        subject=key,
                        memory_key=key,
                        memory_type=entry.memory_type.value if hasattr(entry.memory_type, "value") else str(entry.memory_type),
                        before_value=previous_entry.to_dict() if previous_entry else None,
                        after_value=entry.to_dict(),
                        payload_json={
                            "metadata": entry.metadata,
                            "source": entry.source,
                            "session_id": entry.session_id,
                            "agm_success": True,
                        },
                    )

                if self.enable_audit and self.audit and result.success:
                    self.audit.log(
                        OpType.UPDATE if previous_entry else OpType.CREATE,
                        key,
                        before_value=previous_entry.to_dict() if previous_entry else None,
                        after_value=entry.to_dict(),
                    )

                # Keep an explicitly enabled graph in sync even when the
                # belief revision result is the only state transition. Do it
                # after persistence so a failed write cannot leak a graph
                # projection that the backend does not contain.
                if result.success and hasattr(self, "knowledge_graph") and self.knowledge_graph:
                    self.knowledge_graph.ingest_memory_entry(entry)

                return result
            else:
                # Fallback mode
                if self.backend:
                    previous_entry = await self.backend.load(key)
                    if on_saving is not None:
                        await on_saving()
                    saved = await self.backend.save(entry)
                    if not saved:
                        raise PersistenceWriteError(
                            f"persistence_write_failed: backend save returned false for key '{key}'"
                        )
                    await self._project_claims_for_entry(entry)
                    await self._project_entities_for_entry(entry)
                    await self._append_memory_event(
                        operation=EventOperation.REVISE.value if previous_entry else EventOperation.COMMIT.value,
                        subject=key,
                        memory_key=key,
                        memory_type=entry.memory_type.value if hasattr(entry.memory_type, "value") else str(entry.memory_type),
                        before_value=previous_entry.to_dict() if previous_entry else None,
                        after_value=entry.to_dict(),
                        payload_json={"metadata": entry.metadata, "source": entry.source, "session_id": entry.session_id},
                    )
                if hasattr(self, "knowledge_graph") and self.knowledge_graph:
                    self.knowledge_graph.ingest_memory_entry(entry)
                return entry
        except Exception:
            if hasattr(self, 'metrics') and self.metrics:
                self.metrics.increment("commit_with_agm_errors")
            raise

    def _persist_entry_sync(self, entry: MemoryEntry) -> bool:
        """Persist a MemoryEntry to backend if one exists."""
        if not self.backend:
            return False
        import asyncio
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                return False
            return loop.run_until_complete(self.backend.save(entry))
        except RuntimeError:
            return asyncio.run(self.backend.save(entry))

    def query_graph(self, entity: str, max_depth: int = 2) -> Dict[str, Any]:
        """Query the knowledge graph for an entity."""
        if hasattr(self, "knowledge_graph") and self.knowledge_graph:
            return self.knowledge_graph.traverse(entity, max_depth=max_depth)
        return {"nodes": [], "edges": [], "error": "Knowledge graph not initialized"}

    def get_contradictions(self) -> List[Dict[str, Any]]:
        """Get all contradictions from AGM + Knowledge Graph."""
        contradictions = []
        if hasattr(self, "knowledge_graph") and self.knowledge_graph:
            contradictions.extend(self.knowledge_graph.find_contradictions())
        return contradictions

    def phase3_stats(self) -> Dict[str, Any]:
        """Summary of all Phase 3 components."""
        stats = {"phase": 3}
        if hasattr(self, "agm_engine") and self.agm_engine:
            stats["agm"] = {
                "beliefs": len(self.agm_engine.belief_state.beliefs),
                "operations": self.agm_engine.operations_total,
                "entrenchment_count": len(self.agm_engine.entrenchment),
            }
        if hasattr(self, "knowledge_graph") and self.knowledge_graph:
            stats["knowledge_graph"] = self.knowledge_graph.stats
        if hasattr(self, "belief_sync") and self.belief_sync:
            stats["belief_sync"] = self.belief_sync.get_sync_stats()
        return stats
