"""Phasing partition and the conflict register (spec 12.2)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from ajdna.conflicts import Category, ConflictRegister
from ajdna.missing import Missing, Reason
from ajdna.phasing import (
    paternal_pool,
    phase,
    platform_parent_side,
    reconstruct_parent_union,
)
from ajdna.store import Dataset
from ajdna.types import Match, Platform, Provenance, Segment, Side, Verdict


def mk(match_id, segments, total_cm=200.0, x_cm=0.0, longest=40.0):
    return Match(
        match_id=match_id,
        kit_id="KIT1",
        total_cm=total_cm,
        platform=Platform.FTDNA,
        provenance=Provenance(Path("t.csv"), date(2026, 12, 22), Platform.FTDNA, "test"),
        total_cm_unweighted=Missing(Reason.PLATFORM_LACKS_FIELD),
        segment_count=len([s for s in segments if not s.is_x]) or 1,
        longest_segment_cm=longest,
        x_cm=x_cm,
        segments=tuple(segments),
    )


MATERNAL_REGION = [Segment(5, 120_000_000, 140_000_000, 20.0)]
PATERNAL_REGION = [Segment(1, 10_000_000, 38_000_000, 45.0)]


@pytest.fixture
def synthetic():
    """A subject with one known maternal relative and matches on each side."""
    return Dataset(
        matches=[
            mk("MATREL", MATERNAL_REGION),                       # the known relative
            mk("MAT1", [Segment(5, 122_000_000, 139_000_000, 19.0)]),
            mk("MAT2", [Segment(5, 121_000_000, 141_000_000, 21.0)]),
            mk("PAT1", PATERNAL_REGION),
            mk("PAT2", [Segment(1, 12_000_000, 36_000_000, 42.0)]),
        ]
    )


def test_synthetic_subject_recovers_the_correct_partition(synthetic, config, audit, register):
    """Spec 12.2: a synthetic subject of known parental side partitions correctly."""
    phased = phase(
        synthetic,
        config,
        audit,
        register,
        known_side=Side.MATERNAL,
        relative_ids=["MATREL"],
        work_dir=Path("/tmp"),
    )
    sides = {m.match_id: m.side for m in phased.matches}
    assert sides["MATREL"] is Side.MATERNAL
    assert sides["MAT1"] is Side.MATERNAL
    assert sides["MAT2"] is Side.MATERNAL
    assert sides["PAT1"] is Side.PATERNAL_CANDIDATE
    assert sides["PAT2"] is Side.PATERNAL_CANDIDATE
    assert sorted(m.match_id for m in paternal_pool(phased)) == ["PAT1", "PAT2"]


def test_segment_union_merges_overlapping_spans():
    union = reconstruct_parent_union(
        [
            mk("A", [Segment(5, 100, 200, 10.0)]),
            mk("B", [Segment(5, 150, 300, 10.0)]),
            mk("C", [Segment(7, 100, 200, 10.0)]),
        ],
        ["A", "B", "C"],
    )
    assert union[5] == [(100, 300)]
    assert union[7] == [(100, 200)]


def test_union_excludes_x_from_the_autosomal_reconstruction():
    union = reconstruct_parent_union(
        [mk("A", [Segment(23, 100, 200, 10.0), Segment(5, 100, 200, 10.0)])], ["A"]
    )
    assert 23 not in union and 5 in union


def test_a_match_without_segments_is_unassigned_not_guessed(config, audit, register):
    dataset = Dataset(matches=[mk("MATREL", MATERNAL_REGION), mk("NOSEG", [])])
    phased = phase(
        dataset, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"),
    )
    sides = {m.match_id: m.side for m in phased.matches}
    assert sides["NOSEG"] is Side.UNASSIGNED
    reasons = [e for e in audit.of_kind("phasing_unassigned")]
    assert reasons and "coordinate subtraction" in reasons[0]["reason"]


def test_druid_is_preferred_and_its_absence_is_recorded(config, audit, register, synthetic):
    """Spec 4.2: DRUID preferred; segment union is the fallback, and it is logged."""
    assert config.str_("phasing.method") == "druid"
    phase(
        synthetic, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"),
    )
    external = [e for e in audit.of_kind("external") if e["tool"] == "druid"]
    assert external and external[0]["status"] == "UNAVAILABLE"
    method = audit.of_kind("phasing_method")
    assert method and method[0]["used"] == "segment_union"
    assert "not a reimplementation" in method[0]["note"]


# ------------------------------------------------------------- X conflicts


def test_x_sharing_on_a_paternal_candidate_raises_a_conflict(config, audit, register):
    """Spec 12.2: X>0 on a paternal classification raises a conflict."""
    dataset = Dataset(
        matches=[mk("MATREL", MATERNAL_REGION), mk("PATX", PATERNAL_REGION, x_cm=18.2)]
    )
    phased = phase(
        dataset, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"),
    )
    conflicts = [c for c in register.conflicts if c.category == Category.X_CHROMOSOME]
    assert len(conflicts) == 1
    assert conflicts[0].subject == "PATX"
    assert "contradiction, not a weak signal" in conflicts[0].detail
    # Spec 4.2: the match is NOT silently reclassified.
    assert {m.match_id: m.side for m in phased.matches}["PATX"] is Side.PATERNAL_CANDIDATE


def test_zero_x_on_a_paternal_candidate_is_no_conflict(config, audit, register):
    dataset = Dataset(matches=[mk("MATREL", MATERNAL_REGION), mk("PAT1", PATERNAL_REGION)])
    phase(
        dataset, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"),
    )
    assert not [c for c in register.conflicts if c.category == Category.X_CHROMOSOME]


def test_blank_x_is_not_treated_as_zero(config, audit, register):
    """A platform that publishes no X total must not read as X equals zero."""
    dataset = Dataset(
        matches=[
            mk("MATREL", MATERNAL_REGION),
            mk("PATB", PATERNAL_REGION, x_cm=Missing(Reason.PLATFORM_LACKS_FIELD)),
        ]
    )
    phase(
        dataset, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"),
    )
    assert not [c for c in register.conflicts if c.category == Category.X_CHROMOSOME]


def test_x_filter_does_not_apply_to_a_female_subject(config, audit, register):
    dataset = Dataset(
        matches=[mk("MATREL", MATERNAL_REGION), mk("PATX", PATERNAL_REGION, x_cm=18.2)]
    )
    phase(
        dataset, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"),
        subject_is_male=False,
    )
    assert not [c for c in register.conflicts if c.category == Category.X_CHROMOSOME]
    entries = audit.of_kind("x_filter")
    assert entries and entries[0]["status"] == "NOT_APPLICABLE"


# ------------------------------------------------------------- the register


def test_an_unresolved_conflict_blocks_consistent():
    """Spec 8.3: CONSISTENT may not be emitted while a conflict stands."""
    register = ConflictRegister()
    register.add(Category.X_CHROMOSOME, "M1", "x_cm 18.2 on a paternal candidate", stage="phasing")
    verdict, note = register.cap_verdict("H01", Verdict.CONSISTENT)
    assert verdict is Verdict.STRAINED
    assert "unresolved conflict" in note
    assert register.blocks_consistent("H01") is True


def test_resolving_a_conflict_unblocks_consistent():
    register = ConflictRegister()
    register.add(Category.X_CHROMOSOME, "M1", "x_cm 18.2", stage="phasing")
    register.resolve(0, "the match was retested and the X total is zero")
    verdict, note = register.cap_verdict("H01", Verdict.CONSISTENT)
    assert verdict is Verdict.CONSISTENT and note == ""


def test_a_conflict_with_no_bears_on_bears_on_every_hypothesis():
    register = ConflictRegister()
    register.add(Category.PLATFORM_DISAGREEMENT, "M1", "longest differs by 40 per cent", stage="normalise")
    register.add(Category.DOCUMENTARY, "M2", "burial record places him elsewhere", stage="report", bears_on=["H07"])
    assert len(register.unresolved_for("H01")) == 1
    assert len(register.unresolved_for("H07")) == 2


def test_capping_leaves_strained_and_excluded_alone():
    register = ConflictRegister()
    register.add(Category.X_CHROMOSOME, "M1", "x", stage="phasing")
    for verdict in (Verdict.STRAINED, Verdict.EXCLUDED):
        capped, note = register.cap_verdict("H01", verdict)
        assert capped is verdict and note == ""


def test_register_rows_render_blank_for_an_unresolved_resolution():
    register = ConflictRegister()
    register.add(Category.X_CHROMOSOME, "M1", "x", stage="phasing")
    row = register.rows()[0]
    assert row["resolution"] == "BLANK"
    assert row["bears_on"] == "ALL"
    assert row["resolved"] == "false"


# --- the platform's own parental phasing (Ancestry SideView) ---------------


def mk_no_segments(match_id, reported, total_cm=210.0):
    """A match as an Ancestry shared-match export gives it: a total, a parent
    side, and no coordinates at all."""
    return Match(
        match_id=match_id,
        kit_id="KIT1",
        total_cm=total_cm,
        platform=Platform.ANCESTRY,
        provenance=Provenance(Path("a.csv"), date(2026, 12, 22), Platform.ANCESTRY, "test"),
        total_cm_unweighted=Missing(Reason.NOT_SUPPLIED),
        segment_count=Missing(Reason.NOT_SUPPLIED),
        longest_segment_cm=Missing(Reason.NOT_SUPPLIED),
        x_cm=Missing(Reason.PLATFORM_LACKS_FIELD),
        segments=(),
        reported_parent_side=reported,
    )


def run(dataset, config, audit, register, **kw):
    return phase(
        dataset, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=["MATREL"], work_dir=Path("/tmp"), **kw,
    )


@pytest.mark.parametrize(
    "reported,expected",
    [
        ("Paternal", Side.PATERNAL_CANDIDATE),
        ("paternal side", Side.PATERNAL_CANDIDATE),
        ("Father's side", Side.PATERNAL_CANDIDATE),
        ("Maternal", Side.MATERNAL),
        ("mother", Side.MATERNAL),
    ],
)
def test_a_platform_parent_side_phases_a_match_with_no_segments(
    synthetic, config, audit, register, reported, expected
):
    """Spec 11: SideView is parental phasing done upstream. Without this the
    match carries no side, reaches no pool, and is scored by nothing."""
    synthetic.matches.append(mk_no_segments("ANC1", reported))
    phased = run(synthetic, config, audit, register)
    assert {m.match_id: m.side for m in phased.matches}["ANC1"] is expected


def test_a_platform_phased_paternal_match_reaches_the_paternal_pool(
    synthetic, config, audit, register
):
    """The point of the exercise: scoring operates on the paternal pool only."""
    synthetic.matches.append(mk_no_segments("ANC1", "Paternal"))
    assert "ANC1" in {m.match_id for m in paternal_pool(run(synthetic, config, audit, register))}


@pytest.mark.parametrize("reported", ["Parent 1", "Parent 2", "", "unknown", "both"])
def test_a_label_that_names_no_parent_is_not_guessed_at(
    synthetic, config, audit, register, reported
):
    """Ancestry also labels sides Parent 1 / Parent 2, which withhold WHICH
    parent. Mapping those would invent the one fact the label omits."""
    synthetic.matches.append(mk_no_segments("ANC1", reported))
    phased = run(synthetic, config, audit, register)
    assert {m.match_id: m.side for m in phased.matches}["ANC1"] is Side.UNASSIGNED


def test_a_missing_parent_side_still_goes_unassigned(synthetic, config, audit, register):
    synthetic.matches.append(mk_no_segments("ANC1", Missing(Reason.PLATFORM_LACKS_FIELD)))
    phased = run(synthetic, config, audit, register)
    assert {m.match_id: m.side for m in phased.matches}["ANC1"] is Side.UNASSIGNED


def test_the_config_flag_turns_the_whole_behaviour_off(synthetic, config, audit, register):
    """A switch that cannot be switched off protects nothing (spec 12.1)."""
    config.data["phasing"]["accept_platform_parent_side"] = False
    synthetic.matches.append(mk_no_segments("ANC1", "Paternal"))
    phased = run(synthetic, config, audit, register)
    assert {m.match_id: m.side for m in phased.matches}["ANC1"] is Side.UNASSIGNED


def test_the_engines_own_phasing_wins_and_the_disagreement_is_registered(
    synthetic, config, audit, register
):
    """Spec 8.3: an unresolved conflict is carried, not resolved silently.
    MAT1 sits inside the known maternal region, so subtraction says MATERNAL
    whatever the platform claims."""
    sides = {m.match_id: m for m in synthetic.matches}
    synthetic.matches[synthetic.matches.index(sides["MAT1"])] = replace(
        sides["MAT1"], platform=Platform.ANCESTRY, reported_parent_side="Paternal"
    )
    phased = run(synthetic, config, audit, register)
    assert {m.match_id: m.side for m in phased.matches}["MAT1"] is Side.MATERNAL
    disagreements = [
        c for c in register.conflicts if c.category == Category.PLATFORM_DISAGREEMENT
    ]
    assert disagreements and disagreements[0].subject == "MAT1"
    assert "NOT reclassified" in disagreements[0].detail


def test_the_x_filter_still_fires_on_a_platform_phased_match(
    synthetic, config, audit, register
):
    """Spec 4.2 must not be bypassed by the new route into the paternal pool."""
    match = mk_no_segments("ANC1", "Paternal")
    synthetic.matches.append(replace(match, x_cm=14.0))
    run(synthetic, config, audit, register)
    assert [c for c in register.conflicts if c.category == Category.X_CHROMOSOME]


def test_platform_parent_side_reads_none_when_there_is_nothing_to_read():
    assert platform_parent_side(mk_no_segments("A", None)) is None
    assert platform_parent_side(mk_no_segments("A", Missing(Reason.NOT_SUPPLIED))) is None
