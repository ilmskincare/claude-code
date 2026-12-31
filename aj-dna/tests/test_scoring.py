"""Scoring tests (spec 12.2): known relationship pairs recover the published percentiles."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest

from ajdna.conflicts import Category, ConflictRegister
from ajdna.external import PedsimRequest, pedsim_preflight, probe
from ajdna.hypothesis import DescentPath, Hypothesis, HypothesisError, Prediction, load_hypotheses
from ajdna.identity import IdentityLeak, assert_identity_free
from ajdna.missing import Missing, Reason, is_missing, reason_of
from ajdna.scoring import (
    NoteCode,
    SimulateBackend,
    TableBackend,
    make_backend,
    probabilities,
    rank,
    score_hypothesis,
    score_tester,
)
from ajdna.types import Band, Match, Platform, Provenance, Sex, Verdict


def mk(match_id, total_cm, longest, band=Band.RELIABLE):
    return Match(
        match_id=match_id,
        kit_id="KIT1",
        total_cm=total_cm,
        platform=Platform.FTDNA,
        provenance=Provenance(Path("t.csv"), date(2026, 12, 22), Platform.FTDNA, "test"),
        total_cm_unweighted=Missing(Reason.PLATFORM_LACKS_FIELD),
        segment_count=12,
        longest_segment_cm=longest,
        x_cm=0.0,
        confidence_band=band,
    )


def path(g1, g2, half=False, sexes=("M",)):
    return DescentPath(
        common_ancestors=("A1", "A2"),
        subject_generations=g1,
        match_generations=g2,
        sexes=tuple(Sex(s) for s in sexes) if sexes else (),
        half=half,
    )


# ------------------------------------------------------- published percentiles


@pytest.mark.parametrize(
    "relationship,g1,g2",
    [("1C", 2, 2), ("2C", 3, 3), ("2C1R", 3, 4), ("3C", 4, 4), ("4C", 5, 5)],
)
def test_the_published_mean_sits_at_the_median(reference, audit, relationship, g1, g2):
    """A pair sharing the published mean reads at the 50th percentile."""
    backend = TableBackend(reference=reference, audit=audit)
    result = backend.distributions([path(g1, g2)], label="t")
    assert result.label == relationship
    assert result.backend_used == "table"
    published = reference.relationships.get(relationship)
    assert result.total.percentile(published.total.mean) == pytest.approx(0.5)
    assert result.longest.percentile(published.longest.mean) == pytest.approx(0.5)


@pytest.mark.parametrize("relationship", ["1C", "2C", "3C", "4C"])
def test_the_published_extremes_sit_at_the_ends(reference, relationship):
    row = reference.relationships.get(relationship)
    assert row.total.percentile(row.total.minimum) == 0.0
    assert row.total.percentile(row.total.maximum) == 1.0


def test_a_hypothesis_reads_the_table_row_its_generations_name(reference, audit):
    """2C and 1C2R share a coefficient; the generation pair separates them."""
    backend = TableBackend(reference=reference, audit=audit)
    two_c = backend.distributions([path(3, 3)], label="t").label
    one_c_two_r = backend.distributions([path(2, 4)], label="t").label
    assert two_c == "2C" and one_c_two_r == "1C2R"


def test_half_paths_halve_the_coefficient():
    assert path(1, 1, half=True).coefficient == pytest.approx(0.25)
    assert path(1, 1).coefficient == pytest.approx(0.5)


# ------------------------------------------------------------ the hypothesis


def test_a_hypothesis_is_a_set_of_paths_not_a_label(project_root):
    # project_root, not a bare relative path: the latter only resolves when
    # pytest happens to be run from inside aj-dna/.
    hypotheses = load_hypotheses(project_root / "hypotheses.example.yaml")
    multi = next(h for h in hypotheses if len(h.paths) > 1)
    assert multi.combined_coefficient() == pytest.approx(
        sum(p.coefficient for p in multi.paths)
    )


def test_sharing_is_additive_across_paths(config):
    """Spec 6.1: expected sharing is additive across distinct inheritance paths."""
    one = Hypothesis("H1", (path(3, 3),), (Prediction("T1"),))
    two = Hypothesis("H2", (path(3, 3), path(4, 4)), (Prediction("T1"),))
    genome = config.float_("genome.total_cm")
    assert two.expected_cm(genome) > one.expected_cm(genome)
    assert two.expected_cm(genome) == pytest.approx(
        one.expected_cm(genome) + path(4, 4).coefficient * genome
    )


def test_a_hypothesis_with_no_paths_is_refused(tmp_path):
    bad = tmp_path / "h.yaml"
    bad.write_text("hypotheses:\n  - hypothesis_id: H1\n    predictions:\n      - tester_id: T1\n")
    with pytest.raises(HypothesisError) as exc:
        load_hypotheses(bad)
    assert "set of paths" in str(exc.value)


def test_a_hypothesis_with_no_predictions_is_refused(tmp_path):
    bad = tmp_path / "h.yaml"
    bad.write_text(
        "hypotheses:\n  - hypothesis_id: H1\n    paths:\n"
        "      - subject_generations: 3\n        match_generations: 3\n"
    )
    with pytest.raises(HypothesisError) as exc:
        load_hypotheses(bad)
    assert "nothing can be scored" in str(exc.value)


def _yaml_path(tmp_path, ancestors: str, half: str = "") -> Path:
    """A one-path hypothesis file with the given common_ancestors and half flag."""
    bad = tmp_path / "h.yaml"
    bad.write_text(
        "hypotheses:\n  - hypothesis_id: H1\n    paths:\n"
        f"      - common_ancestors: {ancestors}\n{half}"
        "        subject_generations: 3\n        match_generations: 3\n"
        "    predictions:\n      - tester_id: T1\n"
    )
    return bad


def test_one_common_ancestor_without_the_half_flag_is_refused(tmp_path):
    """``half`` is an explicit flag, so it can disagree with the ancestors named.

    Left unchecked the path scores at twice its true coefficient, which is how
    a half hypothesis once ranked level with its full counterpart.
    """
    with pytest.raises(HypothesisError) as exc:
        load_hypotheses(_yaml_path(tmp_path, "[A1]"))
    assert "one common ancestor" in str(exc.value)
    assert "half: true" in str(exc.value)


def test_the_half_flag_with_a_couple_is_refused(tmp_path):
    with pytest.raises(HypothesisError) as exc:
        load_hypotheses(_yaml_path(tmp_path, "[A1, A2]", "        half: true\n"))
    assert "single shared ancestor" in str(exc.value)


def test_more_than_two_common_ancestors_is_refused(tmp_path):
    with pytest.raises(HypothesisError) as exc:
        load_hypotheses(_yaml_path(tmp_path, "[A, B, C]"))
    assert "one (half) or" in str(exc.value)


@pytest.mark.parametrize(
    "ancestors,half,expected_coeff",
    [("[A1, A2]", "", 0.03125), ("[A1]", "        half: true\n", 0.015625)],
)
def test_the_matching_forms_load_and_halve_the_coefficient(
    tmp_path, ancestors, half, expected_coeff
):
    """A check that only rejects is not enough: prove the legal forms still work
    and that the half form is genuinely worth half the full one."""
    loaded = load_hypotheses(_yaml_path(tmp_path, ancestors, half))
    assert loaded[0].paths[0].coefficient == pytest.approx(expected_coeff)


def test_a_half_path_is_not_described_as_a_couple(tmp_path):
    loaded = load_hypotheses(_yaml_path(tmp_path, "[A1]", "        half: true\n"))
    described = loaded[0].paths[0].describe()
    assert "half, single ancestor" in described
    assert "couple" not in described


def test_over_sharing_does_not_reject_a_hypothesis(reference, config, audit, register):
    """Spec 6.2: exceeding a single-path expectation is the modal case here."""
    hypothesis = Hypothesis("H1", (path(4, 4),), (Prediction("T1"),))   # 3C, mean 113.1
    over = mk("T1", total_cm=300.0, longest=60.0)                      # inside 0-361
    backend = TableBackend(reference=reference, audit=audit)
    score = score_hypothesis(hypothesis, [over], backend, config, audit, register)
    assert score.verdict is not Verdict.EXCLUDED


def test_sexes_are_reported_as_incomplete_when_absent():
    bare = DescentPath(("A1", "A2"), 3, 3, sexes=())
    hypothesis = Hypothesis("H1", (bare,), (Prediction("T1"),))
    completeness = hypothesis.sex_completeness()
    assert completeness["complete"] is False
    assert "sex-averaged map will mis-state" in completeness["note"]


def test_sexes_are_complete_when_every_meiosis_is_given():
    full = DescentPath(("A1", "A2"), 2, 2, sexes=(Sex.M, Sex.M, Sex.F, Sex.M))
    assert full.sexes_complete is True
    assert Hypothesis("H1", (full,), (Prediction("T1"),)).sex_completeness()["complete"] is True


# -------------------------------------------------------- asymmetric penalty


def test_under_and_over_prediction_are_penalised_asymmetrically(reference, config, audit):
    """Spec 6.5 item 5, as configured: predicted-above-observed is penalised harder.

    The two multipliers are configuration, so the asymmetry can be reversed
    without a code change; see docs/asymmetry.md for why the spec's wording is
    ambiguous and which reading is implemented.
    """
    backend = TableBackend(reference=reference, audit=audit)
    row = reference.relationships.get("2C")
    mean = row.total.mean
    # Equal percentile distance either side of the mean.
    below = mk("T_LOW", total_cm=mean - 0.25 * (mean - row.total.minimum), longest=row.longest.mean)
    above = mk("T_HIGH", total_cm=mean + 0.25 * (row.total.maximum - mean), longest=row.longest.mean)
    low = score_tester(below, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    high = score_tester(above, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    assert low.direction_total == "PREDICTED_ABOVE_OBSERVED"
    assert high.direction_total == "PREDICTED_BELOW_OBSERVED"
    assert float(low.component_total) < float(high.component_total)


# The asymmetry at the tails. The test above sits a quarter of the way out from the
# mean, the one region where the exponent alone separates the two directions. A
# verdict is decided at and beyond the published bounds, so these go there.

TAIL_ROWS = [("1C", 2, 2), ("2C", 3, 3)]     # both have a minimum above zero


def _tail_score(reference, config, audit, relationship, g1, g2, *, total=None, longest=None):
    row = reference.relationships.get(relationship)
    match = mk(
        "T",
        total_cm=row.total.mean if total is None else total(row.total),
        longest=row.longest.mean if longest is None else longest(row.longest),
    )
    backend = TableBackend(reference=reference, audit=audit)
    return score_tester(match, [path(g1, g2)], backend, config, audit, hypothesis_id="H")


@pytest.mark.parametrize("relationship,g1,g2", TAIL_ROWS)
@pytest.mark.parametrize("fraction", [0.10, 0.02, 0.001])
def test_the_asymmetry_holds_all_the_way_out_to_the_published_bounds(
    reference, config, audit, relationship, g1, g2, fraction
):
    """Equal tail probability either side, right up against each bound."""
    low = _tail_score(
        reference, config, audit, relationship, g1, g2,
        total=lambda d: d.minimum + 2 * fraction * (d.mean - d.minimum),
    )
    high = _tail_score(
        reference, config, audit, relationship, g1, g2,
        total=lambda d: d.maximum - 2 * fraction * (d.maximum - d.mean),
    )
    assert low.direction_total == "PREDICTED_ABOVE_OBSERVED"
    assert high.direction_total == "PREDICTED_BELOW_OBSERVED"
    assert float(high.component_total) == pytest.approx(fraction)
    assert float(low.component_total) == pytest.approx(
        fraction ** config.float_("scoring.penalty_predicted_above_observed")
    )
    assert 0.0 < float(low.component_total) < float(high.component_total)


@pytest.mark.parametrize("relationship,g1,g2", TAIL_ROWS)
@pytest.mark.parametrize(
    "where", [lambda d: d.minimum, lambda d: d.minimum - 1.0, lambda d: d.minimum / 2],
    ids=["at_minimum", "below_minimum", "far_below_minimum"],
)
@pytest.mark.parametrize("statistic", ["total", "longest"])
def test_a_shortfall_at_or_beyond_the_published_minimum_is_fatal(
    reference, config, audit, register, relationship, g1, g2, where, statistic
):
    """The hard side: endogamy adds sharing, so nothing explains too little."""
    score = _tail_score(reference, config, audit, relationship, g1, g2, **{statistic: where})
    assert getattr(score, f"direction_{statistic}") == "PREDICTED_ABOVE_OBSERVED"
    assert float(getattr(score, f"component_{statistic}")) == 0.0
    assert float(score.score) == 0.0
    hypothesis = Hypothesis("H1", (path(g1, g2),), (Prediction("T"),))
    row = reference.relationships.get(relationship)
    match = mk(
        "T",
        total_cm=where(row.total) if statistic == "total" else row.total.mean,
        longest=where(row.longest) if statistic == "longest" else row.longest.mean,
    )
    backend = TableBackend(reference=reference, audit=audit)
    verdict = score_hypothesis(hypothesis, [match], backend, config, audit, register).verdict
    assert verdict is Verdict.EXCLUDED


# Spec 6.2 / 6.5 item 5: an excess is tolerable, because background relatedness and
# undiscovered paths only ever add sharing. The piecewise CDF returns exactly 1.0 at
# the published maximum, so the upper tail is exactly 0.0 there; the component is
# floored at scoring.oversharing_component_floor instead of scoring 0.0, and the
# verdict is capped at scoring.oversharing_verdict_cap (docs/asymmetry.md). These
# tests were xfail(strict) while that excess was scored 0.0 / EXCLUDED like a shortfall.


@pytest.mark.parametrize("relationship,g1,g2", TAIL_ROWS)
@pytest.mark.parametrize(
    "where", [lambda d: d.maximum, lambda d: d.maximum + 1.0, lambda d: d.maximum * 1.5],
    ids=["at_maximum", "above_maximum", "far_above_maximum"],
)
@pytest.mark.parametrize("statistic", ["total", "longest"])
def test_an_excess_at_or_beyond_the_published_maximum_keeps_a_positive_component(
    reference, config, audit, relationship, g1, g2, where, statistic
):
    score = _tail_score(reference, config, audit, relationship, g1, g2, **{statistic: where})
    assert getattr(score, f"direction_{statistic}") == "PREDICTED_BELOW_OBSERVED"
    assert float(getattr(score, f"component_{statistic}")) > 0.0
    assert float(score.score) > 0.0


@pytest.mark.parametrize("relationship,g1,g2", TAIL_ROWS)
def test_an_excess_beyond_the_published_maximum_does_not_exclude_a_hypothesis(
    reference, config, audit, register, relationship, g1, g2
):
    """Spec 6.2 at the bound, where test_over_sharing_does_not_reject_a_hypothesis is not."""
    row = reference.relationships.get(relationship)
    hypothesis = Hypothesis("H1", (path(g1, g2),), (Prediction("T"),))
    over = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.mean)
    backend = TableBackend(reference=reference, audit=audit)
    score = score_hypothesis(hypothesis, [over], backend, config, audit, register)
    assert float(score.likelihood) > 0.0
    assert score.verdict is not Verdict.EXCLUDED


def test_the_oversharing_floor_and_cap_are_configured(config):
    assert config.float_("scoring.oversharing_component_floor") == 0.05
    assert Verdict(config.str_("scoring.oversharing_verdict_cap")) is Verdict.STRAINED


@pytest.mark.parametrize("statistic", ["total", "longest"])
def test_a_floored_excess_component_is_flagged_and_names_the_published_maximum(
    reference, config, audit, statistic
):
    row = reference.relationships.get("2C")
    score = _tail_score(
        reference, config, audit, "2C", 3, 3, **{statistic: lambda d: d.maximum + 1.0}
    )
    floor = config.float_("scoring.oversharing_component_floor")
    assert float(getattr(score, f"component_{statistic}")) == floor
    assert getattr(score, f"excess_floored_{statistic}") is True
    other = "longest" if statistic == "total" else "total"
    assert getattr(score, f"excess_floored_{other}") is False
    assert score.excess_floored is True
    assert score.has_note(NoteCode.OVERSHARING_FLOORED)
    maximum = getattr(row, statistic).maximum
    assert f"published maximum {maximum:g} cM" in score.note
    assert "oversharing_component_floor" in score.note
    model = [e for e in audit.of_kind("model") if e["backend"] == "table"][-1]["detail"]
    assert model[f"excess_floored_{statistic}"] is True
    assert "OVERSHARING_FLOORED" in model["notes"]


def test_the_floor_is_read_from_configuration(reference, config, audit):
    config.data["scoring"]["oversharing_component_floor"] = 0.11
    score = _tail_score(reference, config, audit, "2C", 3, 3, total=lambda d: d.maximum)
    assert float(score.component_total) == 0.11
    config.data["scoring"]["oversharing_component_floor"] = 0.0
    with pytest.raises(ValueError, match="oversharing_component_floor"):
        _tail_score(reference, config, audit, "2C", 3, 3, total=lambda d: d.maximum)


def test_an_observation_inside_the_published_range_is_never_floored(reference, config, audit):
    """The floor applies at or beyond the published maximum, not to a small upper tail."""
    score = _tail_score(
        reference, config, audit, "2C", 3, 3,
        total=lambda d: d.maximum - 2 * 0.001 * (d.maximum - d.mean),
    )
    assert float(score.component_total) == pytest.approx(0.001)
    assert score.excess_floored is False
    assert not score.has_note(NoteCode.OVERSHARING_FLOORED)


def test_the_component_veto_does_not_fire_on_a_floored_excess(reference, config, audit):
    """Even with the floor configured BELOW the veto, a floored excess never vetoes."""
    config.data["scoring"]["oversharing_component_floor"] = 0.01
    veto = config.float_("scoring.component_veto")
    assert 0.01 < veto
    score = _tail_score(reference, config, audit, "2C", 3, 3, total=lambda d: d.maximum * 1.5)
    assert float(score.component_total) == 0.01
    assert not score.has_note(NoteCode.COMPONENT_VETO)
    w_total = config.float_("scoring.weight_total_cm")
    w_longest = config.float_("scoring.weight_longest_cm")
    # The weighted geometric mean of the floor and the longest segment at its mean.
    expected = math.exp(w_total * math.log(0.01) + w_longest * math.log(0.5))
    assert float(score.score) == pytest.approx(expected)
    assert float(score.score) > 0.01


def test_the_veto_still_fires_on_the_other_statistic_of_a_floored_row(
    reference, config, audit, register
):
    """An excess on the total does not shelter a near-impossible longest segment."""
    row = reference.relationships.get("2C")
    span = row.longest.mean - row.longest.minimum
    # A 1 per cent lower tail. This was 0.2 * span, a 10 per cent tail, which the veto
    # caught only while it was compared with the tail CUBED; a one-in-ten event is not
    # near-impossible and is no longer vetoed (see the calibration tests).
    match = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.minimum + 0.02 * span)
    backend = TableBackend(reference=reference, audit=audit)
    score = score_tester(match, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    assert score.excess_floored_total is True
    assert 0.0 < float(score.component_longest) < config.float_("scoring.component_veto")
    assert float(score.score) == pytest.approx(float(score.component_longest))
    assert score.has_note(NoteCode.COMPONENT_VETO) and score.has_note(NoteCode.OVERSHARING_FLOORED)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    verdict = score_hypothesis(hypothesis, [match], backend, config, audit, register).verdict
    assert verdict is Verdict.EXCLUDED


def test_a_vetoed_row_says_it_was_vetoed(reference, config, audit):
    """The veto's note used to be overwritten by the penalty note on the next line."""
    score = _tail_score(
        reference, config, audit, "2C", 3, 3,
        # A 1 per cent lower tail (was 0.2, a 10 per cent tail: see above).
        total=lambda d: d.minimum + 0.02 * (d.mean - d.minimum),
    )
    veto = config.float_("scoring.component_veto")
    assert 0.0 < float(score.component_total) < veto
    assert float(score.score) == pytest.approx(float(score.component_total))
    assert score.has_note(NoteCode.COMPONENT_VETO)
    assert "scoring.component_veto" in score.note and "stands alone" in score.note
    # The penalty note it used to be replaced by is still there, beside it.
    assert "penalty exponent" in score.note
    unvetoed = _tail_score(reference, config, audit, "2C", 3, 3)
    assert not unvetoed.has_note(NoteCode.COMPONENT_VETO)
    assert "component_veto" not in unvetoed.note


