"""Stage 4, filter (spec section 4.4) and the confidence bands (section 5.4)."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from .audit import AuditLog
from .conflicts import Category, ConflictRegister
from .missing import Missing, Reason, is_missing, render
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
    if match.segments and not any(s.fir_reported for s in match.segments):
        # The segment file has no FIR column. A zero here would be a measurement
        # nobody made: this platform's export does not say which regions are
        # fully identical, so the count is absent, not nought.
        lacks = Missing(
            Reason.PLATFORM_LACKS_FIELD,
            detail="the segment file reports no fully-identical-region column",
        )
        fir_count: int | Missing = lacks
        fir_total: float | Missing = lacks
    elif match.segments:
        fir_count = len(fir_segments)
        fir_total = sum(s.cm for s in fir_segments)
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
    complete = config.bool_("ingest.segment_files_are_complete")
    audit.threshold(
        "min_segment_cm",
        min_segment,
        stage="filter",
        applied_to=(
            "autosomal segment rows (X rows are kept for the phasing filter). Total, "
            "longest segment, segment count, mean segment and the FIR figures are "
            "recomputed from the retained segments where the segment data covers the "
            "match; ingested figures kept, unscreened, where it does not. One "
            "filter_derivation entry per match says which."
        ),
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

    audit.threshold(
        "filter.fir_sibling_floor_cm",
        config.float_("filter.fir_sibling_floor_cm"),
        stage="filter",
        applied_to="matches carrying a fully identical region",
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

    recomputed = kept_ingested = 0
    tolerance = config.float_("ingest.total_segment_sum_tolerance_fraction")
    for match in dataset.matches:
        disagreement = _total_disagreement(match, tolerance)
        if disagreement is not None:
            register.add(Category.TOTAL_DISAGREEMENT, match.match_id, disagreement, stage="filter")
        screened, basis = _screen(
            match, min_segment, complete, keep_ingested_because=disagreement
        )
        derived = derive(screened, config)
        x_only = _x_only(match)
        if x_only is not None:
            # Nothing autosomal: the figures on this row are X sharing. It is not
            # banded on them and it is not scored.
            band = Band.NOISE
            derived = replace(derived, total_cm_used="x_only_no_autosomal_sharing")
            register.add(Category.X_ONLY, match.match_id, x_only, stage="filter")
            audit.rejection(
                match.match_id,
                reason=f"X_ONLY: {x_only}",
                path_model="not scored; no path model assumed",
                stage="filter",
            )
        else:
            band = band_of(derived, config)
        derived = replace(derived, confidence_band=band)
        out.append(derived)
        if basis["basis"] == "retained_segments":
            recomputed += 1
        else:
            kept_ingested += 1
        audit.record("filter_derivation", match_id=match.match_id, threshold_cm=min_segment, **basis)

        _flag_fir(derived, config, audit, register)

        if x_only is not None:
            background.append(derived)
        elif band is Band.NOISE:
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
        "recomputed_from_segments": recomputed,
        "ingested_figures_kept": kept_ingested,
        "background_floor_cm": round(floor.coalescent_cm, 4),
        "background_floor_method": floor.method,
    }
    audit.stage("filter", outputs=dataset.meta["filter"])
    return scored, degraded, background


def _figures(match: Match) -> dict:
    return {
        "total_cm": match.total_cm,
        "longest_segment_cm": render(match.longest_segment_cm),
        "segment_count": render(match.segment_count),
    }


def _x_only(match: Match) -> str | None:
    """Why ``match`` is X-only, or None where it is not (or cannot be shown to be).

    A match whose every supplied segment is on the X, and whose stated total is
    no more than its X sharing, shares nothing autosomal that anyone measured.
    Its total and longest segment are X figures: banded on them it read
    RELIABLE at 80 cM and was scored against autosomal distributions. Where the
    stated total exceeds the X figure the segment file may simply be partial,
    so nothing is concluded.
    """
    if not match.segments or match.autosomal_segments:
        return None
    if is_missing(match.x_cm) or float(match.x_cm) < match.total_cm:
        return None
    return (
        f"every segment supplied for this match is on the X chromosome and its stated "
        f"total {match.total_cm:g} cM is no more than its X sharing "
        f"{float(match.x_cm):g} cM, so it has no measured autosomal sharing. It is set "
        f"aside: not banded on X figures and not scored."
    )


def _total_disagreement(match: Match, tolerance: float) -> str | None:
    """Why the stated total contradicts the segments supplied, or None.

    Checked only where the segment count agrees with the platform's, which is
    the case in which the filter would otherwise REPLACE the stated total with
    the sum of the segments: a row stating 250 cM in one segment, beside one
    45 cM segment, became a 45 cM match with nothing registered.
    """
    supplied = match.autosomal_segments
    if not supplied or is_missing(match.segment_count):
        return None
    if int(match.segment_count) != len(supplied):
        return None
    total = sum(s.cm for s in supplied)
    if abs(match.total_cm - total) <= tolerance * max(match.total_cm, total):
        return None
    return (
        f"stated total {match.total_cm:g} cM in {int(match.segment_count)} segment(s), but "
        f"the {len(supplied)} autosomal segment(s) supplied sum to {total:g} cM, a "
        f"difference beyond ingest.total_segment_sum_tolerance_fraction={tolerance:g}. The two "
        f"cannot both describe this match; the stated figures are kept and are not "
        f"replaced by the segment sum."
    )


def _screen(
    match: Match, min_segment: float, complete: bool, *, keep_ingested_because: str | None = None
) -> tuple[Match, dict]:
    """Drop segments under the threshold and bring the match's figures into line.

    The figures a match is banded and scored on have to describe the segments
    that survive the screen, or the threshold is recorded as applied while the
    total it was applied to is unchanged. They can only be rebuilt from segments
    where the segment data is the whole match, though: a one-to-one comparison
    or a partial browser export lists some segments, and their sum is a sum of
    the file, not a total. The data covers a match where the operator states the
    segment files are complete (``ingest.segment_files_are_complete``) or where
    the number of autosomal segments supplied equals the count the platform
    reported. Otherwise the ingested figures stand, unscreened, and the audit
    entry says so with a reason code (spec 3.3: nothing is imputed).
    """
    kept = tuple(s for s in match.segments if s.is_x or s.cm >= min_segment)
    screened = replace(match, segments=kept)
    before = _figures(match)
    supplied = len(match.autosomal_segments)

    if not match.segments:
        return screened, {
            "basis": "ingested",
            "reason": Reason.NOT_SUPPLIED.value,
            "detail": "no segment-level data for this match; ingested figures kept, unscreened",
            "ingested": before,
            "used": before,
        }
    counted = (not is_missing(match.segment_count)) and int(match.segment_count) == supplied
    if keep_ingested_because is not None:
        return screened, {
            "basis": "ingested",
            "reason": Reason.NOT_COMPUTABLE.value,
            "detail": (
                f"{keep_ingested_because} Segment rows screened, ingested figures kept, "
                f"unscreened; registered as a conflict"
            ),
            "ingested": before,
            "used": before,
        }
    if not (complete or counted):
        return screened, {
            "basis": "ingested",
            "reason": Reason.NOT_COMPUTABLE.value,
            "detail": (
                f"segment data not known to be complete ({supplied} autosomal segment(s) "
                f"supplied, {render(match.segment_count)} reported, "
                f"ingest.segment_files_are_complete is false); segment rows screened, "
                f"ingested figures kept, unscreened"
            ),
            "ingested": before,
            "used": before,
        }

    autosomal = [s for s in kept if not s.is_x]
    longest: float | Missing = (
        max(s.cm for s in autosomal)
        if autosomal
        else Missing(
            Reason.OUTSIDE_THRESHOLD,
            detail=f"no autosomal segment at or above {min_segment:g} cM",
        )
    )
    screened = replace(
        screened,
        total_cm=float(sum(s.cm for s in autosomal)),
        longest_segment_cm=longest,
        segment_count=len(autosomal),
        total_cm_used=f"retained_segments_min_{min_segment:g}cM",
    )
    return screened, {
        "basis": "retained_segments",
        "reason": "",
        "detail": (
            f"{len(autosomal)} of {supplied} autosomal segment(s) retained; figures "
            f"recomputed from them ("
            + ("operator states segment files complete" if complete else "segment count agrees")
            + ")"
        ),
        "ingested": before,
        "used": _figures(screened),
    }


def _flag_fir(match: Match, config, audit: AuditLog, register: ConflictRegister) -> None:
    """Spec 5.5: a FIR must never raise a relationship estimate unaided.

    Under endogamy a fully identical region occurs in distant relatives, where
    the same ancestral haplotype descends along two lines. Any FIR in a match
    whose total places it well below sibling range is emitted to the conflict
    register with that explanation attached.
    """
    if is_missing(match.fir_count) or int(match.fir_count) == 0:
        return
    sibling_floor = config.float_("filter.fir_sibling_floor_cm")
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
