"""Pedigree path enumeration and the exploratory gene drop.

The enumeration is tested against relationships whose path sets are known, and
against an independent recursive kinship calculation. The gene drop is tested
against the theoretical expectation of each relationship, which it must
recover without being told it.
"""

from __future__ import annotations

import csv
import math

import pytest

from ajdna.audit import AuditLog

from ajdna.cli import main
from ajdna.conflicts import ConflictRegister
from ajdna.genedrop import (
    BACKEND, DESCRIPTION, GeneDropResult, PairDistribution, simulate, simulate_from_config,
)
from ajdna.hypothesis import DescentPath, Hypothesis, Prediction
from ajdna.hypothesis import _path_from_dict
from ajdna.missing import Missing, Reason, is_missing
from ajdna.pedigree import Pedigree, PedigreeError, load_pedigree, parse_pairs
from ajdna.reference import EmpiricalDistribution
from ajdna.scoring import (
    GeneDropBackend, NoteCode, SimulateBackend, make_backend, score_hypothesis, score_tester,
)
from ajdna.types import Band, Match, Platform, Sex, Verdict


def family() -> Pedigree:
    """Grandparents G1+G2; children A, B; grandchildren X (of A), Y (of B); Z of X."""
    return Pedigree.build(
        {
            "A": ("G1", "G2"),
            "B": ("G1", "G2"),
            "H": ("G1", "W2"),
            "X": ("A", "SA"),
            "Y": ("SB", "B"),
            "Z": ("X", "SX"),
        }
    )


# ----------------------------------------------------------------- enumeration


@pytest.mark.parametrize(
    "pair, generations, half, coefficient",
    [
        (("A", "B"), (1, 1), False, 0.5),        # full siblings
        (("A", "H"), (1, 1), True, 0.25),        # half siblings
        (("X", "Y"), (2, 2), False, 0.125),      # first cousins
        (("Z", "Y"), (3, 2), False, 0.0625),     # first cousins once removed
        (("X", "B"), (2, 1), False, 0.25),       # niece and aunt
        (("X", "H"), (2, 1), True, 0.125),       # half aunt
    ],
)
def test_known_relationships_are_one_path(pair, generations, half, coefficient):
    (path,) = family().descent_paths(*pair)
    assert (path.subject_generations, path.match_generations) == generations
    assert path.half is half
    assert path.coefficient == pytest.approx(coefficient)


def test_a_couple_is_counted_once_not_twice():
    (path,) = family().descent_paths("X", "Y")
    assert path.common_ancestors == ("G1", "G2")
    assert not path.half


def test_direct_line_is_a_path_with_no_steps_on_one_side():
    """The case a relationship label cannot state and the old scorer returned 0 for."""
    ped = family()
    (parent,) = ped.descent_paths("X", "A")
    assert (parent.subject_generations, parent.match_generations) == (1, 0)
    assert parent.coefficient == pytest.approx(0.5)
    (grand,) = ped.descent_paths("X", "G1")
    assert grand.coefficient == pytest.approx(0.25)
    (great,) = ped.descent_paths("G2", "Z")
    assert (great.subject_generations, great.match_generations) == (0, 3)
    assert great.coefficient == pytest.approx(0.125)


def test_unrelated_people_have_no_path():
    ped = family()
    assert ped.descent_paths("SA", "Y") == ()
    assert ped.path_report("SA", "Y").describe() == "no line of descent in this pedigree"


def test_double_first_cousins_have_two_couple_paths():
    ped = Pedigree.build(
        {
            "A1": ("g1", "g2"), "A2": ("g1", "g2"),
            "B1": ("g3", "g4"), "B2": ("g3", "g4"),
            "X": ("A1", "B1"), "Y": ("A2", "B2"),
        }
    )
    paths = ped.descent_paths("X", "Y")
    assert len(paths) == 2
    assert sum(p.coefficient for p in paths) == pytest.approx(0.25)


def test_cousin_marriage_doubles_the_lines(fixtures):
    """The fixture's point: a hand-written 1C1R states half the sharing."""
    ped = load_pedigree(fixtures / "pedigree_cousin_marriage.yaml")
    report = ped.path_report("S", "T")
    assert len(report.paths) == 2
    assert all((p.subject_generations, p.match_generations) == (3, 2) for p in report.paths)
    single_label = 2.0 ** (1 - 5)
    assert report.coefficient_exact == pytest.approx(2 * single_label)
    assert report.consistent


def test_path_through_a_nearer_common_ancestor_is_not_counted_again():
    """Half-sibling plus a remoter link: two paths, and no third phantom one."""
    ped = Pedigree.build(
        {
            "A": ("G1", "G2"), "B": ("G1", "G2"),
            "X": ("A", "SA"), "Y": ("SB", "B"),
            "Z": ("X", "Y"),          # parents are first cousins
            "W": ("A", "SW"),         # half sibling of X through A
        }
    )
    report = ped.path_report("Z", "W")
    described = sorted(
        (p.common_ancestors, p.subject_generations, p.match_generations) for p in report.paths
    )
    assert described == [(("A",), 2, 1), (("G1", "G2"), 3, 2)]
    assert report.coefficient_from_paths == pytest.approx(0.125 + 0.0625)
    assert report.consistent


@pytest.mark.parametrize("pair", [("X", "Y"), ("Z", "H"), ("Z", "G1"), ("A", "B"), ("Z", "B")])
def test_paths_agree_with_independent_kinship(pair):
    report = family().path_report(*pair)
    assert report.coefficient_from_paths == pytest.approx(report.coefficient_exact)
    assert report.consistent


def test_inbred_common_ancestor_is_reported_not_hidden():
    """Path coefficients omit 1 + F for an inbred apex. The gap must be visible."""
    ped = Pedigree.build(
        {
            "A": ("G1", "G2"), "B": ("G1", "G2"),
            "X": ("A", "SA"), "Y": ("SB", "B"),
            "I": ("X", "Y"),              # inbred: parents are first cousins
            "K1": ("I", "S1"), "K2": ("I", "S2"),
        }
    )
    assert ped.inbreeding("I") == pytest.approx(1 / 16)
    report = ped.path_report("K1", "K2")
    assert report.inbred_apexes == ("I",)
    assert not report.consistent
    assert report.coefficient_exact == pytest.approx(report.coefficient_from_paths * (1 + 1 / 16))


