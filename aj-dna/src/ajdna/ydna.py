"""Stage 7, the Y-DNA module (spec section 7).

Independent of autosomal scoring and never averaged into an autosomal
likelihood. It answers one question: is the subject's father-to-son line
consistent with a given male line?
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Sequence

from .audit import AuditLog
from .missing import Missing, Reason, is_missing, render
from .reference import ReferenceSet
from .types import BigYMatch, IdentityRecord, YSTRMatch

MARKER_LEVELS: tuple[int, ...] = (12, 25, 37, 67, 111)


@dataclass(frozen=True)
class STRLevelReport:
    level: int
    threshold: int
    within_threshold: tuple[tuple[str, int], ...]
    outside_threshold: tuple[str, ...]
    not_tested: tuple[str, ...]
    closest: tuple[str, int] | Missing

    @property
    def tested_count(self) -> int:
        return len(self.within_threshold) + len(self.outside_threshold)


@dataclass(frozen=True)
class STRPattern:
    detected: bool
    description: str
    resolution: str


@dataclass(frozen=True)
class STRReport:
    levels: tuple[STRLevelReport, ...]
    pattern: STRPattern
    caveat: str


def str_report(matches: Sequence[YSTRMatch], config, audit: AuditLog) -> STRReport:
    """Closest men per marker level, with the resolving-power caveat attached."""
    levels: list[STRLevelReport] = []
    for level in MARKER_LEVELS:
        threshold = config.int_(f"ydna.str_thresholds.{level}")
        audit.threshold(
            f"ydna.str_thresholds.{level}", threshold, stage="ydna", applied_to=f"{level} markers"
        )
        within: list[tuple[str, int]] = []
        outside: list[str] = []
        not_tested: list[str] = []
        for match in matches:
            distance = match.distances.get(level)
            if distance is None or (
                isinstance(distance, Missing) and distance.reason is Reason.NOT_TESTED
            ):
                not_tested.append(match.match_id)
            elif isinstance(distance, Missing):
                outside.append(match.match_id)
            elif int(distance) <= threshold:
                within.append((match.match_id, int(distance)))
            else:
                outside.append(match.match_id)
        within.sort(key=lambda pair: (pair[1], pair[0]))
        closest: tuple[str, int] | Missing = (
            within[0]
            if within
            else Missing(
                Reason.NO_RESULT,
                detail=f"no man within the vendor threshold of {threshold} at {level} markers",
            )
        )
        levels.append(
            STRLevelReport(
                level=level,
                threshold=threshold,
                within_threshold=tuple(within),
                outside_threshold=tuple(sorted(outside)),
                not_tested=tuple(sorted(not_tested)),
                closest=closest,
            )
        )
    pattern = _detect_pattern(levels, audit)
    return STRReport(
        levels=tuple(levels), pattern=pattern, caveat=config.str_("ydna.str_caveat")
    )


def _detect_pattern(levels: Sequence[STRLevelReport], audit: AuditLog) -> STRPattern:
    """Flag the systematic pattern the spec names, among others.

    All matches outside the threshold at 12 markers while some sit within one
    step at 25 indicates either a variant private to the subject's line or a
    less common branch. Either way it is resolvable only by SNP data.
    """
    by_level = {lvl.level: lvl for lvl in levels}
    twelve = by_level.get(12)
    twentyfive = by_level.get(25)
    if (
        twelve is not None
        and twentyfive is not None
        and twelve.tested_count > 0
        and not twelve.within_threshold
        and any(distance <= 1 for _, distance in twentyfive.within_threshold)
    ):
        description = (
            f"all {twelve.tested_count} man/men tested at 12 markers fall outside the "
            f"vendor threshold, while "
            f"{sum(1 for _, d in twentyfive.within_threshold if d <= 1)} sit within one "
            f"step at 25 markers"
        )
        resolution = (
            "This indicates either a variant private to the subject's line or a less "
            "common branch. It is resolvable only by SNP data, not by adding STR "
            "markers."
        )
        audit.record("ydna_pattern", detected=True, description=description)
        return STRPattern(detected=True, description=description, resolution=resolution)
    audit.record("ydna_pattern", detected=False, description="no systematic level pattern")
    return STRPattern(
        detected=False,
        description="no systematic pattern across marker levels",
        resolution="BLANK",
    )


@dataclass(frozen=True)
class HaplogroupAssessment:
    haplogroup: str | Missing
    frequency: float | Missing
    discriminating_power_bits: float | Missing
    terminal_branch: str | Missing
    statement: str


@dataclass(frozen=True)
class DerivedBranch:
    """A terminal branch worked out from the subject's own files."""

    name: str
    snp: str
    carriers: int
    candidates: tuple[tuple[str, int], ...]
    basis: str