def test_a_floored_excess_caps_the_verdict_below_consistent(reference, config, audit, register):
    row = reference.relationships.get("2C")
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    backend = TableBackend(reference=reference, audit=audit)
    over = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.mean)
    score = score_hypothesis(hypothesis, [over], backend, config, audit, register)
    # The likelihood alone would read CONSISTENT; the cap is what stops it.
    assert float(score.likelihood) >= config.float_("scoring.verdict_consistent_min_likelihood")
    assert score.verdict is Verdict.STRAINED
    assert "oversharing_verdict_cap" in score.reason and "T" in score.reason
    # The same tester just inside the range, with the same likelihood or better, is not capped.
    inside = mk("T", total_cm=row.total.mean, longest=row.longest.mean)
    assert (
        score_hypothesis(hypothesis, [inside], backend, config, audit, register).verdict
        is Verdict.CONSISTENT
    )


def test_one_floored_tester_caps_a_hypothesis_the_others_would_carry(
    reference, config, audit, register
):
    row = reference.relationships.get("2C")
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"), Prediction("T2")))
    backend = TableBackend(reference=reference, audit=audit)
    pool = [
        mk("T1", total_cm=row.total.mean, longest=row.longest.mean),
        mk("T2", total_cm=row.total.maximum * 1.5, longest=row.longest.mean),
    ]
    score = score_hypothesis(hypothesis, pool, backend, config, audit, register)
    assert float(score.likelihood) >= config.float_("scoring.verdict_consistent_min_likelihood")
    assert score.verdict is Verdict.STRAINED
    assert "T2" in score.reason and "T1," not in score.reason