def test_unmerged_paths_carry_the_sex_of_every_transmitting_parent():
    ped = Pedigree.build(
        {"A": ("G1", "G2"), "B": ("G1", "G2"), "X": ("A", "SA"), "Y": ("SB", "B")},
        {"A": Sex.M, "B": Sex.F},
    )
    paths = ped.descent_paths("X", "Y", merge_couples=False)
    assert len(paths) == 2 and all(p.half for p in paths)
    assert all(p.sexes_complete for p in paths)
    via_father = next(p for p in paths if p.common_ancestors == ("G1",))
    # apex G1 -> A (father of X), then apex G1 -> B (mother of Y)
    assert via_father.sexes == (Sex.M, Sex.M, Sex.M, Sex.F)
    assert sum(p.coefficient for p in paths) == pytest.approx(0.125)


def test_couple_path_leaves_the_apex_sex_blank_with_a_reason():
    (path,) = family().descent_paths("X", "Y")
    assert is_missing(path.sexes[0])
    assert not path.sexes_complete


def test_emitted_paths_load_as_a_hypothesis_path_set(fixtures):
    ped = load_pedigree(fixtures / "pedigree_cousin_marriage.yaml")
    for pair in (("S", "T"), ("S", "H"), ("S", "G1")):
        report = ped.path_report(*pair)
        loaded = [_path_from_dict(raw, "H") for raw in report.as_hypothesis_paths()]
        assert sum(p.coefficient for p in loaded) == pytest.approx(report.coefficient_from_paths)


# ------------------------------------------------------------------ validation


def test_cycle_is_refused():
    with pytest.raises(PedigreeError, match="cycle"):
        Pedigree.build({"A": ("B", "M1"), "B": ("A", "M2")})


def test_parent_of_the_wrong_sex_is_refused():
    with pytest.raises(PedigreeError, match="recorded as sex F"):
        Pedigree.build({"C": ("P", "M")}, {"P": Sex.F})
    # The same person as a father in one place and a mother in another.
    with pytest.raises(PedigreeError, match="mother of D but is recorded as sex M"):
        Pedigree.build({"C": ("P", "M"), "D": ("Q", "P")})


def test_unnamed_parents_are_never_a_shared_ancestor():
    """Two people each missing a father are not thereby half siblings."""
    ped = Pedigree.build({"C": (None, "M1"), "D": (None, "M2")})
    assert ped.descent_paths("C", "D") == ()


def test_unknown_person_and_self_pair_are_refused():
    ped = family()
    with pytest.raises(PedigreeError, match="not in the pedigree"):
        ped.descent_paths("X", "NOBODY")
    with pytest.raises(PedigreeError, match="two different people"):
        ped.descent_paths("X", "X")


def test_pairs_are_parsed_and_malformed_ones_refused():
    assert parse_pairs("A:B, C:D") == [("A", "B"), ("C", "D")]
    for bad in ("AB", "A:B:C", "A:"):
        with pytest.raises(PedigreeError):
            parse_pairs(bad)


def test_loader_refuses_a_duplicate_and_a_bad_sex(tmp_path):
    dup = tmp_path / "dup.yaml"
    dup.write_text("individuals:\n  - {id: A}\n  - {id: A}\n", encoding="utf-8")
    with pytest.raises(PedigreeError, match="listed twice"):
        load_pedigree(dup)
    bad = tmp_path / "bad.yaml"
    bad.write_text("individuals:\n  - {id: A, sex: X}\n", encoding="utf-8")
    with pytest.raises(PedigreeError, match="not M or F"):
        load_pedigree(bad)


# -------------------------------------------------------------------- gene drop

MAP = [286, 269, 223, 215, 204, 192, 187, 169, 167, 174, 160,
       175, 126, 120, 133, 131, 129, 124, 110, 108, 63, 71]
TOTAL = float(sum(MAP))


def drop(ped, pairs, *, n=300, min_segment=0.0, seed=11):
    return simulate(
        ped, pairs, chromosome_lengths_cm=MAP, min_segment_cm=min_segment, replicates=n, seed=seed
    )


def test_parent_and_child_share_the_whole_map_every_time():
    result = drop(family(), [("X", "A")], n=20)
    dist = result.for_pair("A", "X")
    assert all(total == pytest.approx(TOTAL) for total in dist.totals)
    assert dist.mean_longest == pytest.approx(max(MAP))


@pytest.mark.parametrize(
    "pair, fraction",
    [
        (("A", "B"), 0.75),      # full siblings, half-identical or better
        (("A", "H"), 0.5),       # half siblings
        (("X", "B"), 0.5),       # aunt
        (("X", "Y"), 0.25),      # first cousins
        (("Z", "Y"), 0.125),     # first cousins once removed
    ],
)
def test_gene_drop_recovers_the_theoretical_mean(pair, fraction):
    dist = drop(family(), [pair], n=400).for_pair(*pair)
    expected = fraction * TOTAL
    # Three standard errors of the mean.
    assert abs(dist.mean_total - expected) < 3 * dist.sd_total / (400 ** 0.5) + 1.0


def test_gene_drop_is_deterministic_for_a_seed():
    one = drop(family(), [("X", "Y"), ("Z", "H")], n=40, seed=5)
    two = drop(family(), [("X", "Y"), ("Z", "H")], n=40, seed=5)
    other = drop(family(), [("X", "Y"), ("Z", "H")], n=40, seed=6)
    assert one.pairs == two.pairs
    assert one.pairs != other.pairs


