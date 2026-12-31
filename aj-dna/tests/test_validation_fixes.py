"""Regression tests for the defects the validation pass reported.

Every fixture here is synthetic. Each test names the defect it pins: what the
engine used to do, and what it must do now.
"""

from __future__ import annotations

import csv
import json
import math
import random
import shutil
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
import yaml

from ajdna.audit import AuditLog
from ajdna.cli import main
from ajdna.conflicts import Category, ConflictRegister
from ajdna.filtering import apply_filter
from ajdna.genedrop import simulate
from ajdna.hypothesis import DescentPath, Hypothesis, HypothesisError, Prediction, load_hypotheses
from ajdna.ingest import IngestError, ingest_directory
from ajdna.missing import Missing, Reason, is_missing, parse_optional_float, reason_of
from ajdna.pedigree import Pedigree, PedigreeError
from ajdna.reference import EmpiricalDistribution
from ajdna.report import csv_safe, range_overlap_statement
from ajdna.scoring import (
    GeneDropBackend,
    NoteCode,
    SimulateBackend,
    TableBackend,
    score_hypothesis,
    score_tester,
)
from ajdna.store import Dataset, save
from ajdna.types import Band, Match, Platform, Provenance, Segment, Sex, Side, Verdict

FF_HEADER = (
    "Match ID,Full Name,Match Date,Relationship Range,Shared cM,Longest Block,"
    "Shared Segments,X-Match\n"
)
CB_HEADER = "Match Name,Chromosome,Start Location,End Location,Centimorgans,Matching SNPs\n"


def mk(match_id, total_cm, longest, band=Band.RELIABLE, **extra):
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
        **extra,
    )


def path(g1, g2, half=False):
    return DescentPath(
        common_ancestors=("A1",) if half else ("A1", "A2"),
        subject_generations=g1,
        match_generations=g2,
        sexes=(),
        half=half,
    )


def at(distribution, fraction):
    """The value at CDF ``fraction`` of a min/mean/max distribution."""
    if fraction <= 0.5:
        return distribution.minimum + 2 * fraction * (distribution.mean - distribution.minimum)
    return distribution.mean + (2 * fraction - 1) * (distribution.maximum - distribution.mean)


def one(reference, config, total, longest, g=(3, 3), register=None, half=False):
    backend = TableBackend(reference=reference, audit=AuditLog())
    hypothesis = Hypothesis("H1", (path(*g, half=half),), (Prediction("T"),))
    return score_hypothesis(
        hypothesis, [mk("T", total, longest)], backend, config, AuditLog(),
        register or ConflictRegister(),
    )


# ---------------------------------------------------------------- calibration


def test_a_true_hypothesis_is_rarely_excluded_on_the_table_backend(reference, config):
    """Observations drawn from the engine's own distribution for the TRUE relationship
    were EXCLUDED 27 to 48 per cent of the time: the 0.02 thresholds were compared with
    the tail cubed. They are tail probabilities, so about 2 per cent per statistic."""
    row = reference.relationships.get("2C")
    rng = random.Random(config.int_("scoring.random_seed"))
    threshold = config.float_("scoring.verdict_excluded_max_likelihood")
    draws = 1500
    verdicts = []
    for _ in range(draws):
        out = one(reference, config, at(row.total, rng.random()), at(row.longest, rng.random()))
        verdicts.append(out.verdict)
    excluded = verdicts.count(Verdict.EXCLUDED) / draws
    consistent = verdicts.count(Verdict.CONSISTENT) / draws
    # Two statistics, each excluding on a lower tail under the threshold.
    assert excluded <= 2 * threshold + 0.02, excluded
    assert excluded > 0.0, "a shortfall must still be able to exclude"
    assert consistent >= 0.40, consistent


def _first_cousins():
    return Pedigree.build(
        {
            "P1": ("G1", "G2"), "P2": ("G1", "G2"),
            "X": ("P1", "M1"), "Y": ("P2", "M2"),
        },
        {"G1": Sex.M, "G2": Sex.F},
    )


def _drop(config, seed, replicates):
    return simulate(
        _first_cousins(), [("X", "Y")],
        chromosome_lengths_cm=[float(v) for v in config.get("genedrop.chromosome_lengths_cm")],
        min_segment_cm=config.float_("genedrop.min_segment_cm"),
        replicates=replicates,
        seed=seed,
    )


