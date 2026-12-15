"""Statements: what a memory says about one attribute of one subject, and which value is current.

Nothing here reads or writes a store. Whether a value is current is worked out from the stored rows and people's
decisions each time it is asked, and is never stored, so a rollback, a forget or a purge leaves no status behind that
could be wrong.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Any

MAX_OBSERVED_AGE_SECONDS = 3650 * 86_400.0
MAX_OBSERVED_AHEAD_SECONDS = 300.0
MAX_LINE_VALUE = 120
MAX_LINE_LABEL = 60
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _clean(text: Any) -> str:
    """One line of visible text: control, format (bidi, zero-width) and line-break characters become spaces or go."""
    out = []
    for char in str(text):
        category = unicodedata.category(char)
        if char.isspace() or category in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif category[0] != "C":
            out.append(char)
    return " ".join("".join(out).split())


def normalize(text: Any) -> str:
    """The form two spellings of one subject, attribute or value share."""
    return _clean(unicodedata.normalize("NFKC", str(text))).casefold()


def _digest(prefix: str, *parts: str) -> str:
    return prefix + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


def slot_id(subject: str, attribute: str, salt: bytes | None = None) -> str:
    """Names a (subject, attribute) without containing either. With the project's salt (the stores always pass it when
    they have one) the name cannot be matched against a guess, nor across projects: a purge leaves only this name."""
    if not salt:
        return _digest("slot_", normalize(subject), normalize(attribute))
    material = "\x1f".join((normalize(subject), normalize(attribute))).encode("utf-8")
    return "slot_" + hmac.new(salt, material, hashlib.sha256).hexdigest()[:32]


def clamp_observed_at(observed_at: Any, written_at: float) -> float:
    """When the value was observed, kept near the write; the write time when the caller gave nothing usable."""
    if isinstance(observed_at, bool) or not isinstance(observed_at, (int, float)) or not math.isfinite(observed_at):
        return written_at
    return max(written_at - MAX_OBSERVED_AGE_SECONDS, min(float(observed_at), written_at + MAX_OBSERVED_AHEAD_SECONDS))


@dataclass(frozen=True)
class Statement:
    id: str
    slot: str
    memory_key: str
    subject: str
    attribute: str
    value: str
    observed_at: float
    written_at: float
    source: str = ""
    source_ref: str = ""
    evidence: str = ""
    #: The memory's present version says this. False: an earlier version said it.
    live: bool = True
    #: The latest observation of this value by this memory (``observed_at`` stays the first): a memory that says the
    #: same value again with a newer date moves it forward without changing since when the value has held.
    seen_at: float = 0.0

    @classmethod
    def build(
        cls, *, memory_key: str, subject: str, attribute: str, value: Any, written_at: float, observed_at: Any = None,
        source: str = "", source_ref: str = "", evidence: str = "", live: bool = True, salt: bytes | None = None,
    ) -> Statement:
        slot = slot_id(subject, attribute, salt)
        observed = clamp_observed_at(observed_at, written_at)
        return cls(
            id=_digest("st_", memory_key, slot, normalize(value)), slot=slot, memory_key=memory_key,
            subject=str(subject).strip(), attribute=str(attribute).strip(), value=str(value).strip(),
            observed_at=observed, written_at=written_at,
            source=source, source_ref=source_ref, evidence=evidence, live=live, seen_at=observed,
        )

    @property
    def order(self) -> tuple[float, float, str]:
        return (max(self.observed_at, self.seen_at), self.written_at, self.id)


#: The stored columns, in order: the two backends read and write a row as these.
STATEMENT_COLUMNS = ", ".join(field.name for field in fields(Statement))


@dataclass(frozen=True)
class Decision:
    """A person's answer about one statement. It holds no text of the memory.

    It is kept with the slot: an approval holds the slot even after its statement is gone, so no value becomes current
    again without a person. A purge clears ``statement_id`` and keeps that hold.
    """

    statement_id: str
    decision: str  # "approve" | "reject"
    at: float
    slot: str = ""


@dataclass(frozen=True)
class SlotView:
    #: None only while ``held``: a person approved a value of this slot that is no longer stored.
    current: Statement | None
    since: float
    approved: bool = False
    before: Statement | None = None
    pending: Statement | None = None
    conflicts_with: Statement | None = None
    held: bool = False


#: Where an entry keeps its statements. They are bound to the value they came with: once the value changes, by any
#: path, they no longer count, so no writer has to remember to clear them.
STATEMENTS_METADATA_KEY = "statements"
MAX_STATEMENTS = 20
_LIMITS = {"subject": 200, "attribute": 100, "value": 500, "source_ref": 256, "evidence": 300}


def _value_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def bind_statements(value: Any, items: Iterable[dict[str, Any]], *, source: str = "") -> dict[str, Any]:
    """The metadata that says ``value`` makes these statements. Raises ValueError for one that is not usable.

    ``source`` is who wrote this value: an entry's own ``source`` stays the first writer's through every revision.
    """
    bound, seen = [], set()
    for item in items:
        row = {name: str(item.get(name) or "").strip() for name in _LIMITS}
        if any(len(text) > _LIMITS[name] for name, text in row.items()) or not all(
            normalize(row[name]) for name in ("subject", "attribute", "value")
        ):
            raise ValueError("invalid_request")
        slot = slot_id(row["subject"], row["attribute"])
        if slot in seen:  # one memory says one thing about one attribute
            raise ValueError("invalid_request")
        seen.add(slot)
        if item.get("observed_at") is not None:
            row["observed_at"] = item["observed_at"]
        bound.append({**row, "source": source})
    if len(bound) > MAX_STATEMENTS:
        raise ValueError("invalid_request")
    return {"of": _value_digest(value), "items": bound}


def statements_of(entry: Any, salt: bytes | None = None) -> list[Statement]:
    """What an entry's present value says. Anything malformed, or bound to another value, says nothing."""
    bound = (entry.metadata or {}).get(STATEMENTS_METADATA_KEY)
    if not isinstance(bound, dict) or not isinstance(bound.get("items"), list) or bound.get("of") != _value_digest(entry.value):
        return []
    rows = {}
    for item in bound["items"][:MAX_STATEMENTS]:
        if isinstance(item, dict) and all(isinstance(item.get(name), str) for name in _LIMITS):
            row = Statement.build(
                memory_key=entry.key, written_at=float(entry.updated_at), observed_at=item.get("observed_at"),
                source=str(item.get("source") or ""), salt=salt, **{name: item[name] for name in _LIMITS},
            )
            rows[row.id] = row
    return list(rows.values())