def test_inserting_an_unrelated_person_leaves_every_shared_pair_bit_identical():
    """Each person draws from a private substream keyed on who they are.

    One shared stream consumed in pedigree order means that adding anybody,
    related to the measured pairs or not, reshuffles every figure already
    computed, so a change after new people are added cannot be told apart from
    a change in the random numbers.
    """
    pairs = [("X", "Y"), ("Z", "H"), ("A", "B")]
    base = drop(family(), pairs, n=30, min_segment=8.0, seed=5)
    # The newcomers go in FIRST, so they also shift everybody's position in order().
    grown = Pedigree.build(
        {
            "Q": ("QF", "QM"),
            "R": ("Q", "RM"),
            "A": ("G1", "G2"),
            "B": ("G1", "G2"),
            "H": ("G1", "W2"),
            "X": ("A", "SA"),
            "Y": ("SB", "B"),
            "Z": ("X", "SX"),
        }
    )
    assert grown.order() != family().order()
    more = drop(grown, pairs + [("Q", "R")], n=30, min_segment=8.0, seed=5)
    for a, b in pairs:
        assert more.for_pair(a, b).totals == base.for_pair(a, b).totals
        assert more.for_pair(a, b).longests == base.for_pair(a, b).longests
    assert more.seed == base.seed == 5


def test_a_person_s_draws_do_not_depend_on_the_order_pairs_are_listed():
    one = drop(family(), [("X", "Y"), ("Z", "H")], n=20, seed=5)
    two = drop(family(), [("Z", "H"), ("X", "Y")], n=20, seed=5)
    assert one.for_pair("X", "Y").totals == two.for_pair("X", "Y").totals


def _dist(totals):
    return PairDistribution(pair=("P", "Q"), totals=tuple(totals), longests=tuple(totals))


def test_quantile_is_linearly_interpolated_between_order_statistics():
    """Type 7: h = (n - 1) q, interpolated. Not int(q * n) with a silent clamp."""
    dist = _dist([40.0, 10.0, 30.0, 20.0])
    assert dist.quantile_total(0.0) == pytest.approx(10.0)
    assert dist.quantile_total(1.0) == pytest.approx(40.0)
    assert dist.quantile_total(0.5) == pytest.approx(25.0)      # was 30.0
    assert dist.quantile_total(0.25) == pytest.approx(17.5)     # was 20.0
    assert dist.quantile_total(0.95) == pytest.approx(38.5)     # was 40.0
    import statistics

    cuts = statistics.quantiles([10.0, 20.0, 30.0, 40.0], n=20, method="inclusive")
    assert dist.quantile_total(0.05) == pytest.approx(cuts[0])
    assert dist.quantile_total(0.95) == pytest.approx(cuts[-1])


def test_quantile_refuses_a_probability_outside_the_unit_interval():
    for bad in (-0.01, 1.01):
        with pytest.raises(ValueError):
            _dist([1.0, 2.0]).quantile_total(bad)


def test_quantile_inside_the_zero_mass_is_blank_with_a_reason_not_zero():
    """A 5% bound of 0.0 is a screen that cannot fail; it is reported as absent."""
    dist = _dist([0.0, 0.0, 0.0] + [float(v) for v in range(10, 27)])   # 15% zeros
    assert dist.share_zero == pytest.approx(0.15)
    low = dist.quantile_total(0.05)
    assert isinstance(low, Missing)
    assert low.reason is Reason.ZERO_INFLATED
    assert "0.15" in low.detail and "0.05" in low.detail
    # Above the point mass the quantile is an ordinary figure again.
    assert dist.quantile_total(0.95) == pytest.approx(25.05)
    # Zeros present but below q: still a figure.
    few = _dist([0.0] + [float(v) for v in range(1, 100)])
    assert few.quantile_total(0.05) == pytest.approx(4.95)


def test_an_all_zero_pair_has_no_quantile_at_any_level():
    dist = _dist([0.0] * 10)
    for q in (0.05, 0.5, 0.95):
        assert dist.quantile_total(q).reason is Reason.ZERO_INFLATED


# ------------------------------------------------ the longest-segment quantiles


def _longest(longests, totals=None):
    """Totals deliberately different from the longests, so a mix-up cannot pass."""
    totals = [1000.0 + v for v in longests] if totals is None else totals
    return PairDistribution(pair=("P", "Q"), totals=tuple(totals), longests=tuple(longests))


def test_longest_quantile_is_type_7_on_the_longest_segments_not_the_totals():
    import statistics

    dist = _longest([40.0, 10.0, 30.0, 20.0])
    assert dist.quantile_longest(0.0) == pytest.approx(10.0)
    assert dist.quantile_longest(1.0) == pytest.approx(40.0)
    assert dist.quantile_longest(0.5) == pytest.approx(25.0)
    assert dist.quantile_longest(0.25) == pytest.approx(17.5)
    assert dist.quantile_longest(0.95) == pytest.approx(38.5)
    cuts = statistics.quantiles([10.0, 20.0, 30.0, 40.0], n=20, method="inclusive")
    assert dist.quantile_longest(0.05) == pytest.approx(cuts[0])
    assert dist.quantile_longest(0.95) == pytest.approx(cuts[-1])
    # The totals are untouched by any of it.
    assert dist.quantile_total(0.5) == pytest.approx(1025.0)


def test_longest_quantile_refuses_a_probability_outside_the_unit_interval():
    for bad in (-0.01, 1.01):
        with pytest.raises(ValueError):
            _longest([1.0, 2.0]).quantile_longest(bad)


def test_longest_quantile_inside_the_zero_mass_is_blank_with_a_reason_not_zero():
    dist = _longest([0.0, 0.0, 0.0] + [float(v) for v in range(10, 27)])   # 15% zeros
    assert dist.share_zero_longest == pytest.approx(0.15)
    low = dist.quantile_longest(0.05)
    assert isinstance(low, Missing)
    assert low.reason is Reason.ZERO_INFLATED
    assert "0.15" in low.detail and "0.05" in low.detail
    assert dist.quantile_longest(0.95) == pytest.approx(25.05)
    few = _longest([0.0] + [float(v) for v in range(1, 100)])
    assert few.quantile_longest(0.05) == pytest.approx(4.95)
    nothing = _longest([0.0] * 10, totals=[0.0] * 10)
    for q in (0.05, 0.5, 0.95):
        assert nothing.quantile_longest(q).reason is Reason.ZERO_INFLATED


