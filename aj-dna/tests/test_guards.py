"""Provenance and imputation guards (spec 12.2)."""

from __future__ import annotations

import ast
import csv
import re
from pathlib import Path

import pytest

from ajdna.missing import BLANK, Missing, Reason, is_missing, parse_optional_float, render

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "ajdna"

# Patterns that silently put a value where a measurement is absent.
FORBIDDEN_PATTERNS = {
    r"\.fillna\(": "pandas fillna substitutes a default for a missing value",
    r"nan_to_num": "nan_to_num substitutes a default for a missing value",
    r"\.interpolate\(\)": "pandas interpolate invents values between observations",
    r"\bdropna\(": "dropna hides absence instead of reporting it",
    r"or\s+0\.0\b": "'or 0.0' falls through to a default when a value is absent",
    r"or\s+0\b(?!\.)": "'or 0' falls through to a default when a value is absent",
    r"getattr\([^,]+,\s*['\"][a-z_]+['\"],\s*0": "getattr with a numeric default",
}


def python_files() -> list[Path]:
    return sorted(PACKAGE.glob("*.py"))


@pytest.mark.parametrize("path", python_files(), ids=lambda p: p.name)
def test_no_module_imputes_a_default(path):
    """Spec 12.2: no code path writes a default in place of a missing value."""
    source = path.read_text(encoding="utf-8")
    # Comments and docstrings may name the patterns in order to forbid them.
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                docstrings.add(doc)
    code_lines = []
    for line in source.splitlines():
        stripped = line.split("#", 1)[0]
        if any(stripped.strip() and stripped.strip() in doc for doc in docstrings):
            continue
        code_lines.append(stripped)
    code = "\n".join(code_lines)
    for doc in docstrings:
        code = code.replace(doc, "")
    for pattern, why in FORBIDDEN_PATTERNS.items():
        found = re.search(pattern, code)
        assert found is None, f"{path.name}: {found.group(0)!r} -- {why}"


def test_the_guard_would_catch_a_violation(tmp_path):
    """The guard is only worth having if it fails on the thing it forbids."""
    offender = tmp_path / "offender.py"
    offender.write_text("def f(x):\n    return x.total or 0.0\n", encoding="utf-8")
    code = offender.read_text(encoding="utf-8")
    assert any(re.search(p, code) for p in FORBIDDEN_PATTERNS)


def test_a_missing_value_has_no_truth_value():
    """``value or default`` cannot silently fire on an absent value."""
    with pytest.raises(TypeError) as exc:
        bool(Missing(Reason.NOT_TESTED))
    assert "prohibits imputation" in str(exc.value)


def test_an_unparseable_field_is_blank_not_zero():
    for raw in ("", "   ", "-", "BLANK", "not a number"):
        value = parse_optional_float(raw)
        assert is_missing(value)
        assert value != 0.0
    assert parse_optional_float("0") == 0.0      # a real zero survives


def test_a_measured_zero_is_not_an_absence():
    assert parse_optional_float("0.0") == 0.0
    assert not is_missing(parse_optional_float("0.0"))


def test_everything_absent_renders_as_blank():
    assert render(None) == BLANK
    assert render(Missing(Reason.NOT_AVAILABLE)) == BLANK
    assert render(12.345, places=2) == "12.35"
    assert render(True) == "true"


@pytest.mark.parametrize("reason", list(Reason))
def test_every_reason_code_renders_as_blank_with_its_reason(reason):
    from ajdna.missing import reason_of

    value = Missing(reason)
    assert render(value) == BLANK
    assert reason_of(value) == reason.value


# ------------------------------------------------------------- provenance


