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


# ------------------------------------------- figures follow the retained segments


def _filtered(config, audit, register, match, *, complete=None, strict=False):
    from ajdna.reference import ReferenceSet

    if complete is not None:
        config.data["ingest"]["segment_files_are_complete"] = complete
    dataset = Dataset(matches=[match])
    apply_filter(dataset, config, audit, register, ReferenceSet.load(config), strict=strict)
    return dataset.matches[0]


FOUR_SEGMENTS = (
    Segment(1, 1_000_000, 30_000_000, 40.0),
    Segment(2, 1_000_000, 20_000_000, 25.0),
    Segment(3, 1_000_000, 9_000_000, 12.0),
    Segment(4, 1_000_000, 8_000_000, 9.0),
    Segment(23, 1_000_000, 9_000_000, 3.0),
)


def test_the_screen_changes_the_total_it_screens_on(config, audit, register):
    """Total, longest, count and mean describe the segments that were KEPT."""
    match = make_match("M", total_cm=86.0, longest=40.0, segment_count=4, segments=FOUR_SEGMENTS)
    out = _filtered(config, audit, register, match)
    assert [s.cm for s in out.segments] == [40.0, 25.0, 3.0]
    assert out.total_cm == pytest.approx(65.0)          # was 86.0, the pre-filter total
    assert out.segment_count == 2                       # was 4
    assert out.longest_segment_cm == pytest.approx(40.0)
    assert out.mean_segment_cm == pytest.approx(32.5)   # was 21.5
    # 86 cM read RELIABLE; the 65 cM that survive a 15 cM screen do not reach 68.
    assert out.confidence_band is Band.DEGRADED
    assert out.total_cm_used == "retained_segments_min_15cM"
    (entry,) = audit.of_kind("filter_derivation")
    assert entry["basis"] == "retained_segments" and entry["reason"] == ""
    assert entry["ingested"]["total_cm"] == 86.0 and entry["used"]["total_cm"] == 65.0


def test_the_strict_screen_recomputes_at_its_own_threshold(config, audit, register):
    match = make_match("M", total_cm=86.0, longest=40.0, segment_count=4, segments=FOUR_SEGMENTS)
    out = _filtered(config, audit, register, match, strict=True)
    assert out.total_cm == pytest.approx(65.0) and out.segment_count == 2
    strict = replace_segments(match, (Segment(1, 1, 2, 40.0), Segment(2, 1, 2, 20.0)), count=2)
    out = _filtered(config, AuditLog(), ConflictRegister(), strict, strict=True)
    assert out.total_cm == pytest.approx(40.0) and out.longest_segment_cm == pytest.approx(40.0)


def replace_segments(match, segments, *, count):
    from dataclasses import replace

    return replace(match, segments=tuple(segments), segment_count=count)


def test_partial_segment_data_does_not_become_the_total(config, audit, register):
    """Ten segments reported, two supplied: their sum is a sum of the file, not a total."""
    segments = (Segment(1, 1_000_000, 9_000_000, 30.0), Segment(2, 1_000_000, 3_000_000, 6.0))
    match = make_match("M", total_cm=120.0, longest=30.0, segment_count=10, segments=segments)
    out = _filtered(config, audit, register, match, complete=False)
    assert out.total_cm == 120.0 and out.segment_count == 10
    assert out.mean_segment_cm == pytest.approx(12.0)
    assert [s.cm for s in out.segments] == [30.0]
    assert is_missing(out.total_cm_used) or "retained_segments" not in str(out.total_cm_used)
    (entry,) = audit.of_kind("filter_derivation")
    assert entry["basis"] == "ingested"
    assert entry["reason"] == Reason.NOT_COMPUTABLE.value
    assert "not known to be complete" in entry["detail"]


def test_an_operator_statement_of_completeness_is_enough(config, audit, register):
    segments = (Segment(1, 1_000_000, 9_000_000, 30.0), Segment(2, 1_000_000, 3_000_000, 6.0))
    match = make_match(
        "M", total_cm=120.0, longest=30.0, segments=segments,
        segment_count=Missing(Reason.PLATFORM_LACKS_FIELD),
    )
    out = _filtered(config, audit, register, match, complete=True)
    assert out.total_cm == pytest.approx(30.0) and out.segment_count == 1
    assert out.mean_segment_cm == pytest.approx(30.0)