def test_an_excess_alone_never_excludes_whatever_the_floor(reference, config, audit, register):
    """Total far above the maximum and no longest segment: 0.05 x degraded_weight is
    under the exclusion threshold, and the hypothesis is still not EXCLUDED on it."""
    row = reference.relationships.get("2C")
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    backend = TableBackend(reference=reference, audit=audit)
    over = mk("T", total_cm=row.total.maximum * 1.5, longest=Missing(Reason.NOT_SUPPLIED))
    score = score_hypothesis(hypothesis, [over], backend, config, audit, register)
    assert 0.0 < float(score.likelihood) <= config.float_(
        "scoring.verdict_excluded_max_likelihood"
    )
    assert score.verdict is Verdict.STRAINED
    assert "spec 6.2" in score.reason and "not EXCLUDED" in score.reason
    # And with a floor far under every threshold, on both statistics at once.
    config.data["scoring"]["oversharing_component_floor"] = 1e-6
    both = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.maximum + 1.0)
    score = score_hypothesis(hypothesis, [both], backend, config, audit, register)
    assert float(score.likelihood) == pytest.approx(1e-6)
    assert score.verdict is Verdict.STRAINED


def test_an_excess_does_not_rescue_a_shortfall_on_the_other_statistic(
    reference, config, audit, register
):
    row = reference.relationships.get("2C")
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    backend = TableBackend(reference=reference, audit=audit)
    match = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.minimum)
    score = score_hypothesis(hypothesis, [match], backend, config, audit, register)
    (tester,) = score.testers
    assert tester.excess_floored_total is True and tester.excess_floored_longest is False
    assert float(tester.component_longest) == 0.0
    assert float(score.likelihood) == 0.0
    assert score.verdict is Verdict.EXCLUDED


