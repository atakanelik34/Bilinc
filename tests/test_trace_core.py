import re

from bilinc.core.event_ledger import EventOperation, event_type_for_operation
from bilinc.core.trace import (
    TRUST_SERVER,
    batch_hash,
    build_recall_event,
    canonical_event_hash,
    new_trace_id,
    build_write_event,
    keyed,
    query_hash,
    tombstone_payload,
)

SALT = b"k" * 32
ULID = r"[0-9A-HJKMNP-TV-Z]{26}"


def test_trace_ids_carry_the_kind_prefix_and_sort_by_time():
    first = new_trace_id("recall", now=1_800_000_000.0)
    later = new_trace_id("recall", now=1_800_000_001.0)
    assert re.fullmatch(rf"rcl_{ULID}", first)
    assert re.fullmatch(rf"bnd_{ULID}", new_trace_id("bind"))
    assert re.fullmatch(rf"tev_{ULID}", new_trace_id("tool_event"))
    assert first[4:14] < later[4:14]


def test_write_kind_has_an_id_prefix_and_unknown_kinds_are_refused():
    assert re.fullmatch(rf"wrt_{ULID}", new_trace_id("write"))
    try:
        new_trace_id("bogus")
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
        salt=SALT,
    )
    assert row["kind"] == "recall"
    assert row["trust"] == TRUST_SERVER
    assert row["id"].startswith("rcl_")
    assert row["payload"] == {
        "query_hash": query_hash(SALT, "refund limit"),
        "profile": "balanced",
        "results": [
            {"key": "refund.limit", "entry_version": "v1_a", "rank": 1, "score": 0.91, "claim_status": None},
            {"key": "refund.policy", "entry_version": "v1_b", "rank": 2, "score": 0.5, "claim_status": None},
        ],
    }
    assert "query_text" not in row["payload"]
    assert "$25" not in repr(row)
    assert row["source"] == "mcp:Claude Code"
    assert row["session_id"] is None and row["prompt_id"] is None and row["sealed_by"] is None
    assert row["event_hash"] == canonical_event_hash(row, SALT)


def test_keyed_is_an_hmac_that_differs_per_salt_and_value():
    import hashlib
    import hmac

    assert keyed(SALT, "x") == hmac.new(SALT, b"x", hashlib.sha256).hexdigest()
    assert keyed(SALT, "x") != keyed(b"j" * 32, "x")
    assert keyed(SALT, "x") != keyed(SALT, "y")
    assert keyed(SALT, "x") != hashlib.sha256(b"x").hexdigest()


def test_query_hash_is_keyed_by_the_project_salt_and_trims():
    import hashlib

    assert query_hash(SALT, "  q ") == query_hash(SALT, "q") == keyed(SALT, "q")
    assert query_hash(SALT, "q") != query_hash(b"j" * 32, "q")
    assert query_hash(SALT, "q") != hashlib.sha256(b"q").hexdigest()


def test_actor_and_connection_are_stored_keyed_so_they_do_not_correlate_across_projects():
    who = {"actor_id_hash": "a" * 64, "connection": "c" * 64, "source": "api"}
    other = b"j" * 32
    recall = build_recall_event(query="q", profile="fast", results=[], at=1.0, attribution=who, salt=SALT)
    write = build_write_event(op="revise", key="k", entry_version="v1", at=1.0, attribution=who, salt=SALT)
    for row in (recall, write):
        assert row["actor_id_hash"] == keyed(SALT, "a" * 64) != "a" * 64
        assert row["connection"] == keyed(SALT, "c" * 64) != "c" * 64
        assert row["event_hash"] == canonical_event_hash(row, SALT)
    again = build_recall_event(query="q", profile="fast", results=[], at=1.0, attribution=who, salt=other)
    assert again["actor_id_hash"] != recall["actor_id_hash"] and again["connection"] != recall["connection"]
    nobody = build_recall_event(query="q", profile="fast", results=[], at=1.0, attribution=None, salt=SALT)
    assert nobody["actor_id_hash"] is None and nobody["connection"] is None


def test_event_hash_ignores_seal_and_hash_columns_but_covers_the_payload():
    row = build_recall_event(query="q", profile="fast", results=[], at=1.0, attribution=None, salt=SALT)
    sealed = {**row, "sealed_by": "evt_x", "event_hash": "ignored"}
    assert canonical_event_hash(sealed, SALT) == row["event_hash"]
    changed = {**row, "payload": {**row["payload"], "profile": "deep"}}
    assert canonical_event_hash(changed, SALT) != row["event_hash"]


def test_batch_hash_is_sha256_of_the_concatenated_hashes():
    import hashlib

    assert batch_hash(["ab", "cd"]) == hashlib.sha256(b"abcd").hexdigest()


def test_tombstone_replaces_only_the_purged_key():
    payload = {"results": [{"key": "a", "rank": 1}, {"key": "b", "rank": 2}]}
    updated, changed = tombstone_payload(payload, "b", SALT)
    assert changed is True
    assert updated["results"][0] == {"key": "a", "rank": 1}
    assert updated["results"][1]["key"].startswith("purged:")
    assert updated["results"][1]["purged"] is True
    assert tombstone_payload(updated, "zzz", SALT) == (updated, False)


def test_trace_seal_is_a_ledger_operation():
    assert EventOperation.TRACE_SEAL.value == "trace_seal"
    assert event_type_for_operation("trace_seal") == "bilinc.trace.sealed"