def _applies(decision: Decision, rows: dict[str, Statement]) -> bool:
    """A decision is about the row as it was then: a row written again after it (the same value forgotten and said
    again, or said again after another value) is a new question. A rejection is also reopened by a newer observation
    of the same value; an approval is not (saying the approved value again does not undo it)."""
    row = rows.get(decision.statement_id)
    if row is None or row.written_at > decision.at:
        return False
    return decision.decision != "reject" or row.seen_at <= decision.at


def currency(statements: Iterable[Statement], decisions: Iterable[Decision] = ()) -> SlotView | None:
    """Which value of one slot is current. ``statements`` are the slot's stored rows, ``decisions`` the slot's.

    - Once a person approved a value of the slot, only a person makes a value current again: the approved value holds,
      and a different value written after the approval waits (``pending``). If the approved value is no longer stored
      the slot is ``held``: nothing is current and the latest value waits.
    - Without an approval, the live row observed last is current; equal observation times go to the later write.
    - A rejected row counts for nothing.
    """
    rows = {row.id: row for row in statements}
    ordered = sorted(decisions, key=lambda item: item.at)
    last = {d.statement_id: d for d in ordered if _applies(d, rows)}
    kept = sorted((r for r in rows.values() if r.id not in last or last[r.id].decision != "reject"), key=lambda r: r.order)
    live = [row for row in kept if row.live]
    approvals = [d for d in ordered if d.decision == "approve"]
    # Only the latest approval counts: if it no longer applies, the slot waits for a person; an older approval that a
    # person replaced never comes back on its own.
    in_force = approvals[-1] if approvals and last.get(approvals[-1].statement_id) is approvals[-1] else None

    if approvals and in_force is None:
        waiting = [row for row in live if max(row.written_at, row.seen_at) > approvals[-1].at] or live
        return SlotView(None, 0.0, held=True, pending=waiting[-1]) if waiting else None
    pending = None
    if in_force is not None:
        current = rows[in_force.statement_id]
        waiting = [
            row for row in live
            if normalize(row.value) != normalize(current.value)
            and row.order > current.order
            and max(row.written_at, row.seen_at) > in_force.at
        ]
        pending = waiting[-1] if waiting else None
    elif live:
        current = live[-1]
    else:
        return None

    value = normalize(current.value)
    since, before, conflict = current.observed_at, None, None
    for row in reversed([row for row in kept if row.order < current.order]):
        if normalize(row.value) == value:
            since = row.observed_at
        elif row.live and row.observed_at == current.observed_at and in_force is None:
            conflict = conflict or row
        else:
            before = row
            break
    return SlotView(current, since, in_force is not None, before, pending, conflict)


