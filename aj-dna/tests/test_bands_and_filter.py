"""Band boundary cases at 14, 15 and 68 cM (spec 12.2), and the filter stage."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from ajdna.audit import AuditLog
from ajdna.conflicts import Category, ConflictRegister
from ajdna.filtering import apply_filter, band_of, derive
from ajdna.missing import Missing, Reason, is_missing, reason_of
from ajdna.store import Dataset
from ajdna.types import Band, Match, Platform, Provenance, Segment


def make_match(
    match_id="M1",
    total_cm=100.0,
    longest=20.0,
    segment_count=10,
    segments=(),
    x_cm=0.0,
):
    return Match(
        match_id=match_id,
        kit_id="KIT1",
        total_cm=total_cm,
        platform=Platform.FTDNA,
        provenance=Provenance(Path("t.csv"), date(2026, 12, 22), Platform.FTDNA, "test"),
        total_cm_unweighted=Missing(Reason.PLATFORM_LACKS_FIELD),
        segment_count=segment_count,
        longest_segment_cm=longest,
        x_cm=x_cm,
        segments=tuple(segments),
    )


# -------------------------------------------------------------- boundaries


@pytest.mark.parametrize(
    "total,longest,expected",
    [
        (13.99, 20.0, Band.NOISE),       # just below the noise floor
        (14.0, 20.0, Band.DEGRADED),     # at the floor: not noise
        (14.01, 20.0, Band.DEGRADED),
        (67.99, 20.0, Band.DEGRADED),    # just below 1 per cent of the genome
        (68.0, 20.0, Band.RELIABLE),     # at 1 per cent with a long segment
        (68.0, 14.99, Band.DEGRADED),    # longest just below the inversion point
        (68.0, 15.0, Band.RELIABLE),     # longest at the inversion point
        (1000.0, 14.99, Band.DEGRADED),  # a large total cannot rescue a short longest
    ],
)
def test_band_boundaries(config, total, longest, expected):
    assert band_of(make_match(total_cm=total, longest=longest), config) is expected


def test_boundary_values_come_from_configuration(config):
    assert config.float_("bands.noise_max_total_cm") == 14.0
    assert config.float_("bands.reliable_min_total_cm") == 68.0
    assert config.float_("bands.reliable_min_longest_cm") == 15.0


def test_sixty_eight_cm_is_one_per_cent_of_the_genome(config):
    assert config.float_("bands.reliable_min_total_cm") == pytest.approx(
        0.01 * config.float_("genome.total_cm")
    )


def test_blank_longest_cannot_be_reliable(config):
    """A missing primary statistic cannot support a RELIABLE band."""
    match = make_match(total_cm=500.0, longest=Missing(Reason.PLATFORM_LACKS_FIELD))
    assert band_of(match, config) is Band.DEGRADED


# ----------------------------------------------------------------- derived


def test_mean_segment_cm_is_computed_not_ingested(config):
    derived = derive(make_match(total_cm=120.0, segment_count=10), config)
    assert derived.mean_segment_cm == pytest.approx(12.0)


def test_mean_segment_is_blank_when_count_is_blank(config):
    match = make_match(segment_count=Missing(Reason.PLATFORM_LACKS_FIELD))
    derived = derive(match, config)
    assert is_missing(derived.mean_segment_cm)
    assert reason_of(derived.mean_segment_cm) == Reason.NOT_COMPUTABLE.value
    assert derived.mean_segment_cm != 0.0


def test_zero_segment_count_does_not_divide(config):
    derived = derive(make_match(segment_count=0), config)
    assert is_missing(derived.mean_segment_cm)


def test_endogamy_signature_is_many_short_segments(config):
    many_short = derive(make_match(total_cm=200.0, segment_count=50), config)
    few_long = derive(make_match(total_cm=200.0, segment_count=5), config)
    assert many_short.endogamy_signature is True
    assert few_long.endogamy_signature is False


# --------------------------------------------------------------------- FIR


def test_fir_in_a_distant_match_raises_a_conflict_and_does_not_raise_the_estimate(
    config, audit, register
):
    """Spec 5.5: a FIR must never raise a relationship estimate unaided."""
    segments = (Segment(1, 1_000_000, 9_000_000, 18.0, is_fir=True),)
    match = make_match(match_id="FIRCASE", total_cm=120.0, segments=segments)
    dataset = Dataset(matches=[match])
    from ajdna.reference import ReferenceSet

    apply_filter(dataset, config, audit, register, ReferenceSet.load(config))
    categories = [c.category for c in register.conflicts]
    assert Category.FIR_IN_DISTANT_MATCH in categories
    entry = next(c for c in register.conflicts if c.category == Category.FIR_IN_DISTANT_MATCH)
    assert "does not raise the relationship estimate" in entry.detail
    # The band is unchanged by the FIR.
    assert dataset.matches[0].confidence_band is Band.RELIABLE


def test_fir_in_a_close_match_is_not_flagged(config, audit, register):
    segments = (Segment(1, 1_000_000, 9_000_000, 18.0, is_fir=True),)
    match = make_match(match_id="SIB", total_cm=2600.0, longest=180.0, segments=segments)
    dataset = Dataset(matches=[match])
    from ajdna.reference import ReferenceSet

    apply_filter(dataset, config, audit, register, ReferenceSet.load(config))
    assert not [c for c in register.conflicts if c.category == Category.FIR_IN_DISTANT_MATCH]


def test_fir_fields_are_blank_without_segment_data(config):
    derived = derive(make_match(segments=()), config)
    assert is_missing(derived.fir_count)
    assert reason_of(derived.fir_count) == Reason.NOT_SUPPLIED.value


# ------------------------------------------------------------- partitioning


def test_filter_partitions_and_records_the_floor(config, audit, register):
    from ajdna.reference import ReferenceSet

    dataset = Dataset(
        matches=[
            make_match("RELIABLE1", total_cm=200.0, longest=40.0),
            make_match("DEGRADED1", total_cm=40.0, longest=11.0),
            make_match("NOISE1", total_cm=9.0, longest=7.0),
        ]
    )
    scored, degraded, background = apply_filter(
        dataset, config, audit, register, ReferenceSet.load(config)
    )
    assert [m.match_id for m in scored] == ["RELIABLE1"]
    assert [m.match_id for m in degraded] == ["DEGRADED1"]
    assert [m.match_id for m in background] == ["NOISE1"]
    floors = audit.of_kind("background_floor")
    assert floors and floors[0]["threshold_cm"] == config.float_("filter.min_segment_cm")
    assert floors[0]["citations"]


def test_strict_threshold_is_used_when_asked(config, audit, register):
    from ajdna.reference import ReferenceSet

    dataset = Dataset(matches=[make_match("M", total_cm=200.0, longest=40.0)])
    apply_filter(dataset, config, audit, register, ReferenceSet.load(config), strict=True)
    thresholds = [e for e in audit.of_kind("threshold") if e["name"] == "min_segment_cm"]
    assert thresholds[0]["value"] == config.float_("filter.strict_min_segment_cm") == 23.0


def test_segments_below_the_threshold_are_dropped_but_x_is_kept(config, audit, register):
    """X is excluded from autosomal scoring but retained for the phasing filter."""
    from ajdna.reference import ReferenceSet

    segments = (
        Segment(1, 1_000_000, 9_000_000, 20.0),
        Segment(2, 1_000_000, 3_000_000, 4.0),
        Segment(23, 1_000_000, 9_000_000, 3.0),
    )
    dataset = Dataset(matches=[make_match("M", total_cm=200.0, segments=segments)])
    apply_filter(dataset, config, audit, register, ReferenceSet.load(config))
    kept = dataset.matches[0].segments
    assert [s.chromosome for s in kept] == [1, 23]
