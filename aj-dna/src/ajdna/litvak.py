"""The Litvak and Prussian-Lithuanian records module (spec section 10).

The Tilsit-Ragnit-Pillkallen-Memel corridor is Lithuania Minor, and its Jewish
communities are late-forming and small, so origin searching must cross the
administrative border into the Russian Empire. The module searches German AND
Russian-Empire record systems for the same family and reconciles the results.

Because the engine makes no network calls at run time (spec 12.4), this module
tracks and reconciles search STATE rather than querying an archive. A search
log supplied by the researcher records what was searched and what was found;
everything else stands at NOT DONE until it is. The distinction between NOT
AVAILABLE, NOT DONE and NO RESULT is the point of the module, not a detail of
its reporting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

from .audit import AuditLog
from .missing import Missing, Reason


class SearchState(str, Enum):
    NOT_DONE = "NOT DONE"            # not searched
    NOT_AVAILABLE = "NOT AVAILABLE"  # the record set does not survive
    NO_RESULT = "NO RESULT"          # searched, nothing found
    RESULT = "RESULT"                # searched, something found


@dataclass(frozen=True)
class RecordSystem:
    system_id: str
    label: str
    jurisdiction: str
    jurisdiction_label: str
    coverage: str
    surnames_from: int | Missing
    caveat: str | Missing
    print_caveat_on_null_result: bool
    note: str | Missing


@dataclass(frozen=True)
class SearchEntry:
    surname: str
    place: str
    system_id: str
    state: SearchState
    detail: str | Missing
    citation: str | Missing


@dataclass(frozen=True)
class OriginHypothesis:
    origin_id: str
    origin: str
    jurisdiction: str
    evidence_for: tuple[str, ...]
    evidence_against: tuple[str, ...]
    state: str

    def as_text(self) -> str:
        lines = [f"{self.origin_id}: {self.origin} ({self.jurisdiction}) [{self.state}]"]
        for item in self.evidence_for:
            lines.append(f"  for:     {item}")
        for item in self.evidence_against:
            lines.append(f"  against: {item}")
        return "\n".join(lines)


@dataclass
class LitvakModule:
    registry: dict[str, Any]
    systems: dict[str, RecordSystem]
    config: Any

    @classmethod
    def load(cls, config) -> "LitvakModule":
        raw = yaml.safe_load(
            config.reference_file("litvak_record_systems").read_text(encoding="utf-8")
        )
        systems: dict[str, RecordSystem] = {}
        for jurisdiction, block in raw["jurisdictions"].items():
            for entry in block["systems"]:
                systems[entry["id"]] = RecordSystem(
                    system_id=entry["id"],
                    label=entry["label"],
                    jurisdiction=jurisdiction,
                    jurisdiction_label=block["label"],
                    coverage=entry.get("coverage", "BLANK"),
                    surnames_from=entry.get("surnames_from")
                    or Missing(Reason.NOT_SUPPLIED, detail="no surname-adoption date for this system"),
                    caveat=entry.get("caveat")
                    or Missing(Reason.NOT_SUPPLIED, detail="no caveat recorded"),
                    print_caveat_on_null_result=bool(entry.get("print_caveat_on_null_result", False)),
                    note=entry.get("note") or Missing(Reason.NOT_SUPPLIED, detail="no note"),
                )
        return cls(registry=raw, systems=systems, config=config)

    # ---------------------------------------------------------------- search

    def required_systems(self) -> tuple[RecordSystem, ...]:
        wanted = set(self.config.get("litvak.search_jurisdictions"))
        return tuple(s for s in self.systems.values() if s.jurisdiction in wanted)

    def plan(self, surnames: Sequence[str], places: Sequence[str]) -> list[SearchEntry]:
        """Every surname-and-place pair against every required record system.

        Everything starts at NOT DONE. A system that is known not to survive for
        a place is marked NOT AVAILABLE by the search log, not by this planner,
        which has no way to know and will not guess.
        """
        return [
            SearchEntry(
                surname=surname,
                place=place,
                system_id=system.system_id,
                state=SearchState.NOT_DONE,
                detail=Missing(Reason.NOT_DONE, detail="not searched"),
                citation=Missing(Reason.NOT_DONE, detail="not searched"),
            )
            for surname in surnames
            for place in places
            for system in self.required_systems()
        ]

    def apply_log(
        self, plan: Sequence[SearchEntry], log_path: Path | None, audit: AuditLog
    ) -> list[SearchEntry]:
        if log_path is None or not log_path.is_file():
            audit.record(
                "litvak_search_log",
                status="ABSENT",
                detail=(
                    "no search log supplied, so every record system stands at NOT DONE. "
                    "NOT DONE is not NO RESULT and is not NOT AVAILABLE."
                ),
            )
            return list(plan)
        raw = yaml.safe_load(log_path.read_text(encoding="utf-8")) or {}
        index: dict[tuple[str, str, str], dict[str, Any]] = {}
        for entry in raw.get("searches", ()):
            key = (
                str(entry["surname"]).strip().lower(),
                str(entry["place"]).strip().lower(),
                str(entry["system_id"]).strip(),
            )
            index[key] = entry
        out: list[SearchEntry] = []
        for item in plan:
            key = (item.surname.strip().lower(), item.place.strip().lower(), item.system_id)
            record = index.get(key)
            if record is None:
                out.append(item)
                continue
            state = SearchState(str(record["state"]).strip().upper().replace("_", " "))
            out.append(
                SearchEntry(
                    surname=item.surname,
                    place=item.place,
                    system_id=item.system_id,
                    state=state,
                    detail=record.get("detail")
                    or Missing(Reason.NOT_SUPPLIED, detail="no detail recorded"),
                    citation=record.get("citation")
                    or Missing(Reason.NOT_SUPPLIED, detail="no citation recorded"),
                )
            )
        audit.record(
            "litvak_search_log",
            status="APPLIED",
            file=str(log_path),
            entries=len(index),
            states={s.value: sum(1 for e in out if e.state is s) for s in SearchState},
        )
        return out

    # ------------------------------------------------------------ assertions

    def assert_both_sides(self, entries: Sequence[SearchEntry], audit: AuditLog) -> list[str]:
        """Spec 10.3: the border is permeable for persons, not for record systems.

        A family searched on only one side of it has not been searched.
        """
        if not self.config.bool_("litvak.require_both_sides"):
            return []
        by_family: dict[tuple[str, str], set[str]] = {}
        for entry in entries:
            if entry.state in (SearchState.RESULT, SearchState.NO_RESULT):
                by_family.setdefault((entry.surname, entry.place), set()).add(
                    self.systems[entry.system_id].jurisdiction
                )
        wanted = set(self.config.get("litvak.search_jurisdictions"))
        gaps: list[str] = []
        for (surname, place), seen in sorted(by_family.items()):
            missing = wanted - seen
            if missing:
                gap = (
                    f"{surname} of {place}: searched in {sorted(seen)} but not in "
                    f"{sorted(missing)}. Memel vital records routinely reference towns "
                    f"in the Lithuanian interior, so a one-sided search is incomplete "
                    f"(spec 10.3)."
                )
                gaps.append(gap)
                audit.record("litvak_one_sided_search", surname=surname, place=place, missing=sorted(missing))
        return gaps

    def null_result_caveats(self, entries: Sequence[SearchEntry]) -> list[str]:
        """Caveats that must be printed on any null result (spec 10.2)."""
        out: list[str] = []
        if not self.config.bool_("litvak.print_revision_list_caveat_on_null"):
            return out
        for entry in entries:
            if entry.state is not SearchState.NO_RESULT:
                continue
            system = self.systems[entry.system_id]
            if system.print_caveat_on_null_result and not isinstance(system.caveat, Missing):
                out.append(
                    f"{entry.surname} of {entry.place}, {system.label}: NO RESULT. "
                    f"{' '.join(str(system.caveat).split())}"
                )
        return out

    def surname_era_warnings(self, entries: Sequence[SearchEntry]) -> list[str]:
        """Spec 10.4: pre-1816 Russian Empire records are patronymic.

        A surname search against a record set that predates surname adoption
        will return nothing whatever the family did, so the null is
        uninformative and is labelled rather than reported as absence.
        """
        out: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            system = self.systems[entry.system_id]
            if isinstance(system.surnames_from, Missing) or system.system_id in seen:
                continue
            seen.add(system.system_id)
            out.append(
                f"{system.label}: surnames appear only from {int(system.surnames_from)}. "
                f"Earlier lists are largely patronymic, so a surname search against them "
                f"is uninformative; index the patronymic form as a searchable identifier "
                f"in its own right (spec 10.4)."
            )
        return out

    # ------------------------------------------------------- counter-evidence

    def counter_evidence(self) -> dict[str, Any]:
        """The Tilsit citizenship sample, carried alongside and never suppressed."""
        return dict(self.registry["tilsit_citizenship_sample"])

    def counter_evidence_text(self) -> str:
        sample = self.counter_evidence()
        sizes = self.registry["community_size_tilsit"]
        return "\n".join(
            [
                "COUNTER-EVIDENCE, carried alongside and not suppressed:",
                f"  Of {sample['applicants']} Jews applying for Tilsit citizenship "
                f"{sample['period']}, {sample['already_tilsit_born']} were already "
                f"Tilsit-born, {sample['from_west_prussia']} came from West Prussia, "
                f"{sample['from_markisch_friedland']} from Markisch Friedland, and only "
                f"{sample['from_non_german_regions']} ({sample['non_german_share']:.1%}) "
                f"from non-German regions.",
                f"  {' '.join(str(sample['conclusion']).split())}",
                f"  SCOPE LIMIT: {' '.join(str(sample['scope_limit']).split())}",
                "  Community size at Tilsit: "
                + ", ".join(f"{row['jews']} Jews in {row['year']}" for row in sizes)
                + ".",
            ]
        )

    # ------------------------------------------------------------ hypotheses

    def origin_hypotheses(
        self, entries: Sequence[SearchEntry], audit: AuditLog
    ) -> list[OriginHypothesis]:
        """An origin hypothesis SET with evidence for each, not a single origin."""
        results = [e for e in entries if e.state is SearchState.RESULT]
        hypotheses: list[OriginHypothesis] = []
        counter = self.counter_evidence()

        by_jurisdiction: dict[str, list[SearchEntry]] = {}
        for entry in results:
            by_jurisdiction.setdefault(self.systems[entry.system_id].jurisdiction, []).append(entry)

        index = 0
        for jurisdiction, found in sorted(by_jurisdiction.items()):
            index += 1
            label = self.systems[found[0].system_id].jurisdiction_label
            against: list[str] = []
            if jurisdiction == "russian_empire_lithuania":
                against.append(
                    f"only {counter['from_non_german_regions']} of {counter['applicants']} "
                    f"Tilsit citizenship applicants {counter['period']} came from "
                    f"non-German regions ({counter['non_german_share']:.1%})"
                )
            if jurisdiction == "german_east_prussian":
                against.append(
                    "a community of 13 Jews in 1811 rising to 780 by 1895 is built by "
                    "in-migration, so a German-side record does not by itself establish "
                    "German-side origin"
                )
            hypotheses.append(
                OriginHypothesis(
                    origin_id=f"O{index:02d}",
                    origin=label,
                    jurisdiction=jurisdiction,
                    evidence_for=tuple(
                        f"{self.systems[e.system_id].label}: {e.surname} of {e.place}"
                        f"{'' if isinstance(e.detail, Missing) else ' - ' + str(e.detail)}"
                        for e in found
                    ),
                    evidence_against=tuple(against),
                    state="SUPPORTED_BY_RECORD",
                )
            )

        if not hypotheses:
            hypotheses.append(
                OriginHypothesis(
                    origin_id="O00",
                    origin="BLANK",
                    jurisdiction="BLANK",
                    evidence_for=(),
                    evidence_against=(
                        "no record system has returned a result; this is NOT DONE or "
                        "NO RESULT, not evidence of an origin elsewhere",
                    ),
                    state="NOT_ESTABLISHED",
                )
            )
        audit.record(
            "litvak_origin_hypotheses",
            count=len(hypotheses),
            states=[h.state for h in hypotheses],
            note="an origin hypothesis set is emitted, never a single origin (spec 10.3)",
        )
        return hypotheses

    # ---------------------------------------------------------------- report

    def report(
        self,
        entries: Sequence[SearchEntry],
        hypotheses: Sequence[OriginHypothesis],
        gaps: Sequence[str],
        audit: AuditLog,
    ) -> str:
        region = self.registry["region_definition"]["lithuania_minor"]
        lines = [
            "# Litvak and Prussian-Lithuanian records report",
            "",
            f"Region: Lithuania Minor, also called {region['also_called']}. "
            f"{region['description']} Capital: {region['capital']}. "
            f"Districts: {', '.join(region['districts'])}.",
            "",
            "State vocabulary: NOT AVAILABLE means the record set does not survive. "
            "NOT DONE means it was not searched. NO RESULT means it was searched and "
            "nothing was found. The three are not interchangeable.",
            "",
            "## Record systems by surname and place",
            "",
            "| Surname | Place | Record system | Jurisdiction | Coverage | State | Detail |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for entry in entries:
            system = self.systems[entry.system_id]
            detail = "BLANK" if isinstance(entry.detail, Missing) else str(entry.detail)
            lines.append(
                f"| {entry.surname} | {entry.place} | {system.label} | "
                f"{system.jurisdiction_label} | {system.coverage} | {entry.state.value} | "
                f"{detail} |"
            )

        lines += ["", "## Caveats on null results", ""]
        caveats = self.null_result_caveats(entries)
        lines += [f"- {c}" for c in caveats] if caveats else ["- None: no null result to caveat."]

        lines += ["", "## Naming-convention warnings", ""]
        lines += [f"- {w}" for w in self.surname_era_warnings(entries)]

        lines += ["", "## Cross-border reconciliation", ""]
        lines += [f"- {g}" for g in gaps] if gaps else [
            "- Every family with a searched record system was searched on both sides of "
            "the border."
        ]

        lines += ["", "## Counter-evidence", "", "```", self.counter_evidence_text(), "```"]

        lines += ["", "## Origin hypothesis set", ""]
        for hypothesis in hypotheses:
            lines += ["```", hypothesis.as_text(), "```", ""]

        lines += ["## Aggregated access and repositories", ""]
        for item in self.registry["aggregated_access"]:
            records = item.get("records")
            lines.append(
                f"- {item['label']}: {records:,} records"
                if isinstance(records, int)
                else f"- {item['label']}"
            )
        for repo in self.registry["repositories"]:
            lines.append(f"- {repo['label']} ({repo['inventories']})")
        audit.record("litvak_report", entries=len(entries), hypotheses=len(hypotheses))
        return "\n".join(lines) + "\n"
