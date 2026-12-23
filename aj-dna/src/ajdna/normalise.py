"""Stage 3, normalise (spec section 4.3).

Platform totals are not comparable and are never pooled. This stage does not
make them comparable: it records which total was used, flags disagreement
beyond the expected envelope, and enforces the consequence that longest segment
is the primary statistic.
"""

from __future__ import annotations

from dataclasses import replace
from itertools import combinations
from typing import Sequence

from .audit import AuditLog
from .conflicts import Category, ConflictRegister
from .missing import Missing, Reason, is_missing
from .store import Dataset
from .types import Match, Platform


class CrossPlatformPooling(RuntimeError):
    """Raised when matches from different platforms would be pooled."""


def assert_single_platform(matches: Sequence[Match], config, *, where: str) -> Platform:
    """Spec 4.3: cross-platform pooling raises unless explicitly overridden."""
    platforms = {m.platform for m in matches}
    if len(platforms) <= 1:
        return next(iter(platforms)) if platforms else Platform.GEDMATCH_UPLOAD
    if config.bool_("normalise.allow_cross_platform_pooling"):
        return next(iter(sorted(platforms, key=lambda p: p.value)))
    raise CrossPlatformPooling(
        f"{where}: matches span {sorted(p.value for p in platforms)}. Platform totals "
        f"are not comparable (Timber down-weighting, chip effects, vendor imputation). "
        f"Set normalise.allow_cross_platform_pooling to override, knowing that the "
        f"totals being compared are not the same measurement."
    )


def normalise(dataset: Dataset, config, audit: AuditLog, register: ConflictRegister) -> Dataset:
    prefer_unweighted = config.bool_("normalise.prefer_unweighted_total_when_available")
    audit.record(
        "normalise_policy",
        prefer_unweighted_total=prefer_unweighted,
        allow_cross_platform_pooling=config.bool_("normalise.allow_cross_platform_pooling"),
        primary_statistic="longest_segment_cm",
        note=(
            "Ancestry Timber down-weights pile-up regions, depressing Ancestry totals. "
            "Chip effects move totals by 15-35 per cent while longest segment moves by "
            "under 2 per cent. Vendor imputation differs and inflates short segments. "
            "Longest segment is therefore primary and total secondary (spec 4.3)."
        ),
    )

    out: list[Match] = []
    for match in dataset.matches:
        used = "total_cm"
        total = match.total_cm
        if (
            prefer_unweighted
            and not is_missing(match.total_cm_unweighted)
            and match.platform is Platform.ANCESTRY
        ):
            total = float(match.total_cm_unweighted)
            used = "total_cm_unweighted"
            audit.record(
                "normalise_total_choice",
                match_id=match.match_id,
                platform=match.platform.value,
                used=used,
                weighted=match.total_cm,
                unweighted=total,
                note="Timber-weighted total set aside in favour of the unweighted figure",
            )
        threshold = config.get(f"normalise.platform_min_segment_cm.{match.platform.value}")
        audit.threshold(
            f"platform_min_segment_cm.{match.platform.value}",
            threshold,
            stage="normalise",
            applied_to=match.match_id,
        )
        out.append(replace(match, total_cm=total, total_cm_used=used))

    _flag_platform_disagreement(out, config, audit, register)

    dataset.matches = out
    dataset.meta["normalise"] = {
        "platforms": sorted({m.platform.value for m in out}),
        "unweighted_used": sum(1 for m in out if m.total_cm_used == "total_cm_unweighted"),
    }
    audit.stage("normalise", outputs=dataset.meta["normalise"])
    return dataset


def _flag_platform_disagreement(
    matches: Sequence[Match], config, audit: AuditLog, register: ConflictRegister
) -> None:
    """Flag the same pair measured on two platforms beyond the expected envelope.

    A 15 to 35 per cent difference in total with under 2 per cent in longest
    segment is the expected chip effect and is not a conflict. A large
    divergence in LONGEST segment is, because longest segment is near-invariant
    across chips.
    """
    total_tolerance = config.float_("normalise.expected_total_cm_delta_fraction")
    longest_tolerance = config.float_("normalise.expected_longest_cm_delta_fraction")
    audit.threshold(
        "expected_longest_cm_delta_fraction",
        longest_tolerance,
        stage="normalise",
        applied_to="cross-platform pairs",
    )

    groups: dict[str, list[Match]] = {}
    for match in matches:
        groups.setdefault(match.match_id, []).append(match)

    for match_id, group in groups.items():
        if len(group) < 2:
            continue
        for a, b in combinations(group, 2):
            if a.platform is b.platform:
                continue
            if is_missing(a.longest_segment_cm) or is_missing(b.longest_segment_cm):
                audit.record(
                    "platform_comparison",
                    match_id=match_id,
                    status="BLANK",
                    reason=Reason.NOT_COMPUTABLE.value,
                    detail="longest segment absent on one platform, so the invariant cannot be tested",
                )
                continue
            la, lb = float(a.longest_segment_cm), float(b.longest_segment_cm)
            base = max(la, lb)
            if base <= 0:
                continue
            delta_longest = abs(la - lb) / base
            delta_total = (
                abs(a.total_cm - b.total_cm) / max(a.total_cm, b.total_cm)
                if max(a.total_cm, b.total_cm) > 0
                else 0.0
            )
            if delta_longest > longest_tolerance:
                register.add(
                    Category.PLATFORM_DISAGREEMENT,
                    match_id,
                    (
                        f"{a.platform.value} longest {la:g} cM against "
                        f"{b.platform.value} longest {lb:g} cM, a difference of "
                        f"{delta_longest:.1%} where longest segment is expected to be "
                        f"invariant within {longest_tolerance:.1%}. Total differs by "
                        f"{delta_total:.1%} (expected envelope {total_tolerance:.0%})."
                    ),
                    stage="normalise",
                )
            else:
                audit.record(
                    "platform_comparison",
                    match_id=match_id,
                    status="WITHIN_ENVELOPE",
                    delta_total=round(delta_total, 4),
                    delta_longest=round(delta_longest, 4),
                )
