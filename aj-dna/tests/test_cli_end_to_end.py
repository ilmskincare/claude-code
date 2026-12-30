"""The nine stages run in order, each writing a checkpoint (spec 4, 12.3)."""

from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

import pytest

from ajdna.cli import STAGES, build_parser, main
from ajdna.config import Config


@pytest.fixture
def run(tmp_path, project_root, fixtures):
    """A self-contained working copy, so a run never touches the project tree."""
    root = tmp_path / "project"
    root.mkdir()
    shutil.copytree(project_root / "data", root / "data")
    shutil.copy(project_root / "config.yaml", root / "config.yaml")
    shutil.copy(project_root / "hypotheses.example.yaml", root / "hypotheses.yaml")
    inputs = root / "in"
    inputs.mkdir()
    for path in fixtures.glob("*.csv"):
        if path.name != "litvak_search_log.yaml":
            shutil.copy(path, inputs / path.name)
    shutil.copy(fixtures / "pedigree.ged", inputs / "pedigree.ged")
    shutil.copy(fixtures / "litvak_search_log.yaml", root / "search_log.yaml")
    (root / "surnames.txt").write_text("Saiger\n", encoding="utf-8")
    (root / "places.txt").write_text("Tilsit\nMemel\n", encoding="utf-8")
    return root


def call(root: Path, *args: str) -> int:
    return main(["--config", str(root / "config.yaml"), *args])


def _pipeline_to_score(root: Path) -> None:
    """Every stage a report depends on, so a report test states only its own setup."""
    assert call(root, "ingest", "--in", str(root / "in"), "--kit-id", "KIT1") == 0
    assert call(root, "phase", "--side", "maternal", "--testers", "FT0002") == 0
    assert call(root, "normalise") == 0
    assert call(root, "filter", "--min-segment", "15.0") == 0
    assert call(root, "cluster") == 0
    assert call(
        root, "score", "--model", "table", "--hypotheses", str(root / "hypotheses.yaml")
    ) == 0
    assert call(root, "ydna", "--haplogroup", "R1a1", "--surnames", "Saiger") == 0
    assert call(
        root, "litvak",
        "--surnames", str(root / "surnames.txt"),
        "--places", str(root / "places.txt"),
        "--log", str(root / "search_log.yaml"),
    ) == 0


def test_the_whole_pipeline_runs_and_checkpoints_each_stage(run, capsys):
    assert call(run, "ingest", "--in", str(run / "in"), "--kit-id", "KIT1") == 0
    assert call(run, "phase", "--side", "maternal", "--testers", "FT0002") == 0
    assert call(run, "normalise") == 0
    assert call(run, "filter", "--min-segment", "15.0") == 0
    assert call(run, "cluster") == 0
    assert call(run, "score", "--model", "table", "--hypotheses", str(run / "hypotheses.yaml")) == 0
    assert call(run, "ydna", "--haplogroup", "R1a1", "--surnames", "Saiger") == 0
    assert call(
        run, "litvak",
        "--surnames", str(run / "surnames.txt"),
        "--places", str(run / "places.txt"),
        "--log", str(run / "search_log.yaml"),
    ) == 0
    assert call(run, "report", "--gps") == 0

    work = run / "work"
    for stage in ("ingest", "phasing", "normalise", "filter", "cluster", "score", "ydna"):
        assert (work / f"{stage}.json").is_file(), f"no checkpoint for {stage}"

    out = run / "out"
    for name in (
        "paternal_pool.csv", "hypotheses.csv", "background.csv", "clusters.csv",
        "ydna_report.md", "conflicts.csv", "audit.log", "litvak_report.md", "report.md",
    ):
        assert (out / name).is_file(), f"missing output {name}"


def test_a_stage_refuses_to_run_before_its_predecessor(run):
    with pytest.raises(FileNotFoundError):
        call(run, "normalise")