def test_percentile_of_longest_and_its_standard_deviation():
    dist = _longest([10.0, 20.0, 30.0, 40.0])
    assert dist.percentile_of_longest(5.0) == 0.0
    assert dist.percentile_of_longest(20.0) == pytest.approx(50.0)     # at or below
    assert dist.percentile_of_longest(25.0) == pytest.approx(50.0)
    assert dist.percentile_of_longest(40.0) == pytest.approx(100.0)
    assert dist.percentile_of_total(40.0) == 0.0                       # totals start at 1010
    assert dist.mean_longest == pytest.approx(25.0)
    assert dist.sd_longest == pytest.approx(math.sqrt(125.0))          # population sd
    assert _longest([7.0] * 5).sd_longest == 0.0


def test_parent_and_child_longest_segment_is_the_longest_chromosome():
    """They share every chromosome end to end, so the longest segment is chromosome 1."""
    result = drop(family(), [("X", "A")], n=20)
    dist = result.for_pair("X", "A")
    assert all(longest == pytest.approx(max(MAP)) for longest in dist.longests)
    assert dist.sd_longest == pytest.approx(0.0)
    for q in (0.0, 0.05, 0.5, 0.95, 1.0):
        assert dist.quantile_longest(q) == pytest.approx(max(MAP))
    assert dist.percentile_of_longest(max(MAP) - 1.0) == 0.0
    assert dist.percentile_of_longest(max(MAP) + 1e-6) == 100.0


# ------------------------------------- the gene drop as a named scoring backend


def _observed(match_id, total, longest, platform):
    return Match(
        match_id=match_id, kit_id="S", total_cm=total, platform=platform, provenance=None,
        longest_segment_cm=longest, confidence_band=Band.RELIABLE,
    )


def _cousin_backend(config, audit, *, replicates=200):
    result = simulate_from_config(family(), [("X", "Y")], config, audit, replicates=replicates)
    return result, GeneDropBackend(
        result=result, pair_for={"T": ("X", "Y")}, audit=audit, pedigree=family()
    )


def _cousin_paths():
    return family().descent_paths("X", "Y")


def test_a_row_scored_on_the_gene_drop_has_a_numeric_longest_component(config, audit):
    """Spec 4.3: longest segment is the primary statistic. It used to be BLANK on
    every simulated row, so the row was scored on the total alone."""
    result, backend = _cousin_backend(config, audit)
    dist = result.for_pair("X", "Y")
    match = _observed("T", dist.mean_total, dist.mean_longest, Platform.ANCESTRY)
    score = score_tester(match, _cousin_paths(), backend, config, audit, hypothesis_id="H")

    assert score.backend == BACKEND
    assert not is_missing(score.expected_longest)
    assert score.expected_longest.kind == "longest_segment_cm"
    assert score.expected_longest.n == result.replicates
    assert score.expected_longest.minimum == pytest.approx(min(dist.longests))
    assert score.expected_longest.mean == pytest.approx(dist.mean_longest)
    assert score.expected_longest.maximum == pytest.approx(max(dist.longests))
    assert score.expected_total.mean == pytest.approx(dist.mean_total)
    assert isinstance(score.component_longest, float)
    assert 0.0 < score.component_longest <= 1.0
    assert isinstance(score.percentile_longest, float)
    assert score.direction_longest == "PREDICTED_BELOW_OBSERVED"       # at the mean
    assert not score.has_note(NoteCode.PRIMARY_STATISTIC_BLANK)
    assert BACKEND in score.expected_longest.approximation


def test_the_audit_log_says_where_the_longest_distribution_came_from(config, audit):
    result, backend = _cousin_backend(config, audit)
    dist = result.for_pair("X", "Y")
    threshold = config.float_("genedrop.min_segment_cm")
    platform_threshold = config.float_("normalise.platform_min_segment_cm.ANCESTRY")
    assert threshold == platform_threshold
    match = _observed("T", dist.mean_total, dist.mean_longest, Platform.ANCESTRY)
    score = score_tester(match, _cousin_paths(), backend, config, audit, hypothesis_id="H")

    rows = [e["detail"] for e in audit.of_kind("model") if e["backend"] == BACKEND]
    scored = [d for d in rows if "observed_longest_cm" in d][-1]
    assert "empirical" in scored["longest_distribution"]
    assert "exploratory gene drop" in scored["longest_distribution"]
    assert "genedrop.min_segment_cm" in scored["longest_distribution"]
    assert scored["genedrop.min_segment_cm"] == threshold
    assert scored["observed_platform"] == "ANCESTRY"
    assert float(scored["normalise.platform_min_segment_cm.ANCESTRY"]) == platform_threshold
    assert scored["segment_thresholds_agree"] is True
    assert isinstance(scored["component_longest"], float)
    built = [d for d in rows if "pedigree_pair" in d][-1]
    assert built["pedigree_pair"] == "X:Y" and built["spec_6_3_compliant"] is False
    assert not score.has_note(NoteCode.SEGMENT_THRESHOLD_MISMATCH)


def test_a_different_platform_threshold_is_noted_on_the_row_not_refused(config, audit):
    result, backend = _cousin_backend(config, audit)
    dist = result.for_pair("X", "Y")
    simulated = config.float_("genedrop.min_segment_cm")
    platform_threshold = config.float_("normalise.platform_min_segment_cm.FTDNA")
    assert simulated != platform_threshold
    match = _observed("T", dist.mean_total, dist.mean_longest, Platform.FTDNA)
    score = score_tester(match, _cousin_paths(), backend, config, audit, hypothesis_id="H")

    assert isinstance(score.score, float) and score.score > 0.0          # scored, not refused
    assert isinstance(score.component_longest, float)
    (note,) = [n for n in score.notes if n.code is NoteCode.SEGMENT_THRESHOLD_MISMATCH]
    assert f"{simulated:g} cM" in note.text and f"{platform_threshold:g} cM" in note.text
    assert "genedrop.min_segment_cm" in note.text and "FTDNA" in note.text
    assert "SEGMENT_THRESHOLD_MISMATCH" in score.note
    scored = [
        e["detail"] for e in audit.of_kind("model")
        if e["backend"] == BACKEND and "observed_longest_cm" in e["detail"]
    ][-1]
    assert scored["segment_thresholds_agree"] is False
    assert scored["genedrop.min_segment_cm"] == simulated
    assert float(scored["normalise.platform_min_segment_cm.FTDNA"]) == platform_threshold
    assert "SEGMENT_THRESHOLD_MISMATCH" in scored["notes"]