def test_a_true_hypothesis_is_rarely_excluded_on_the_gene_drop(config):
    """An independent seed of the SAME pedigree was EXCLUDED 41 per cent of the time
    (first cousins) against the gene drop's own replicates."""
    audit = AuditLog()
    seed = config.int_("scoring.random_seed")
    model = _drop(config, seed, 400)
    truth = _drop(config, seed + 1, 250).for_pair("X", "Y")
    pedigree = _first_cousins()
    backend = GeneDropBackend(
        result=model, pair_for={"T": ("X", "Y")}, audit=audit, pedigree=pedigree
    )
    hypothesis = Hypothesis("H", pedigree.descent_paths("X", "Y"), (Prediction("T"),))
    verdicts = []
    for total, longest in zip(truth.totals, truth.longests):
        match = replace(mk("T", total, longest), platform=Platform.ANCESTRY)
        verdicts.append(
            score_hypothesis(hypothesis, [match], backend, config, audit, ConflictRegister()).verdict
        )
    excluded = verdicts.count(Verdict.EXCLUDED) / len(verdicts)
    assert excluded <= 0.10, excluded


@pytest.mark.parametrize("fraction", [0.2, 0.3, 0.45])
def test_an_ordinary_below_mean_observation_is_not_excluded(reference, config, fraction):
    """The 20th percentile of BOTH statistics scored 0.2 ** 3 = 0.008 and was EXCLUDED;
    nothing below the mean could be CONSISTENT because 0.5 ** 3 = 0.125 < 0.20."""
    row = reference.relationships.get("2C")
    out = one(reference, config, at(row.total, fraction), at(row.longest, fraction))
    assert out.verdict is Verdict.CONSISTENT
    assert float(out.tail_likelihood) == pytest.approx(fraction)
    # The ranking figure is still the penalised one.
    penalty = config.float_("scoring.penalty_predicted_above_observed")
    assert float(out.likelihood) == pytest.approx(fraction ** penalty)
    assert "tail likelihood" in out.reason and "asymmetric penalty" in out.reason


def test_the_veto_is_a_tail_probability_not_a_cubed_one(reference, config):
    row = reference.relationships.get("2C")
    backend = TableBackend(reference=reference, audit=AuditLog())
    veto = config.float_("scoring.component_veto")
    ten_per_cent = score_tester(
        mk("T", row.total.mean, at(row.longest, 0.10)), [path(3, 3)], backend, config,
        AuditLog(), hypothesis_id="H",
    )
    assert float(ten_per_cent.tail_longest) == pytest.approx(0.10)
    assert float(ten_per_cent.component_longest) < veto        # 0.001: it used to veto
    assert not ten_per_cent.has_note(NoteCode.COMPONENT_VETO)
    one_per_cent = score_tester(
        mk("T", row.total.mean, at(row.longest, 0.01)), [path(3, 3)], backend, config,
        AuditLog(), hypothesis_id="H",
    )
    assert one_per_cent.has_note(NoteCode.COMPONENT_VETO)
    assert float(one_per_cent.score) == pytest.approx(float(one_per_cent.component_longest))


def test_a_shortfall_under_the_minimum_of_a_small_row_is_not_fatal(reference, config):
    """Half siblings rest on 36 submissions. Their minimum is the smallest of 36, not a
    bound: a pair just under it scored 0.0 and was EXCLUDED as impossible."""
    row = reference.relationships.get("half_siblings")
    assert row.n < config.int_("scoring.hard_bounds_min_n")
    out = one(reference, config, row.total.minimum - 20.0, row.longest.mean, g=(1, 1), half=True)
    (tester,) = out.testers
    assert float(tester.tail_total) == pytest.approx(1 / (row.n + 1))
    assert float(tester.component_total) > 0.0
    assert tester.has_note(NoteCode.SMALL_SAMPLE_BOUND)
    assert out.verdict is not Verdict.EXCLUDED
    # A large row keeps its published minimum as a hard bound.
    big = reference.relationships.get("1C")
    assert big.n >= config.int_("scoring.hard_bounds_min_n")
    fatal = one(reference, config, big.total.minimum - 20.0, big.longest.mean, g=(2, 2))
    assert float(fatal.testers[0].component_total) == 0.0
    assert fatal.verdict is Verdict.EXCLUDED


def test_a_strained_verdict_on_the_floor_names_the_tester_and_the_maximum(reference, config):
    """1,500 cM against a third-cousin maximum of 361 read 'toward the edge of the
    published distribution', with no word that it was four times beyond it."""
    row = reference.relationships.get("3C")
    out = one(reference, config, 1500.0, 200.0, g=(4, 4))
    assert out.verdict is Verdict.STRAINED
    assert "T: observed total 1500 cM is at or beyond the published maximum" in out.reason
    assert f"{row.total.maximum:g} cM" in out.reason
    assert "observed longest segment 200 cM" in out.reason


