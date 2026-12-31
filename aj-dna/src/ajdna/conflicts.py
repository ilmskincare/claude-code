"""The conflict register (spec section 8.3).

Any contradiction detected at any stage is written here and attached to every
hypothesis it bears on. A hypothesis carrying an unresolved conflict may not be
emitted with verdict CONSISTENT, whatever its likelihood score.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Iterable

from .missing import render
from .types import Conflict, Verdict


class Category:
    X_CHROMOSOME = "X_CHROMOSOME_CONTRADICTION"
    FIR_IN_DISTANT_MATCH = "FIR_IN_DISTANT_MATCH"
    PLATFORM_DISAGREEMENT = "PLATFORM_DISAGREEMENT"
    STATED_RELATIONSHIP = "STATED_RELATIONSHIP_INCONSISTENT"
    DOCUMENTARY = "DOCUMENTARY_CONFLICT"
    PARENTAL_CONSANGUINITY = "PARENTAL_CONSANGUINITY"
    FILE_PAIRING = "FILE_PAIRING"
    SEGMENT_DISAGREEMENT = "SEGMENT_DISAGREES_WITH_STATED_LONGEST"
    TRIANGULATION_CONTRADICTED = "PAIR_SHARES_WINDOW_WITH_SUBJECT_BUT_NOT_EACH_OTHER"
    TOTAL_DISAGREEMENT = "TOTAL_DISAGREES_WITH_SEGMENT_SUM"
    DUPLICATE_MATCH = "DUPLICATE_MATCH_ID"
    X_ONLY = "X_ONLY_MATCH"


CATEGORIES: tuple[str, ...] = (
    Category.X_CHROMOSOME,
    Category.FIR_IN_DISTANT_MATCH,
    Category.PLATFORM_DISAGREEMENT,
    Category.STATED_RELATIONSHIP,
    Category.DOCUMENTARY,
    Category.PARENTAL_CONSANGUINITY,
    Category.FILE_PAIRING,
    Category.SEGMENT_DISAGREEMENT,
    Category.TOTAL_DISAGREEMENT,
    Category.DUPLICATE_MATCH,
    Category.X_ONLY,
)


@dataclass
class ConflictRegister:
    conflicts: list[Conflict] = field(default_factory=list)

    def add(
        self,
        category: str,
        subject: str,
        detail: str,
        *,
        stage: str,
        bears_on: Iterable[str] = (),
    ) -> Conflict:
        conflict = Conflict(
            category=category,
            subject=subject,
            detail=detail,
            stage=stage,
            bears_on=tuple(bears_on),
        )
        self.conflicts.append(conflict)
        return conflict

    def resolve(self, index: int, resolution: str) -> Conflict:
        self.conflicts[index] = replace(
            self.conflicts[index], resolved=True, resolution=resolution
        )
        return self.conflicts[index]

    def bearing_on(self, hypothesis_id: str) -> tuple[Conflict, ...]:
        """Conflicts attached to this hypothesis.

        A conflict with an empty ``bears_on`` bears on every hypothesis: a
        contradiction in the data itself is not confined to one reading of it.
        """
        return tuple(
            c
            for c in self.conflicts
            if not c.bears_on or hypothesis_id in c.bears_on
        )

    def unresolved_for(self, hypothesis_id: str) -> tuple[Conflict, ...]:
        return tuple(c for c in self.bearing_on(hypothesis_id) if not c.resolved)

    def unresolved_for_testers(
        self,
        hypothesis_id: str,
        tester_ids: Iterable[str],
        match_scoped_categories: Iterable[str],
    ) -> tuple[Conflict, ...]:
        """``unresolved_for``, with a conflict about one match confined to that match.

        A conflict registered with an empty ``bears_on`` bears on every
        hypothesis. That is right for a contradiction in the data as a whole and
        wrong for one about a single match: an orphan segment row for an id in
        no match list, or X sharing on one paternal candidate, says nothing
        about a hypothesis that names neither. A conflict whose category is in
        ``match_scoped_categories`` (report.match_scoped_conflict_categories)
        and which was not explicitly attached to a hypothesis therefore counts
        only where its subject is one of the testers the hypothesis names. One
        attached explicitly through ``bears_on`` always counts.
        """
        scoped = set(match_scoped_categories)
        named = set(tester_ids)
        out = []
        for conflict in self.unresolved_for(hypothesis_id):
            if not conflict.bears_on and conflict.category in scoped:
                subjects = {part.strip() for part in conflict.subject.split(",")}
                if not subjects & named:
                    continue
            out.append(conflict)
        return tuple(out)

    def blocks_consistent(self, hypothesis_id: str) -> bool:
        return bool(self.unresolved_for(hypothesis_id))

    def cap_verdict(self, hypothesis_id: str, verdict: Verdict) -> tuple[Verdict, str]:
        """Downgrade CONSISTENT to STRAINED where an unresolved conflict stands."""
        unresolved = self.unresolved_for(hypothesis_id)
        if verdict is Verdict.CONSISTENT and unresolved:
            categories = ", ".join(sorted({c.category for c in unresolved}))
            return (
                Verdict.STRAINED,
                f"capped from CONSISTENT: {len(unresolved)} unresolved conflict(s) "
                f"[{categories}] (spec 8.3)",
            )
        return verdict, ""

    def rows(self) -> list[dict[str, str]]:
        return [
            {
                "category": c.category,
                "subject": c.subject,
                "detail": c.detail,
                "stage": c.stage,
                "bears_on": ";".join(c.bears_on) if c.bears_on else "ALL",
                "resolved": "true" if c.resolved else "false",
                "resolution": render(c.resolution),
            }
            for c in self.conflicts
        ]

    def __len__(self) -> int:
        return len(self.conflicts)