@pytest.mark.parametrize("statistic", ["total", "longest"])
def test_a_shortfall_is_never_floored_or_flagged(reference, config, audit, statistic):
    score = _tail_score(reference, config, audit, "2C", 3, 3, **{statistic: lambda d: d.minimum})
    assert float(getattr(score, f"component_{statistic}")) == 0.0
    assert score.excess_floored is False
    assert not score.has_note(NoteCode.OVERSHARING_FLOORED)
    assert float(score.score) == 0.0
    assert float(score.score_excluding_excess) == 0.0


def test_the_verdict_cap_must_be_an_intermediate_verdict(reference, config, audit, register):
    row = reference.relationships.get("2C")
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    backend = TableBackend(reference=reference, audit=audit)
    over = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.mean)
    for bad in ("CONSISTENT", "EXCLUDED", "PLAUSIBLE"):
        config.data["scoring"]["oversharing_verdict_cap"] = bad
        with pytest.raises(ValueError, match="oversharing_verdict_cap"):
            score_hypothesis(hypothesis, [over], backend, config, audit, register)


def test_a_blended_multi_path_row_with_no_n_is_floored_on_an_excess(
    reference, config, audit, register
):
    """The floor is configuration, so a blended row whose n is BLANK needs no n."""
    paths = (path(3, 3), path(4, 4))
    backend = TableBackend(reference=reference, audit=audit)
    blended = backend.distributions(paths, label="probe")
    assert is_missing(blended.total.n) and is_missing(blended.longest.n)
    match = mk("T", total_cm=blended.total.maximum + 5.0, longest=blended.longest.mean)
    tester = score_tester(match, paths, backend, config, audit, hypothesis_id="H")
    assert tester.excess_floored_total is True
    assert float(tester.component_total) == config.float_("scoring.oversharing_component_floor")
    assert float(tester.score) > 0.0
    assert f"{blended.total.maximum:g} cM" in tester.note
    hypothesis = Hypothesis("H1", paths, (Prediction("T"),))
    score = score_hypothesis(hypothesis, [match], backend, config, audit, register)
    assert score.verdict is Verdict.STRAINED


def test_the_floor_flag_and_the_note_reach_the_hypotheses_table(
    reference, config, audit, register
):
    from ajdna.report import HYPOTHESIS_COLUMNS, hypothesis_rows

    row = reference.relationships.get("2C")
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    backend = TableBackend(reference=reference, audit=audit)
    over = mk("T", total_cm=row.total.maximum + 1.0, longest=row.longest.mean)
    score = score_hypothesis(hypothesis, [over], backend, config, audit, register)
    (out,) = hypothesis_rows([score], [over], probabilities([score]))
    assert {"excess_floored", "tester_note"} <= set(HYPOTHESIS_COLUMNS)
    assert out["excess_floored"] == "total"
    assert "OVERSHARING_FLOORED" in out["tester_note"]
    assert out["verdict"] == "STRAINED"