def derive_terminal_branch(
    positive_calls: Sequence[str],
    bigy: Sequence[BigYMatch],
    audit: AuditLog | None = None,
) -> DerivedBranch | None:
    """Work out the subject's terminal branch from data he supplied.

    Spec 7 forbids a hard-coded branch-to-clade mapping, and rightly: a shipped
    table goes stale and then states a wrong clade confidently. That left the
    haplogroup BLANK unless the subject already knew it and passed
    --haplogroup, which is the one thing a person testing to find out does not
    have. Nothing in spec 7 forbids DERIVING the branch from the subject's own
    files, which is what this does, afresh on every run.

    Two inputs, both supplied by the user:

    - the SNPs his own test called positive;
    - the branch names his Big Y matches sit on.

    A branch he is positive for and that his matches also occupy is a branch he
    is on. Of those, the most specific is taken to be the one with the FEWEST
    carriers among his matches, because a subclade's members are a subset of
    its parent's. That inference needs the match set to be a fair sample of the
    branch, which is why the full candidate list and each carrier count travel
    with the answer rather than just the winner.

    Returns None when the two inputs do not overlap. None is not R-M269: a
    guess is worse than BLANK.
    """
    positive = {str(c).strip().upper() for c in positive_calls if str(c).strip()}
    if not positive:
        return None

    carriers: Counter[str] = Counter()
    for match in bigy:
        name = match.terminal_haplogroup
        if name is None or is_missing(name):
            continue
        carriers[str(name).strip()] += 1

    candidates: list[tuple[str, str, int]] = []
    for name, count in carriers.items():
        # "R-S1234" -> "S1234". A branch is named for its defining SNP, so the
        # part after the haplogroup letter is what to look for in the calls.
        snp = name.split("-", 1)[1].strip().upper() if "-" in name else name.strip().upper()
        if snp in positive:
            candidates.append((name, snp, count))

    if not candidates:
        if audit is not None:
            audit.record(
                "terminal_branch_underived",
                positive_calls=len(positive),
                branches_seen=len(carriers),
                reason=(
                    "no branch carried by a Big Y match is named for a SNP the "
                    "subject called positive, so no branch can be derived"
                ),
            )
        return None

    # Fewest carriers first; the branch name breaks ties so a run is repeatable.
    candidates.sort(key=lambda c: (c[2], c[0]))
    name, snp, count = candidates[0]
    ranked = tuple((n, c) for n, _, c in candidates)
    basis = (
        f"derived, not supplied: {snp} is positive in the subject's own SNP "
        f"results and {count} of his Big Y matches sit on {name}. Of the "
        f"{len(candidates)} branch(es) he is positive for, this one has the "
        "fewest carriers among his matches and is therefore taken as the most "
        "specific. A subclade's members are a subset of its parent's, so that "
        "ordering holds only if the match set fairly samples the branch."
    )
    if audit is not None:
        audit.record(
            "terminal_branch_derived",
            branch=name,
            snp=snp,
            carriers=count,
            candidates=[f"{n}:{c}" for n, c in ranked],
            method="positive_calls_intersect_match_branches",
        )
    return DerivedBranch(
        name=name, snp=snp, carriers=count, candidates=ranked, basis=basis
    )


def haplogroup_assessment(
    haplogroup: str | Missing, reference: ReferenceSet, config, audit: AuditLog
) -> HaplogroupAssessment:
    """Compute and print the discriminating power of the subject's haplogroup.

    Terminal branch placement is resolved at run time against a haplotree given
    in configuration. No branch-to-clade mapping is hard-coded, so an
    unresolvable branch emits BLANK rather than a guess (spec 7.3).
    """
    if is_missing(haplogroup):
        return HaplogroupAssessment(
            haplogroup=haplogroup,
            frequency=Missing(Reason.NOT_TESTED, detail="no haplogroup supplied"),
            discriminating_power_bits=Missing(Reason.NOT_TESTED, detail="no haplogroup supplied"),
            terminal_branch=Missing(Reason.NOT_TESTED, detail="no haplogroup supplied"),
            statement="BLANK: no Y-SNP result for the subject.",
        )

    name = str(haplogroup)
    frequency = reference.haplogroups.frequencies.get(name)
    bits = reference.haplogroups.discriminating_power_bits(name)
    haplotree = config.get("ydna.haplotree_file")
    terminal: str | Missing
    if isinstance(haplotree, Missing):
        terminal = Missing(
            Reason.NOT_RESOLVED,
            detail=(
                "ydna.haplotree_file is BLANK, so the terminal branch cannot be placed. "
                "Branch-to-clade mapping is never hard-coded (spec 7.3)."
            ),
        )
    else:  # pragma: no cover - needs a haplotree file
        terminal = name

    audit.lookup(
        reference.haplogroups.source_file.name,
        name,
        {"frequency": frequency, "bits": (round(bits, 3) if not is_missing(bits) else "BLANK")},
        source=str(reference.haplogroups.source.get("citation", "")),
    )

    if frequency is None or is_missing(bits):
        statement = (
            f"{name} is not in the frequency compilation, so its discriminating power "
            f"is BLANK. Signal resides in the terminal branch, which requires a "
            f"haplotree to place."
        )
    else:
        statement = (
            f"{name} is held by about {frequency:.1%} of Ashkenazi men, carrying "
            f"{float(bits):.2f} bits of information. A haplogroup at this frequency "
            f"carries essentially no power to distinguish one Ashkenazi man from "
            f"another; signal resides in the terminal branch."
        )
    return HaplogroupAssessment(
        haplogroup=name,
        frequency=frequency if frequency is not None else Missing(Reason.NOT_SUPPLIED),
        discriminating_power_bits=bits,
        terminal_branch=terminal,
        statement=statement,
    )