def test_a_match_without_segment_data_keeps_its_ingested_figures_and_says_why(
    config, audit, register
):
    out = _filtered(config, audit, register, make_match("M", total_cm=200.0, longest=40.0))
    assert out.total_cm == 200.0 and out.longest_segment_cm == 40.0 and out.segment_count == 10
    (entry,) = audit.of_kind("filter_derivation")
    assert entry["basis"] == "ingested" and entry["reason"] == Reason.NOT_SUPPLIED.value


def test_nothing_retained_is_a_zero_total_and_a_blank_longest(config, audit, register):
    segments = (Segment(1, 1_000_000, 9_000_000, 9.0), Segment(2, 1_000_000, 3_000_000, 8.0))
    match = make_match("M", total_cm=17.0, longest=9.0, segment_count=2, segments=segments)
    out = _filtered(config, audit, register, match)
    assert out.total_cm == 0.0 and out.segment_count == 0
    assert reason_of(out.longest_segment_cm) == Reason.OUTSIDE_THRESHOLD.value
    assert is_missing(out.mean_segment_cm)
    assert out.confidence_band is Band.NOISE


def test_a_fir_that_the_screen_removed_is_not_counted(config, audit, register):
    segments = (
        Segment(1, 1_000_000, 30_000_000, 40.0),
        Segment(2, 1_000_000, 9_000_000, 9.0, is_fir=True),
    )
    match = make_match("M", total_cm=49.0, longest=40.0, segment_count=2, segments=segments)
    out = _filtered(config, audit, register, match)
    assert out.fir_count == 0 and out.fir_total_cm == 0.0
    assert not register.conflicts


def test_the_audit_entry_says_what_the_threshold_was_applied_to(config, audit, register):
    match = make_match("M", total_cm=86.0, longest=40.0, segment_count=4, segments=FOUR_SEGMENTS)
    _filtered(config, audit, register, match)
    (entry,) = [e for e in audit.of_kind("threshold") if e["name"] == "min_segment_cm"]
    assert entry["applied_to"] != "segments and longest segment"
    assert "recomputed from the retained segments" in entry["applied_to"]
    assert "ingested figures kept" in entry["applied_to"]
    stage = audit.of_kind("stage")[-1]["outputs"]
    assert stage["recomputed_from_segments"] == 1 and stage["ingested_figures_kept"] == 0


# ------------------------------------------------- the FIR floor is configuration


def _fir_flagged(config, total_cm):
    from ajdna.reference import ReferenceSet

    register = ConflictRegister()
    segments = (Segment(1, 1_000_000, 9_000_000, 18.0, is_fir=True),)
    match = make_match("F", total_cm=total_cm, longest=60.0, segments=segments)
    apply_filter(Dataset(matches=[match]), config, AuditLog(), register, ReferenceSet.load(config))
    return any(c.category == Category.FIR_IN_DISTANT_MATCH for c in register.conflicts)


def test_the_fir_sibling_floor_is_read_from_configuration(config):
    floor = config.float_("filter.fir_sibling_floor_cm")
    assert _fir_flagged(config, floor - 1.0) is True
    assert _fir_flagged(config, floor) is False
    # Moving the key moves the guard: nothing in the code holds the figure.
    config.data["filter"]["fir_sibling_floor_cm"] = floor + 1000.0
    assert _fir_flagged(config, floor) is True
    assert _fir_flagged(config, floor + 999.0) is True
    assert _fir_flagged(config, floor + 1000.0) is False


def test_the_fir_floor_is_not_a_multiple_of_the_reliable_band(config):
    """It used to be bands.reliable_min_total_cm * 10, with the 10 in the code."""
    floor = config.float_("filter.fir_sibling_floor_cm")
    config.data["bands"]["reliable_min_total_cm"] = 20.0
    assert _fir_flagged(config, floor - 1.0) is True
    assert _fir_flagged(config, 250.0) is True      # 20 * 10 = 200 would have let this through


def test_the_fir_floor_in_force_is_written_to_the_audit_log(config, audit, register):
    from ajdna.reference import ReferenceSet

    apply_filter(Dataset(matches=[]), config, audit, register, ReferenceSet.load(config))
    (entry,) = [e for e in audit.of_kind("threshold") if e["name"] == "filter.fir_sibling_floor_cm"]
    assert entry["value"] == config.float_("filter.fir_sibling_floor_cm")