def test_gene_drop_scoring_is_deterministic_for_a_fixed_seed(config):
    def run(seed):
        config.data["scoring"]["random_seed"] = seed
        audit = AuditLog()
        result, backend = _cousin_backend(config, audit, replicates=120)
        match = _observed("T", 700.0, 90.0, Platform.ANCESTRY)
        score = score_tester(match, _cousin_paths(), backend, config, audit, hypothesis_id="H")
        dist = result.for_pair("X", "Y")
        return (
            dist.longests, dist.quantile_longest(0.5), dist.sd_longest,
            score.expected_longest, score.percentile_longest, score.component_longest,
            score.score,
        )

    seed = config.int_("scoring.random_seed")
    first, again, other = run(seed), run(seed), run(seed + 1)
    assert first == again
    assert first[0] != other[0]


def test_the_gene_drop_scores_only_the_pairs_it_simulated(config, audit):
    result, backend = _cousin_backend(config, audit, replicates=20)
    stranger = _observed("NOT_SIMULATED", 700.0, 90.0, Platform.ANCESTRY)
    score = score_tester(stranger, _cousin_paths(), backend, config, audit, hypothesis_id="H")
    assert is_missing(score.score) and score.score.reason is Reason.NOT_COMPUTABLE
    assert is_missing(score.component_longest)
    wrong = GeneDropBackend(
        result=result, pair_for={"T": ("X", "Z")}, audit=audit, pedigree=family()
    )
    score = score_tester(
        _observed("T", 700.0, 90.0, Platform.ANCESTRY), _cousin_paths(), wrong, config, audit,
        hypothesis_id="H",
    )
    assert is_missing(score.score) and "was not simulated" in score.score.detail


# ---- the declared path model must be the pair that was simulated


def _declared(g1, g2, half=False):
    return DescentPath(
        common_ancestors=("A1", "A2"), subject_generations=g1, match_generations=g2, half=half
    )


def test_a_path_model_the_gene_drop_did_not_simulate_is_not_scored(config, audit):
    """First cousins were simulated. A hypothesis declaring fourth cousins used to be
    scored against the first-cousin replicates and read CONSISTENT at 0.5."""
    result, backend = _cousin_backend(config, audit, replicates=60)
    dist = result.for_pair("X", "Y")
    match = _observed("T", dist.mean_total, dist.mean_longest, Platform.ANCESTRY)

    def run(paths):
        hypothesis = Hypothesis("H", tuple(paths), (Prediction("T"),))
        return score_hypothesis(hypothesis, [match], backend, config, audit, ConflictRegister())

    right = run([_declared(2, 2)])
    assert right.verdict is Verdict.CONSISTENT and isinstance(right.likelihood, float)

    wrong = run([_declared(5, 5)])
    assert is_missing(wrong.likelihood)
    assert wrong.verdict is not Verdict.CONSISTENT
    (row,) = wrong.testers
    assert is_missing(row.score) and row.score.reason is Reason.NOT_COMPUTABLE
    assert is_missing(row.expected_total) and is_missing(row.expected_longest)
    for text in (row.score.detail, row.note, wrong.reason):
        assert "g5+g5" in text and "g2+g2" in text and "X:Y" in text
    refused = [
        e["detail"] for e in audit.of_kind("model")
        if e["detail"].get("declared_paths_match_simulated_pair") is False
    ]
    assert refused and refused[-1]["pedigree_pair"] == "X:Y"
    # Same coefficient is not enough: half siblings once removed is not first cousins.
    assert is_missing(run([_declared(1, 2, half=True)]).likelihood)


def test_a_mismatched_tester_is_named_when_another_carries_the_hypothesis(config, audit):
    ped = family()
    result = simulate_from_config(ped, [("X", "Y"), ("Z", "Y")], config, audit, replicates=60)
    backend = GeneDropBackend(
        result=result, pair_for={"T1": ("X", "Y"), "T2": ("Z", "Y")}, audit=audit, pedigree=ped
    )
    d1 = result.for_pair("X", "Y")
    d2 = result.for_pair("Z", "Y")
    pool = [
        _observed("T1", d1.mean_total, d1.mean_longest, Platform.ANCESTRY),
        _observed("T2", d2.mean_total, d2.mean_longest, Platform.ANCESTRY),
    ]
    # One declared path set for both testers: right for T1 (1C), wrong for T2 (1C1R).
    hypothesis = Hypothesis("H", (_declared(2, 2),), (Prediction("T1"), Prediction("T2")))
    out = score_hypothesis(hypothesis, pool, backend, config, audit, ConflictRegister())
    assert isinstance(out.likelihood, float)
    assert "Not scored: T2" in out.reason and "g3+g2" in out.reason


def test_declared_paths_match_in_either_orientation_and_merged_or_not(config, audit):
    ped = family()
    result = simulate_from_config(ped, [("Z", "Y")], config, audit, replicates=30)
    backend = GeneDropBackend(result=result, pair_for={"T": ("Z", "Y")}, audit=audit, pedigree=ped)
    dist = result.for_pair("Z", "Y")
    match = _observed("T", dist.mean_total, dist.mean_longest, Platform.ANCESTRY)
    unmerged = ped.descent_paths("Z", "Y", merge_couples=False)
    assert len(unmerged) == 2 and all(p.half for p in unmerged)
    for paths in ([_declared(3, 2)], [_declared(2, 3)], list(unmerged)):
        score = score_tester(match, paths, backend, config, audit, hypothesis_id="H")
        assert isinstance(score.score, float) and score.score > 0.0
    for paths in ([_declared(2, 2)], [unmerged[0]], [_declared(3, 2), _declared(3, 2)]):
        score = score_tester(match, paths, backend, config, audit, hypothesis_id="H")
        assert is_missing(score.score)