def test_each_row_records_a_direction_for_both_statistics(reference, config, audit):
    """One field per statistic: the total and the longest segment can disagree."""
    backend = TableBackend(reference=reference, audit=audit)
    row = reference.relationships.get("2C")
    mixed = mk("T", total_cm=row.total.mean * 0.5, longest=row.longest.maximum * 0.9)
    score = score_tester(mixed, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    assert score.direction_total == "PREDICTED_ABOVE_OBSERVED"
    assert score.direction_longest == "PREDICTED_BELOW_OBSERVED"
    # The reported primary direction is the longest segment's.
    assert score.direction == score.direction_longest


def test_the_penalty_exponents_are_configured(config):
    assert config.float_("scoring.penalty_predicted_above_observed") == 3.0
    assert config.float_("scoring.penalty_predicted_below_observed") == 1.0


def test_reversing_the_asymmetry_needs_no_code_change(reference, config, audit):
    backend = TableBackend(reference=reference, audit=audit)
    row = reference.relationships.get("2C")
    below = mk("T", total_cm=row.total.mean * 0.5, longest=row.longest.mean)
    first = score_tester(below, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    config.data["scoring"]["penalty_predicted_above_observed"] = 1.0
    config.data["scoring"]["penalty_predicted_below_observed"] = 3.0
    second = score_tester(below, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    assert float(second.component_total) > float(first.component_total)


def test_longest_segment_outweighs_total(config):
    """Spec 4.3: longest segment is the primary statistic, total secondary."""
    assert config.float_("scoring.weight_longest_cm") > config.float_("scoring.weight_total_cm")
    assert config.float_("scoring.weight_longest_cm") + config.float_(
        "scoring.weight_total_cm"
    ) == pytest.approx(1.0)


# ------------------------------------------------------------------ bands


def test_noise_is_excluded_from_scoring(reference, config, audit, register):
    """Spec 6.5 item 6: exclude NOISE."""
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("NOISY"),))
    noisy = mk("NOISY", total_cm=9.0, longest=7.0, band=Band.NOISE)
    backend = TableBackend(reference=reference, audit=audit)
    score = score_hypothesis(hypothesis, [noisy], backend, config, audit, register)
    assert score.testers == ()
    assert "NOISE" in score.reason
    assert is_missing(score.likelihood)


def test_degraded_is_included_with_reduced_weight(reference, config, audit):
    backend = TableBackend(reference=reference, audit=audit)
    degraded = mk("D", total_cm=200.0, longest=40.0, band=Band.DEGRADED)
    reliable = mk("R", total_cm=200.0, longest=40.0, band=Band.RELIABLE)
    d = score_tester(degraded, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    r = score_tester(reliable, [path(3, 3)], backend, config, audit, hypothesis_id="H")
    assert d.weight == config.float_("bands.degraded_weight") < r.weight == 1.0


def test_a_degraded_tester_cannot_carry_a_hypothesis_alone(reference, config, audit, register):
    """A DEGRADED match may not independently support a conclusion."""
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("D"),))
    backend = TableBackend(reference=reference, audit=audit)
    degraded = mk("D", total_cm=272.04, longest=48.62, band=Band.DEGRADED)
    score = score_hypothesis(hypothesis, [degraded], backend, config, audit, register)
    assert all(t.band is Band.DEGRADED for t in score.testers)
    assert all(t.weight < 1.0 for t in score.testers)


# ------------------------------------------------------------ the firewall


def test_identity_metadata_cannot_reach_a_score():
    """Spec 1.2, enforced in code rather than by convention."""
    with pytest.raises(IdentityLeak):
        assert_identity_free({"match_id": "M1", "surnames": ("Saiger",)}, where="test")
    with pytest.raises(IdentityLeak):
        assert_identity_free({"match_id": "M1", "places": ("Tilsit",)}, where="test")
    assert_identity_free({"match_id": "M1", "total_cm": 100.0}, where="test")


def test_the_match_type_carries_no_identity_field():
    from dataclasses import fields

    from ajdna.identity import FORBIDDEN_FIELDS

    assert not {f.name for f in fields(Match)} & FORBIDDEN_FIELDS


# ------------------------------------------------------------- the verdicts


def test_verdicts_come_from_configured_thresholds(reference, config, audit, register):
    backend = TableBackend(reference=reference, audit=audit)
    row = reference.relationships.get("2C")
    exact = mk("T1", total_cm=row.total.mean, longest=row.longest.mean)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"),))
    score = score_hypothesis(hypothesis, [exact], backend, config, audit, register)
    assert float(score.likelihood) >= config.float_("scoring.verdict_consistent_min_likelihood")
    assert score.verdict is Verdict.CONSISTENT
    assert "published range" in score.reason


def test_an_unresolved_conflict_blocks_a_consistent_verdict(reference, config, audit):
    """Spec 8.3, enforced at the point the verdict is emitted."""
    register = ConflictRegister()
    register.add(Category.X_CHROMOSOME, "T1", "x_cm 18.2 on a paternal candidate", stage="phasing")
    backend = TableBackend(reference=reference, audit=audit)
    row = reference.relationships.get("2C")
    exact = mk("T1", total_cm=row.total.mean, longest=row.longest.mean)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"),))
    score = score_hypothesis(hypothesis, [exact], backend, config, audit, register)
    assert score.verdict is Verdict.STRAINED
    assert "capped from CONSISTENT" in score.reason
    assert score.conflicts


def test_every_row_records_its_backend_and_path_model(reference, config, audit, register):
    backend = TableBackend(reference=reference, audit=audit)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"),))
    score = score_hypothesis(hypothesis, [mk("T1", 272.0, 48.0)], backend, config, audit, register)
    assert score.backend == "table"
    assert "coeff=" in score.path_model
    for tester in score.testers:
        assert tester.backend == "table" and tester.path_model


def test_an_excluded_hypothesis_states_the_range_it_was_excluded_against(
    reference, config, audit, register
):
    backend = TableBackend(reference=reference, audit=audit)
    hypothesis = Hypothesis("H1", (path(1, 1),), (Prediction("T1"),))   # full siblings
    far = mk("T1", total_cm=40.0, longest=9.0)
    score = score_hypothesis(hypothesis, [far], backend, config, audit, register)
    assert score.verdict is Verdict.EXCLUDED
    assert "outside the published range" in score.reason


# ---------------------------------------------------------------- ranking


def test_ranking_and_probabilities(reference, config, audit, register):
    backend = TableBackend(reference=reference, audit=audit)
    tester = mk("T1", total_cm=272.04, longest=48.62)    # the 2C mean
    close = Hypothesis("H_CLOSE", (path(3, 3),), (Prediction("T1"),))
    far = Hypothesis("H_FAR", (path(1, 1),), (Prediction("T1"),))
    scores = rank(
        [score_hypothesis(h, [tester], backend, config, audit, register) for h in (far, close)]
    )
    assert scores[0].hypothesis_id == "H_CLOSE"
    probs = probabilities(scores)
    assert probs["H_CLOSE"] > probs["H_FAR"]
    assert sum(float(v) for v in probs.values()) == pytest.approx(1.0)