def test_ingest_aborts_on_a_file_pairing_failure(run, capsys):
    """Spec 4.1: failure aborts the run."""
    code = call(run, "ingest", "--in", str(run / "in"), "--subject-kits", "FT0001,FT0002")
    assert code == 2
    assert "ABORTED" in capsys.readouterr().err
    assert not (run / "work" / "ingest.json").is_file()


def test_autocluster_is_refused_at_the_command_line(run, capsys):
    call(run, "ingest", "--in", str(run / "in"))
    call(run, "phase", "--side", "maternal", "--testers", "FT0002")
    call(run, "normalise")
    call(run, "filter")
    assert call(run, "cluster", "--autocluster") == 2
    assert "REFUSED" in capsys.readouterr().err


def test_help_states_the_refused_methods():
    text = build_parser().format_help()
    assert "What Are The Odds" in text
    assert "Leeds Method" in text
    assert "Mutual-match autoclustering" in text
    assert "Ashkenazic Shared DNA Survey" in text


def test_the_audit_log_records_thresholds_lookups_models_and_rejections(run):
    call(run, "ingest", "--in", str(run / "in"))
    call(run, "phase", "--side", "maternal", "--testers", "FT0002")
    call(run, "normalise")
    call(run, "filter")
    call(run, "cluster")
    call(run, "score", "--model", "table", "--hypotheses", str(run / "hypotheses.yaml"))
    entries = [
        json.loads(line)
        for line in (run / "out" / "audit.log").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    kinds = {e["kind"] for e in entries}
    for required in ("threshold", "lookup", "model", "rejection", "seed", "stage", "checkpoint"):
        assert required in kinds, f"audit log has no {required} entry"
    seeds = [e for e in entries if e["kind"] == "seed"]
    assert seeds and seeds[0]["value"] == 20261222


def test_the_run_is_deterministic(run, project_root, tmp_path, fixtures):
    """Spec 12.4: deterministic given a fixed random seed."""
    def once() -> str:
        for stage, args in (
            ("ingest", ["--in", str(run / "in")]),
            ("phase", ["--side", "maternal", "--testers", "FT0002"]),
            ("normalise", []),
            ("filter", []),
            ("cluster", []),
            ("score", ["--model", "table", "--hypotheses", str(run / "hypotheses.yaml")]),
        ):
            call(run, stage, *args)
        return (run / "out" / "hypotheses.csv").read_text(encoding="utf-8")

    first = once()
    shutil.rmtree(run / "work")
    second = once()
    assert first == second


def test_every_hypothesis_row_names_its_backend_and_expected_range(run):
    call(run, "ingest", "--in", str(run / "in"))
    call(run, "phase", "--side", "maternal", "--testers", "FT0002")
    call(run, "normalise")
    call(run, "filter")
    call(run, "cluster")
    call(run, "score", "--model", "table", "--hypotheses", str(run / "hypotheses.yaml"))
    with (run / "out" / "hypotheses.csv").open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows
    for row in rows:
        assert row["backend"] == "table"
        assert row["path_model"]
        assert row["expected_total_range"] not in ("", "BLANK")
        assert row["verdict"] in ("CONSISTENT", "STRAINED", "EXCLUDED")
        assert row["provenance"] not in ("", "BLANK")


def test_the_report_never_emits_a_single_relationship_label(run):
    call(run, "ingest", "--in", str(run / "in"))
    call(run, "phase", "--side", "maternal", "--testers", "FT0002")
    call(run, "normalise")
    call(run, "filter")
    call(run, "cluster")
    call(run, "score", "--model", "table", "--hypotheses", str(run / "hypotheses.yaml"))
    call(run, "report", "--gps")
    text = (run / "out" / "report.md").read_text(encoding="utf-8")
    assert "No single figure identifies a relationship" in text
    assert "ranked hypotheses with probabilities" in text
    assert "| Rank | Hypothesis | Likelihood | Probability |" in text
    assert "Genealogical Proof Standard" in text
    for element in (
        "Reasonably exhaustive research",
        "Complete and accurate citation",
        "Analysis and correlation of evidence",
        "Resolution of conflicting evidence",
        "Soundly reasoned written conclusion",
    ):
        assert element in text


def test_the_report_names_what_would_overturn_the_conclusion(run):
    call(run, "ingest", "--in", str(run / "in"))
    call(run, "phase", "--side", "maternal", "--testers", "FT0002")
    call(run, "normalise")
    call(run, "filter")
    call(run, "cluster")
    call(run, "score", "--model", "table", "--hypotheses", str(run / "hypotheses.yaml"))
    call(run, "report", "--gps")
    text = (run / "out" / "report.md").read_text(encoding="utf-8")
    assert "would be overturned by" in text


def test_background_rows_show_the_computed_floor(run):
    call(run, "ingest", "--in", str(run / "in"))
    call(run, "phase", "--side", "maternal", "--testers", "FT0002")
    call(run, "normalise")
    call(run, "filter")
    call(run, "cluster")
    call(run, "score", "--model", "table", "--hypotheses", str(run / "hypotheses.yaml"))
    with (run / "out" / "background.csv").open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows, "the fixtures include matches below the noise floor"
    for row in rows:
        assert float(row["background_floor_cm"]) >= 0.0
        assert row["floor_method"] == "bottleneck_coalescent_exponential_segment_length"
        assert "Carmi" in row["floor_citations"]


def test_the_stage_list_matches_the_specification():
    assert STAGES == (
        "ingest", "phasing", "normalise", "filter", "cluster", "score", "ydna",
        "annotate", "report",
    )


def test_the_gps_assessment_is_emitted_without_asking(run):
    """Spec 8.2 requires the five-element assessment, so it is not opt-in."""
    _pipeline_to_score(run)
    assert call(run, "report") == 0
    text = (run / "out" / "report.md").read_text(encoding="utf-8")
    assert "## Genealogical Proof Standard assessment" in text
    body = text.split("## Genealogical Proof Standard assessment", 1)[1]
    assert "the assessment was not carried out" not in body
    for element in (
        "1. Reasonably exhaustive research.",
        "2. Complete and accurate citation.",
        "3. Analysis and correlation of evidence.",
        "4. Resolution of conflicting evidence.",
        "5. Soundly reasoned written conclusion.",
    ):
        assert element in body, f"GPS element missing: {element}"
    # "NOT DONE" belongs here as the spec-10 count of unsearched record systems,
    # which is the opposite of the suppression notice.
    assert "NOT DONE:" in body


def test_suppressing_the_gps_assessment_says_so_rather_than_leaving_a_blank(run):
    """An empty section would read as 'assessed, nothing to report'."""
    _pipeline_to_score(run)
    assert call(run, "report", "--no-gps") == 0
    text = (run / "out" / "report.md").read_text(encoding="utf-8")
    body = text.split("## Genealogical Proof Standard assessment", 1)[1]
    assert "NOT DONE" in body
    assert "--no-gps" in body
    assert "not a finding that the standard is met" in body
    assert body.strip(), "the section must not be silently empty"


def test_the_report_leads_with_the_verification_caveat(run):
    """A reader who acts on a conclusion must meet the caveat before the figures."""
    _pipeline_to_score(run)
    assert call(run, "report") == 0
    text = (run / "out" / "report.md").read_text(encoding="utf-8")
    assert "Some reference data is unverified" in text
    caveat_at = text.index("Some reference data is unverified")
    ranked_at = text.index("## Ranked hypotheses")
    assert caveat_at < ranked_at, "the caveat must precede the figures it qualifies"
    for table in ("haplogroup_frequency", "background_model"):
        assert table in text, f"the caveat must name {table}, which is unverified"
    # The two checked tables carry their own citation and must not be smeared
    # by a caveat that no longer applies to them.
    caveat = text[caveat_at : text.index("## Methods this engine refuses")]
    # The verified tables appear only in the "checked" line, never as a warning.
    warning, _, checked = caveat.partition("Checked cell by cell")
    assert "relationship_table" not in warning
    assert "segment_distribution" not in warning
    assert "relationship_table" in checked and "segment_distribution" in checked
    # The caveat must say what each unverified table actually affects.
    assert "No autosomal relationship estimate uses this table" in warning


def test_an_unverified_run_warns_on_stderr(run, capsys):
    """The terminal reader who never opens the report still gets told."""
    _pipeline_to_score(run)
    capsys.readouterr()
    call(run, "report")
    err = capsys.readouterr().err
    assert "reference data not verified" in err
    assert "provisional" in err


def test_the_analytic_expectation_carries_the_survey_baseline_not_the_coalescent_floor(run):
    """Spec 6.1: coefficient x genome + endogamy baseline.

    The score command used to pass the coalescent floor at the filter threshold,
    about 0.02 cM, as that baseline, so the printed analytic expectation was the
    pedigree term alone while the documentation said the baseline was included.
    Which baseline is meant is configuration (scoring.analytic_baseline).
    """
    from ajdna.reference import ReferenceSet

    _pipeline_to_score(run)
    config = Config.load(run / "config.yaml")
    assert config.str_("scoring.analytic_baseline") == "survey_residual"
    genome = config.float_("genome.total_cm")
    fitted = ReferenceSet.load(config).relationships.endogamy_baseline(
        genome, config.float_("scoring.endogamy_residual_max_coefficient")
    )
    assert fitted > 30.0
    with (run / "out" / "hypotheses.csv").open(newline="", encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if r["hypothesis_id"] == "H01"]
    assert rows
    for row in rows:
        # H01 is one 3+3 path: coefficient 2 ** (1 - 6).
        assert float(row["analytic_expected_cm"]) == pytest.approx(
            genome * 2 ** -5 + fitted, abs=0.01
        )
    log = [json.loads(line) for line in (run / "out" / "audit.log").read_text().splitlines()]
    (entry,) = [e for e in log if e.get("kind") == "analytic_baseline"]
    assert entry["method"] == "survey_residual"
    assert entry["baseline_cm"] == pytest.approx(fitted, abs=1e-3)
    assert "not added to the table" in entry["note"]


def test_a_mixed_platform_hypothesis_aborts_the_score_stage(run, capsys):
    """Spec 4.3, enforced by the pipeline and not only by a unit test of the guard."""
    import yaml

    assert call(run, "ingest", "--in", str(run / "in"), "--kit-id", "KIT1") == 0
    assert call(run, "phase", "--side", "maternal", "--testers", "FT0002") == 0
    assert call(run, "normalise") == 0
    assert call(run, "filter", "--min-segment", "15.0") == 0
    assert call(run, "cluster") == 0
    checkpoint = json.loads((run / "work" / "cluster.json").read_text(encoding="utf-8"))
    pool = [
        m for m in checkpoint["matches"]
        if m["side"] == "PATERNAL_CANDIDATE" and m["confidence_band"] != "NOISE"
    ]
    first = pool[0]
    other = next(m for m in pool if m["platform"] != first["platform"])
    mixed = run / "mixed.yaml"
    mixed.write_text(
        yaml.safe_dump(
            {
                "hypotheses": [
                    {
                        "hypothesis_id": "HMIX",
                        "paths": [
                            {
                                "common_ancestors": ["A1", "A2"],
                                "subject_generations": 3,
                                "match_generations": 3,
                            }
                        ],
                        "predictions": [
                            {"tester_id": first["match_id"]},
                            {"tester_id": other["match_id"]},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    code = call(run, "score", "--model", "table", "--hypotheses", str(mixed))
    assert code == 2
    err = capsys.readouterr().err
    assert "ABORTED" in err and "score_hypothesis(HMIX)" in err
    assert "allow_cross_platform_pooling" in err
    assert not (run / "work" / "score.json").is_file()
    log = (run / "out" / "audit.log").read_text(encoding="utf-8")
    assert "cross_platform_pooling_refused" in log