def test_without_the_pedigree_the_gene_drop_scores_nothing(config, audit):
    """The declared paths cannot be checked, so the row is BLANK, not assumed right."""
    result = simulate_from_config(family(), [("X", "Y")], config, audit, replicates=20)
    backend = GeneDropBackend(result=result, pair_for={"T": ("X", "Y")}, audit=audit)
    score = score_tester(
        _observed("T", 700.0, 90.0, Platform.ANCESTRY), _cousin_paths(), backend, config, audit,
        hypothesis_id="H",
    )
    assert is_missing(score.score) and score.score.reason is Reason.NOT_COMPUTABLE
    assert "no pedigree was supplied" in score.score.detail


# ---- gene-drop rows are scored from the replicates; sample extremes bound nothing


def test_empirical_tails_are_k_plus_one_over_n_plus_one():
    dist = EmpiricalDistribution.from_replicates(
        [30.0, 10.0, 20.0, 40.0], label="p", kind="total_cm", source="s", approximation="a"
    )
    assert dist.replicates == (10.0, 20.0, 30.0, 40.0)
    assert (dist.minimum, dist.mean, dist.maximum, dist.n) == (10.0, 25.0, 40.0, 4)
    assert dist.hard_bounds is False and "simulated" in dist.range_name
    assert dist.percentile(20.0) == 0.5 and dist.percentile(5.0) == 0.0
    assert dist.lower_tail(20.0) == pytest.approx(3 / 5)
    assert dist.upper_tail(20.0) == pytest.approx(4 / 5)
    # Outside every replicate the tail is the resolution limit, never zero.
    assert dist.lower_tail(1.0) == dist.upper_tail(99.0) == dist.tail_resolution == 1 / 5
    assert dist.share_zero == 0.0 and not dist.lower_tail_inside_zero_mass(1.0)
    with pytest.raises(ValueError):
        EmpiricalDistribution.from_replicates(
            [], label="p", kind="total_cm", source="s", approximation="a"
        )


def test_gene_drop_rows_report_the_empirical_percentile_of_the_replicates(config, audit):
    """The row used to carry a piecewise CDF through min/mean/max under the label
    'empirical'; percentile_of_total / percentile_of_longest were never consulted."""
    result, backend = _cousin_backend(config, audit, replicates=150)
    dist = result.for_pair("X", "Y")
    for total, longest in ((700.0, 90.0), (950.0, 140.0), (dist.mean_total, dist.mean_longest)):
        score = score_tester(
            _observed("T", total, longest, Platform.ANCESTRY), _cousin_paths(), backend,
            config, audit, hypothesis_id="H",
        )
        assert isinstance(score.expected_total, EmpiricalDistribution)
        assert score.expected_total.replicates == tuple(sorted(dist.totals))
        assert score.percentile_total == pytest.approx(dist.percentile_of_total(total) / 100)
        assert score.percentile_longest == pytest.approx(dist.percentile_of_longest(longest) / 100)


def _excess_and_shortfall(config, replicates):
    audit = AuditLog()
    result, backend = _cousin_backend(config, audit, replicates=replicates)
    dist = result.for_pair("X", "Y")
    hypothesis = Hypothesis("H", _cousin_paths(), (Prediction("T"),))

    def run(total):
        match = _observed("T", total, dist.mean_longest, Platform.ANCESTRY)
        return score_hypothesis(hypothesis, [match], backend, config, audit, ConflictRegister())

    return dist, run


def test_the_replicate_count_does_not_decide_the_verdict_of_an_excess(config):
    """1,380 cM against first cousins was STRAINED on 200 replicates (beyond the sample
    maximum, floored) and EXCLUDED on 2,000 (inside it, tail vetoed): excluded on
    over-sharing alone, by running a bigger simulation."""
    floor = config.float_("scoring.oversharing_component_floor")
    seen = {}
    for replicates in (40, 400):
        dist, run = _excess_and_shortfall(config, replicates)
        seen[replicates] = max(dist.totals)
        for total in (max(dist.totals) - 1.0, max(dist.totals), 1380.0, 3000.0):
            out = run(total)
            (row,) = out.testers
            assert row.component_total == floor and row.excess_floored_total is True
            assert not row.has_note(NoteCode.COMPONENT_VETO)
            assert out.verdict is Verdict.STRAINED
            (note,) = [n for n in row.notes if n.code is NoteCode.OVERSHARING_FLOORED]
            assert f"simulated maximum of {replicates} replicates" in note.text
            assert "not a bound" in note.text
            assert "published" not in row.note and "published" not in out.reason
            assert "simulated replicates" in out.reason
    assert seen[40] != seen[400]


def test_the_smallest_replicate_is_not_a_fatal_bound(config):
    """Below the sample minimum the component used to be exactly 0.0, on 50 replicates
    but not on 2,000. It is the resolution limit of the replicates, to the penalty."""
    penalty = config.float_("scoring.penalty_predicted_above_observed")
    # 60, not 40: forty replicates resolve a tail no finer than 1/41 = 2.4 per cent,
    # which is above the 2 per cent exclusion threshold now that it is compared with
    # the tail and not the tail cubed, so they cannot exclude on a shortfall at all.
    for replicates in (60, 400):
        dist, run = _excess_and_shortfall(config, replicates)
        out = run(min(dist.totals) - 25.0)
        (row,) = out.testers
        assert row.direction_total == "PREDICTED_ABOVE_OBSERVED"
        assert row.component_total == pytest.approx((1 / (replicates + 1)) ** penalty)
        assert 0.0 < float(row.score) and row.excess_floored is False
        assert out.verdict is Verdict.EXCLUDED
        assert "simulated range" in out.reason and "published" not in out.reason


def _zero_inflated_backend(audit, totals, longests):
    """Hand-built replicates for a distant pair: a point mass at zero, then a tail."""
    ped = Pedigree.build({
        "A": ("G1", "G2"), "B": ("G1", "G2"), "A2": ("A", "S1"), "B2": ("B", "S2"),
        "X": ("A2", "S3"), "Y": ("B2", "S4"),
    })
    result = GeneDropResult(
        backend=BACKEND, description=DESCRIPTION, seed=1, replicates=len(totals),
        min_segment_cm=8.0, map_total_cm=TOTAL,
        pairs=(PairDistribution(pair=("X", "Y"), totals=tuple(totals), longests=tuple(longests)),),
    )
    backend = GeneDropBackend(result=result, pair_for={"T": ("X", "Y")}, audit=audit, pedigree=ped)
    return backend, ped.descent_paths("X", "Y")