def test_an_unscorable_hypothesis_is_ranked_last_not_dropped(reference, config, audit, register):
    backend = TableBackend(reference=reference, audit=audit)
    scorable = Hypothesis("H_OK", (path(3, 3),), (Prediction("T1"),))
    absent = Hypothesis("H_NONE", (path(3, 3),), (Prediction("MISSING"),))
    scores = rank(
        [
            score_hypothesis(h, [mk("T1", 272.04, 48.62)], backend, config, audit, register)
            for h in (absent, scorable)
        ]
    )
    assert [s.hypothesis_id for s in scores] == ["H_OK", "H_NONE"]
    assert is_missing(scores[-1].likelihood)
    assert is_missing(probabilities(scores)["H_NONE"])


# ------------------------------------------------------------- simulation


def test_pedsim_is_refused_without_a_sex_specific_map(config):
    """Spec 6.3: a sex-averaged map would mis-state a male-line hypothesis."""
    request = PedsimRequest(
        def_text="def t 1 3\n",
        replicates=10,
        map_file=Missing(Reason.NOT_AVAILABLE, detail="BLANK in config"),
        interference_file="intf.tsv",
        seed=1,
        label="t",
    )
    blocked = pedsim_preflight(request, config)
    assert is_missing(blocked)
    assert "sex-averaged" in str(blocked.detail) or "not on PATH" in str(blocked.detail)


def test_pedsim_config_requires_both_a_map_and_an_interference_model(config):
    assert config.bool_("simulate.require_sex_specific_map") is True
    assert config.bool_("simulate.require_interference_model") is True
    effects = config.get("simulate.published_effects")
    assert effects["interference_sd_reduction"] == pytest.approx(0.104)
    assert effects["sex_specific_map_sd_increase"] == pytest.approx(0.042)
    assert effects["female_to_male_crossover_ratio"] == pytest.approx(1.6)


@pytest.mark.skipif(probe("pedsim").available, reason="ped-sim is installed; see the live test")
def test_simulate_backend_without_pedsim_substitutes_nothing_silently(
    reference, config, audit, tmp_path
):
    """Spec 11: no internal approximation stands in for an absent tool.

    Where Ped-sim is absent the backend may fall back to the table, but the
    substitution is recorded on the row and in the audit log. It is never
    reported as a simulation.
    """
    backend = SimulateBackend(
        reference=reference, audit=audit, config=config, work_dir=tmp_path,
        _fallback=TableBackend(reference=reference, audit=audit),
    )
    result = backend.distributions([path(3, 3)], label="t")
    assert "table backend substituted for simulate" in result.label
    # The backend actually used travels with the result, so the output row
    # cannot claim a simulation that did not happen (spec 6.3).
    assert result.backend_used == "simulate->table"
    substitutions = audit.of_kind("backend_substitution")
    assert substitutions and substitutions[0]["requested"] == "simulate"
    externals = [e for e in audit.of_kind("external") if e["tool"] == "pedsim"]
    assert externals and externals[0]["status"] == "UNAVAILABLE"


@pytest.mark.skipif(probe("pedsim").available, reason="ped-sim is installed")
def test_a_substituted_backend_is_named_on_the_scored_row(reference, config, audit, register, tmp_path):
    """A row must never report 'simulate' where the table was read."""
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"),))
    backend = SimulateBackend(
        reference=reference, audit=audit, config=config, work_dir=tmp_path,
        _fallback=TableBackend(reference=reference, audit=audit),
    )
    score = score_hypothesis(
        hypothesis, [mk("T1", 272.04, 48.62)], backend, config, audit, register
    )
    assert score.backend == "simulate->table"
    assert all(t.backend == "simulate->table" for t in score.testers)
    assert all("substituted" in t.relationship_read for t in score.testers)


@pytest.mark.skipif(probe("pedsim").available, reason="ped-sim is installed")
def test_simulate_backend_with_no_fallback_returns_blank(reference, config, audit, tmp_path):
    backend = SimulateBackend(
        reference=reference, audit=audit, config=config, work_dir=tmp_path, _fallback=None
    )
    result = backend.distributions([path(3, 3)], label="t")
    assert is_missing(result.total)
    assert reason_of(result.total) == Reason.TOOL_ABSENT.value
    assert "No internal substitute" in str(result.total.detail)
    assert result.backend_used == "simulate"


@pytest.mark.skipif(
    not probe("pedsim").available, reason="ped-sim is not installed in this environment"
)
def test_pedsim_output_matches_the_analytic_expectation(reference, config, audit, tmp_path):
    """Spec 12.2: Ped-sim output for a simple pedigree matches the analytic expectation.

    Runs only where ped-sim is installed; otherwise the two tests above assert
    that its absence produces BLANK or a recorded substitution, never a figure
    presented as a simulation.
    """
    backend = SimulateBackend(
        reference=reference, audit=audit, config=config, work_dir=tmp_path, _fallback=None
    )
    result = backend.distributions([path(2, 2)], label="first_cousins")
    assert not is_missing(result.total)
    assert result.backend_used == "simulate"
    analytic = path(2, 2).coefficient * config.float_("genome.total_cm")
    assert result.total.mean == pytest.approx(analytic, rel=0.15)


# ------------------------------------------- cross-pair predictions


def _cross_pair_yaml(tmp_path, cm, between='[Someone, Another]'):
    p = tmp_path / "cross.yaml"
    p.write_text(
        "hypotheses:\n"
        "  - hypothesis_id: X\n"
        "    paths:\n"
        "      - common_ancestors: [A1, A2]\n"
        "        subject_generations: 2\n"
        "        match_generations: 3\n"
        "        sexes: [M, F, F, M, F]\n"
        "    predictions:\n"
        "      - tester_id: PAIR\n"
        f"        observed_total_cm: {cm}\n"
        f"        between: {between}\n"
    )
    return p


def test_a_prediction_can_name_a_pair_the_subject_is_not_in(tmp_path):
    """Under endogamy a pedigree must fit every pair in it, not only the
    pairs holding the subject."""
    h = load_hypotheses(_cross_pair_yaml(tmp_path, 107))[0]
    prediction = h.predictions[0]
    assert prediction.is_cross_pair
    assert prediction.observed_total_cm == 107
    assert prediction.between == ("Someone", "Another")


def test_a_figure_without_a_pair_is_refused(tmp_path):
    """A figure for a pair must name the pair, or no report can say whose
    relationship was tested."""
    p = tmp_path / "bad.yaml"
    p.write_text(
        "hypotheses:\n  - hypothesis_id: X\n    paths:\n"
        "      - common_ancestors: [A1, A2]\n        subject_generations: 2\n"
        "        match_generations: 3\n        sexes: [M, F, F, M, F]\n"
        "    predictions:\n      - tester_id: PAIR\n        observed_total_cm: 107\n"
    )
    with pytest.raises(HypothesisError, match="without `between`"):
        load_hypotheses(p)


