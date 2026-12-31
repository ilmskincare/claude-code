"""Stage 2, parental phasing (spec section 4.2).

Where the subject has genotyped relatives of known parental side, the
contribution of the corresponding parent is reconstructed and the match set is
partitioned. DRUID is preferred; segment-union subtraction is the fallback.

The X filter here is a hard filter, not a weighting. For a male subject the X
chromosome is inherited only from the mother, so X sharing on a match
classified PATERNAL_CANDIDATE is a contradiction. It goes to the conflict
register; the match is not silently reclassified.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Iterable, Sequence

from .audit import AuditLog
from .conflicts import Category, ConflictRegister
from .external import run_druid
from .missing import Missing, Reason, is_missing
from .store import Dataset
from .types import Match, Segment, Side


def _union(segments: Iterable[Segment]) -> dict[int, list[tuple[int, int]]]:
    """Merge segments into a per-chromosome union of base-pair intervals."""
    by_chrom: dict[int, list[tuple[int, int]]] = {}
    for seg in segments:
        by_chrom.setdefault(seg.chromosome, []).append((seg.start_bp, seg.end_bp))
    out: dict[int, list[tuple[int, int]]] = {}
    for chrom, spans in by_chrom.items():
        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        out[chrom] = merged
    return out


def _covered_fraction(segment: Segment, union: dict[int, list[tuple[int, int]]]) -> float:
    spans = union.get(segment.chromosome, [])
    length = segment.end_bp - segment.start_bp
    if length <= 0:
        return 0.0
    covered = 0
    for start, end in spans:
        covered += max(0, min(segment.end_bp, end) - max(segment.start_bp, start))
    return covered / length


def reconstruct_parent_union(
    matches: Sequence[Match], relative_ids: Sequence[str]
) -> dict[int, list[tuple[int, int]]]:
    """Segment-union fallback: the union of segments shared with known-side relatives."""
    wanted = set(relative_ids)
    segments = [
        seg
        for match in matches
        if match.match_id in wanted
        for seg in match.segments
        if not seg.is_x
    ]
    return _union(segments)


#: What a platform's own parent-side column may say, and what it means here.
_PLATFORM_SIDE_WORDS: dict[str, Side] = {
    "paternal": Side.PATERNAL_CANDIDATE,
    "paternal side": Side.PATERNAL_CANDIDATE,
    "father": Side.PATERNAL_CANDIDATE,
    "fathers side": Side.PATERNAL_CANDIDATE,
    "father's side": Side.PATERNAL_CANDIDATE,
    "maternal": Side.MATERNAL,
    "maternal side": Side.MATERNAL,
    "mother": Side.MATERNAL,
    "mothers side": Side.MATERNAL,
    "mother's side": Side.MATERNAL,
}


def platform_parent_side(match: Match) -> Side | None:
    """The platform's own parental verdict for this match, or None.

    Only an explicitly named parent is read. Ancestry also labels sides
    "Parent 1" and "Parent 2", which carry no claim about WHICH parent, so
    they are deliberately not in the table above: mapping them would invent
    the one fact the label withholds.
    """
    raw = match.reported_parent_side
    if raw is None or is_missing(raw):
        return None
    return _PLATFORM_SIDE_WORDS.get(str(raw).strip().lower().rstrip("."))


def phase(
    dataset: Dataset,
    config,
    audit: AuditLog,
    register: ConflictRegister,
    *,
    known_side: Side,
    relative_ids: Sequence[str],
    work_dir: Path,
    subject_is_male: bool = True,
) -> Dataset:
    """Partition the match set, returning a dataset whose matches carry ``side``.

    ``known_side`` is the side the named relatives sit on. Matches covered by
    that side's reconstructed contribution are assigned to it; the remainder
    become candidates for the other side.
    """
    other_side = (
        Side.PATERNAL_CANDIDATE if known_side is Side.MATERNAL else Side.MATERNAL
    )
    method = config.str_("phasing.method")
    fallback = config.str_("phasing.fallback")
    min_fraction = config.float_("cluster.min_overlap_fraction")
    accept_platform = config.bool_("phasing.accept_platform_parent_side")
    audit.threshold(
        "phasing.min_overlap_fraction", min_fraction, stage="phasing", applied_to="segment coverage"
    )

    used_method = method
    if method == "druid":
        outcome = run_druid(relative_ids, work_dir / "segments.tsv", config, work_dir)
        if isinstance(outcome, Missing):
            audit.external("druid", status="UNAVAILABLE", detail=outcome.detail)
            used_method = fallback
        else:  # pragma: no cover - requires DRUID installed
            audit.external("druid", status="RAN", detail=str(outcome))
    if used_method != "druid":
        audit.record(
            "phasing_method",
            requested=method,
            used=used_method,
            note=(
                "DRUID reconstructs the IBD profile of an ungenotyped ancestor and is "
                "preferred; segment-union subtraction is the spec 4.2 fallback, not a "
                "reimplementation of it"
            ),
        )

    union = reconstruct_parent_union(dataset.matches, relative_ids)
    audit.record(
        "phasing_reconstruction",
        method=used_method,
        relatives=list(relative_ids),
        chromosomes=sorted(union),
        spans=sum(len(v) for v in union.values()),
    )

    relatives = set(relative_ids)
    phased: list[Match] = []
    counts = {Side.MATERNAL: 0, Side.PATERNAL_CANDIDATE: 0, Side.UNASSIGNED: 0}

    for match in dataset.matches:
        reported = platform_parent_side(match) if accept_platform else None
        if match.match_id in relatives:
            side = known_side
        elif not match.segments:
            # No coordinates to subtract. If the platform phased this match
            # itself, take its verdict rather than discarding the match: a
            # match that reaches no pool is scored by nothing at all.
            if reported is not None:
                side = reported
                audit.record(
                    "phasing_assignment",
                    match_id=match.match_id,
                    side=side.value,
                    source="platform",
                    platform=match.platform.value,
                    reported=str(match.reported_parent_side),
                    note=(
                        "no segment data; side taken from the platform's own "
                        "parental phasing, not computed here (spec 11)"
                    ),
                )
            else:
                side = Side.UNASSIGNED
                audit.record(
                    "phasing_unassigned",
                    match_id=match.match_id,
                    reason=(
                        "no segment-level data, so coordinate subtraction cannot be "
                        "applied, and no platform parent-side was supplied"
                    ),
                )
        elif not union:
            # Nothing was reconstructed to subtract: no relatives were supplied, or
            # the ones that were carry no segments. _covered_fraction is then 0 for
            # every segment, 0 is below min_overlap_fraction, and the match would
            # fall through and be declared the OTHER side - a side asserted from no
            # evidence at all. Carrying segment data says nothing about which parent
            # a match comes through (spec 3.3: absence is not a measurement).
            if reported is not None:
                side = reported
                audit.record(
                    "phasing_assignment", match_id=match.match_id, side=side.value,
                    source="platform",
                    note="nothing to subtract against; side taken from the platform",
                )
            else:
                side = Side.UNASSIGNED
                audit.record(
                    "phasing_unassigned", match_id=match.match_id,
                    reason=(
                        "no parental contribution was reconstructed, so coordinate "
                        "subtraction establishes nothing; a side is NOT imputed from "
                        "the mere presence of segment data"
                    ),
                )
        else:
            autosomal = [s for s in match.segments if not s.is_x]
            if not autosomal:
                side = Side.UNASSIGNED
                audit.record(
                    "phasing_unassigned",
                    match_id=match.match_id,
                    reason=(
                        "only X-chromosome segments were supplied for this match; X "
                        "sharing is not autosomal sharing and no side is derived from it"
                    ),
                )
            else:
                weighted = sum(
                    s.cm * _covered_fraction(s, union) for s in autosomal
                ) / sum(s.cm for s in autosomal)
                side = known_side if weighted >= min_fraction else other_side
                audit.record(
                    "phasing_assignment",
                    match_id=match.match_id,
                    covered_fraction=round(weighted, 4),
                    side=side.value,
                    source="coordinate_subtraction",
                )
                # Both determinations exist and disagree. The engine's own
                # stands, because it was computed from the segments in hand,
                # but the disagreement is recorded rather than resolved away.
                if reported is not None and reported is not side:
                    register.add(
                        Category.PLATFORM_DISAGREEMENT,
                        match.match_id,
                        (
                            f"{match.platform.value} phased this match "
                            f"{reported.value}; segment subtraction against "
                            f"{len(relatives)} known relative(s) puts it "
                            f"{side.value} at covered fraction "
                            f"{weighted:.4f}. The engine's own determination "
                            f"is kept and the match is NOT reclassified."
                        ),
                        stage="phasing",
                    )
        counts[side] = counts.get(side, 0) + 1
        phased.append(replace(match, side=side))

    phased = _apply_x_filter(
        phased, config, audit, register, subject_is_male=subject_is_male
    )

    dataset.matches = phased
    dataset.meta["phasing"] = {
        "method_requested": method,
        "method_used": used_method,
        "known_side": known_side.value,
        "relatives": list(relative_ids),
        "counts": {k.value: v for k, v in counts.items()},
    }
    audit.stage("phasing", inputs=dataset.meta["phasing"], outputs=len(phased))
    return dataset


def _apply_x_filter(
    matches: Sequence[Match],
    config,
    audit: AuditLog,
    register: ConflictRegister,
    *,
    subject_is_male: bool,
) -> list[Match]:
    if not subject_is_male:
        audit.record(
            "x_filter",
            status="NOT_APPLICABLE",
            detail="the X filter as specified applies to a male subject (spec 4.2)",
        )
        return list(matches)
    if not config.bool_("phasing.x_on_paternal_is_conflict"):
        audit.record("x_filter", status="DISABLED", detail="phasing.x_on_paternal_is_conflict is false")
        return list(matches)

    tolerance = config.float_("phasing.x_cm_tolerance")
    audit.threshold("phasing.x_cm_tolerance", tolerance, stage="phasing", applied_to="X sharing")
    out = []
    for match in matches:
        if match.side is Side.PATERNAL_CANDIDATE and not is_missing(match.x_cm):
            if float(match.x_cm) > tolerance:
                register.add(
                    Category.X_CHROMOSOME,
                    match.match_id,
                    (
                        f"x_cm {float(match.x_cm):g} on a match classified "
                        f"PATERNAL_CANDIDATE. For a male subject the X descends only "
                        f"from the mother, so this is a contradiction, not a weak "
                        f"signal. The match is NOT reclassified here (spec 4.2)."
                    ),
                    stage="phasing",
                )
                audit.rejection(
                    match.match_id,
                    reason="X_CHROMOSOME_CONTRADICTION",
                    path_model="paternal classification with non-zero X sharing",
                    stage="phasing",
                )
        out.append(match)
    return out


def paternal_pool(dataset: Dataset) -> list[Match]:
    """The set all downstream scoring operates on (spec 4.2 output)."""
    return [m for m in dataset.matches if m.side is Side.PATERNAL_CANDIDATE]