def test_a_lower_tail_inside_the_zero_mass_is_blank_with_a_reason(config, audit):
    """genedrop._quantile's convention, applied where the scorer reads a tail."""
    totals = [0.0] * 4 + [40.0, 60.0, 80.0, 100.0, 150.0, 200.0]
    longests = [0.0] * 4 + [20.0, 25.0, 30.0, 35.0, 50.0, 70.0]
    backend, paths = _zero_inflated_backend(audit, totals, longests)

    # Longest below every replicate that has a segment: the primary statistic is BLANK.
    row = score_tester(
        _observed("T", 60.0, 10.0, Platform.ANCESTRY), paths, backend, config, audit,
        hypothesis_id="H",
    )
    assert is_missing(row.component_longest)
    assert row.component_longest.reason is Reason.ZERO_INFLATED
    assert row.has_note(NoteCode.PRIMARY_STATISTIC_BLANK) and row.has_note(NoteCode.ZERO_INFLATED)
    assert "0.4 of the 10 simulated replicates" in row.note
    assert float(row.score) == pytest.approx(
        float(row.component_total) * config.float_("bands.degraded_weight")
    )
    scored = [d["detail"] for d in audit.of_kind("model") if "share_zero_total" in d["detail"]]
    assert scored[-1]["share_zero_total"] == 0.4 and scored[-1]["share_zero_longest"] == 0.4
    assert "ZERO_INFLATED" in scored[-1]["notes"]

    # Above the smallest non-zero replicate the tail is measured, and includes the mass.
    row = score_tester(
        _observed("T", 60.0, 20.0, Platform.ANCESTRY), paths, backend, config, audit,
        hypothesis_id="H",
    )
    penalty = config.float_("scoring.penalty_predicted_above_observed")
    assert row.direction_longest == "PREDICTED_ABOVE_OBSERVED"
    assert row.component_longest == pytest.approx((6 / 11) ** penalty)
    assert row.percentile_longest == pytest.approx(0.5)
    assert row.has_note(NoteCode.ZERO_INFLATED)

    # Total below every replicate that shares anything: the row is not scored at all.
    row = score_tester(
        _observed("T", 12.0, 25.0, Platform.ANCESTRY), paths, backend, config, audit,
        hypothesis_id="H",
    )
    assert is_missing(row.score) and row.score.reason is Reason.ZERO_INFLATED
    assert "point mass at zero" in row.score.detail and row.has_note(NoteCode.ZERO_INFLATED)


def test_a_pair_with_no_zero_mass_carries_no_zero_inflation_note(config, audit):
    result, backend = _cousin_backend(config, audit, replicates=40)
    dist = result.for_pair("X", "Y")
    assert dist.share_zero == 0.0
    row = score_tester(
        _observed("T", dist.mean_total, dist.mean_longest, Platform.ANCESTRY), _cousin_paths(),
        backend, config, audit, hypothesis_id="H",
    )
    assert not row.has_note(NoteCode.ZERO_INFLATED)


def test_the_gene_drop_is_never_what_the_simulate_backend_returns(
    reference, config, audit, tmp_path
):
    """Spec 11 and docs/deviations.md: no internal substitute stands in for Ped-sim."""
    backend = make_backend("simulate", reference, config, audit, tmp_path)
    assert isinstance(backend, SimulateBackend) and not isinstance(backend, GeneDropBackend)
    assert backend.name == "simulate"
    with pytest.raises(ValueError):
        make_backend(BACKEND, reference, config, audit, tmp_path)


def test_segment_threshold_only_removes_sharing():
    ped = family()
    loose = drop(ped, [("Z", "Y")], n=200, min_segment=0.0).for_pair("Z", "Y")
    strict = drop(ped, [("Z", "Y")], n=200, min_segment=8.0).for_pair("Z", "Y")
    assert all(s <= l + 1e-9 for s, l in zip(strict.totals, loose.totals))
    assert strict.mean_total < loose.mean_total


def test_relatives_on_the_same_side_are_correlated_and_unlinked_ones_are_not():
    """Why related matches cannot be scored as independent observations.

    S reaches B, C and B's descendants through ONE grandparent, PG. How much of
    PG's genome S happened to inherit is a single draw that raises or lowers
    all of them together.
    """
    ped = Pedigree.build(
        {
            "PG": ("GG1", "GG2"), "B": ("GG1", "GG2"), "C": ("GG1", "GG2"),
            "F": ("PG", "PGM"),
            "S": ("F", "MO"),
            "Y1": ("B", "SB"), "K1": ("Y1", "SK"),
            "U": ("OTHER", "MO"),      # half sibling of S on the OTHER side
        }
    )
    result = drop(
        ped, [("S", "B"), ("S", "C"), ("S", "Y1"), ("S", "K1"), ("S", "U")], n=600
    )
    siblings_of_grandparent = result.correlation(("S", "B"), ("S", "C"))
    parent_and_child = result.correlation(("S", "Y1"), ("S", "K1"))
    other_side = result.correlation(("S", "B"), ("S", "U"))
    assert siblings_of_grandparent > 0.35
    assert parent_and_child > 0.5
    assert abs(other_side) < 0.15


def test_cousin_marriage_shows_in_the_simulation_too(fixtures):
    ped = load_pedigree(fixtures / "pedigree_cousin_marriage.yaml")
    result = drop(ped, [("S", "T"), ("C1", "T")], n=400, min_segment=0.0)
    doubled = result.for_pair("S", "T").mean_total
    single = result.for_pair("C1", "T").mean_total
    # C1 is a first cousin of T (one path); S, a generation further down, would
    # share half of that by one line and shares about the same by two.
    assert doubled == pytest.approx(single, rel=0.12)
    assert doubled > 0.75 * 0.25 * TOTAL