def test_pedsim_replicates_are_scored_as_a_sample_not_as_bounds(
    reference, config, tmp_path, monkeypatch
):
    """The Ped-sim wrapper summarised its replicates to min/mean/max with hard bounds,
    so the smallest replicate was a published minimum and a shortfall scored 0.0."""
    import ajdna.scoring as scoring

    values = [800.0 + 3.0 * i for i in range(60)]
    monkeypatch.setattr(scoring, "run_pedsim", lambda request, cfg, work: list(values))
    backend = SimulateBackend(
        reference=reference, audit=AuditLog(), config=config, work_dir=tmp_path, _fallback=None
    )
    result = backend.distributions([path(2, 2)], label="first_cousins")
    assert result.backend_used == "simulate"
    assert isinstance(result.total, EmpiricalDistribution)
    assert result.total.hard_bounds is False
    assert result.total.lower_tail(min(values) - 50.0) == pytest.approx(1 / 61)
    score = score_tester(
        mk("T", min(values) - 50.0, Missing(Reason.NOT_SUPPLIED)), [path(2, 2)], backend,
        config, AuditLog(), hypothesis_id="H",
    )
    assert float(score.component_total) > 0.0


def test_the_analytic_expectation_for_full_siblings_is_half_identical(reference, config):
    """0.5 x 6,800 = 3,400 cM counts both-copies stretches twice; a sibling match list
    shows about 2,650. The half-identical expectation is 0.375 x genome."""
    backend = TableBackend(reference=reference, audit=AuditLog())
    genome = config.float_("genome.total_cm")
    row = reference.relationships.get("full_siblings")
    score = score_tester(
        mk("T", row.total.mean, row.longest.mean), [path(1, 1)], backend, config, AuditLog(),
        hypothesis_id="H", endogamy_baseline=50.0,
    )
    assert score.analytic_expected_cm == pytest.approx(0.375 * genome + 50.0)
    assert score.has_note(NoteCode.ANALYTIC_HALF_IDENTICAL)
    assert abs(score.analytic_expected_cm - row.total.mean) < 100.0
    cousin = score_tester(
        mk("T", 900.0, 80.0), [path(2, 2)], backend, config, AuditLog(), hypothesis_id="H",
    )
    assert cousin.analytic_expected_cm == pytest.approx(0.125 * genome)
    assert not cousin.has_note(NoteCode.ANALYTIC_HALF_IDENTICAL)


def test_a_conflict_about_one_match_caps_only_hypotheses_naming_it(reference, config):
    """One orphan segment row for an id in no match list capped EVERY hypothesis from
    CONSISTENT."""
    row = reference.relationships.get("2C")
    orphan = ConflictRegister()
    orphan.add(Category.FILE_PAIRING, "ZZ9", "segment rows with no match row", stage="ingest")
    out = one(reference, config, row.total.mean, row.longest.mean, register=orphan)
    assert out.verdict is Verdict.CONSISTENT and out.conflicts == ()

    own = ConflictRegister()
    own.add(Category.X_CHROMOSOME, "T", "x on a paternal candidate", stage="phasing")
    capped = one(reference, config, row.total.mean, row.longest.mean, register=own)
    assert capped.verdict is Verdict.STRAINED and "capped from CONSISTENT" in capped.reason

    explicit = ConflictRegister()
    explicit.add(Category.FILE_PAIRING, "ZZ9", "attached by name", stage="ingest", bears_on=["H1"])
    assert one(
        reference, config, row.total.mean, row.longest.mean, register=explicit
    ).verdict is Verdict.STRAINED

    dataset_wide = ConflictRegister()
    dataset_wide.add(Category.DOCUMENTARY, "ZZ9", "a record contradicts the tree", stage="report")
    assert one(
        reference, config, row.total.mean, row.longest.mean, register=dataset_wide
    ).verdict is Verdict.STRAINED


def test_a_retained_segment_total_scored_on_the_table_says_so(reference, config):
    backend = TableBackend(reference=reference, audit=AuditLog())
    rebuilt = mk("T", 202.0, 46.0, total_cm_used="retained_segments_min_15cM")
    score = score_tester(rebuilt, [path(3, 3)], backend, config, AuditLog(), hypothesis_id="H")
    assert score.has_note(NoteCode.RETAINED_SEGMENT_TOTAL)
    stated = score_tester(
        mk("T", 202.0, 46.0), [path(3, 3)], backend, config, AuditLog(), hypothesis_id="H"
    )
    assert not stated.has_note(NoteCode.RETAINED_SEGMENT_TOTAL)


def test_a_close_relative_scored_on_the_gene_drop_flags_its_longest_segment(config):
    """The simulated longest segment runs 6 to 16 cM longer than a match list reports
    for first cousins and closer; the row is scored and says so."""
    audit = AuditLog()
    pedigree = _first_cousins()
    backend = GeneDropBackend(
        result=_drop(config, 7, 60), pair_for={"T": ("X", "Y")}, audit=audit, pedigree=pedigree
    )
    score = score_tester(
        replace(mk("T", 850.0, 90.0), platform=Platform.ANCESTRY),
        pedigree.descent_paths("X", "Y"), backend, config, audit, hypothesis_id="H",
    )
    assert score.has_note(NoteCode.LONGEST_NOT_COMPARABLE)
    assert "genedrop.longest_comparable_max_coefficient" in score.note