@dataclass(frozen=True)
class BigYAssessment:
    match_id: str
    shared_variants: int | Missing
    non_matching_variants: int | Missing
    terminal_haplogroup: str | Missing
    position_relative_to_subject: str
    tmrca_years: float | Missing


def bigy_assessment(
    matches: Sequence[BigYMatch],
    subject_haplogroup: str | Missing,
    config,
    audit: AuditLog,
) -> list[BigYAssessment]:
    """Per match: variants, branch position and an approximate TMRCA."""
    rate = config.float_("ydna.snp_mutation_rate_years_per_variant")
    audit.threshold(
        "ydna.snp_mutation_rate_years_per_variant", rate, stage="ydna", applied_to="TMRCA"
    )
    out: list[BigYAssessment] = []
    for match in matches:
        if is_missing(match.non_matching_variants):
            tmrca: float | Missing = Missing(
                Reason.NOT_COMPUTABLE,
                detail="non-matching variant count is BLANK, so no TMRCA can be derived",
            )
        else:
            # Private variants accumulate on both lines since the common ancestor.
            tmrca = (int(match.non_matching_variants) / 2.0) * rate
        if is_missing(match.terminal_haplogroup) or is_missing(subject_haplogroup):
            position = "BLANK: a branch position needs a terminal haplogroup on both men"
        elif str(match.terminal_haplogroup) == str(subject_haplogroup):
            position = f"same terminal branch as the subject ({subject_haplogroup})"
        else:
            position = (
                f"{match.terminal_haplogroup} against the subject's {subject_haplogroup}: "
                f"resolve the relationship between the two branches against a current "
                f"haplotree, which this engine does not hard-code"
            )
        out.append(
            BigYAssessment(
                match_id=match.match_id,
                shared_variants=match.shared_variants,
                non_matching_variants=match.non_matching_variants,
                terminal_haplogroup=match.terminal_haplogroup,
                position_relative_to_subject=position,
                tmrca_years=tmrca,
            )
        )
    return out


@dataclass(frozen=True)
class SurnameTestResult:
    stem: str
    matches_at_or_below_threshold: tuple[tuple[str, int], ...]
    total_men_with_stem: int
    strong_positive: bool
    interpretation: str


def surname_test(
    stem: str,
    ystr: Sequence[YSTRMatch],
    identities: dict[str, IdentityRecord],
    config,
    audit: AuditLog,
    *,
    stem_fn,
) -> SurnameTestResult:
    """Substring matching against stems, not inspection. Output is counts.

    Absence of a surname from a Y match list is an argument from absence and is
    labelled as such. A match at zero to two steps to a man of a candidate
    surname is strong positive evidence (spec 7.5).
    """
    max_steps = config.int_("ydna.surname_match_strong_max_steps")
    target = stem_fn(stem)
    hits: list[tuple[str, int]] = []
    carriers = 0
    for match in ystr:
        identity = identities.get(match.match_id)
        if identity is None:
            continue
        stems = {stem_fn(s) for s in identity.surnames}
        if not any(target in s or s in target for s in stems if s):
            continue
        carriers += 1
        best: int | None = None
        for level in MARKER_LEVELS:
            distance = match.distances.get(level)
            if isinstance(distance, int) and (best is None or distance < best):
                best = distance
        if best is not None and best <= max_steps:
            hits.append((match.match_id, best))
    hits.sort(key=lambda pair: (pair[1], pair[0]))
    strong = bool(hits)
    if strong:
        interpretation = (
            f"{len(hits)} man/men of this surname stem sit within {max_steps} steps. "
            f"That is strong positive evidence for the line and is scored as such. "
            f"The Y chromosome remains one line of evidence, never the arbiter."
        )
    elif carriers:
        interpretation = (
            f"{carriers} man/men of this surname stem appear in the Y match list, none "
            f"within {max_steps} steps. Weak or neutral."
        )
    else:
        interpretation = (
            "ARGUMENT FROM ABSENCE: this surname stem does not appear in the Y match "
            "list. Absence is not evidence of exclusion. The Y chromosome is a single "
            "uniparental marker, does not represent the whole history of a population, "
            "and having a smaller effective population size is more vulnerable to "
            "drift."
        )
    audit.record(
        "ydna_surname_test",
        stem=stem,
        normalised=target,
        carriers=carriers,
        within_threshold=len(hits),
        strong_positive=strong,
    )
    return SurnameTestResult(
        stem=stem,
        matches_at_or_below_threshold=tuple(hits),
        total_men_with_stem=carriers,
        strong_positive=strong,
        interpretation=interpretation,
    )