def test_no_output_row_lacks_provenance(tmp_path, config, reference, audit, register):
    """Spec 8.1: every row carries provenance."""
    from datetime import date

    from ajdna.hypothesis import DescentPath, Hypothesis, Prediction
    from ajdna.report import write_hypotheses, write_paternal_pool
    from ajdna.scoring import TableBackend, score_hypothesis
    from ajdna.types import Band, Match, Platform, Provenance

    match = Match(
        match_id="T1",
        kit_id="KIT1",
        total_cm=272.04,
        platform=Platform.FTDNA,
        provenance=Provenance(Path("src.csv"), date(2026, 12, 22), Platform.FTDNA, "test_method"),
        total_cm_unweighted=Missing(Reason.PLATFORM_LACKS_FIELD),
        segment_count=12,
        longest_segment_cm=48.62,
        x_cm=0.0,
        confidence_band=Band.RELIABLE,
    )
    hypothesis = Hypothesis(
        "H1", (DescentPath(("A1", "A2"), 3, 3),), (Prediction("T1"),)
    )
    backend = TableBackend(reference=reference, audit=audit)
    score = score_hypothesis(hypothesis, [match], backend, config, audit, register)

    pool_path = write_paternal_pool(tmp_path, [match])
    hyp_path = write_hypotheses(tmp_path, [score], [match])
    for path in (pool_path, hyp_path):
        with path.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        assert rows, path.name
        for row in rows:
            assert "provenance" in row, path.name
            assert row["provenance"] not in ("", "BLANK"), f"{path.name}: {row}"
            assert "test_method" in row["provenance"]


def test_provenance_records_file_date_platform_and_method():
    from datetime import date

    from ajdna.types import Platform, Provenance

    field = Provenance(
        Path("/data/export.csv"), date(2026, 12, 22), Platform.ANCESTRY, "ancestry_match_export"
    ).as_field()
    assert "export.csv" in field
    assert "2026-12-22" in field
    assert "ANCESTRY" in field
    assert "ancestry_match_export" in field


def test_every_reference_table_carries_a_citation_and_a_retrieval_date(reference):
    for source in (
        reference.relationships.source,
        reference.segments.source,
        reference.haplogroups.source,
    ):
        assert source.get("citation")
        assert source.get("retrieved")
        assert source.get("version")


# ------------------------------------------------------- no magic numbers


THRESHOLD_NAMES = (
    "min_segment_cm", "reliable_min_total_cm", "noise_max_total_cm",
    "self_match_min_cm", "penalty_predicted_above_observed",
)


@pytest.mark.parametrize("name", THRESHOLD_NAMES)
def test_thresholds_are_not_hard_coded_in_the_package(name, config):
    """Spec 12.1: all thresholds live in config.yaml; no literals in code."""
    found = [p.name for p in python_files() if re.search(rf"{name}\s*[:=]\s*[0-9]", p.read_text())]
    assert not found, f"{name} appears as a literal in {found}"


def test_a_missing_configuration_key_raises_rather_than_defaulting(config):
    from ajdna.config import ConfigError

    with pytest.raises(ConfigError) as exc:
        config.get("filter.a_key_that_does_not_exist")
    assert "no default is supplied" in str(exc.value)


def test_a_blank_configuration_value_becomes_missing(config):
    value = config.get("simulate.map_file")
    assert is_missing(value)
    assert value != ""



def test_a_triangulated_overlap_is_not_a_pairwise_segment(tmp_path, config, audit, register):
    """Spec 4.3. A triangulated overlap is an intersection across several people and
    shrinks with every person added to it. Recording one as a match's longest segment
    understates the pair's sharing and biases every score that follows, so a stated
    longest that disagrees with the segments ingested must reach the conflict register."""
    from ajdna.conflicts import Category
    from ajdna.ingest import _attach_segments
    from ajdna.types import Match, Platform, Segment

    segment = Segment(chromosome=15, start_bp=20_000_000, end_bp=64_000_000, cm=79.4)
    match = Match(
        match_id="M1",
        kit_id="SUBJECT",
        total_cm=95.7,
        platform=Platform.MYHERITAGE,
        provenance=None,
        longest_segment_cm=59.7,      # a triangulated overlap, not this pair's block
    )

    out = _attach_segments([match], [{"M1": [segment]}], audit, config, register)

    assert out[0].segments[0].cm == 79.4
    raised = [c for c in register.conflicts if c.category == Category.SEGMENT_DISAGREEMENT]
    assert len(raised) == 1, "a 59.7 cM overlap against a 79.4 cM segment must be flagged"
    assert raised[0].subject == "M1"
    assert "79.4" in raised[0].detail and "59.7" in raised[0].detail


