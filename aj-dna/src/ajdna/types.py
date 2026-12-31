"""Core entities (spec section 3).

Identity metadata is deliberately absent from every type that reaches scoring.
``Match`` carries no name, surname, place or tree content; those live in
``IdentityRecord``, which is joined only at annotation (spec 1.2, 9.1).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum
from pathlib import Path

from .missing import BLANK, Missing, Reason, is_missing


class Platform(str, Enum):
    ANCESTRY = "ANCESTRY"
    MYHERITAGE = "MYHERITAGE"
    FTDNA = "FTDNA"
    GEDMATCH_UPLOAD = "GEDMATCH_UPLOAD"
    TWENTYTHREEANDME = "23ANDME"


class Side(str, Enum):
    MATERNAL = "MATERNAL"
    PATERNAL_CANDIDATE = "PATERNAL_CANDIDATE"
    UNASSIGNED = "UNASSIGNED"


class Band(str, Enum):
    RELIABLE = "RELIABLE"
    DEGRADED = "DEGRADED"
    NOISE = "NOISE"


class Verdict(str, Enum):
    CONSISTENT = "CONSISTENT"
    STRAINED = "STRAINED"
    EXCLUDED = "EXCLUDED"


class ClusterStatus(str, Enum):
    PROVISIONAL = "PROVISIONAL"
    # Every pair in the group has been shown to share the group's window with
    # EACH OTHER, not merely with the subject. That is the difference between a
    # co-location and a triangulation, and it is a stronger claim than
    # PROVISIONAL without being the claim CONFIRMED makes (spec 4.5).
    TRIANGULATED = "TRIANGULATED"
    CONFIRMED = "CONFIRMED"


class Sex(str, Enum):
    M = "M"
    F = "F"


@dataclass(frozen=True)
class Provenance:
    source_file: Path
    read_date: date
    platform: Platform
    parse_method: str
    notes: str | None = None

    def as_field(self) -> str:
        parts = [
            self.source_file.name,
            self.read_date.isoformat(),
            self.platform.value,
            self.parse_method,
        ]
        if self.notes:
            parts.append(self.notes)
        return "|".join(parts)


@dataclass(frozen=True)
class Kit:
    kit_id: str
    platform: Platform
    chip: str | None
    subject_ref: str
    uploaded_from: Platform | None
    source_file: Path
    read_date: date


@dataclass(frozen=True)
class Segment:
    chromosome: int          # 1-22 autosomal; 23 retained for the X filter
    start_bp: int
    end_bp: int
    cm: float
    snp_count: int | Missing | None = None
    is_fir: bool = False
    # Whether the file this row came from reports fully identical regions at all.
    # False means ``is_fir`` is not a measurement: the export has no such column,
    # so "not FIR" was never stated (spec 3.3).
    fir_reported: bool = True

    @property
    def is_x(self) -> bool:
        return self.chromosome == 23

    def overlaps(self, other: "Segment") -> bool:
        return (
            self.chromosome == other.chromosome
            and self.start_bp < other.end_bp
            and other.start_bp < self.end_bp
        )

    def overlap_bp(self, other: "Segment") -> int:
        if not self.overlaps(other):
            return 0
        return min(self.end_bp, other.end_bp) - max(self.start_bp, other.start_bp)


@dataclass(frozen=True)
class CrossMatch:
    """A segment shared by TWO MATCHES, neither of them the subject.

    Match.segments holds only subject-to-match segments, so on its own the
    engine can find groups whose members all overlap the SUBJECT in one window
    and call them candidates - but it can never confirm one. A triangulation
    needs three legs: subject-A, subject-B and A-B. This is the third leg.

    Without it a group of people who each match the subject on the same stretch
    is indistinguishable from a group who match the subject there on DIFFERENT
    parental copies, which is not a triangulation at all.
    """

    match_a: str
    match_b: str
    segment: Segment

    @property
    def pair(self) -> frozenset[str]:
        """Unordered, so A-B and B-A are the same leg."""
        return frozenset({self.match_a, self.match_b})


@dataclass(frozen=True)
class Match:
    """A match as read from a source file, with no identity metadata.

    ``total_cm_unweighted`` is populated only where the platform supplies it
    (Ancestry). Elsewhere it is ``Missing(PLATFORM_LACKS_FIELD)``, never zero.

    ``reported_parent_side`` is the platform's OWN parental-phasing verdict,
    where it publishes one (Ancestry SideView). It is a genetic determination
    made upstream, not identity metadata, so spec 1.2 does not bar it; but it
    is someone else's result, so it is carried verbatim and never merged into
    a field the engine computes for itself (spec 11).
    """

    match_id: str
    kit_id: str
    total_cm: float
    platform: Platform
    provenance: Provenance
    total_cm_unweighted: float | Missing | None = None
    segment_count: int | Missing | None = None
    longest_segment_cm: float | Missing | None = None
    x_cm: float | Missing | None = None
    segments: tuple[Segment, ...] = ()
    stated_relationship: str | Missing | None = None
    reported_parent_side: str | Missing | None = None

    # Derived (spec 3.2). Computed by the filter stage, never ingested.
    mean_segment_cm: float | Missing | None = None
    endogamy_signature: bool | Missing | None = None
    side: Side = Side.UNASSIGNED
    confidence_band: Band | Missing | None = None
    fir_count: int | Missing | None = None
    fir_total_cm: float | Missing | None = None
    total_cm_used: str | Missing | None = None   # which total the engine used

    def with_derived(self, **kwargs) -> "Match":
        return replace(self, **kwargs)

    @property
    def autosomal_segments(self) -> tuple[Segment, ...]:
        return tuple(s for s in self.segments if not s.is_x)


@dataclass(frozen=True)
class IdentityRecord:
    """Identity metadata. Joined at annotation only; never reaches scoring."""

    match_id: str
    display_name: str | None = None
    surnames: tuple[str, ...] = ()
    places: tuple[str, ...] = ()
    tree_url: str | None = None
    notes: str | None = None


@dataclass(frozen=True)
class YSTRMatch:
    """A Y-STR match. ``distances`` maps marker level to genetic distance.

    A level the man was tested at but fell outside the threshold for is
    ``Missing(OUTSIDE_THRESHOLD)`` (vendor ``x``); a level not tested is
    ``Missing(NOT_TESTED)`` (vendor ``-``). The two are not interchangeable.
    """

    match_id: str
    distances: dict[int, int | Missing]
    terminal_haplogroup: str | Missing | None = None
    provenance: Provenance | None = None


@dataclass(frozen=True)
class PrivateVariant:
    """One Y variant carried by the subject and not yet named on the haplotree.

    Private only in the sense that no one else who has tested shares it yet. A
    variant can stop being private the moment a relative tests, which is why the
    count is read as a measure of how well the branch is covered, never as a
    property of the man.
    """

    position: int
    ancestral: str
    derived: str


@dataclass(frozen=True)
class BigYMatch:
    match_id: str
    shared_variants: int | Missing | None = None
    non_matching_variants: int | Missing | None = None
    terminal_haplogroup: str | Missing | None = None
    provenance: Provenance | None = None


@dataclass(frozen=True)
class Individual:
    """A GEDCOM individual, pedigree side only."""

    xref: str
    sex: Sex | Missing | None = None
    father: str | None = None
    mother: str | None = None
    # Identity metadata, kept separate from the structure used for scoring.
    identity: IdentityRecord | None = None


@dataclass(frozen=True)
class Conflict:
    """An entry in the conflict register (spec 8.3)."""

    category: str
    subject: str                 # match_id, kit_id or hypothesis_id
    detail: str
    stage: str
    bears_on: tuple[str, ...] = ()   # hypothesis ids, empty meaning all
    resolved: bool = False
    resolution: str | Missing | None = None


def platform_of(raw: str) -> Platform:
    key = raw.strip().upper().replace("-", "").replace(" ", "")
    if key in ("23ANDME", "TWENTYTHREEANDME"):
        return Platform.TWENTYTHREEANDME
    try:
        return Platform(key)
    except ValueError as exc:
        raise ValueError(f"unknown platform {raw!r}") from exc
