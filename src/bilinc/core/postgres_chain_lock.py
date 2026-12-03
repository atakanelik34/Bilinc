"""Database-side serialization of hash-chain appends.

An append reads the chain head and inserts the next link in one transaction. Without a lock two
transactions can read the same head and both link to it, which forks the chain for good. Every
append takes this transaction-scoped advisory lock first, so only one append per tenant schema
and chain is between reading the head and committing. The lock key follows ``current_schema()``,
so it is per tenant (or ``public``) without the caller naming it.
"""
from __future__ import annotations

# Bounds the wait: a second writer stuck idle in a transaction fails the append instead of
# freezing a process that waits in a blocking call.
CHAIN_LOCK_TIMEOUT = "10s"

_CHAINS = ("audit_log", "memory_events")


def lock_timeout_sql() -> str:
    return f"SET LOCAL lock_timeout = '{CHAIN_LOCK_TIMEOUT}'"


def lock_sql(chain: str) -> str:
    if chain not in _CHAINS:
        raise ValueError(f"unknown chain: {chain}")
    return f"SELECT pg_advisory_xact_lock(hashtextextended('bilinc_chain:{chain}:' || current_schema(), 0))"


def trace_seal_try_lock_sql() -> str:
    """Non-blocking, transaction-scoped lock for one trace seal per tenant schema (spec 5.2).

    Not a chain lock: a worker that does not get it skips its seal round instead of waiting.
    """
    return "SELECT pg_try_advisory_xact_lock(hashtextextended('bilinc_trace_seal:' || current_schema(), 0))"


#: How long a durable mutation waits for the cross-process project lock before it gives up with a retryable error.
PROJECT_MUTATION_LOCK_TIMEOUT = "30s"
#: How long a plane open waits for the schema migration advisory lock another process holds (the open then fails retryably).
SCHEMA_MIGRATION_LOCK_TIMEOUT = "30s"
#: How long `purge_project`'s `DROP SCHEMA` waits for table locks held by other sessions (readers, the trace writer).
PROJECT_DROP_LOCK_TIMEOUT = "10s"

#: The project lock's key, derived from the tenant schema NAME that the caller passes as `$1`, never from
#: `current_schema()`: `purge_project` takes the lock on an ordinary connection that has no tenant search path (it must
#: not open the plane it is about to drop), and the lock only excludes anyone if both sides compute the same key.
#: The string carries its own prefix, so it is per project and cannot collide with the other advisory keys of this
#: module (`bilinc_chain:<chain>:<schema>` and `bilinc_trace_seal:<schema>` use other prefixes, and the schema migration
#: lock hashes `bilinc_schema_migration:` through `hashtext`). The key is the same value `current_schema()` gave before,
#: because a tenant connection pins its search path to the schema of that name (`public` when the backend has none).
PROJECT_MUTATION_LOCK_KEY_SQL = "hashtextextended('bilinc_project_mutation:' || $1::text, 0)"


def project_mutation_lock_sql(*, wait: bool) -> str:
    """Session-level advisory lock that serializes every durable mutation of one project across processes.

    `$1` is the tenant schema name (`PROJECT_MUTATION_LOCK_KEY_SQL`): the normal guard passes its backend's schema and
    `purge_project` passes `project_schema(project_id)`, so both land on one key. Unlike the chain and seal locks it is
    session-scoped, not transaction-scoped: the holder keeps one connection for the whole mutation, which is many
    statements and transactions. `wait=False` is the try form (`pg_try_advisory_lock`, answers a boolean at once);
    `wait=True` blocks, bounded by `lock_timeout` on that connection (PROJECT_MUTATION_LOCK_TIMEOUT).
    """
    key = PROJECT_MUTATION_LOCK_KEY_SQL
    return f"SELECT pg_try_advisory_lock({key})" if not wait else f"SELECT pg_advisory_lock({key})"


def project_mutation_unlock_sql() -> str:
    """Release of `project_mutation_lock_sql`'s lock (`$1` is the same schema name)."""
    return f"SELECT pg_advisory_unlock({PROJECT_MUTATION_LOCK_KEY_SQL})"