def test_agreeing_longest_raises_no_conflict(tmp_path, config, audit, register):
    """The guard must not fire on ordinary rounding."""
    from ajdna.conflicts import Category
    from ajdna.ingest import _attach_segments
    from ajdna.types import Match, Platform, Segment

    segment = Segment(chromosome=15, start_bp=20_000_000, end_bp=64_000_000, cm=79.4)
    match = Match(
        match_id="M2",
        kit_id="SUBJECT",
        total_cm=95.7,
        platform=Platform.MYHERITAGE,
        provenance=None,
        longest_segment_cm=79.2,      # within ingest.longest_segment_tolerance_cm
    )
    _attach_segments([match], [{"M2": [segment]}], audit, config, register)
    assert not [c for c in register.conflicts if c.category == Category.SEGMENT_DISAGREEMENT]


def test_a_segment_for_an_unknown_match_is_not_silently_dropped(config, audit, register):
    """Orphan segment rows were discarded while the audit note claimed they were
    retained. Discarding input without a conflict is exactly the silent failure the
    register exists to prevent."""
    from ajdna.ingest import _attach_segments
    from ajdna.types import Segment

    orphan = Segment(chromosome=15, start_bp=27_770_713, end_bp=49_714_400, cm=31.1)
    _attach_segments([], [{"NOBODY": [orphan]}], audit, config, register)
    assert [c for c in register.conflicts if c.subject == "NOBODY"], (
        "a segment naming a match with no match-level record must reach the register"
    )


def test_a_cluster_does_not_publish_a_column_that_reads_as_a_segment_length():
    """A cluster's cM figure is the SUM of its members' pairwise segments, not the
    length of the block they share. Published as 'total_cm' it reads like a segment
    length, and scoring it as one is the error this register exists to catch."""
    from ajdna.report import CLUSTER_COLUMNS

    assert "total_cm" not in CLUSTER_COLUMNS, (
        "'total_cm' on a cluster invites the sum to be scored as a shared block"
    )
    assert "sum_of_member_cm" in CLUSTER_COLUMNS
    assert "overlap_bp" in CLUSTER_COLUMNS, "the real shared block length must be published"


def test_a_segment_spanning_the_window_is_in_its_own_cluster(config, audit):
    """The overlap scan runs forward from the seed only, so a segment that sorts earlier
    can never join a group seeded later. A segment that CONTAINS the whole window shares
    the entire region with every member; leaving it out of its own triangulation group
    misreports who shares that region."""
    from ajdna.clustering import cluster_by_overlap
    from ajdna.types import Match, Platform, Segment

    def match(mid, start, end, cm):
        return Match(
            match_id=mid, kit_id="SUBJECT", total_cm=cm, platform=Platform.MYHERITAGE,
            provenance=None, segments=(Segment(chromosome=15, start_bp=start, end_bp=end, cm=cm),),
        )

    # SPAN contains the window the other three settle on, but sorts first on start_bp
    # and is pulled into a doomed 2-member group by SHORT before the real group forms.
    matches = [
        match("SPAN",  20_000_000, 64_000_000, 79.4),
        match("SHORT", 20_000_000, 29_500_000, 33.9),
        match("A",     27_700_000, 49_700_000, 31.1),
        match("B",     33_800_000, 61_700_000, 33.5),
        match("C",     39_000_000, 62_900_000, 26.0),
    ]
    clusters = cluster_by_overlap(matches, config, audit)
    assert clusters, "three mutually overlapping segments must form a group"
    assert "SPAN" in clusters[0].members, (
        f"a segment containing the window must be in the cluster; got {clusters[0].members}"
    )
    assert "SHORT" not in clusters[0].members, "a disjoint segment must stay out"


def test_a_group_is_not_triangulated_without_the_third_leg(config, audit):
    """Members of a cluster each share the window with the SUBJECT. That alone does not
    make a triangulation: they could sit on opposite parental copies. Without the
    match-to-match segments the group must stay PROVISIONAL."""
    from ajdna.clustering import Cluster, confirm_triangulations
    from ajdna.types import ClusterStatus

    c = Cluster(
        cluster_id="C001", chromosome=14, start_bp=69_000_000, end_bp=86_000_000,
        members=("A", "B", "C"), total_cm=58.0,
        status=ClusterStatus.PROVISIONAL, caveat="",
    )
    out = confirm_triangulations([c], [], config, audit)
    assert out[0].status is ClusterStatus.PROVISIONAL
    assert not out[0].is_triangulated