def test_a_pair_without_a_figure_is_refused(tmp_path):
    p = tmp_path / "bad2.yaml"
    p.write_text(
        "hypotheses:\n  - hypothesis_id: X\n    paths:\n"
        "      - common_ancestors: [A1, A2]\n        subject_generations: 2\n"
        "        match_generations: 3\n        sexes: [M, F, F, M, F]\n"
        "    predictions:\n      - tester_id: PAIR\n        between: [A, B]\n"
    )
    with pytest.raises(HypothesisError, match="without observed_total_cm"):
        load_hypotheses(p)


def test_negative_sharing_is_refused(tmp_path):
    with pytest.raises(HypothesisError, match="not negative"):
        load_hypotheses(_cross_pair_yaml(tmp_path, -5))


def test_between_takes_exactly_two_names(tmp_path):
    with pytest.raises(HypothesisError, match="exactly two names"):
        load_hypotheses(_cross_pair_yaml(tmp_path, 107, between="[One, Two, Three]"))


def test_an_ordinary_prediction_is_not_a_cross_pair(tmp_path):
    h = load_hypotheses(_yaml_path(tmp_path, "[A1, A2]"))[0]
    assert not h.predictions[0].is_cross_pair
    assert h.predictions[0].observed_total_cm is None


def test_a_blank_primary_statistic_cannot_raise_a_hypothesis(reference, config, audit):
    """A BLANK longest segment used to let the total carry the whole weight, so the
    same observation with NO primary statistic measured outscored the one with it.
    An absent measurement must never improve a hypothesis (spec 3.3), and the primary
    statistic carries 0.7 against the total's 0.3 (spec 4.3)."""
    backend = TableBackend(reference=reference, audit=audit)

    def tester(longest):
        return Match(
            match_id="M0001", kit_id="S", total_cm=57.0, platform=Platform.GEDMATCH_UPLOAD,
            provenance=None, longest_segment_cm=longest, confidence_band=Band.RELIABLE,
        )

    blank = score_tester(
        tester(Missing(Reason.NOT_SUPPLIED)), [path(5, 5)], backend, config, audit,
        hypothesis_id="H",
    )
    measured = score_tester(
        tester(15.6), [path(5, 5)], backend, config, audit, hypothesis_id="H",
    )
    assert float(blank.score) <= float(measured.score), (
        f"a blank primary statistic scored {float(blank.score):.6f}, above the "
        f"{float(measured.score):.6f} the same observation earns with it measured"
    )
    assert "degraded_weight" in str(blank.note), blank.note


def test_the_endogamy_baseline_is_fitted_from_the_survey_not_the_coalescent_floor(reference, config):
    """The coalescent floor is a sanity bound and reads about 1.4 cM at an 8 cM
    threshold - orders of magnitude under what two Ashkenazim actually share. The
    baseline used where pedigree sharing is modelled alone is fitted from the survey
    itself: published mean minus coefficient * genome_cm, which is flat across the
    table because an additive background does not depend on the pedigree path."""
    g = config.float_("genome.total_cm")
    fitted = reference.relationships.endogamy_baseline(
        g, config.float_("scoring.endogamy_residual_max_coefficient")
    )
    floor = reference.background.floor(config.float_("genedrop.min_segment_cm")).coalescent_cm
    assert 30.0 < fitted < 90.0, f"fitted baseline {fitted} is outside the plausible range"
    assert fitted > floor * 10, (
        f"the fitted baseline {fitted:.1f} must not collapse to the coalescent floor {floor:.1f}"
    )
    # and it must be flat: the residual at 3C and at 5C should agree within a factor of 2
    r3 = reference.relationships.get("3C")
    r5 = reference.relationships.get("5C")
    d3 = r3.total.mean - r3.coefficient * g
    d5 = r5.total.mean - r5.coefficient * g
    assert 0.5 < d3 / d5 < 2.0, f"background is not flat: 3C {d3:.1f} vs 5C {d5:.1f}"


@pytest.mark.parametrize("method", ["survey_residual", "coalescent_floor", "none"])
def test_the_analytic_baseline_is_chosen_in_configuration(reference, config, audit, method):
    from ajdna.scoring import analytic_baseline

    config.data["scoring"]["analytic_baseline"] = method
    value = analytic_baseline(reference, config, audit)
    expected = {
        "survey_residual": reference.relationships.endogamy_baseline(
            config.float_("genome.total_cm"),
            config.float_("scoring.endogamy_residual_max_coefficient"),
        ),
        "coalescent_floor": reference.background.floor(
            config.float_("filter.min_segment_cm")
        ).coalescent_cm,
        "none": 0.0,
    }[method]
    assert value == pytest.approx(expected)
    assert audit.of_kind("analytic_baseline")[-1]["method"] == method


def test_an_unknown_analytic_baseline_is_an_error_not_a_default(reference, config, audit):
    from ajdna.scoring import analytic_baseline

    config.data["scoring"]["analytic_baseline"] = "whatever"
    with pytest.raises(ValueError, match="scoring.analytic_baseline"):
        analytic_baseline(reference, config, audit)


def test_the_shipped_baseline_convention_is_the_survey_residual(reference, config, audit):
    from ajdna.scoring import analytic_baseline

    value = analytic_baseline(reference, config, audit)
    floor = reference.background.floor(config.float_("filter.min_segment_cm")).coalescent_cm
    assert value > 30.0 > floor


# --------------------------------------------- cross-platform pooling at score


def _on(match, platform):
    from dataclasses import replace

    return replace(match, platform=platform)


def test_a_hypothesis_combining_two_platforms_totals_is_refused_at_score(
    reference, config, audit, register
):
    """Spec 4.3. The guard existed and was called only by its own tests."""
    from ajdna.normalise import CrossPlatformPooling

    hypothesis = Hypothesis("H1", (path(4, 4),), (Prediction("T1"), Prediction("T2")))
    pool = [mk("T1", 120.0, 30.0), _on(mk("T2", 110.0, 28.0), Platform.MYHERITAGE)]
    backend = TableBackend(reference=reference, audit=audit)
    with pytest.raises(CrossPlatformPooling, match=r"score_hypothesis\(H1\)"):
        score_hypothesis(hypothesis, pool, backend, config, audit, register)
    # Refused before anything was scored, not after a partial result.
    assert not audit.of_kind("model")


def test_the_pooling_override_has_to_be_set_deliberately(reference, config, audit, register):
    hypothesis = Hypothesis("H1", (path(4, 4),), (Prediction("T1"), Prediction("T2")))
    pool = [mk("T1", 120.0, 30.0), _on(mk("T2", 110.0, 28.0), Platform.MYHERITAGE)]
    backend = TableBackend(reference=reference, audit=audit)
    assert config.bool_("normalise.allow_cross_platform_pooling") is False
    config.data["normalise"]["allow_cross_platform_pooling"] = True
    score = score_hypothesis(hypothesis, pool, backend, config, audit, register)
    assert len(score.testers) == 2