def statement_report(view: SlotView, row: Statement) -> dict[str, Any]:
    """What a recall says about one slot of the memory that holds ``row``."""

    def brief(item: Statement | None) -> dict[str, Any] | None:
        return None if item is None else {"id": item.id, "value": item.value, "observed_at": item.observed_at}

    same = view.current is not None and normalize(row.value) == normalize(view.current.value)
    waits = view.pending is not None and normalize(row.value) == normalize(view.pending.value)
    return {
        "subject": row.subject,
        "attribute": row.attribute,
        "status": "current" if same else "pending" if waits else "superseded",
        "approved": view.approved,
        "held": view.held,
        "since": view.since,
        "current": brief(view.current),
        "before": brief(view.before),
        "pending": brief(view.pending),
        "line": statement_line(view),
    }


def entry_statements(
    entry: Any, rows: Iterable[Statement], decisions: Iterable[Decision], salt: bytes | None = None
) -> list[dict[str, Any]] | None:
    """The reports for one memory, from the rows of its slots. None: the rows do not match the entry, so say nothing.

    A slot the memory spoke about before and no longer does is reported only while a person's approval holds it: an
    approved rule must not go quiet because its memory was rewritten without it.
    """
    rows, decisions = list(rows), list(decisions)
    own = [row for row in rows if row.memory_key == entry.key]
    if {row.id for row in own if row.live} != {row.id for row in statements_of(entry, salt)}:
        return None
    reports = []
    for slot in dict.fromkeys(row.slot for row in sorted(own, key=lambda r: (r.attribute, r.slot))):
        view = currency([row for row in rows if row.slot == slot], [item for item in decisions if item.slot == slot])
        mine = max((row for row in own if row.slot == slot), key=lambda r: (r.live, r.order))
        if view is not None and (mine.live or view.approved or view.held):
            reports.append(statement_report(view, mine))
    return reports


def _date(at: float) -> str:
    day = datetime.fromtimestamp(at, tz=timezone.utc)
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _quoted(value: str) -> str:
    # Cut first: a cut after escaping could split an escape and free the closing quote.
    return '"' + _cut(_clean(value), MAX_LINE_VALUE).replace("\\", "\\\\").replace('"', '\\"') + '"'


def statement_line(view: SlotView) -> str:
    """The one line a recall shows above the memory. Values and labels are data from writers and cannot end their place.

    It starts with ``Approved:`` only for a person's approval; the label in parentheses is the server's name for the
    connection that wrote the value, cut to plain characters, so it cannot pose as either.
    """
    if view.current is None:
        line = "No approved value: the value a person approved is no longer stored."
        return line + (f" Pending change: {_quoted(view.pending.value)}, not approved." if view.pending else "")
    plain = "".join(char if char.isalnum() or char in " :_.-" else " " for char in view.current.source)
    # A connection's name is chosen by whoever registered it: it may not say "approved" in any form.
    label = _cut(_clean(re.sub(r"(?i)approv\w*", " ", plain)), MAX_LINE_LABEL)
    head = "Approved" if view.approved else "Current"
    line = f"{head}: {_quoted(view.current.value)} since {_date(view.since)}" + (f" ({label})" if label else "")
    if view.current.source_ref.startswith("transcript:") and not view.approved:
        line += " [imported, not confirmed]"
    line += "."
    if view.before is not None:
        line += f" Before: {_quoted(view.before.value)} until {_date(view.since)}."
    if view.conflicts_with is not None:
        line += f" Conflicts with {_quoted(view.conflicts_with.value)}, observed at the same time."
    if view.pending is not None:
        line += f" Pending change: {_quoted(view.pending.value)}, not approved."
    return line