def test_every_leg_present_triangulates_the_group(config, audit):
    """With a segment between each pair covering the window, the group is triangulated."""
    from ajdna.clustering import Cluster, confirm_triangulations
    from ajdna.types import ClusterStatus, CrossMatch, Segment

    c = Cluster(
        cluster_id="C001", chromosome=14, start_bp=69_000_000, end_bp=86_000_000,
        members=("A", "B", "C"), total_cm=58.0,
        status=ClusterStatus.PROVISIONAL, caveat="",
    )
    leg = lambda a, b: CrossMatch(
        a, b, Segment(chromosome=14, start_bp=68_000_000, end_bp=87_000_000, cm=24.3)
    )
    out = confirm_triangulations(
        [c], [leg("A", "B"), leg("B", "C"), leg("A", "C")], config, audit
    )
    assert out[0].status is ClusterStatus.TRIANGULATED, out[0].caveat
    assert out[0].is_triangulated


def test_a_pair_that_shares_nothing_contradicts_the_triangulation(config, audit, register):
    """Two people who share the window with the subject but NOT with each other are on
    different parental copies. That is a conflict, not a triangulation."""
    from ajdna.clustering import Cluster, confirm_triangulations
    from ajdna.types import ClusterStatus, CrossMatch, Segment

    c = Cluster(
        cluster_id="C001", chromosome=14, start_bp=69_000_000, end_bp=86_000_000,
        members=("A", "B", "C"), total_cm=58.0,
        status=ClusterStatus.PROVISIONAL, caveat="",
    )
    legs = [
        CrossMatch("A", "B", Segment(chromosome=14, start_bp=68_000_000, end_bp=87_000_000, cm=24.3)),
        CrossMatch("B", "C", Segment(chromosome=14, start_bp=68_000_000, end_bp=87_000_000, cm=24.3)),
        # A and C share chr14 well above the cross-match floor, but nowhere near
        # this window - so the leg is real evidence, and it contradicts.
        CrossMatch("A", "C", Segment(chromosome=14, start_bp=10_000_000, end_bp=30_000_000, cm=22.0)),
    ]
    out = confirm_triangulations([c], legs, config, audit, register)
    assert out[0].status is ClusterStatus.PROVISIONAL
    assert out[0].contradicted, "a contradicted group must be marked as such"
    assert not out[0].is_triangulation_candidate, (
        "a group on opposite parental copies must stop advertising itself as a candidate"
    )
    assert any("not a triangulation" in e.detail for e in register.conflicts), register.conflicts


def test_absent_cross_match_data_is_not_read_as_a_contradiction(config, audit, register):
    """Spec 3.3: absence of a record is not a measurement. A pair with no supplied
    segment leaves the group PROVISIONAL and raises NO conflict - unless the caller
    states the data is exhaustive, in which case the silence IS informative."""
    from ajdna.clustering import Cluster, confirm_triangulations
    from ajdna.types import ClusterStatus, CrossMatch, Segment

    c = Cluster(
        cluster_id="C001", chromosome=14, start_bp=69_000_000, end_bp=86_000_000,
        members=("A", "B", "C"), total_cm=58.0,
        status=ClusterStatus.PROVISIONAL, caveat="",
    )
    partial = [CrossMatch("A", "B", Segment(chromosome=14, start_bp=68_000_000, end_bp=87_000_000, cm=24.3))]

    out = confirm_triangulations([c], partial, config, audit, register)
    assert out[0].status is ClusterStatus.PROVISIONAL
    assert not register.conflicts, "a missing record must not raise a conflict by default"

    out = confirm_triangulations([c], partial, config, audit, register, exhaustive=True)
    assert out[0].status is ClusterStatus.PROVISIONAL
    assert register.conflicts, "when the data is complete, silence IS a contradiction"


