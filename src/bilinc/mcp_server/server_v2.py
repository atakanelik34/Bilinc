"""
Bilinc MCP Server v2

Exposes full Bilinc functionality via Model Context Protocol (MCP).
Includes Phase 3 features: AGM Belief Revision, Knowledge Graph, Multi-Agent Sync.

Compatible with: Claude Code, OpenClaw, Cursor, Windsurf, any MCP-compatible agent.

Transport: stdio (default for Claude Code integration)
"""

from __future__ import annotations

import contextlib
import hashlib
import asyncio
import hmac
import csv
import importlib.metadata
import io
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import Tool, TextContent
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

from bilinc.core.stateplane import PersistenceWriteError, StatePlane
from bilinc.core.models import MemoryEntry, MemoryType
from bilinc.core.time_intent import local_timezone, mentions_low_signal, parse_time_intent
from bilinc.core.audit import OpType
from bilinc.core.cognitive_workspace import CognitiveWorkspace
from bilinc.integrations.agent_runtime import BilincAgentRuntime
from bilinc.mcp_server.rate_limiter import TokenBucketLimiter
from bilinc.observability.logging import log_event
from bilinc.security.validator import InputValidator
from bilinc.security.resource_limits import ResourceLimits

logger = logging.getLogger(__name__)

DEFAULT_HERMES_SESSION_TTL_SECONDS = 14 * 24 * 60 * 60


