"""Statements: what a memory says about one attribute of one subject, and which value is current.

Nothing here reads or writes a store. Whether a value is current is worked out from the stored rows and people's
decisions each time it is asked, and is never stored, so a rollback, a forget or a purge leaves no status behind that
could be wrong.
"""

from __future__ import annotations

import hashlib
import math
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


def slot_id(subject: str, attribute: str) -> str:
    """Names a (subject, attribute) without containing either."""
    return _digest("slot_", normalize(subject), normalize(attribute))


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

    @classmethod
    def build(
        cls, *, memory_key: str, subject: str, attribute: str, value: Any, written_at: float, observed_at: Any = None,
        source: str = "", source_ref: str = "", evidence: str = "", live: bool = True,
    ) -> Statement:
        slot = slot_id(subject, attribute)
        return cls(
            id=_digest("st_", memory_key, slot, normalize(value)), slot=slot, memory_key=memory_key,
            subject=str(subject).strip(), attribute=str(attribute).strip(), value=str(value).strip(),
            observed_at=clamp_observed_at(observed_at, written_at), written_at=written_at,
            source=source, source_ref=source_ref, evidence=evidence, live=live,
        )

    @property
    def order(self) -> tuple[float, float, str]:
        return (self.observed_at, self.written_at, self.id)


#: The stored columns, in order: the two backends read and write a row as these.
STATEMENT_COLUMNS = ", ".join(field.name for field in fields(Statement))


@dataclass(frozen=True)
class Decision:
    """A person's answer about one statement. It holds no text of the memory."""

    statement_id: str
    decision: str  # "approve" | "reject"
    at: float


@dataclass(frozen=True)
class SlotView:
    current: Statement
    since: float
    approved: bool = False
    before: Statement | None = None
    pending: Statement | None = None
    conflicts_with: Statement | None = None


def currency(statements: Iterable[Statement], decisions: Iterable[Decision] = ()) -> SlotView | None:
    """Which value of one slot is current. ``statements`` are the slot's stored rows, in any order.

    - A person's approval holds until a person changes it: a newer, different value written after it waits (``pending``).
    - Without one, the live row observed last is current; equal observation times go to the later write.
    - A rejected row counts for nothing. A decision about a row that no longer exists has no effect.
    """
    rows = {row.id: row for row in statements}
    last: dict[str, Decision] = {}
    for decision in sorted(decisions, key=lambda item: item.at):
        if decision.statement_id in rows:
            last[decision.statement_id] = decision
    kept = sorted((r for r in rows.values() if r.id not in last or last[r.id].decision != "reject"), key=lambda r: r.order)
    live = [row for row in kept if row.live]
    approval = max((d for d in last.values() if d.decision == "approve"), key=lambda d: d.at, default=None)

    pending = None
    if approval is not None:
        current = rows[approval.statement_id]
        waiting = [
            row for row in live
            if normalize(row.value) != normalize(current.value) and row.order > current.order and row.written_at > approval.at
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
        elif row.live and row.observed_at == current.observed_at:
            conflict = conflict or row
        else:
            before = row
            break
    return SlotView(current, since, approval is not None, before, pending, conflict)


def _date(at: float) -> str:
    day = datetime.fromtimestamp(at, tz=timezone.utc)
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _quoted(value: str) -> str:
    # Cut first: a cut after escaping could split an escape and free the closing quote.
    return '"' + _cut(_clean(value), MAX_LINE_VALUE).replace("\\", "\\\\").replace('"', '\\"') + '"'


def statement_line(view: SlotView) -> str:
    """The one line a recall shows above the memory. Values and labels are data from callers and cannot end their place."""
    label = _cut(_clean("".join(" " if char in '"\\()[]' else char for char in view.current.source)), MAX_LINE_LABEL)
    notes = ", ".join(part for part in (label, "approved" if view.approved else "") if part)
    line = f"Current: {_quoted(view.current.value)} since {_date(view.since)}" + (f" ({notes})" if notes else "")
    if view.current.source.startswith("import:") and not view.approved:
        line += " [imported, not confirmed]"
    line += "."
    if view.before is not None:
        line += f" Before: {_quoted(view.before.value)} until {_date(view.since)}."
    if view.conflicts_with is not None:
        line += f" Conflicts with {_quoted(view.conflicts_with.value)}, observed at the same time."
    if view.pending is not None:
        line += f" Pending change: {_quoted(view.pending.value)}, not approved."
    return line