def test_the_subject_counts_as_a_member_of_its_own_group(config, audit):
    """Every segment in a group is a segment the SUBJECT shares, so the subject is a
    member of it. Counting only the match ids made a threshold of 3 demand a four-way
    overlap, and the commonest triangulation of all - subject plus two matches - was
    never formed."""
    from ajdna.clustering import cluster_by_overlap
    from ajdna.types import Match, Platform, Segment

    def match(mid, start, end, cm):
        return Match(
            match_id=mid, kit_id="SUBJECT", total_cm=cm, platform=Platform.GEDMATCH_UPLOAD,
            provenance=None, segments=(Segment(chromosome=14, start_bp=start, end_bp=end, cm=cm),),
        )

    # Two matches sharing one window with the subject: three people, a real triangle.
    clusters = cluster_by_overlap(
        [match("A", 69_171_613, 86_114_052, 18.9), match("B", 69_360_631, 85_918_380, 18.5)],
        config, audit,
    )
    assert clusters, "subject + two matches on one window is a three-way group"
    assert set(clusters[0].members) == {"A", "B"}
    assert clusters[0].is_triangulation_candidate


def test_a_side_is_not_imputed_from_the_presence_of_segments(tmp_path, config, audit, register):
    """With no relatives supplied there is nothing to subtract, so the covered fraction
    is 0 for every segment, 0 is below the threshold, and the match would be declared
    the OTHER side - a side asserted from no evidence. Carrying segment data says
    nothing about which parent a match comes through (spec 3.3)."""
    from ajdna.phasing import phase
    from ajdna.store import Dataset
    from ajdna.types import Match, Platform, Segment, Side

    def match(mid):
        return Match(
            match_id=mid, kit_id="SUBJECT", total_cm=90.0, platform=Platform.GEDMATCH_UPLOAD,
            provenance=None,
            segments=(Segment(chromosome=14, start_bp=69_000_000, end_bp=86_000_000, cm=18.9),),
        )

    ds = Dataset(matches=[match("A"), match("B")])
    out = phase(
        ds, config, audit, register,
        known_side=Side.MATERNAL, relative_ids=[], work_dir=tmp_path,
    )
    assert all(m.side is Side.UNASSIGNED for m in out.matches), (
        f"no testers means no determination; got {[m.side for m in out.matches]}"
    )


def test_a_short_cross_match_leg_cannot_confirm_a_triangulation(config, audit):
    """A leg below the floor is not evidence. Confirming a group on a 0.1 cM
    cross-match would make TRIANGULATED a weaker claim than PROVISIONAL."""
    from ajdna.clustering import Cluster, confirm_triangulations
    from ajdna.types import ClusterStatus, CrossMatch, Segment

    c = Cluster(
        cluster_id="C001", chromosome=14, start_bp=69_000_000, end_bp=86_000_000,
        members=("A", "B", "C"), total_cm=58.0, status=ClusterStatus.PROVISIONAL, caveat="",
    )
    tiny = lambda a, b: CrossMatch(
        a, b, Segment(chromosome=14, start_bp=68_000_000, end_bp=87_000_000, cm=0.1)
    )
    out = confirm_triangulations(
        [c], [tiny("A", "B"), tiny("B", "C"), tiny("A", "C")], config, audit
    )
    assert out[0].status is ClusterStatus.PROVISIONAL, "0.1 cM legs must not confirm"


def test_a_cluster_cannot_be_born_triangulated_by_configuration(config, audit):
    """cluster.default_status was read straight into the Cluster, so setting it to
    TRIANGULATED made every group arrive triangulated without one leg being examined.
    A status that records evidence must not be settable as a default."""
    import pytest as _pytest

    from ajdna.clustering import cluster_by_overlap
    from ajdna.types import Match, Platform, Segment

    class _Cfg:
        def __init__(self, inner): self._i = inner
        def __getattr__(self, n): return getattr(self._i, n)
        def str_(self, key):
            return "TRIANGULATED" if key == "cluster.default_status" else self._i.str_(key)

    pool = [
        Match(match_id=m, kit_id="S", total_cm=90.0, platform=Platform.GEDMATCH_UPLOAD,
              provenance=None,
              segments=(Segment(chromosome=14, start_bp=69_000_000, end_bp=86_000_000, cm=18.9),))
        for m in ("A", "B")
    ]
    with _pytest.raises(ValueError, match="born PROVISIONAL"):
        cluster_by_overlap(pool, _Cfg(config), audit)