def _cousins_of_degree(degree):
    """Two people who are ``degree``-th cousins through one ancestral couple."""
    parents = {"A1": ("G1", "G2"), "B1": ("G1", "G2")}
    for level in range(2, degree + 2):
        parents[f"A{level}"] = (f"A{level - 1}", f"SA{level}")
        parents[f"B{level}"] = (f"B{level - 1}", f"SB{level}")
    return Pedigree.build(parents, {"G1": Sex.M, "G2": Sex.F}), (f"A{degree + 1}", f"B{degree + 1}")


@pytest.mark.parametrize(
    "degree,none_at_zero,none_at_seven",
    [(3, 0.02, 0.095), (4, 0.30, 0.525)],
)
def test_distant_cousins_sharing_nothing_matches_the_benchmark_at_each_threshold(
    config, degree, none_at_zero, none_at_seven
):
    """The benchmark 'about 2 / 30 / 70 per cent of 3rd / 4th / 5th cousins share
    nothing' is the probability of NO IBD AT ALL. At a 7 cM threshold the figures are
    about 9.5 / 52 / 84 per cent. The gene drop reproduces each at its own threshold."""
    pedigree, pair = _cousins_of_degree(degree)
    lengths = [float(v) for v in config.get("genedrop.chromosome_lengths_cm")]
    shares = {}
    for threshold in (0.0, 7.0):
        result = simulate(
            pedigree, [pair], chromosome_lengths_cm=lengths, min_segment_cm=threshold,
            replicates=700, seed=config.int_("scoring.random_seed"),
        )
        shares[threshold] = result.for_pair(*pair).share_zero
    assert shares[0.0] == pytest.approx(none_at_zero, abs=0.04)
    assert shares[7.0] == pytest.approx(none_at_seven, abs=0.05)
    assert shares[7.0] > shares[0.0] + 0.04


# ------------------------------------------------------------ number parsing


@pytest.mark.parametrize("raw", ["nan", "NaN", "inf", "-inf", "1e999", "-50", "-0.5"])
def test_a_figure_that_is_not_a_finite_non_negative_number_is_blank(raw):
    """'nan' parsed as a float, compared false with every band, and was scored."""
    value = parse_optional_float(raw)
    assert is_missing(value)
    assert reason_of(value) == Reason.NOT_COMPUTABLE.value


def test_an_ordinary_figure_still_parses():
    assert parse_optional_float("1,234.5") == 1234.5
    assert parse_optional_float("0") == 0.0


def test_a_checkpoint_cannot_hold_a_non_finite_number(tmp_path):
    dataset = Dataset()
    dataset.meta["figure"] = float("nan")
    with pytest.raises(ValueError):
        save(dataset, tmp_path, "ingest")


# -------------------------------------------------------------- hypotheses


def _hyp(tmp_path, body):
    target = tmp_path / "h.yaml"
    target.write_text(body, encoding="utf-8")
    return target


def _one_hyp(paths="", predictions="      - tester_id: T1\n", hid="H1"):
    return (
        "hypotheses:\n"
        f"  - hypothesis_id: {hid}\n"
        "    paths:\n"
        + (paths or "      - {common_ancestors: [A1, A2], subject_generations: 3, match_generations: 3}\n")
        + "    predictions:\n"
        + predictions
    )


@pytest.mark.parametrize(
    "body,message",
    [
        ("", "empty"),
        ("hypotheses: []\n", "lists no hypothesis"),
        (
            _one_hyp("      - {subject_generations: 2.5, match_generations: 3}\n"),
            "whole number",
        ),
        (_one_hyp("      - {subject_generations: 0, match_generations: 0}\n"), r"0 \+ 0"),
        (_one_hyp("      - {subject_generations: -1, match_generations: 3}\n"), "negative"),
        (
            _one_hyp("      - {subject_generations: 2, match_generations: 2, sexes: [M, F]}\n"),
            "sexes",
        ),
        (
            _one_hyp(
                "      - {common_ancestors: [A1, A2], subject_generations: 3, match_generations: 3}\n"
                "      - {common_ancestors: [A2, A1], subject_generations: 3, match_generations: 3}\n"
            ),
            "listed twice",
        ),
        (_one_hyp(predictions="      - tester_id: T1\n      - tester_id: T1\n"), "more than once"),
        (
            _one_hyp(
                predictions="      - {tester_id: P, observed_total_cm: .nan, between: [B1, B2]}\n"
            ),
            "finite",
        ),
        (
            _one_hyp() + _one_hyp().split("hypotheses:\n")[1],
            "used twice",
        ),
    ],
)
def test_an_invalid_hypothesis_file_is_refused_with_its_reason(tmp_path, body, message):
    with pytest.raises(HypothesisError, match=message):
        load_hypotheses(_hyp(tmp_path, body))