def test_another_platforms_match_the_hypothesis_does_not_name_is_not_pooled(
    reference, config, audit, register
):
    """Several platforms in one dataset is not pooling; adding their totals up is."""
    hypothesis = Hypothesis("H1", (path(4, 4),), (Prediction("T1"),))
    pool = [
        mk("T1", 120.0, 30.0),
        _on(mk("BYSTANDER", 110.0, 28.0), Platform.MYHERITAGE),
        _on(mk("NOISE", 9.0, 7.0, band=Band.NOISE), Platform.ANCESTRY),
    ]
    backend = TableBackend(reference=reference, audit=audit)
    score = score_hypothesis(hypothesis, pool, backend, config, audit, register)
    assert [t.tester_id for t in score.testers] == ["T1"]


# ------------------------------------ an excess is set aside, never rewarded

_RANK = {Verdict.EXCLUDED: 0, Verdict.STRAINED: 1, Verdict.CONSISTENT: 2}

_OVER_SHARERS = {
    "total_just_inside_maximum": (lambda r: r.total.maximum - 0.01, lambda r: r.longest.mean),
    "total_above_maximum": (lambda r: r.total.maximum + 1.0, lambda r: r.longest.mean),
    "longest_above_maximum": (lambda r: r.total.mean, lambda r: r.longest.maximum + 1.0),
    "both_three_times_maximum": (lambda r: r.total.maximum * 3, lambda r: r.longest.maximum * 3),
}


@pytest.mark.parametrize("case", sorted(_OVER_SHARERS))
def test_an_excess_never_yields_a_better_verdict_than_the_same_tester_at_the_mean(
    reference, config, audit, register, case
):
    """T2 has a real shortfall. With T1 exactly on the mean (the best a tester can
    do) the hypothesis is EXCLUDED; T1 sharing MORE than the model allows used to
    count as 1.0 when set aside and read STRAINED, blaming T1 for the exclusion."""
    row = reference.relationships.get("2C")
    backend = TableBackend(reference=reference, audit=audit)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"), Prediction("T2")))
    span = row.longest.mean - row.longest.minimum
    # A 0.04 per cent lower tail. This was 2 * 0.09, a 9 per cent tail, which excluded
    # only while the threshold was compared with the tail CUBED. Pooled with a tester
    # exactly on the mean (tail 0.5) the shortfall has to be this deep to exclude:
    # sqrt(0.5 * 0.0004) = 0.014, under verdict_excluded_max_likelihood.
    short = mk("T2", total_cm=row.total.mean, longest=row.longest.minimum + 2 * 0.0004 * span)

    def run(t1):
        return score_hypothesis(hypothesis, [t1, short], backend, config, audit, register)

    at_mean = run(mk("T1", total_cm=row.total.mean, longest=row.longest.mean))
    assert at_mean.verdict is Verdict.EXCLUDED
    total, longest = _OVER_SHARERS[case]
    over = run(mk("T1", total_cm=total(row), longest=longest(row)))
    assert _RANK[over.verdict] <= _RANK[at_mean.verdict]
    assert over.verdict is Verdict.EXCLUDED
    assert float(over.likelihood) <= float(at_mean.likelihood)
    t1 = next(t for t in over.testers if t.tester_id == "T1")
    best = next(t for t in at_mean.testers if t.tester_id == "T1")
    assert float(t1.score_excluding_excess) <= float(best.score)
    # The exclusion is T2's shortfall; T1's excess is said not to be the cause.
    assert "only because" not in over.reason
    assert "not the cause" in over.reason and "T1" in over.reason


@pytest.mark.parametrize("with_longest", [True, False], ids=["both_statistics", "total_only"])
def test_the_verdict_never_improves_and_never_excludes_as_sharing_rises_past_the_mean(
    reference, config, audit, register, with_longest
):
    """Spec 6.2 at the verdict, on the whole excess side. Just inside the published
    maximum the small measured tail is vetoed and the row used to read EXCLUDED,
    while at the maximum itself it read STRAINED."""
    row = reference.relationships.get("2C")
    backend = TableBackend(reference=reference, audit=audit)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T"),))
    span = row.total.maximum - row.total.mean
    totals = [row.total.mean + f * span for f in (0.0, 0.5, 0.9, 0.97, 0.999, 1.0, 1.5)]
    verdicts, scores = [], []
    for total in totals:
        longest = row.longest.mean if with_longest else Missing(Reason.NOT_SUPPLIED)
        out = score_hypothesis(
            hypothesis, [mk("T", total_cm=total, longest=longest)], backend, config, audit, register
        )
        verdicts.append(out.verdict)
        scores.append(float(out.likelihood))
    assert Verdict.EXCLUDED not in verdicts
    ranks = [_RANK[v] for v in verdicts]
    assert ranks == sorted(ranks, reverse=True)
    # The score itself is untouched: the tail just inside the maximum is still
    # measured, still vetoed, and still ranks the hypothesis last.
    veto = config.float_("scoring.component_veto")
    assert scores[4] < veto


def test_an_exclusion_resting_on_an_in_range_excess_names_only_that_tester(
    reference, config, audit, register
):
    row = reference.relationships.get("2C")
    backend = TableBackend(reference=reference, audit=audit)
    hypothesis = Hypothesis("H1", (path(3, 3),), (Prediction("T1"), Prediction("T2")))
    pool = [
        mk("T1", total_cm=row.total.maximum - 0.001, longest=row.longest.mean),
        mk("T2", total_cm=row.total.mean, longest=row.longest.mean),
    ]
    out = score_hypothesis(hypothesis, pool, backend, config, audit, register)
    assert float(out.likelihood) <= config.float_("scoring.verdict_excluded_max_likelihood")
    assert out.verdict is Verdict.STRAINED
    assert "only because T1 shares" in out.reason and "T2" not in out.reason
    assert "spec 6.2" in out.reason and "upper tail" in out.reason
    assert "published maximum" not in out.reason        # T1 is inside it


def test_a_floor_above_the_at_mean_component_is_refused(reference, config, audit):
    """An excess must not score better than a perfect fit."""
    at_mean = 0.5 ** config.float_("scoring.penalty_predicted_below_observed")
    config.data["scoring"]["oversharing_component_floor"] = at_mean
    score = _tail_score(reference, config, audit, "2C", 3, 3, total=lambda d: d.maximum)
    assert float(score.component_total) == at_mean
    config.data["scoring"]["oversharing_component_floor"] = at_mean + 0.01
    with pytest.raises(ValueError, match="oversharing_component_floor"):
        _tail_score(reference, config, audit, "2C", 3, 3, total=lambda d: d.maximum)
