"""Stage 4, filter (spec section 4.4) and the confidence bands (section 5.4)."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from .audit import AuditLog
from .conflicts import Category, ConflictRegister
from .missing import Missing, Reason, is_missing
from .reference import ReferenceSet
from .store import Dataset
from .types import Band, Match


def derive(match: Match, config) -> Match:
    """Compute the derived fields of spec 3.2. Never ingested, always computed."""
    if is_missing(match.segment_count) or int(match.segment_count) == 0:
        mean_segment: float | Missing = Missing(
            Reason.NOT_COMPUTABLE,
            detail=(
                "segment count is BLANK or zero, so total/count is undefined; "
                "no default is substituted"
            ),
        )
        endogamy: bool | Missing = Missing(
            Reason.NOT_COMPUTABLE, detail="endogamy signature needs a segment count"
        )
    else:
        mean_segment = match.total_cm / int(match.segment_count)
        endogamy = bool(
            int(match.segment_count)
            >= config.int_("filter.endogamy_signature_min_segment_count")
            and mean_segment <= config.float_("filter.endogamy_signature_max_mean_segment_cm")
        )

    fir_segments = [s for s in match.segments if s.is_fir]
    if match.segments:
        fir_count: int | Missing = len(fir_segments)
        fir_total: float | Missing = sum(s.cm for s in fir_segments)
    else:
        fir_count = Missing(Reason.NOT_SUPPLIED, detail="no segment-level data for this match")
        fir_total = Missing(Reason.NOT_SUPPLIED, detail="no segment-level data for this match")

    return replace(
        match,
        mean_segment_cm=mean_segment,
        endogamy_signature=endogamy,
        fir_count=fir_count,
        fir_total_cm=fir_total,
    )


def band_of(match: Match, config) -> Band:
    """Assign the confidence band (spec 5.4).

    RELIABLE needs both a total at or above 1 per cent of the genome and a
    longest segment at or above the point where Ashkenazi sharing becomes
    comparatively rare. A match that fails either test is DEGRADED and may not
    independently support a conclusion. Below the noise floor it is excluded.
    """
    noise_max = config.float_("bands.noise_max_total_cm")
    reliable_total = config.float_("bands.reliable_min_total_cm")
    reliable_longest = config.float_("bands.reliable_min_longest_cm")

    if match.total_cm < noise_max:
        return Band.NOISE
    if is_missing(match.longest_segment_cm):
        return Band.DEGRADED
    if match.total_cm >= reliable_total and float(match.longest_segment_cm) >= reliable_longest:
        return Band.RELIABLE
    return Band.DEGRADED


def apply_filter(
    dataset: Dataset,
    config,
    audit: AuditLog,
    register: ConflictRegister,
    reference: ReferenceSet,
    *,
    strict: bool = False,
) -> tuple[list[Match], list[Match], list[Match]]:
    """Return ``(scored, degraded, background)``."""
    min_segment = config.float_(
        "filter.strict_min_segment_cm" if strict else "filter.min_segment_cm"
    )
    audit.threshold(
        "min_segment_cm", min_segment, stage="filter", applied_to="segments and longest segment"
    )
    audit.threshold(
        "bands", 
        {
            "reliable_min_total_cm": config.float_("bands.reliable_min_total_cm"),
            "reliable_min_longest_cm": config.float_("bands.reliable_min_longest_cm"),
            "noise_max_total_cm": config.float_("bands.noise_max_total_cm"),
        },
        stage="filter",
        applied_to="all matches",
    )

    floor = reference.background.floor(min_segment)
    audit.record(
        "background_floor",
        threshold_cm=min_segment,
        coalescent_cm=round(floor.coalescent_cm, 4),
        method=floor.method,
        parameters=floor.parameters,
        citations=floor.citations,
    )

    scored: list[Match] = []
    degraded: list[Match] = []
    background: list[Match] = []
    out: list[Match] = []

    for match in dataset.matches:
        derived = derive(match, config)
        band = band_of(derived, config)
        kept_segments = tuple(
            s for s in derived.segments if s.is_x or s.cm >= min_segment
        )
        derived = replace(derived, confidence_band=band, segments=kept_segments)
        out.append(derived)

        _flag_fir(derived, config, audit, register)

        if band is Band.NOISE:
            background.append(derived)
            audit.rejection(
                derived.match_id,
                reason=f"NOISE: total {derived.total_cm:g} cM is below the "
                f"{config.float_('bands.noise_max_total_cm'):g} cM floor",
                path_model="not scored; no path model assumed",
                stage="filter",
            )
        elif band is Band.DEGRADED:
            degraded.append(derived)
        else:
            scored.append(derived)

    dataset.matches = out
    dataset.meta["filter"] = {
        "min_segment_cm": min_segment,
        "strict": strict,
        "scored": len(scored),
        "degraded": len(degraded),
        "background": len(background),
        "background_floor_cm": round(floor.coalescent_cm, 4),
        "background_floor_method": floor.method,
    }
    audit.stage("filter", outputs=dataset.meta["filter"])
    return scored, degraded, background


def _flag_fir(match: Match, config, audit: AuditLog, register: ConflictRegister) -> None:
    """Spec 5.5: a FIR must never raise a relationship estimate unaided.

    Under endogamy a fully identical region occurs in distant relatives, where
    the same ancestral haplotype descends along two lines. Any FIR in a match
    whose total places it well below sibling range is emitted to the conflict
    register with that explanation attached.
    """
    if is_missing(match.fir_count) or int(match.fir_count) == 0:
        return
    sibling_floor = config.float_("bands.reliable_min_total_cm") * 10
    if match.total_cm < sibling_floor:
        register.add(
            Category.FIR_IN_DISTANT_MATCH,
            match.match_id,
            (
                f"{int(match.fir_count)} fully identical region(s) totalling "
                f"{float(match.fir_total_cm):g} cM in a match sharing "
                f"{match.total_cm:g} cM. A FIR normally indicates full siblings or "
                f"closer, but under endogamy FIRs occur in distant relatives where "
                f"the same ancestral haplotype descends along two lines. This FIR "
                f"does not raise the relationship estimate without corroboration "
                f"(spec 5.5)."
            ),
            stage="filter",
        )
        audit.record(
            "fir_flag",
            match_id=match.match_id,
            fir_count=int(match.fir_count),
            total_cm=match.total_cm,
            action="conflict registered; estimate not raised",
        )