def _json_safe(obj: Any) -> Any:
    """Make any object JSON-serializable."""
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, (list, tuple)):
        return [_json_safe(i) for i in obj]
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    # Dataclass-like objects: use __dict__ or to_dict() if available
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "__dict__"):
        return {k: _json_safe(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


def _result_text(payload: Dict[str, Any]) -> List[TextContent]:
    return [TextContent(type="text", text=json.dumps(_json_safe(payload), ensure_ascii=False, indent=2))]


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _error_text(tool_name: str, error: Exception) -> List[TextContent]:
    """Helper to create a structured error response."""
    return _result_text({
        "tool": tool_name,
        "error": type(error).__name__,
        "message": str(error),
        "success": False,
    })


def _resolve_auth_token(auth_token: Optional[str]) -> Optional[str]:
    """Canonical auth token resolution."""
    return auth_token or os.environ.get("BILINC_MCP_AUTH_TOKEN")


def _extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    """Extract Bearer token from Authorization header."""
    if not authorization:
        return None
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None
    return parts[1].strip()



def _enforce_auth_policy(required_token: Optional[str], provided_token: Optional[str], transport_mode: str) -> Optional[Dict[str, Any]]:
    """
    Enforce auth policy:
    - stdio: trusted-local, token optional
    - http: token required and constant-time compared
    """
    if transport_mode == "stdio":
        return None
    if not required_token:
        return {
            "tool": "auth",
            "success": False,
            "error": "server_misconfigured",
            "message": "HTTP transport requires auth token policy.",
        }
    if not provided_token:
        return {
            "tool": "auth",
            "success": False,
            "error": "unauthorized",
            "message": "Missing auth token.",
        }
    if not hmac.compare_digest(str(provided_token), str(required_token)):
        return {
            "tool": "auth",
            "success": False,
            "error": "unauthorized",
            "message": "Invalid auth token.",
        }
    return None


def _hash_client_token(token: str) -> str:
    """Generate a stable non-reversible client identity from a bearer token."""
    return f"token:{hashlib.sha256(token.encode()).hexdigest()[:16]}"


def _resolve_http_client_id(token: Optional[str], scope: Dict[str, Any]) -> str:
    """Resolve HTTP client identity from token or client IP."""
    if token:
        return _hash_client_token(token)
    client = scope.get("client")
    if client and client[0]:
        return f"ip:{client[0]}"
    return "anonymous"


def _http_error(status_code: int, error: str, message: str) -> JSONResponse:
    """Standard JSON error shape for HTTP transport."""
    return JSONResponse(
        {
            "success": False,
            "error": error,
            "message": message,
        },
        status_code=status_code,
    )


def _increment_metric(plane: Optional[StatePlane], name: str, value: int = 1) -> None:
    if plane is not None and hasattr(plane, "metrics"):
        plane.metrics.increment(name, value)


def _record_latency(plane: Optional[StatePlane], name: str, value_ms: float) -> None:
    if plane is not None and hasattr(plane, "metrics"):
        plane.metrics.record_latency(name, value_ms)


def _record_http_request(
    plane: Optional[StatePlane],
    surface: str,
    start_time: float,
    status_code: int,
) -> None:
    elapsed = (time.perf_counter() - start_time) * 1000
    _increment_metric(plane, "http_requests_total")
    _increment_metric(plane, f"http_{surface}_requests_total")
    _record_latency(plane, f"http_{surface}_latency_ms", elapsed)
    if plane is not None and hasattr(plane, "health"):
        plane.health.update_gauge_on_metrics(plane.metrics)
    log_event(
        logger,
        "info",
        "http_request",
        surface=surface,
        status_code=status_code,
        latency_ms=round(elapsed, 3),
    )


def _health_http_status(readiness: Dict[str, Any]) -> int:
    return 503 if readiness["status"] == "failed" else 200


def _health_payload(plane: StatePlane) -> Dict[str, Any]:
    plane.health.update_gauges(plane.metrics)  # an explicit read always refreshes
    readiness = plane.health.readiness()
    liveness = plane.health.liveness()
    return {
        "service": "bilinc-mcp-http",
        "status": readiness["status"],
        "ephemeral": readiness["ephemeral"],
        "liveness": liveness,
        "readiness": readiness,
    }




def _run_coro_sync(coro):
    """Run coroutine from sync handler contexts."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            raise RuntimeError("Cannot run sync coroutine while event loop is active.")
        return loop.run_until_complete(coro)
    except RuntimeError:
        return asyncio.run(coro)


def _build_metadata(args):
    """Build metadata dict from MCP tool arguments, supporting Hermes contract."""
    metadata = args.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    for field in ("source", "session_id", "canonical", "priority", "ttl"):
        val = args.get(field)
        if val is not None:
            metadata[field] = val
    return metadata

def _create_server_v2(
    plane: Optional[StatePlane] = None,
    rate_limiter: Optional[TokenBucketLimiter] = None,
    transport_mode: str = "stdio",
) -> Server:
    """Build the shared MCP server instance used by stdio and HTTP transports."""
    if plane is None:
        plane = StatePlane(backend=None, enable_verification=False, enable_audit=False)
        # Initialize Phase 3 components
        plane.init_agm()
        plane.init_knowledge_graph()

    server = Server("bilinc-v2")

    # ─── Tool Definitions ──────────────────────────────────

    @server.list_tools()
    async def list_tools() -> List[Tool]:
        return [
            Tool(
                name="commit_mem",
                description=(
                    "Store a memory entry with automatic AGM belief revision. "
                    "If the key already exists with a conflicting value, the AGM engine "
                    "resolves the conflict based on importance and strategy."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Unique identifier for this memory"},
                        "value": {"type": "string", "description": "The memory content (any JSON-serializable value)"},
                        "memory_type": {
                            "type": "string",
                            "enum": ["episodic", "procedural", "semantic", "working", "spatial"],
                            "default": "semantic",
                            "description": "Type of memory to store",
                        },
                        "importance": {"type": "number", "default": 1.0, "minimum": 0.0, "maximum": 1.0,
                                       "description": "Importance weight 0.0-1.0 (affects AGM conflict resolution)"},
                        "source": {"type": "string", "default": "mcp", "description": "Source system that created this memory"},
                        "metadata": {"type": "object", "description": "Additional metadata dict (Hermes contract)"},
                        "session_id": {"type": "string", "description": "Session identifier for multi-session tracking"},
                        "canonical": {"type": "boolean", "default": False, "description": "Mark as canonical (preferred) entry"},
                        "priority": {"type": "number", "default": 0.5, "description": "Priority for recall ordering (0.0-1.0)"},
                        "ttl": {"type": "number", "description": "Time-to-live in seconds (optional expiry)"},
                    },
                    "required": ["key", "value"],
                },
            ),
            Tool(
                name="recall",
                description=(
                    "Retrieve memory entries by key, type, or all entries. "
                    "Returns matching entries with metadata including strength, verification status, and timestamps."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Specific memory key to recall (optional)"},
                        "memory_type": {
                            "type": "string",
                            "enum": ["episodic", "procedural", "semantic", "working", "spatial"],
                            "description": "Filter by memory type (optional)",
                        },
                        "limit": {"type": "integer", "default": 20, "description": "Max entries to return"},
                        "min_strength": {"type": "number", "default": 0.0,
                                         "description": "Minimum current_strength to include"},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="forget",
                description=(
                    "Permanently remove a memory entry by key. "
                    "The reason is tracked for audit purposes."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Memory key to delete"},
                        "reason": {"type": "string", "default": "manual",
                                   "description": "Why this memory is being forgotten"},
                        "purge": {"type": "boolean", "default": False,
                                  "description": "Also remove the key's stored values from the audit trail, "
                                                 "the event history and the entity index (removal from storage "
                                                 "and history; key names and value hashes remain). Works on a "
                                                 "key forgotten earlier."},
                    },
                    "required": ["key"],
                },
            ),
            Tool(
                name="revise",
                description=(
                    "Perform AGM belief revision on an existing memory. "
                    "If the new value conflicts with existing belief, the specified "
                    "strategy determines the resolution."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Memory key to revise"},
                        "value": {"type": "string", "description": "New value for the memory"},
                        "importance": {"type": "number", "default": 1.0,
                                       "description": "Importance of new belief (determines if it replaces existing)"},
                        "strategy": {
                            "type": "string",
                            "enum": ["entrenchment", "recency", "verification", "importance"],
                            "default": "entrenchment",
                            "description": "Conflict resolution strategy",
                        },
                    },
                    "required": ["key", "value"],
                },
            ),
            Tool(
                name="status",
                description=(
                    "Get operational statistics including Phase 3 components "
                    "(AGM beliefs, Knowledge Graph, Multi-Agent Sync)."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            ),
            Tool(
                name="verify",
                description="Run Z3 SMT verification on a specific memory key (if verifier is enabled).",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Memory key to verify"},
                    },
                    "required": ["key"],
                },
            ),
            Tool(
                name="consolidate",
                description=(
                    "Trigger the sleep consolidation cycle. "
                    "Moves entries from working memory to long-term storage, applies forgetting curves."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "memory_type": {
                            "type": "string",
                            "enum": ["episodic", "procedural", "semantic", "working", "spatial"],
                            "description": "Only consolidate this type (optional)",
                        },
                    },
                    "required": [],
                },
            ),
            Tool(
                name="snapshot",
                description=(
                    "Get a verifiable state snapshot of all current beliefs, "
                    "including AGM operation history and entrenchment values."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "include_audit": {"type": "boolean", "default": False,
                                          "description": "Include full AGM operation log"},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="diff",
                description=(
                    "Get the difference between two snapshots or timestamps. "
                    "Shows which beliefs were added, changed, or removed."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "ts_a": {"type": "number", "description": "First timestamp (Unix epoch)"},
                        "ts_b": {"type": "number", "description": "Second timestamp (Unix epoch)"},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="rollback",
                description="Restore the belief state to a previous snapshot. Destructive — use with caution.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "ts": {"type": "number", "description": "Timestamp to rollback to (Unix epoch)"},
                    },
                    "required": ["ts"],
                },
            ),
            Tool(
                name="query_graph",
                description=(
                    "Query the Knowledge Graph for entities and their relations. "
                    "Returns a traversable subgraph starting from the specified entity."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "entity": {"type": "string", "description": "Entity name to query"},
                        "max_depth": {"type": "integer", "default": 2,
                                      "description": "Maximum traversal depth"},
                        "relation_filter": {
                            "type": "array",
                            "items": {"type": "string",
                                      "enum": ["related_to", "causes", "contradicts", "supports", "temporal_before"]},
                            "description": "Only include these relation types (optional)",
                        },
                    },
                    "required": ["entity"],
                },
            ),
            Tool(
                name="contradictions",
                description=(
                    "List all detected contradictions in the knowledge graph. "
                    "Returns pairs of conflicting beliefs that need resolution."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            ),
            Tool(
                name="claims_list",
                description="List projected epistemic claims without replacing source memories.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "holder": {"type": "string"},
                        "subject": {"type": "string"},
                        "kind": {"type": "string", "enum": ["fact", "belief", "preference", "commitment", "prediction", "hunch"]},
                        "active": {"type": "boolean", "default": True},
                        "limit": {"type": "integer", "default": 100},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="claims_search",
                description="Search projected epistemic claims by claim text, holder, or subject.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "default": 10},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="claims_for_entity",
                description="List active claims for an entity/subject with memory provenance.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "entity": {"type": "string"},
                        "active": {"type": "boolean", "default": True},
                        "limit": {"type": "integer", "default": 100},
                    },
                    "required": ["entity"],
                },
            ),
            Tool(
                name="claim_contradictions",
                description="Read-only contradiction probe over projected claims with provenance.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "holder": {"type": "string"},
                        "subject": {"type": "string"},
                        "limit": {"type": "integer", "default": 1000},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="bilinc_recall_smart",
                description=(
                    "Advanced recall with reflection loop and adequacy scoring. "
                    "Time questions such as 'today', 'yesterday', 'since Monday', 'bugün', 'dün' "
                    "return the entries written in that window, newest first."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "default": 10},
                        "max_reflections": {"type": "integer", "default": 2},
                        "adequacy_threshold": {"type": "number", "default": 0.55},
                        "profile": {"type": "string", "enum": ["fast", "balanced", "verified", "deep"]},
                        "explain": {"type": "boolean", "default": False},
                        "query_timestamp": {
                            "type": "string",
                            "description": "Optional ISO-8601 or epoch event-time cutoff for point-in-time recall.",
                        },
                        "memory_types": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["episodic", "procedural", "semantic", "working", "spatial"]},
                        },
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="bilinc_query_analysis",
                description="Analyze a query and produce expanded retrieval intent.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                    },
                    "required": ["query"],
                },
            ),
            Tool(
                name="bilinc_event_segment",
                description="Create or fetch event-based memory segments.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["create", "retrieve"], "default": "retrieve"},
                        "event_id": {"type": "string"},
                        "keys": {"type": "array", "items": {"type": "string"}},
                        "limit": {"type": "integer", "default": 50},
                    },
                    "required": ["event_id"],
                },
            ),
            Tool(
                name="bilinc_summarize",
                description="Summarize episodic sessions into semantic memories.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "min_entries": {"type": "integer"},
                        "token_threshold": {"type": "integer"},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="bilinc_workspace_preview",
                description=(
                    "Preview the SDK cognitive workspace context packet for debugging. "
                    "Optional admin/debug surface only; normal agents should use BilincAgentRuntime."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "default": "mcp-preview"},
                        "user_input": {"type": "string", "description": "User turn to preview context for"},
                        "agent_id": {"type": "string", "default": "mcp-admin"},
                        "profile": {"type": "string", "enum": ["fast", "balanced", "verified", "deep"], "default": "balanced"},
                        "budget_tokens": {"type": "integer", "default": 4096},
                        "limit": {"type": "integer", "default": 10},
                        "memory_types": {
                            "type": "array",
                            "items": {"type": "string", "enum": ["episodic", "procedural", "semantic", "working", "spatial"]},
                        },
                    },
                    "required": ["user_input"],
                },
            ),
            Tool(
                name="bilinc_workspace_status",
                description="Inspect local cognitive runtime/admin availability and storage counts.",
                inputSchema={"type": "object", "properties": {}, "required": []},
            ),
            Tool(
                name="bilinc_workspace_replay_session",
                description=(
                    "Read-only replay preview of workspace-related memories for a session. "
                    "Optional admin/debug surface, not the primary runtime path."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string"},
                        "limit": {"type": "integer", "default": 50},
                    },
                    "required": ["session_id"],
                },
            ),
            Tool(
                name="bilinc_health",
                description="Return full health + metrics report.",
                inputSchema={"type": "object", "properties": {}, "required": []},
            ),
            Tool(
                name="bilinc_benchmark",
                description="Run lightweight in-process benchmark over recall and retrieval paths.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "default": "bilinc memory"},
                        "iterations": {"type": "integer", "default": 5},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="bilinc_export",
                description="Export memories to JSON or CSV. Optional path writes backup file.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "format": {"type": "string", "enum": ["json", "csv"], "default": "json"},
                        "path": {"type": "string"},
                        "limit": {"type": "integer", "default": 1000},
                    },
                    "required": [],
                },
            ),
            Tool(
                name="bilinc_import",
                description="Import memories from JSON or CSV payload/path.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "format": {"type": "string", "enum": ["json", "csv"], "default": "json"},
                        "path": {"type": "string"},
                        "data": {},
                        "default_memory_type": {
                            "type": "string",
                            "enum": ["episodic", "procedural", "semantic", "working", "spatial"],
                            "default": "semantic",
                        },
                    },
                    "required": [],
                },
            ),
        ]

    # ─── Tool Handlers ─────────────────────────────────────

    @server.call_tool()
    async def call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
        start_time = time.perf_counter()
        if rate_limiter is not None:
            client_id = "stdio" if transport_mode == "stdio" else "transport"
            if not rate_limiter.allow(client_id):
                _increment_metric(plane, "rate_limit_hits_total")
                _increment_metric(plane, "tool_rate_limit_hits_total")
                log_event(
                    logger,
                    "warning",
                    "tool_rate_limited",
                    tool=name,
                    transport=transport_mode,
                    client_id=client_id,
                )
                return _result_text({"error": "rate_limited", "message": "Too many requests. Try again later."})

        try:
            _increment_metric(plane, "tool_calls_total")
            _increment_metric(plane, f"tool_{name}_calls_total")
            if name == "commit_mem":
                result = await _handle_commit_mem(plane, arguments)

            elif name == "recall":
                result = await _handle_recall(plane, arguments)

            elif name == "forget":
                result = await _handle_forget(plane, arguments)

            elif name == "revise":
                result = await _handle_revise(plane, arguments)

            elif name == "status":
                result = await _handle_status(plane)

            elif name == "verify":
                result = await _handle_verify(plane, arguments)

            elif name == "consolidate":
                result = await _handle_consolidate(plane, arguments)

            elif name == "snapshot":
                if plane.backend and plane.enable_audit:
                    snapshot = await plane.snapshot()
                    snapshot["tool"] = "snapshot"
                    result = _result_text(snapshot)
                else:
                    result = await _handle_snapshot(plane, arguments)

            elif name == "diff":
                result = await _handle_diff(plane, arguments)

            elif name == "rollback":
                if plane.backend and plane.enable_audit:
                    rollback = await plane.rollback(arguments["ts"])
                    rollback["tool"] = "rollback"
                    result = _result_text(rollback)
                else:
                    result = await _handle_rollback(plane, arguments)

            elif name == "query_graph":
                result = _handle_query_graph(plane, arguments)

            elif name == "contradictions":
                result = _handle_contradictions(plane)
            elif name == "claims_list":
                result = await _handle_claims_list(plane, arguments)
            elif name == "claims_search":
                result = await _handle_claims_search(plane, arguments)
            elif name == "claims_for_entity":
                result = await _handle_claims_for_entity(plane, arguments)
            elif name == "claim_contradictions":
                result = await _handle_claim_contradictions(plane, arguments)
            elif name == "bilinc_recall_smart":
                result = await _handle_bilinc_recall_smart(plane, arguments)
            elif name == "bilinc_query_analysis":
                result = _handle_bilinc_query_analysis(plane, arguments)
            elif name == "bilinc_event_segment":
                result = await _handle_bilinc_event_segment(plane, arguments)
            elif name == "bilinc_summarize":
                result = await _handle_bilinc_summarize(plane, arguments)
            elif name == "bilinc_workspace_preview":
                result = await _handle_bilinc_workspace_preview(plane, arguments)
            elif name == "bilinc_workspace_status":
                result = await _handle_bilinc_workspace_status(plane, arguments)
            elif name == "bilinc_workspace_replay_session":
                result = await _handle_bilinc_workspace_replay_session(plane, arguments)
            elif name == "bilinc_health":
                result = await _handle_bilinc_health(plane, arguments)
            elif name == "bilinc_benchmark":
                result = await _handle_bilinc_benchmark(plane, arguments)
            elif name == "bilinc_export":
                result = await _handle_bilinc_export(plane, arguments)
            elif name == "bilinc_import":
                result = await _handle_bilinc_import(plane, arguments)

            else:
                result = _error_text(
                    name,
                    ValueError(
                        "Unknown tool: "
                        f"{name}. Available tools: commit_mem, recall, forget, revise, status, verify, "
                        "consolidate, snapshot, diff, rollback, query_graph, contradictions, "
                        "claims_list, claims_search, claims_for_entity, claim_contradictions, "
                        "bilinc_recall_smart, bilinc_query_analysis, bilinc_event_segment, bilinc_summarize, "
                        "bilinc_workspace_preview, bilinc_workspace_status, bilinc_workspace_replay_session, "
                        "bilinc_health, bilinc_benchmark, bilinc_export, bilinc_import"
                    ),
                )

            _record_latency(plane, "tool_call_latency_ms", (time.perf_counter() - start_time) * 1000)
            log_event(logger, "info", "tool_call", tool=name, transport=transport_mode, status="success")
            return result

        except Exception as e:
            _increment_metric(plane, "backend_errors_total")
            _increment_metric(plane, "tool_errors_total")
            _record_latency(plane, "tool_call_latency_ms", (time.perf_counter() - start_time) * 1000)
            log_event(
                logger,
                "error",
                "tool_call",
                tool=name,
                transport=transport_mode,
                status="failed",
                error_type=type(e).__name__,
                error=str(e),
            )
            return _error_text(name, e)

    return server




def create_mcp_server_v2(
    plane: Optional[StatePlane] = None,
    auth_token: Optional[str] = None,
    max_tokens: int = 10,
    refill_rate: float = 1.0,
) -> Server:
    """
    Create an MCP server instance exposing Bilinc v0.4.0 features.
    
    Args:
        plane: StatePlane instance (creates default if None)
        auth_token: Optional API key for server protection
        max_tokens: Rate limit max tokens per client (default: 10)
        refill_rate: Token refill rate per second (default: 1.0)
    """
    if auth_token:
        logger.info("stdio transport is trusted-local only; auth_token is ignored for request-level auth")
    rate_limiter = TokenBucketLimiter(max_tokens=max_tokens, refill_rate=refill_rate)
    return _create_server_v2(plane=plane, rate_limiter=rate_limiter, transport_mode="stdio")


def create_mcp_http_app(
    plane: Optional[StatePlane] = None,
    auth_token: Optional[str] = None,
    max_tokens: int = 10,
    refill_rate: float = 1.0,
    allow_unauthenticated: bool = False,
    route_prefix: str = "/mcp",
) -> Starlette:
    """
    Create a production-oriented HTTP MCP app with bearer auth and client-aware rate limiting.

    HTTP auth is enforced by default. To allow unauthenticated local development,
    pass allow_unauthenticated=True explicitly.
    """
    resolved_auth = _resolve_auth_token(auth_token)
    if not allow_unauthenticated and not resolved_auth:
        raise ValueError(
            "HTTP MCP auth requires auth_token or BILINC_MCP_AUTH_TOKEN unless allow_unauthenticated=True."
        )

    route_prefix = "/" + route_prefix.strip("/")
    if plane is None:
        plane = StatePlane(backend=None, enable_verification=False, enable_audit=False)
        plane.init_agm()
        plane.init_knowledge_graph()
    plane.http_transport_config = {
        "route_prefix": route_prefix,
        "auth_required": not allow_unauthenticated,
        "rate_limit": {"max_tokens": max_tokens, "refill_rate": refill_rate},
    }

    server = _create_server_v2(plane=plane, rate_limiter=None, transport_mode="http")
    session_manager = StreamableHTTPSessionManager(server, json_response=True)
    rate_limiter = TokenBucketLimiter(max_tokens=max_tokens, refill_rate=refill_rate)
    scheduler = None

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        nonlocal scheduler

        async with session_manager.run():
            if os.getenv("BILINC_ENABLE_SCHEDULER", "1").strip().lower() in {"1", "true", "yes", "on"}:
                try:
                    from bilinc.scheduler import BackgroundScheduler, initial_delay_from_env
                except ModuleNotFoundError:
                    logger.warning("Background scheduler module is unavailable; continuing without scheduled jobs")
                else:
                    scheduler = BackgroundScheduler(plane)
                    scheduler.register_phase7_jobs()
                    tick_seconds = float(os.getenv("BILINC_SCHEDULER_TICK_SECONDS", "5.0"))
                    await scheduler.start(tick_seconds=tick_seconds, initial_delay=initial_delay_from_env())
            try:
                yield
            finally:
                if scheduler is not None:
                    await scheduler.stop()
                    scheduler = None

    async def _authorize(scope, receive, send, surface: str, start_time: float) -> Optional[str]:
        headers = Headers(scope=scope)
        bearer_token = _extract_bearer_token(headers.get("authorization"))
        client_id = _resolve_http_client_id(bearer_token, scope)

        if resolved_auth:
            if bearer_token is None:
                _increment_metric(plane, "auth_failures_total")
                _record_http_request(plane, surface, start_time, 401)
                log_event(
                    logger,
                    "warning",
                    "http_auth_failed",
                    surface=surface,
                    reason="missing_bearer_token",
                    client_id=client_id,
                )
                await _http_error(401, "unauthorized", "Missing Authorization: Bearer token.")(scope, receive, send)
                return None
            if not hmac.compare_digest(bearer_token, resolved_auth):
                _increment_metric(plane, "auth_failures_total")
                _record_http_request(plane, surface, start_time, 401)
                log_event(
                    logger,
                    "warning",
                    "http_auth_failed",
                    surface=surface,
                    reason="invalid_bearer_token",
                    client_id=client_id,
                )
                await _http_error(401, "unauthorized", "Invalid bearer token.")(scope, receive, send)
                return None
        elif not allow_unauthenticated:
            _increment_metric(plane, "auth_failures_total")
            _record_http_request(plane, surface, start_time, 401)
            log_event(
                logger,
                "warning",
                "http_auth_failed",
                surface=surface,
                reason="auth_required",
                client_id=client_id,
            )
            await _http_error(401, "unauthorized", "HTTP auth is required.")(scope, receive, send)
            return None

        if not rate_limiter.allow(client_id):
            _increment_metric(plane, "rate_limit_hits_total")
            _record_http_request(plane, surface, start_time, 429)
            log_event(
                logger,
                "warning",
                "http_rate_limited",
                surface=surface,
                client_id=client_id,
            )
            await _http_error(429, "rate_limited", "Too many requests. Try again later.")(scope, receive, send)
            return None
        return client_id

    def _authorize_request(request: Request, surface: str, start_time: float) -> tuple[Optional[str], Optional[JSONResponse]]:
        headers = request.headers
        bearer_token = _extract_bearer_token(headers.get("authorization"))
        client_id = _resolve_http_client_id(bearer_token, request.scope)

        if resolved_auth:
            if bearer_token is None:
                _increment_metric(plane, "auth_failures_total")
                _record_http_request(plane, surface, start_time, 401)
                log_event(
                    logger,
                    "warning",
                    "http_auth_failed",
                    surface=surface,
                    reason="missing_bearer_token",
                    client_id=client_id,
                )
                return None, _http_error(401, "unauthorized", "Missing Authorization: Bearer token.")
            if not hmac.compare_digest(bearer_token, resolved_auth):
                _increment_metric(plane, "auth_failures_total")
                _record_http_request(plane, surface, start_time, 401)
                log_event(
                    logger,
                    "warning",
                    "http_auth_failed",
                    surface=surface,
                    reason="invalid_bearer_token",
                    client_id=client_id,
                )
                return None, _http_error(401, "unauthorized", "Invalid bearer token.")
        elif not allow_unauthenticated:
            _increment_metric(plane, "auth_failures_total")
            _record_http_request(plane, surface, start_time, 401)
            log_event(
                logger,
                "warning",
                "http_auth_failed",
                surface=surface,
                reason="auth_required",
                client_id=client_id,
            )
            return None, _http_error(401, "unauthorized", "HTTP auth is required.")

        if not rate_limiter.allow(client_id):
            _increment_metric(plane, "rate_limit_hits_total")
            _record_http_request(plane, surface, start_time, 429)
            log_event(
                logger,
                "warning",
                "http_rate_limited",
                surface=surface,
                client_id=client_id,
            )
            return None, _http_error(429, "rate_limited", "Too many requests. Try again later.")
        return client_id, None

    async def http_transport(scope, receive, send):
        start_time = time.perf_counter()
        client_id = await _authorize(scope, receive, send, "mcp", start_time)
        if client_id is None:
            return

        await session_manager.handle_request(scope, receive, send)
        _record_http_request(plane, "mcp", start_time, 200)
        log_event(logger, "info", "http_mcp_request", client_id=client_id, status_code=200)

    async def health_endpoint(request: Request) -> JSONResponse:
        start_time = time.perf_counter()
        client_id, error_response = _authorize_request(request, "health", start_time)
        if error_response is not None:
            return error_response

        payload = _health_payload(plane)
        status_code = _health_http_status(payload["readiness"])
        _record_http_request(plane, "health", start_time, status_code)
        log_event(
            logger,
            "info",
            "health_check",
            client_id=client_id,
            readiness_status=payload["readiness"]["status"],
            liveness_status=payload["liveness"]["status"],
            status_code=status_code,
        )
        return JSONResponse(payload, status_code=status_code)

    async def metrics_endpoint(request: Request) -> PlainTextResponse:
        start_time = time.perf_counter()
        client_id, error_response = _authorize_request(request, "metrics", start_time)
        if error_response is not None:
            return PlainTextResponse(error_response.body.decode(), status_code=error_response.status_code)

        plane.health.update_gauges(plane.metrics)  # a scrape always sees fresh gauges
        output = plane.metrics.export_prometheus()
        _record_http_request(plane, "metrics", start_time, 200)
        log_event(logger, "info", "metrics_scrape", client_id=client_id, status_code=200)
        return PlainTextResponse(output, media_type="text/plain; version=0.0.4")

    return Starlette(
        routes=[
            Route("/health", endpoint=health_endpoint, methods=["GET"]),
            Route("/metrics", endpoint=metrics_endpoint, methods=["GET"]),
            Mount(route_prefix, app=http_transport),
        ],
        lifespan=lifespan,
    )


# ─── Handler Functions (sync, called from async handlers) ─────────

def _scan_local_write(tool: str, key: str, value: Any, metadata: Any, labels: Dict[str, Any]):
    """The hosted runtime's write check, applied locally.

    Provider-shaped secrets (API keys, tokens, private keys) are refused and
    credential fields are masked before anything is stored. Returns
    ``(value, metadata, warnings, refusal)``; ``refusal`` is a tool result to
    return instead of writing. ``BILINC_SECRET_SCAN=off`` turns it off.
    """
    from bilinc.security.secret_scan import scan_write, scanning_enabled

    if not scanning_enabled():
        return value, metadata, [], None
    scan = scan_write(key=key, value=value, metadata=metadata, labels=labels)
    if scan.rejection:
        logger.warning(
            "Refused a memory write that looks like it contains a secret: rule=%s field=%s",
            scan.rejection.rule,
            scan.rejection.field,
        )
        return value, metadata, [], _result_text({
            "tool": tool,
            "key": key,
            "success": False,
            "error": "secret_detected",
            "rule": scan.rejection.rule,
            "field": scan.rejection.field,
        })
    warnings = [{"code": "secret_redacted", "rule": item.rule, "field": item.field} for item in scan.redactions]
    return scan.value, scan.metadata, warnings, None


async def _handle_commit_mem(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    try:
        key = InputValidator.validate_key(args["key"])
        value = InputValidator.validate_value(args["value"])
    except ValueError as e:
        return _result_text({"tool": "commit_mem", "success": False, "error": str(e)})
    
    # Try to parse JSON values
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            pass  # Keep as string

    memory_type = args.get("memory_type", "semantic")
    importance = args.get("importance", 1.0)
    source = args.get("source", "mcp")
    session_id = args.get("session_id", "")
    metadata = _build_metadata(args)
    ttl = args.get("ttl")

    if ttl is None and str(source).startswith("hermes_session"):
        ttl = DEFAULT_HERMES_SESSION_TTL_SECONDS

    value, metadata, scan_warnings, refusal = _scan_local_write(
        "commit_mem", key, value, metadata, {"source": source, "session_id": session_id}
    )
    if refusal is not None:
        return refusal

    # Resource limit check
    if hasattr(plane, "working_memory") and memory_type == "working":
        if not ResourceLimits.check_entry_capacity(MemoryType.WORKING, plane.working_memory.count):
            return _result_text({
                "tool": "commit_mem", "success": False, 
                "error": f"Working memory full (max {ResourceLimits.LIMITS['max_entries'][MemoryType.WORKING]})"
            })

    # Commit with AGM
    try:
        if hasattr(plane, "commit_with_agm_async"):
            result = await plane.commit_with_agm_async(
                key,
                value,
                memory_type=memory_type,
                importance=importance,
                metadata=metadata,
                source=source,
                session_id=session_id,
                ttl=ttl,
            )
        else:
            result = plane.commit_with_agm(key, value, memory_type=memory_type, importance=importance)
    except PersistenceWriteError as exc:
        return _result_text({
            "tool": "commit_mem",
            "key": key,
            "success": False,
            "error": "persistence_write_failed",
            "message": str(exc),
        })

    # AGMResult or MemoryEntry
    if hasattr(result, "success"):
        # It's an AGMResult
        return _result_text({
            "tool": "commit_mem",
            "key": key,
            "success": result.success,
            "operation": result.operation.value if hasattr(result.operation, "value") else str(result.operation),
            "conflicts_resolved": result.conflicts_resolved,
            "explanation": result.explanation_text,
            "affected_keys": result.affected_keys,
            "removed_keys": result.removed_keys,
            "metadata": metadata,
            "ttl": ttl,
            **({"warnings": scan_warnings} if scan_warnings else {}),
        })
    else:
        # It's a MemoryEntry (fallback mode)
        return _result_text({
            "tool": "commit_mem",
            "key": result.key,
            "success": True,
            "mode": "fallback_no_agm",
            "memory_type": result.memory_type.value if hasattr(result.memory_type, "value") else str(result.memory_type),
        })


async def _handle_recall(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    key = args.get("key")
    memory_type = args.get("memory_type")
    limit = args.get("limit", 20)
    min_strength = args.get("min_strength", 0.0)
    canonical_only = bool(args.get("canonical_only", False))
    exclude_session_summaries = bool(args.get("exclude_session_summaries", False))

    entries_by_key = {}
    stored_by_key: Dict[str, Any] = {}

    # Start from persistent backend when available.
    if plane.backend:
        backend_entries = []
        if key:
            backend_entries = await plane.recall(key=key)
        elif memory_type:
            backend_entries = await plane.recall(memory_type=MemoryType(memory_type), limit=limit)
        elif hasattr(plane.backend, "list_all"):
            backend_entries = await plane.backend.list_all()

        stored_by_key = {entry.key: entry for entry in backend_entries}
        for entry in backend_entries:
            if entry.current_strength < min_strength:
                continue
            entries_by_key[entry.key] = entry

        # The backend is the shared truth: other agent processes write the same
        # file, so the in-process belief cache is brought in line with what was
        # read instead of being shown over it. A missing row only counts as
        # forgotten when this read covered every row in scope.
        agm = getattr(plane, "agm_engine", None)
        if agm:
            covers_scope = bool(key) or not memory_type
            for belief in list(agm.belief_state.get_all_beliefs()):
                if key and belief.key != key:
                    continue
                stored = stored_by_key.get(belief.key)
                if stored is not None or covers_scope:
                    plane._refresh_cached_belief(belief.key, stored)

    # Without a backend the belief set is the store.
    elif hasattr(plane, "agm_engine") and plane.agm_engine:
        beliefs = plane.agm_engine.belief_state.get_all_beliefs()
        for entry in beliefs:
            if key and entry.key != key:
                continue
            if memory_type and entry.memory_type.value != memory_type:
                continue
            if entry.current_strength < min_strength:
                continue
            existing = entries_by_key.get(entry.key)
            if existing is not None and existing.created_at > entry.created_at:
                continue
            entries_by_key[entry.key] = entry

    # Include working memory entries when present. A slot that copies a stored
    # row (warmed at startup) does not replace the row itself.
    if hasattr(plane, "working_memory"):
        for slot in plane.working_memory.get_all():
            if key and slot.key != key:
                continue
            if slot.key in stored_by_key:
                continue
            if memory_type and slot.memory_type.value != memory_type:
                continue
            if slot.current_strength < min_strength:
                continue
            entries_by_key[slot.key] = slot

    # Apply limit
    entries = list(entries_by_key.values())[:limit]

    # Backend fallback for fresh process / persistent mode
    if not entries and getattr(plane, "backend", None):
        backend_entries = await plane.backend.list_all()
        for e in backend_entries:
            if key and e.key != key:
                continue
            if memory_type and e.memory_type.value != memory_type:
                continue
            if e.current_strength < min_strength:
                continue
            entries.append(e)

    # Apply limit
    entries = list(entries_by_key.values())[:limit]

    if canonical_only:
        entries = [e for e in entries if bool((e.metadata or {}).get("canonical", False))]
    if exclude_session_summaries:
        entries = [e for e in entries if not str(e.key).startswith("hermes_session::")]

    entry_payloads = []
    for entry in entries:
        payload = _json_safe(entry)
        if not isinstance(payload, dict):
            payload = {"key": getattr(entry, "key", ""), "value": payload}
        metadata = payload.get("metadata")
        if not isinstance(metadata, dict):
            payload["metadata"] = {}
        entry_payloads.append(payload)

    return _result_text({
        "tool": "recall",
        "count": len(entry_payloads),
        "entries": entry_payloads,
    })


async def _handle_forget(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    key = args["key"]
    reason = args.get("reason", "manual")
    purge = _coerce_bool(args.get("purge"), False)
    audit = getattr(plane, "audit", None) if getattr(plane, "enable_audit", False) else None

    if purge and audit is not None and not (hasattr(audit, "purge_key") and hasattr(audit, "has_purgeable_rows")):
        # Refuse before anything changes rather than report a purge the audit trail did not do.
        return _result_text({"tool": "forget", "key": key, "success": False, "error": "purge_unsupported"})

    agm = getattr(plane, "agm_engine", None)
    had_belief = bool(agm and agm.belief_state.get_belief(key))
    in_working_memory = hasattr(plane, "working_memory") and plane.working_memory.get(key) is not None
    stored = await plane.backend.load(key) if plane.backend else None

    unpurged_events = getattr(plane.backend, "has_unpurged_memory_events", None)
    if purge and stored is None and not had_belief and not in_working_memory and not (
        (audit is not None and audit.has_purgeable_rows(key))
        # A purge cut short (a crash after the audit step) can be finished.
        or (unpurged_events is not None and await unpurged_events(key))
    ):
        return _result_text({"tool": "forget", "key": key, "success": False, "error": "memory_not_found"})

    backend_removed = False
    if stored is not None or had_belief or in_working_memory:
        # One path for every caller: backend row, belief cache, graph, audit and event.
        backend_removed = await plane.forget(key, reason=reason)

    result = {
        "tool": "forget",
        "key": key,
        "reason": reason,
        "removed": backend_removed or had_belief or in_working_memory,
        "backend_removed": backend_removed,
    }
    if purge:
        try:
            result["purged"] = await _purge_key_history(plane, audit, key, reason)
        except Exception as exc:
            logger.warning("a purge did not finish: %s", type(exc).__name__)  # no key: the log must not keep what was purged
            # The forget is already committed; every purge step deletes by key, so a retry finishes it.
            return _result_text({
                "tool": "forget",
                "key": key,
                "success": False,
                "error": "purge_incomplete",
                "detail": "The memory was forgotten but the purge did not finish; run the purge again.",
            })
    return _result_text(result)


async def _purge_key_history(plane: StatePlane, audit, key: str, reason: str) -> Dict[str, int]:
    """Remove one key's values from the audit trail, event ledger and entity index (as Bilinc Cloud does)."""
    # Capture rows that name the key go first, so a failure leaves purgeable audit rows and a retry is admitted.
    purge_capture = getattr(plane.backend, "purge_eval_candidates", None)
    if purge_capture is not None:
        await purge_capture(key)
    audit_rows = audit.purge_key(key, metadata={"reason": reason, "origin": "bilinc_stdio"}) if audit else 0
    events = 0
    purge_events = getattr(plane.backend, "purge_memory_event_payloads", None)
    if purge_events is not None:
        events = await purge_events(key)
    purge_requests = getattr(plane.backend, "purge_write_requests", None)
    if purge_requests is not None:
        await purge_requests(key)  # the store may hold cloud write requests of the key (`has_unpurged_memory_events` counts them)
    purge_statements = getattr(plane.backend, "purge_statements", None)
    if purge_statements is not None:
        await purge_statements(key)
    delete_mentions = getattr(plane.backend, "delete_entity_mentions_for_memory_key", None)
    if delete_mentions is not None:
        await delete_mentions(key)
    compact_index = getattr(plane.backend, "compact_search_index", None)
    checkpointed = await compact_index() if compact_index is not None else None
    agm = getattr(plane, "agm_engine", None)
    if agm is not None:
        from bilinc.adaptive.agm_engine import redact_operation_log

        redact_operation_log(agm, key)
    result = {"audit_rows": audit_rows, "events": events}
    if checkpointed is False:
        # Another process held the write-ahead log open: old page images may stay
        # in it until the next checkpoint.
        result["wal_checkpointed"] = False
    return result


async def _handle_revise(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    from bilinc.adaptive.agm_engine import ConflictStrategy
    from bilinc.core.models import MemoryEntry

    key = args["key"]
    value = args["value"]
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            pass

    importance = args.get("importance", 1.0)
    strategy_str = args.get("strategy", "entrenchment")

    value, scanned_metadata, scan_warnings, refusal = _scan_local_write(
        "revise", key, value, args.get("metadata"),
        {name: args[name] for name in ("source", "session_id") if args.get(name)},
    )
    if refusal is not None:
        return refusal
    if scanned_metadata is not None:
        args = {**args, "metadata": scanned_metadata}

    try:
        strategy = ConflictStrategy(strategy_str)
    except ValueError:
        strategy = ConflictStrategy.ENTRENCHMENT

    if not hasattr(plane, "agm_engine") or not plane.agm_engine:
        return _result_text({
            "error": "AGM engine not initialized",
            "hint": "Call plane.init_agm() before using revise",
        })

    previous_entry = await plane.backend.load(key) if plane.backend else None
    if plane.backend:
        # Revise against what is stored, not a belief another process has since replaced.
        plane._refresh_cached_belief(key, previous_entry)
    previous_belief = plane.agm_engine.belief_state.get_belief(key)
    base_entry = previous_entry or previous_belief

    if base_entry is not None:
        entry_data: Dict[str, Any] = base_entry.to_dict()
        metadata = dict(base_entry.metadata) if isinstance(base_entry.metadata, dict) else {}
    else:
        entry_data = {
            "key": key,
            "memory_type": args.get("memory_type", MemoryType.SEMANTIC.value),
            "metadata": {},
        }
        metadata = {}

    metadata.update(_build_metadata(args))
    entry_data.update({
        "key": key,
        "value": value,
        "importance": importance,
        "memory_type": args.get("memory_type", entry_data.get("memory_type", MemoryType.SEMANTIC.value)),
        "metadata": metadata,
        "updated_at": time.time(),
    })

    if "source" in args:
        entry_data["source"] = args.get("source") or ""
    if "session_id" in args:
        entry_data["session_id"] = args.get("session_id") or ""
    if "ttl" in args:
        ttl = args.get("ttl")
        entry_data["ttl"] = float(ttl) if ttl is not None else None
        entry_data["invalid_at"] = time.time() + float(ttl) if ttl is not None else None

    entry = MemoryEntry.from_dict(entry_data)
    if hasattr(plane, "_apply_entry_verification"):
        plane._apply_entry_verification(entry)
    result = plane.agm_engine.revise(entry, strategy=strategy)
    winning_entry = plane.agm_engine.belief_state.get_belief(key)

    if result.success and winning_entry and entry.value == winning_entry.value and entry.to_dict() != winning_entry.to_dict():
        # AGM treats identical values as a no-op, but MCP revise can still carry
        # explicit metadata/provenance/ttl/claims corrections that must persist.
        plane.agm_engine.belief_state.add_belief(entry)
        if key not in result.affected_keys:
            result.affected_keys.append(key)
        result.new_beliefs[key] = entry
        winning_entry = entry

    if result.success and winning_entry and not plane.backend and getattr(plane, "knowledge_graph", None):
        plane.knowledge_graph.forget_memory(key)
        plane.knowledge_graph.ingest_memory_entry(winning_entry)

    if plane.backend and result.success and winning_entry:
        save_ok = await plane.backend.save(winning_entry)
        if not save_ok:
            return _result_text({
                "tool": "revise",
                "key": key,
                "strategy": strategy.value,
                "success": False,
                "error": "persistence_write_failed",
                "message": f"backend save returned false for key '{key}'",
                "conflicts_resolved": result.conflicts_resolved,
            })
        if hasattr(plane, "_project_claims_for_entry"):
            await plane._project_claims_for_entry(winning_entry)
        await plane._record_revision(
            key,
            previous_entry.to_dict() if previous_entry else None,
            winning_entry,
            revision_strategy=strategy.value,
        )
        if plane.enable_audit and plane.audit:
            previous_state = previous_entry.to_dict() if previous_entry else None
            next_state = winning_entry.to_dict()
            if previous_state != next_state:
                plane.audit.log(
                    OpType.UPDATE if previous_entry else OpType.CREATE,
                    key,
                    before_value=previous_state,
                    after_value=next_state,
                    metadata={
                        "revision_strategy": strategy.value,
                        "conflicts_resolved": result.conflicts_resolved,
                    },
                )


    return _result_text({
        "tool": "revise",
        "key": key,
        "strategy": strategy.value,
        "success": result.success,
        "conflicts_resolved": result.conflicts_resolved,
        "explanation": result.explanation_text,
        "affected_keys": result.affected_keys,
        "removed_keys": result.removed_keys,
        **({"warnings": scan_warnings} if scan_warnings else {}),
    })


def _bilinc_version() -> str:
    try:
        return importlib.metadata.version("bilinc")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


async def _handle_status(plane: StatePlane, args: Dict[str, Any] = None) -> List[TextContent]:
    status = {"tool": "status", "version": _bilinc_version()}


    # AGM stats
    if hasattr(plane, "agm_engine") and plane.agm_engine:
        agm = plane.agm_engine
        status["agm"] = {
            "beliefs": len(agm.belief_state.get_all_beliefs()),
            "operations": agm.operations_total,
            "entrenchment_keys": len(agm.entrenchment),
            "last_operation": agm.operation_log[-1].operation.value if agm.operation_log else None,
        }
    else:
        status["agm"] = "not_initialized"

    # Knowledge Graph stats
    if hasattr(plane, "knowledge_graph") and plane.knowledge_graph:
        status["knowledge_graph"] = plane.knowledge_graph.stats
    else:
        status["knowledge_graph"] = "not_initialized"

    # Belief sync stats
    if hasattr(plane, "belief_sync") and plane.belief_sync:
        status["belief_sync"] = plane.belief_sync.get_sync_stats()
    else:
        status["belief_sync"] = "not_initialized"

    # Working memory
    if hasattr(plane, "working_memory"):
        status["working_memory"] = {
            "slots_used": plane.working_memory.count,
            "capacity": plane.working_memory.max_slots,
        }
    if getattr(plane, "backend", None):
        try:
            if hasattr(plane.backend, "stats"):
                status["backend"] = await plane.backend.stats()
            elif hasattr(plane.backend, "get_stats"):
                status["backend"] = await plane.backend.get_stats()
        except Exception as exc:
            status["backend"] = {"error": str(exc)}

    if plane.backend:
        status["backend"] = await plane.backend.stats()

    status["health"] = {
        "liveness": plane.health.liveness()["status"],
        "readiness": plane.health.readiness()["status"],
    }

    return _result_text(status)


async def _handle_verify(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    key = args["key"]
    agm = plane.agm_engine if hasattr(plane, "agm_engine") and plane.agm_engine else None

    def _payload(entry):
        return _result_text({
            "tool": "verify",
            "key": key,
            "exists": True,
            "is_verified": entry.is_verified,
            "verification_score": entry.verification_score,
            "verification_method": entry.verification_method,
            "entrenchment": agm.get_entrenchment(key) if agm else None,
            "strength": entry.current_strength,
        })

    if plane.backend:
        # The stored row is the truth; another process may have changed or forgotten it.
        entry = await plane.backend.load(key)
        plane._refresh_cached_belief(key, entry)
        if entry is not None:
            return _payload(entry)
    elif agm:
        entry = agm.belief_state.get_belief(key)
        if entry is not None:
            return _payload(entry)

    return _result_text({
        "tool": "verify",
        "key": key,
        "exists": False,
    })


async def _handle_consolidate(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    memory_type = args.get("memory_type")
    count = 0
    if hasattr(plane, "working_memory") and plane.working_memory.count > 0:
        entries = plane.working_memory.get_all()
        if memory_type:
            entries = [e for e in entries if e.memory_type == memory_type or e.memory_type.value == memory_type]
        count = await plane.consolidate()
    return _result_text({
        "tool": "consolidate",
        "status": "consolidation_complete",
        "consolidated_count": count,
        "message": f"{count} working memory entries consolidated to backend." if count > 0 else "No entries to consolidate.",
    })


async def _handle_snapshot(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    include_audit = args.get("include_audit", False)

    snapshot = {
        "tool": "snapshot",
        "timestamp": time.time(),
    }

    # AGM beliefs
    if hasattr(plane, "agm_engine") and plane.agm_engine:
        agm = plane.agm_engine
        beliefs = {}
        for key, entry in agm.belief_state.beliefs.items():
            beliefs[key] = _json_safe(entry)
            beliefs[key]["entrenchment"] = agm.get_entrenchment(key)
        snapshot["beliefs"] = beliefs
        snapshot["belief_count"] = len(beliefs)
        snapshot["revision_count"] = agm.belief_state.revision_count

        if include_audit:
            snapshot["operation_log"] = [
                {
                    "operation": r.operation.value if hasattr(r.operation, "value") else str(r.operation),
                    "success": r.success,
                    "affected_keys": r.affected_keys,
                    "explanation": r.explanation_text,
                }
                for r in agm.operation_log[-50:]  # Last 50 operations
            ]

    if getattr(plane, "backend", None):
        try:
            snap = await plane.snapshot()
            snapshot["backend_snapshot"] = snap
        except Exception as exc:
            snapshot["backend_snapshot_error"] = str(exc)

    return _result_text(snapshot)


async def _handle_diff(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    ts_a = args.get("ts_a")
    ts_b = args.get("ts_b")
    if ts_a is None or ts_b is None:
        return _result_text({
            "tool": "diff",
            "success": False,
            "error": "ts_a and ts_b are required for diff",
        })
    if not getattr(plane, "backend", None) and not getattr(plane, "audit", None):
        return _result_text({
            "tool": "diff",
            "success": False,
            "error": "persistent backend or audit trail required",
        })
    data = await plane.diff(float(ts_a), float(ts_b))
    data["tool"] = "diff"
    data["success"] = True
    return _result_text(data)


async def _handle_rollback(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    ts = args.get("ts")
    if ts is None:
        return _result_text({"tool": "rollback", "success": False, "error": "ts is required"})
    if not getattr(plane, "backend", None) and not getattr(plane, "audit", None):
        return _result_text({
            "tool": "rollback",
            "success": False,
            "error": "persistent backend or audit trail required",
        })
    try:
        restored = await plane.rollback(float(ts))
    except Exception as exc:
        return _result_text({
            "tool": "rollback",
            "success": False,
            "target_ts": float(ts),
            "error": "rollback_failed",
            "message": str(exc),
        })
    if isinstance(restored, dict):
        counts = restored.get("counts") or {}
        restored_count = int(counts.get("created", 0)) + int(counts.get("updated", 0)) + int(counts.get("deleted", 0))
    else:
        restored_count = int(restored)
    return _result_text({
        "tool": "rollback",
        "success": True,
        "restored_count": restored_count,
        "target_ts": float(ts),
        "details": restored if isinstance(restored, dict) else None,
    })


def _handle_query_graph(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    entity = args["entity"]
    max_depth = args.get("max_depth", 2)
    relation_filter = args.get("relation_filter")

    if not hasattr(plane, "knowledge_graph") or not plane.knowledge_graph:
        return _result_text({
            "tool": "query_graph",
            "error": "Knowledge graph not initialized",
            "hint": "Call plane.init_knowledge_graph() first",
        })

    rel_filter = None
    if relation_filter:
        from bilinc.core.knowledge_graph import EdgeType
        try:
            rel_filter = [EdgeType(r) for r in relation_filter]
        except ValueError:
            rel_filter = None

    result = plane.knowledge_graph.traverse(entity, max_depth=max_depth, relation_filter=rel_filter)
    result["tool"] = "query_graph"
    return _result_text(result)


def _handle_contradictions(plane: StatePlane, args: Dict[str, Any] = None) -> List[TextContent]:
    if not hasattr(plane, "knowledge_graph") or not plane.knowledge_graph:
        return _result_text({
            "tool": "contradictions",
            "error": "Knowledge graph not initialized",
        })

    contradictions = plane.knowledge_graph.find_contradictions()
    return _result_text({
        "tool": "contradictions",
        "count": len(contradictions),
        "contradictions": contradictions,
    })


def _claim_payloads(claims) -> list[dict[str, Any]]:
    return [claim.to_dict() if hasattr(claim, "to_dict") else dict(claim) for claim in claims]


async def _handle_claims_list(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    if not getattr(plane, "backend", None) or not hasattr(plane.backend, "list_claims"):
        return _result_text({"tool": "claims_list", "success": False, "error": "claim storage unavailable"})
    claims = await plane.backend.list_claims(
        holder=args.get("holder"),
        subject=args.get("subject"),
        kind=args.get("kind"),
        active=args.get("active", True),
        limit=int(args.get("limit", 100)),
    )
    return _result_text({"tool": "claims_list", "success": True, "count": len(claims), "claims": _claim_payloads(claims)})


async def _handle_claims_search(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    query = (args.get("query") or "").strip()
    if not query:
        return _result_text({"tool": "claims_search", "success": False, "error": "query is required"})
    if not getattr(plane, "backend", None) or not hasattr(plane.backend, "search_claims"):
        return _result_text({"tool": "claims_search", "success": False, "error": "claim storage unavailable"})
    claims = await plane.backend.search_claims(query, limit=int(args.get("limit", 10)))
    return _result_text({"tool": "claims_search", "success": True, "count": len(claims), "claims": _claim_payloads(claims)})


async def _handle_claims_for_entity(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    entity = (args.get("entity") or args.get("subject") or "").strip()
    if not entity:
        return _result_text({"tool": "claims_for_entity", "success": False, "error": "entity is required"})
    if not getattr(plane, "backend", None) or not hasattr(plane.backend, "list_claims"):
        return _result_text({"tool": "claims_for_entity", "success": False, "error": "claim storage unavailable"})
    claims = await plane.backend.list_claims(subject=entity, active=args.get("active", True), limit=int(args.get("limit", 100)))
    return _result_text({"tool": "claims_for_entity", "success": True, "entity": entity, "count": len(claims), "claims": _claim_payloads(claims)})


async def _handle_claim_contradictions(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    if not getattr(plane, "backend", None) or not hasattr(plane.backend, "list_claims"):
        return _result_text({"tool": "claim_contradictions", "success": False, "error": "claim storage unavailable"})
    claims = await plane.backend.list_claims(
        holder=args.get("holder"),
        subject=args.get("subject"),
        active=True,
        limit=int(args.get("limit", 1000)),
    )
    from bilinc.eval.contradictions import ContradictionReport, detect_claim_contradictions

    findings = detect_claim_contradictions(claims)
    report = ContradictionReport.from_findings(findings)
    payload = report.to_dict()
    payload.update({"tool": "claim_contradictions", "success": True, "read_only": True})
    return _result_text(payload)


async def _handle_bilinc_recall_smart(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    query = (args.get("query") or "").strip()
    if not query:
        return _result_text({"tool": "bilinc_recall_smart", "success": False, "error": "query is required"})
    started_at = time.perf_counter()
    limit = int(args.get("limit", 10))
    profile = args.get("profile")
    max_reflections = int(args.get("max_reflections", 2))
    adequacy_threshold = float(args.get("adequacy_threshold", 0.55))
    explain = _coerce_bool(args.get("explain"), default=False)
    query_timestamp = args.get("query_timestamp")
    raw_types = args.get("memory_types") or []
    memory_types = []
    for mt in raw_types:
        try:
            memory_types.append(MemoryType(mt))
        except Exception:
            continue
    payload = None
    if not query_timestamp:
        tz = local_timezone()
        intent = parse_time_intent(query, now=datetime.now(timezone.utc), tz=tz)
        if intent:
            low_signal = [s.strip() for s in os.environ.get("BILINC_LOW_SIGNAL_SOURCES", "").split(",") if s.strip()]
            if profile:
                window_reflections = args.get("max_reflections") if "max_reflections" in args else None
                window_threshold = args.get("adequacy_threshold") if "adequacy_threshold" in args else None
            else:
                window_reflections, window_threshold = max_reflections, adequacy_threshold
            payload = await plane.recall_time_window(
                intent,
                limit=limit,
                memory_types=memory_types or None,
                low_signal_sources=low_signal,
                include_low_signal=mentions_low_signal(query),
                query=query,
                profile=profile or None,
                explain=explain,
                max_reflections=window_reflections,
                adequacy_threshold=window_threshold,
                time_zone=str(getattr(tz, "key", None) or "UTC"),
            )
            if payload is not None:
                max_reflections = int(payload.get("max_reflections", max_reflections))
                adequacy_threshold = float(payload.get("adequacy_threshold", adequacy_threshold))
    if payload is None and profile:
        payload = await plane.recall_profiled(
            query=query,
            profile=profile,
            limit=limit,
            memory_types=memory_types or None,
            max_reflections=args.get("max_reflections") if "max_reflections" in args else None,
            adequacy_threshold=args.get("adequacy_threshold") if "adequacy_threshold" in args else None,
            explain=explain,
            query_timestamp=query_timestamp,
        )
        max_reflections = int(payload.get("max_reflections", max_reflections))
        adequacy_threshold = float(payload.get("adequacy_threshold", adequacy_threshold))
    elif payload is None:
        payload = await plane.recall_reflective(
            query=query,
            limit=limit,
            max_reflections=max_reflections,
            adequacy_threshold=adequacy_threshold,
            memory_types=memory_types or None,
            explain=explain,
            query_timestamp=query_timestamp,
        )
    if hasattr(plane, "_record_eval_capture"):
        await plane._record_eval_capture(
            tool_name="bilinc_recall_smart",
            query=query,
            results=payload.get("results", []),
            started_at=started_at,
            detail={
                "limit": limit,
                "max_reflections": max_reflections,
                "adequacy_threshold": adequacy_threshold,
                "reflections_used": payload.get("reflections_used", 0),
                "adequacy": payload.get("adequacy"),
                "queries_tried": payload.get("queries_tried", []),
                "profile": payload.get("profile"),
                "query_timestamp": query_timestamp,
                # Lets fusion tuning tell time-window answers from fused recall.
                **(
                    {"routed": payload["routed"], "time_window_label": payload["time_window"]["label"]}
                    if payload.get("routed")
                    else {}
                ),
            },
        )
    payload["tool"] = "bilinc_recall_smart"
    payload["success"] = True
    return _result_text(payload)


def _handle_bilinc_query_analysis(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    query = (args.get("query") or "").strip()
    if not query:
        return _result_text({"tool": "bilinc_query_analysis", "success": False, "error": "query is required"})
    tokens = plane._tokenize_query(query) if hasattr(plane, "_tokenize_query") else query.lower().split()
    expanded = plane._expand_reflection_query(query) if hasattr(plane, "_expand_reflection_query") else query
    entities = []
    if hasattr(plane, "knowledge_graph") and plane.knowledge_graph:
        entities = sorted(list(plane.knowledge_graph._extract_entities_from_text(query)))
    return _result_text({
        "tool": "bilinc_query_analysis",
        "success": True,
        "query": query,
        "tokens": tokens,
        "expanded_query": expanded,
        "entity_candidates": entities,
        "token_count": len(tokens),
    })


async def _handle_bilinc_event_segment(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    event_id = (args.get("event_id") or "").strip()
    if not event_id:
        return _result_text({"tool": "bilinc_event_segment", "success": False, "error": "event_id is required"})
    action = args.get("action", "retrieve")
    limit = int(args.get("limit", 50))

    if action == "create":
        keys = args.get("keys") or []
        if not keys:
            return _result_text({"tool": "bilinc_event_segment", "success": False, "error": "keys required for create"})
        updated = 0
        missing = []
        for key in keys:
            existing = await plane.backend.load(key) if plane.backend else None
            if existing is None:
                wm = plane.working_memory.get(key) if hasattr(plane, "working_memory") else None
                existing = wm
            if existing is None:
                missing.append(key)
                continue
            if not isinstance(existing.metadata, dict):
                existing.metadata = {}
            existing.metadata["event_id"] = event_id
            existing.metadata["event_segmented_at"] = time.time()
            if plane.backend:
                if hasattr(plane.backend, "restore"):
                    await plane.backend.restore(existing)
                else:
                    await plane.backend.save(existing)
            updated += 1
        return _result_text({
            "tool": "bilinc_event_segment",
            "success": True,
            "action": "create",
            "event_id": event_id,
            "updated": updated,
            "missing": missing,
        })

    # retrieve
    entries = []
    if plane.backend:
        entries = await plane.backend.list_all()
    elif hasattr(plane, "working_memory"):
        entries = plane.working_memory.get_all()
    selected = [
        e for e in entries
        if isinstance(e.metadata, dict) and e.metadata.get("event_id") == event_id
    ][:limit]
    return _result_text({
        "tool": "bilinc_event_segment",
        "success": True,
        "action": "retrieve",
        "event_id": event_id,
        "count": len(selected),
        "entries": [_json_safe(e) for e in selected],
    })


async def _handle_bilinc_summarize(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    min_entries = args.get("min_entries")
    token_threshold = args.get("token_threshold")
    session_id = args.get("session_id")

    summaries = await plane.summarize_episodic_sessions(
        min_entries=min_entries if min_entries is not None else None,
        token_threshold=token_threshold if token_threshold is not None else None,
    )
    if session_id:
        summaries = [s for s in summaries if (s.metadata or {}).get("session_id") == session_id]
    return _result_text({
        "tool": "bilinc_summarize",
        "success": True,
        "count": len(summaries),
        "summaries": [_json_safe(s) for s in summaries],
    })


async def _handle_bilinc_workspace_preview(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    user_input = (args.get("user_input") or "").strip()
    if not user_input:
        return _result_text({"tool": "bilinc_workspace_preview", "success": False, "error": "user_input is required"})
    session_id = (args.get("session_id") or "mcp-preview").strip() or "mcp-preview"
    agent_id = (args.get("agent_id") or "mcp-admin").strip() or "mcp-admin"
    profile = args.get("profile") or "balanced"
    budget_tokens = max(128, int(args.get("budget_tokens", 4096)))
    limit = max(1, min(50, int(args.get("limit", 10))))
    memory_types = _parse_memory_type_list(args.get("memory_types") or [])

    workspace = CognitiveWorkspace(state_plane=plane, agent_id=agent_id, default_profile=profile)
    bundle = await workspace.prepare_context(
        session_id,
        user_input,
        budget_tokens=budget_tokens,
        profile=profile,
        limit=limit,
        memory_types=memory_types or None,
        metadata={"surface": "mcp_admin_preview", "admin_debug_only": True},
    )
    return _result_text({
        "tool": "bilinc_workspace_preview",
        "success": True,
        "admin_debug_only": True,
        "primary_runtime_path": "sdk_runtime",
        "session_id": session_id,
        "agent_id": agent_id,
        "context": _redact_admin_payload(bundle.to_dict()),
        "selected_memory_keys": list(bundle.selected_memory_keys),
        "warnings": _redact_admin_payload(bundle.warnings),
    })


async def _handle_bilinc_workspace_status(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    entries = await _workspace_admin_entries(plane)
    counts: Dict[str, int] = {mt.value: 0 for mt in MemoryType}
    for entry in entries:
        mt = entry.memory_type.value if hasattr(entry.memory_type, "value") else str(entry.memory_type)
        counts[mt] = counts.get(mt, 0) + 1
    storage_stats = {}
    if plane.backend and hasattr(plane.backend, "stats"):
        try:
            storage_stats = await plane.backend.stats()
        except Exception as exc:  # pragma: no cover - defensive diagnostics
            storage_stats = {"error": type(exc).__name__}
    return _result_text({
        "tool": "bilinc_workspace_status",
        "success": True,
        "admin_debug_only": True,
        "primary_runtime_path": "sdk_runtime",
        "runtime": {
            "workspace_available": True,
            "agent_runtime_available": True,
            "workspace_class": CognitiveWorkspace.__name__,
            "agent_runtime_class": BilincAgentRuntime.__name__,
        },
        "storage": {
            "backend": type(plane.backend).__name__ if plane.backend else "working_memory_only",
            "entry_count": len(entries),
            "memory_type_counts": counts,
            "stats": _redact_admin_payload(storage_stats),
        },
    })


async def _handle_bilinc_workspace_replay_session(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    session_id = (args.get("session_id") or "").strip()
    if not session_id:
        return _result_text({"tool": "bilinc_workspace_replay_session", "success": False, "error": "session_id is required"})
    limit = max(1, min(500, int(args.get("limit", 50))))
    entries = await _workspace_admin_entries(plane)
    selected = [entry for entry in entries if _entry_session_id(entry) == session_id]
    selected.sort(key=lambda entry: getattr(entry, "created_at", 0) or getattr(entry, "updated_at", 0) or 0)
    selected = selected[:limit]
    events = []
    for entry in selected:
        events.append({
            "key": entry.key,
            "memory_type": entry.memory_type.value if hasattr(entry.memory_type, "value") else str(entry.memory_type),
            "created_at": getattr(entry, "created_at", None),
            "updated_at": getattr(entry, "updated_at", None),
            "metadata": _redact_admin_payload(entry.metadata or {}),
            "value": _redact_admin_payload(entry.value),
        })
    return _result_text({
        "tool": "bilinc_workspace_replay_session",
        "success": True,
        "admin_debug_only": True,
        "primary_runtime_path": "sdk_runtime",
        "session_id": session_id,
        "event_count": len(events),
        "events": events,
    })


def _parse_memory_type_list(raw_types: List[Any]) -> List[MemoryType]:
    memory_types: List[MemoryType] = []
    for raw in raw_types:
        try:
            memory_types.append(MemoryType(raw))
        except Exception:
            continue
    return memory_types


async def _workspace_admin_entries(plane: StatePlane) -> List[MemoryEntry]:
    if plane.backend:
        return list(await plane.backend.list_all())
    if hasattr(plane, "working_memory"):
        return list(plane.working_memory.get_all())
    return []


def _entry_session_id(entry: MemoryEntry) -> Optional[str]:
    metadata = entry.metadata or {}
    if isinstance(metadata, dict) and metadata.get("session_id"):
        return str(metadata.get("session_id"))
    value = entry.value
    if isinstance(value, dict) and value.get("session_id"):
        return str(value.get("session_id"))
    return None


_SENSITIVE_ADMIN_KEYS = {"token", "secret", "password", "api_key", "apikey", "authorization", "bearer", "credential"}
_SECRET_PATTERN = re.compile(r"(?i)(bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9]{20,}|pypi-[a-z0-9_-]{20,}|secret-token)")


def _redact_admin_payload(value: Any, *, key_hint: str = "") -> Any:
    key_l = key_hint.lower()
    if any(sensitive in key_l for sensitive in _SENSITIVE_ADMIN_KEYS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _redact_admin_payload(v, key_hint=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_admin_payload(item, key_hint=key_hint) for item in value]
    if isinstance(value, tuple):
        return [_redact_admin_payload(item, key_hint=key_hint) for item in value]
    if isinstance(value, str):
        return _SECRET_PATTERN.sub("[REDACTED]", value)
    return value


async def _handle_bilinc_health(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    report = await plane.health_metrics_report()
    report["tool"] = "bilinc_health"
    report["success"] = True
    report["phase3"] = plane.phase3_stats() if hasattr(plane, "phase3_stats") else {}
    return _result_text(report)


async def _handle_bilinc_benchmark(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    query = args.get("query", "bilinc memory")
    iterations = max(1, min(20, int(args.get("iterations", 5))))

    timings = {"recall_intelligent_ms": [], "recall_reflective_ms": []}
    for _ in range(iterations):
        t0 = time.perf_counter()
        await plane.recall_intelligent(query, limit=10)
        timings["recall_intelligent_ms"].append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        await plane.recall_reflective(query, limit=10, max_reflections=2, adequacy_threshold=0.55)
        timings["recall_reflective_ms"].append((time.perf_counter() - t1) * 1000.0)

    def _avg(xs: List[float]) -> float:
        return round(sum(xs) / max(len(xs), 1), 3)

    payload = {
        "tool": "bilinc_benchmark",
        "success": True,
        "iterations": iterations,
        "query": query,
        "results": {
            "recall_intelligent_avg_ms": _avg(timings["recall_intelligent_ms"]),
            "recall_reflective_avg_ms": _avg(timings["recall_reflective_ms"]),
        },
        "raw": {k: [round(v, 3) for v in vals] for k, vals in timings.items()},
    }
    return _result_text(payload)


def _entry_to_export_row(entry: Any) -> Dict[str, Any]:
    as_dict = _json_safe(entry)
    if not isinstance(as_dict, dict):
        return {"key": str(getattr(entry, "key", "")), "value": as_dict}
    return as_dict


async def _handle_bilinc_export(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    export_format = args.get("format", "json")
    limit = max(1, int(args.get("limit", 1000)))
    path = args.get("path")

    entries = []
    if plane.backend:
        entries = await plane.backend.list_all()
    elif hasattr(plane, "working_memory"):
        entries = plane.working_memory.get_all()
    entries = entries[:limit]
    rows = [_entry_to_export_row(e) for e in entries]

    payload: Dict[str, Any] = {
        "tool": "bilinc_export",
        "success": True,
        "format": export_format,
        "count": len(rows),
    }

    if export_format == "csv":
        columns = [
            "key",
            "memory_type",
            "value",
            "importance",
            "current_strength",
            "access_count",
            "created_at",
            "updated_at",
            "metadata",
        ]
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "key": row.get("key"),
                "memory_type": row.get("memory_type"),
                "value": json.dumps(row.get("value"), ensure_ascii=False),
                "importance": row.get("importance"),
                "current_strength": row.get("current_strength"),
                "access_count": row.get("access_count"),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
                "metadata": json.dumps(row.get("metadata", {}), ensure_ascii=False),
            })
        content = buffer.getvalue()
        payload["data"] = content if not path else None
        if path:
            output_path = Path(path).expanduser()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(content, encoding="utf-8")
            payload["path"] = str(output_path)
    else:
        payload["data"] = rows if not path else None
        if path:
            output_path = Path(path).expanduser()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            payload["path"] = str(output_path)

    return _result_text(payload)


async def _handle_bilinc_import(plane: StatePlane, args: Dict[str, Any]) -> List[TextContent]:
    import_format = args.get("format", "json")
    source_path = args.get("path")
    incoming = args.get("data")
    default_memory_type = args.get("default_memory_type", "semantic")

    if source_path:
        path = Path(source_path).expanduser()
        if not path.exists():
            return _result_text({"tool": "bilinc_import", "success": False, "error": f"path_not_found: {path}"})
        raw = path.read_text(encoding="utf-8")
        if import_format == "csv":
            incoming = list(csv.DictReader(io.StringIO(raw)))
        else:
            incoming = json.loads(raw)

    if incoming is None:
        return _result_text({"tool": "bilinc_import", "success": False, "error": "data or path required"})

    if isinstance(incoming, dict):
        incoming = [incoming]
    if not isinstance(incoming, list):
        return _result_text({"tool": "bilinc_import", "success": False, "error": "data must be list/object"})

    imported = 0
    failed = 0
    errors = []

    for idx, item in enumerate(incoming):
        try:
            if not isinstance(item, dict):
                raise ValueError("row must be object")
            key = str(item.get("key") or f"imported:{idx}")
            raw_value = item.get("value")
            if import_format == "csv" and isinstance(raw_value, str):
                try:
                    value = json.loads(raw_value)
                except Exception:
                    value = raw_value
            else:
                value = raw_value
            mem_type = str(item.get("memory_type") or default_memory_type)
            if plane.backend is None and mem_type != MemoryType.WORKING.value:
                mem_type = MemoryType.WORKING.value
            importance = float(item.get("importance", 1.0))
            metadata = item.get("metadata", {})
            if import_format == "csv" and isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except Exception:
                    metadata = {}
            value, metadata, _, refusal = _scan_local_write(
                "bilinc_import", key, value, metadata if isinstance(metadata, dict) else {}, {}
            )
            if refusal is not None:
                failed += 1
                errors.append({"index": idx, "error": "secret_detected"})
                continue
            await plane.commit_with_agm_async(
                key=key,
                value=value,
                memory_type=mem_type,
                importance=importance,
                metadata=metadata if isinstance(metadata, dict) else {},
                source="import",
            )
            imported += 1
        except Exception as exc:
            failed += 1
            errors.append({"index": idx, "error": str(exc)})

    return _result_text({
        "tool": "bilinc_import",
        "success": failed == 0,
        "imported": imported,
        "failed": failed,
        "errors": errors[:20],
    })