def test_two_paths_of_one_shape_through_different_couples_are_a_double_relationship(tmp_path):
    loaded = load_hypotheses(
        _hyp(
            tmp_path,
            _one_hyp(
                "      - {common_ancestors: [A1, A2], subject_generations: 2, match_generations: 2}\n"
                "      - {common_ancestors: [B1, B2], subject_generations: 2, match_generations: 2}\n"
            ),
        )
    )
    assert loaded[0].combined_coefficient() == pytest.approx(0.25)


# ------------------------------------------------------------------ the CLI


def project(tmp_path, project_root, ff_rows=(), cb_rows=None, name="p"):
    root = tmp_path / name
    (root / "in").mkdir(parents=True)
    shutil.copytree(project_root / "data", root / "data")
    shutil.copy(project_root / "config.yaml", root / "config.yaml")
    (root / "in" / "ff.csv").write_text(
        FF_HEADER + "".join(r + "\n" for r in ff_rows), encoding="utf-8"
    )
    if cb_rows is not None:
        (root / "in" / "cb.csv").write_text(
            CB_HEADER + "".join(r + "\n" for r in cb_rows), encoding="utf-8"
        )
    return root


def call(root, *args):
    return main(["--config", str(root / "config.yaml"), *args])


def hypotheses(root, entries):
    doc = {
        "hypotheses": [
            {
                "hypothesis_id": hid,
                "paths": [
                    {"common_ancestors": ["CA1", "CA2"], "subject_generations": a,
                     "match_generations": b}
                ],
                "predictions": [{"tester_id": t} for t in testers],
            }
            for hid, (a, b), testers in entries
        ]
    }
    (root / "hyp.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return root / "hyp.yaml"


def to_cluster(root, testers="", subject_kits=None):
    extra = ["--subject-kits", subject_kits] if subject_kits else []
    assert call(root, "ingest", "--in", str(root / "in"), "--kit-id", "KIT1", *extra) == 0
    assert call(root, "phase", "--side", "maternal", "--testers", testers) == 0
    assert call(root, "normalise") == 0
    assert call(root, "filter") == 0
    assert call(root, "cluster") == 0


def rows(root, name):
    with (root / "out" / name).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


SECOND_COUSIN = "T1,Synthetic One,2024-03-01,2nd Cousin,272.04,48.62,14,0"


def test_user_input_errors_are_one_line_and_a_nonzero_exit(tmp_path, project_root, capsys):
    """An empty hypotheses file, a missing one, a Latin-1 export and a missing input
    directory each surfaced as a raw traceback."""
    root = project(tmp_path, project_root, [SECOND_COUSIN])
    to_cluster(root)
    capsys.readouterr()

    (root / "empty.yaml").write_text("", encoding="utf-8")
    assert call(root, "score", "--hypotheses", str(root / "empty.yaml")) == 2
    assert "score: empty.yaml: the file is empty" in capsys.readouterr().err

    assert call(root, "score", "--hypotheses", str(root / "absent.yaml")) == 2
    assert "does not exist" in capsys.readouterr().err

    assert call(root, "ingest", "--in", str(root / "nowhere"), "--kit-id", "KIT1") == 2
    assert "does not exist" in capsys.readouterr().err

    latin = project(tmp_path, project_root, name="latin")
    (latin / "in" / "ff.csv").write_bytes(
        FF_HEADER.encode() + "T1,Synth\xe9tique,2024-03-01,2C,272.04,48.62,14,0\n".encode("latin-1")
    )
    assert call(latin, "ingest", "--in", str(latin / "in"), "--kit-id", "KIT1") == 2
    assert "not UTF-8" in capsys.readouterr().err


def test_an_input_directory_with_nothing_recognisable_aborts(tmp_path, project_root, capsys):
    """Every stage ran to completion on zero matches and exited 0."""
    root = project(tmp_path, project_root)
    (root / "in" / "ff.csv").unlink()
    (root / "in" / "notes.csv").write_text("alpha,beta\n1,2\n", encoding="utf-8")
    assert call(root, "ingest", "--in", str(root / "in"), "--kit-id", "KIT1") == 2
    assert "no file in" in capsys.readouterr().err
    with pytest.raises(IngestError):
        ingest_directory(root / "in", __import__("ajdna.config", fromlist=["Config"]).Config.load(
            root / "config.yaml"
        ), AuditLog())

    header_only = project(tmp_path, project_root, name="header_only")
    assert call(header_only, "ingest", "--in", str(header_only / "in"), "--kit-id", "KIT1") == 0
    assert "hold no match row" in capsys.readouterr().err


def test_a_repeated_match_id_is_a_conflict_and_one_row(tmp_path, project_root):
    """T1 at 250 and T1 at 40 were both kept, with nothing registered."""
    root = project(
        tmp_path, project_root,
        ["T1,Synthetic One,2024-03-01,2C,250,40,12,0", "T1,Synthetic One,2024-03-01,4C,40,12,4,0"],
    )
    assert call(root, "ingest", "--in", str(root / "in"), "--kit-id", "KIT1") == 0
    checkpoint = json.loads((root / "work" / "ingest.json").read_text())
    assert [m["total_cm"] for m in checkpoint["matches"]] == [250.0]
    (conflict,) = checkpoint["conflicts"]
    assert conflict["category"] == Category.DUPLICATE_MATCH and conflict["subject"] == "T1"


def test_a_subjects_second_kit_is_not_left_in_the_match_set(tmp_path, project_root):
    """K2 at 3,550 cM passed the self-match assertion and became a paternal candidate."""
    root = project(
        tmp_path, project_root,
        ["K1,Subject Kit One,2024-03-01,Self,3550,280,23,0",
         "K2,Subject Kit Two,2024-03-01,Self,3550,280,23,0",
         SECOND_COUSIN],
    )
    assert call(
        root, "ingest", "--in", str(root / "in"), "--kit-id", "K1", "--subject-kits", "K1,K2"
    ) == 0
    checkpoint = json.loads((root / "work" / "ingest.json").read_text())
    assert [m["match_id"] for m in checkpoint["matches"]] == ["T1"]
    assert checkpoint["meta"]["ingest"]["subject_rows_removed"] == ["K1", "K2"]


def test_an_x_only_match_is_set_aside_not_banded_and_scored(tmp_path, project_root):
    """One X segment of 80 cM made a match RELIABLE at 80 cM and it was scored."""
    root = project(
        tmp_path, project_root,
        ["XO2,Synthetic Two,2024-03-01,3C,80.0,80.0,1,80.0", SECOND_COUSIN],
        cb_rows=["XO2,X,10000000,90000000,80.0,2200"],
    )
    to_cluster(root)
    checkpoint = json.loads((root / "work" / "filter.json").read_text())
    (xo,) = [m for m in checkpoint["matches"] if m["match_id"] == "XO2"]
    assert xo["confidence_band"] == "NOISE"
    assert xo["total_cm_used"] == "x_only_no_autosomal_sharing"
    assert any(c["category"] == Category.X_ONLY for c in checkpoint["conflicts"])
    hyp = hypotheses(root, [("H1", (4, 4), ["XO2"])])
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    (row,) = rows(root, "hypotheses.csv")
    assert row["likelihood"] == "BLANK" and "excluded from scoring" in row["reason"]


def _filtered(config, register, match):
    from ajdna.reference import ReferenceSet

    dataset = Dataset(matches=[match])
    apply_filter(dataset, config, AuditLog(), register, ReferenceSet.load(config))
    return dataset.matches[0]


def test_a_stated_total_the_segments_contradict_is_a_conflict_and_is_kept(config):
    """250 cM in one segment, beside one 45 cM segment, became a 45 cM match."""
    register = ConflictRegister()
    match = replace(
        mk("M", 250.0, 45.0, band=None),
        segment_count=1,
        segments=(Segment(1, 1_000_000, 40_000_000, 45.0),),
    )
    out = _filtered(config, register, match)
    assert out.total_cm == 250.0
    (conflict,) = register.conflicts
    assert conflict.category == Category.TOTAL_DISAGREEMENT and conflict.subject == "M"
    # Agreeing figures are still rebuilt from the retained segments, without a conflict.
    agree = ConflictRegister()
    ok = replace(
        mk("M", 45.0, 45.0, band=None),
        segment_count=1,
        segments=(Segment(1, 1_000_000, 40_000_000, 45.0),),
    )
    assert _filtered(config, agree, ok).total_cm_used == "retained_segments_min_15cM"
    assert not agree.conflicts


def test_fir_figures_are_blank_where_the_platform_does_not_report_them(config):
    """A browser export with no FIR column produced fir_count 0: a measured zero for a
    field nobody measured."""
    unreported = replace(
        mk("M", 45.0, 45.0, band=None),
        segment_count=1,
        segments=(Segment(1, 1_000_000, 40_000_000, 45.0, fir_reported=False),),
    )
    out = _filtered(config, ConflictRegister(), unreported)
    assert is_missing(out.fir_count) and is_missing(out.fir_total_cm)
    assert reason_of(out.fir_count) == Reason.PLATFORM_LACKS_FIELD.value
    reported = replace(
        unreported, segments=(Segment(1, 1_000_000, 40_000_000, 45.0, fir_reported=True),)
    )
    out = _filtered(config, ConflictRegister(), reported)
    assert out.fir_count == 0 and out.fir_total_cm == 0.0


def test_the_browser_parser_records_whether_fir_was_reported(tmp_path, project_root):
    root = project(
        tmp_path, project_root, [SECOND_COUSIN],
        cb_rows=["T1,1,10000000,38000000,46.9,5600"],
    )
    to_cluster(root)
    hyp = hypotheses(root, [("H1", (3, 3), ["T1"])])
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    (row,) = rows(root, "unphased_pool.csv")
    assert row["fir_count"] == "BLANK"
    assert "fir_count=PLATFORM_LACKS_FIELD" in row["blank_reasons"]


def test_an_empty_paternal_pool_is_never_filled_with_maternal_matches(
    tmp_path, project_root, capsys
):
    """With no paternal candidate, score fell back to EVERY match, wrote a MATERNAL
    tester into paternal_pool.csv, and said nothing."""
    root = project(
        tmp_path, project_root,
        ["MAT1,Synthetic Maternal,2024-03-01,2C,260,45,12,0", SECOND_COUSIN],
    )
    to_cluster(root, testers="MAT1")
    capsys.readouterr()
    hyp = hypotheses(root, [("H1", (3, 3), ["T1"]), ("H2", (3, 3), ["MAT1"])])
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    assert "paternal pool is EMPTY" in capsys.readouterr().err
    assert rows(root, "paternal_pool.csv") == []
    unphased = rows(root, "unphased_pool.csv")
    assert [r["match_id"] for r in unphased] == ["T1"]
    assert {r["side"] for r in unphased} == {Side.UNASSIGNED.value}
    scored = {r["hypothesis_id"]: r for r in rows(root, "hypotheses.csv")}
    assert "POOL_FALLBACK" in scored["H1"]["reason"]
    # The maternal tester is not in the pool, so nothing is scored on it.
    assert scored["H2"]["likelihood"] == "BLANK"
    log = [json.loads(line) for line in (root / "out" / "audit.log").read_text().splitlines()]
    assert any(e.get("kind") == "pool_fallback" for e in log)


def test_every_blank_cell_of_the_pool_carries_its_reason(tmp_path, project_root):
    root = project(tmp_path, project_root, [SECOND_COUSIN])
    to_cluster(root)
    assert call(root, "score", "--hypotheses", str(hypotheses(root, [("H1", (3, 3), ["T1"])]))) == 0
    (row,) = rows(root, "unphased_pool.csv")
    blank = [k for k, v in row.items() if v == "BLANK"]
    assert blank
    for column in blank:
        assert f"{column}=" in row["blank_reasons"], column


@pytest.mark.parametrize(
    "cell,safe",
    [
        ("=cmd|' /C calc'!A0", "'=cmd|' /C calc'!A0"),
        ("+1+1", "'+1+1"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("-2+3", "'-2+3"),
        ("-12.50", "-12.50"),
        ("Synthetic Name", "Synthetic Name"),
        (12.5, 12.5),
    ],
)
def test_a_cell_a_spreadsheet_would_run_is_written_as_text(cell, safe):
    assert csv_safe(cell) == safe


def test_a_formula_in_a_display_name_does_not_reach_the_csv_live(tmp_path, project_root):
    root = project(
        tmp_path, project_root, ["T1,=HYPERLINK(1),2024-03-01,2nd Cousin,272.04,48.62,14,0"]
    )
    to_cluster(root)
    assert call(root, "score", "--hypotheses", str(hypotheses(root, [("H1", (3, 3), ["T1"])]))) == 0
    (row,) = rows(root, "hypotheses.csv")
    assert row["display_name"].startswith("'=")


def test_the_range_overlap_statement_is_read_from_the_table(reference):
    """It said a second cousin 'averages about 229 cM over about 41 to 592 cM' while the
    same report scored 2C against 6.8 to 698 cM, mean 272.04."""
    row = reference.relationships.get("2C")
    text = range_overlap_statement(reference)
    for figure in (row.total.mean, row.total.minimum, row.total.maximum):
        assert f"{figure:g}" in text
    assert "229" not in text and "592" not in text
    assert "1C1R" in text and "2C1R" in text


def test_a_stage_refuses_a_checkpoint_whose_input_has_been_rewritten(
    tmp_path, project_root, capsys
):
    """The input total went from 250 to 900, only ingest was re-run, and score exited 0
    on the old 250."""
    root = project(tmp_path, project_root, ["T1,Synthetic One,2024-03-01,2C,250,40,12,0"])
    to_cluster(root)
    hyp = hypotheses(root, [("H1", (3, 3), ["T1"])])
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    (root / "in" / "ff.csv").write_text(
        FF_HEADER + "T1,Synthetic One,2024-03-01,1C,900,85,30,0\n", encoding="utf-8"
    )
    assert call(root, "ingest", "--in", str(root / "in"), "--kit-id", "KIT1") == 0
    capsys.readouterr()
    assert call(root, "score", "--hypotheses", str(hyp)) == 2
    err = capsys.readouterr().err
    assert "stale" in err and "phasing" in err
    # Re-running the stages in between clears it, and the new figure is the one scored.
    to_cluster(root)
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    (row,) = rows(root, "hypotheses.csv")
    assert row["observed_total_cm"] == "900.00"


def test_a_conflict_can_be_resolved_from_the_command_line(tmp_path, project_root, capsys):
    """Spec 8.3 lets a resolved conflict stop capping a verdict; nothing could resolve one."""
    root = project(
        tmp_path, project_root, [SECOND_COUSIN],
        cb_rows=["ZZ9,1,10000000,38000000,46.9,5600"],
    )
    to_cluster(root)
    hyp = hypotheses(root, [("H1", (3, 3), ["T1"]), ("H2", (3, 3), ["ZZ9"])])
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    first = {r["hypothesis_id"]: r for r in rows(root, "hypotheses.csv")}
    # The orphan rows are about ZZ9: they do not cap the hypothesis about T1.
    assert first["H1"]["verdict"] == "CONSISTENT"
    capsys.readouterr()
    assert call(root, "conflicts") == 0
    assert "0: FILE_PAIRING on ZZ9" in capsys.readouterr().out
    assert call(root, "conflicts", "--resolve", "0") == 2
    assert call(root, "conflicts", "--resolve", "7", "--resolution", "x") == 2
    assert call(
        root, "conflicts", "--resolve", "0", "--resolution", "ZZ9 is a mistyped id; rows dropped"
    ) == 0
    (conflict,) = rows(root, "conflicts.csv")
    assert conflict["resolved"] == "true" and "mistyped" in conflict["resolution"]
    # The scores were built before the resolution, so a report on them is refused.
    assert call(root, "report") == 2
    assert call(root, "score", "--hypotheses", str(hyp)) == 0
    assert call(root, "report") == 0


# --------------------------------------------------------- pedigree command


PEDIGREE = """individuals:
  - {id: G1, sex: M}
  - {id: G2, sex: F}
  - {id: P1, father: G1, mother: G2, sex: M}
  - {id: P2, father: G1, mother: G2, sex: F}
  - {id: X, father: P1, mother: M1, sex: M}
  - {id: Y, father: F2, mother: P2, sex: F}
  - {id: LONER, sex: M}
"""


def _pedigree(tmp_path, project_root, *args):
    root = project(tmp_path, project_root)
    (root / "ped.yaml").write_text(PEDIGREE, encoding="utf-8")
    code = call(root, "pedigree", "--file", str(root / "ped.yaml"), *args)
    return root, code


def test_an_observed_pair_is_matched_whichever_way_round_it_is_typed(tmp_path, project_root):
    """--observed Y:X=900 with --pairs X:Y was dropped without a word."""
    root, code = _pedigree(
        tmp_path, project_root, "--pairs", "X:Y,P1:P2,G1:P1", "--observed", "Y:X=900",
        "--simulate", "--replicates", "40",
    )
    assert code == 0
    by_pair = {(r["subject"], r["match"]): r for r in rows(root, "pedigree_paths.csv")}
    cousins = by_pair[("X", "Y")]
    assert cousins["observed_total_cm"] == "900" and cousins["observed_total_reason"] == ""
    assert cousins["observed_percentile"] != "BLANK"
    assert cousins["paths_account_for_all_sharing"] == "true"
    assert cousins["expected_cm_is_half_identical"] == "true"
    assert "relatedness scale" in cousins["expected_cm_scale"]
    assert float(cousins["sim_map_cm"]) == pytest.approx(3536.0)
    # Full siblings: 2 x kinship x genome is not what a match list reports.
    siblings = by_pair[("P1", "P2")]
    assert siblings["expected_cm_is_half_identical"] == "false"
    assert siblings["observed_total_cm"] == "BLANK"
    assert siblings["observed_total_reason"] == Reason.NOT_SUPPLIED.value
    # Parent and child: pedigree plus background cannot exceed one copy of the map.
    parent = by_pair[("G1", "P1")]
    assert float(parent["sim_mean_total_with_background_cm"]) <= float(parent["sim_map_cm"])
    assert float(parent["sim_p95_total_with_background_cm"]) <= float(parent["sim_map_cm"])


@pytest.mark.parametrize(
    "observed,message",
    [("P1:P2=900", "not one of the pairs"), ("X:Y=-5", "zero or more"), ("X:Y=nan", "finite"),
     ("X:Y=lots", "not a number")],
)
def test_a_bad_observed_figure_is_refused(tmp_path, project_root, capsys, observed, message):
    _root, code = _pedigree(tmp_path, project_root, "--pairs", "X:Y", "--observed", observed)
    assert code == 2
    assert message in capsys.readouterr().err


def test_a_listed_person_with_no_relatives_is_not_called_absent(tmp_path, project_root, capsys):
    _root, code = _pedigree(tmp_path, project_root, "--pairs", "X:LONER")
    assert code == 2
    err = capsys.readouterr().err
    assert "listed in the pedigree file" in err and "not in the pedigree" not in err
    with pytest.raises(PedigreeError, match="not in the pedigree"):
        _first_cousins().descent_paths("X", "NOBODY")