def test_simulation_refuses_an_unknown_person_and_no_pairs():
    with pytest.raises(PedigreeError):
        drop(family(), [("X", "NOBODY")])
    with pytest.raises(ValueError):
        drop(family(), [])


def test_config_run_records_backend_seed_and_non_compliance(config, audit):
    result = simulate_from_config(family(), [("X", "Y")], config, audit, replicates=10)
    assert result.backend == BACKEND == "genedrop_exploratory"
    assert result.map_total_cm == pytest.approx(sum(config.get("genedrop.chromosome_lengths_cm")))
    assert audit.of_kind("seed")[-1]["value"] == config.int_("scoring.random_seed")
    (model,) = audit.of_kind("model")
    assert model["backend"] == BACKEND
    assert model["detail"]["spec_6_3_compliant"] is False
    assert model["detail"]["replicates"] == 10


def test_configured_map_is_the_22_autosomes(config):
    lengths = config.get("genedrop.chromosome_lengths_cm")
    assert len(lengths) == 22
    assert 3300 < sum(lengths) < 3700
    # The self-match window of spec 4.1 is a parent/child-equivalent total, so
    # the simulated map has to fall inside it.
    assert config.float_("ingest.self_match_min_cm") <= sum(lengths) <= config.float_(
        "ingest.self_match_max_cm"
    )


# -------------------------------------------------------------------------- CLI


def _cli_config(tmp_path, project_root):
    import yaml

    data = yaml.safe_load((project_root / "config.yaml").read_text(encoding="utf-8"))
    data["paths"] = {
        "data_dir": str(project_root / "data"),
        "work_dir": str(tmp_path / "work"),
        "out_dir": str(tmp_path / "out"),
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_cli_writes_paths_and_labels_the_backend(tmp_path, project_root, fixtures, capsys):
    cfg = _cli_config(tmp_path, project_root)
    emitted = tmp_path / "paths.yaml"
    code = main(
        [
            "--config", str(cfg), "pedigree",
            "--file", str(fixtures / "pedigree_cousin_marriage.yaml"),
            "--pairs", "S:T,S:G1",
            "--simulate", "--replicates", "50",
            "--observed", "S:T=700",
            "--emit-hypothesis-paths", str(emitted),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "genedrop_exploratory" in out and "not the spec 6.3 Ped-sim backend" in out
    rows = list(csv.DictReader((tmp_path / "out" / "pedigree_paths.csv").open(encoding="utf-8")))
    assert [r["n_paths"] for r in rows] == ["2", "2"]
    assert rows[0]["backend"] == "genedrop_exploratory"
    assert rows[0]["observed_total_cm"] == "700" and rows[0]["observed_percentile"] != "BLANK"
    assert rows[1]["observed_total_cm"] == "BLANK"
    assert "S:T" in emitted.read_text(encoding="utf-8")
    log = (tmp_path / "out" / "audit.log").read_text(encoding="utf-8")
    assert '"kind": "seed"' in log and "genedrop_exploratory" in log


def test_cli_without_simulate_leaves_simulation_columns_blank(tmp_path, project_root, fixtures):
    cfg = _cli_config(tmp_path, project_root)
    code = main(
        ["--config", str(cfg), "pedigree",
         "--file", str(fixtures / "pedigree_cousin_marriage.yaml"), "--pairs", "C1:C2"]
    )
    assert code == 0
    (row,) = list(csv.DictReader((tmp_path / "out" / "pedigree_paths.csv").open(encoding="utf-8")))
    assert row["backend"] == "BLANK" and row["sim_mean_total_cm"] == "BLANK"
    assert row["coefficient_exact"] == "0.125"


def test_cli_writes_blank_and_the_reason_for_a_zero_inflated_quantile(
    tmp_path, project_root, fixtures, capsys
):
    """S and M3 are unrelated in the fixture: every replicate shares nothing."""
    cfg = _cli_config(tmp_path, project_root)
    code = main(
        ["--config", str(cfg), "pedigree",
         "--file", str(fixtures / "pedigree_cousin_marriage.yaml"),
         "--pairs", "S:M3,S:T", "--simulate", "--replicates", "30"]
    )
    assert code == 0
    out = capsys.readouterr().out
    rows = list(csv.DictReader((tmp_path / "out" / "pedigree_paths.csv").open(encoding="utf-8")))
    unrelated, related = rows
    assert unrelated["sim_share_zero"] == "1.0000"
    for column in (
        "sim_p05_total_cm", "sim_p95_total_cm",
        "sim_p05_total_with_background_cm", "sim_p95_total_with_background_cm",
    ):
        assert unrelated[column] == "BLANK"
    assert unrelated["sim_p05_total_reason"] == "ZERO_INFLATED"
    assert unrelated["sim_p95_total_reason"] == "ZERO_INFLATED"
    assert unrelated["sim_mean_total_cm"] == "0.0"          # a measured zero stays a zero
    assert related["sim_p05_total_cm"] != "BLANK" and related["sim_p05_total_reason"] == ""
    assert "BLANK (ZERO_INFLATED)" in out


def test_cli_reports_a_bad_pair_and_exits_nonzero(tmp_path, project_root, fixtures, capsys):
    cfg = _cli_config(tmp_path, project_root)
    code = main(
        ["--config", str(cfg), "pedigree",
         "--file", str(fixtures / "pedigree_cousin_marriage.yaml"), "--pairs", "S:NOBODY"]
    )
    assert code == 2
    assert "not in the pedigree" in capsys.readouterr().err


def test_means_do_not_depend_on_the_order_of_the_replicates():
    """Python 3.11's sum() and 3.12's give different last digits for the same numbers in a
    different order, which flipped 'at the mean' between interpreters. fsum does not."""
    from ajdna.genedrop import PairDistribution

    values = (0.1, 1e16, -1e16, 0.2, 0.3, 7.7, 1e-9) * 13
    forward = PairDistribution(pair=("A", "B"), totals=values, longests=values)
    backward = PairDistribution(pair=("A", "B"), totals=values[::-1], longests=tuple(sorted(values)))
    assert forward.mean_total == backward.mean_total
    assert forward.mean_longest == backward.mean_longest
    assert forward.sd_total == backward.sd_total
