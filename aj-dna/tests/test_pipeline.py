"""Stage integration: ingest assertions, normalise, cluster, Y-DNA, Litvak, CLI."""

from __future__ import annotations

import csv
import shutil
from datetime import date
from pathlib import Path

import pytest

from ajdna.audit import AuditLog
from ajdna.clustering import RefusedMethod, all_refusals, cluster_by_overlap, refusal_text
from ajdna.conflicts import Category
from ajdna.ingest import FilePairingError, assert_self_match, ingest_directory
from ajdna.litvak import LitvakModule, SearchState
from ajdna.missing import Missing, Reason, is_missing, reason_of
from ajdna.normalise import CrossPlatformPooling, assert_single_platform, normalise
from ajdna.store import Dataset, load, save
from ajdna.types import Band, ClusterStatus, Match, Platform, Provenance, Segment, Side


def mk(match_id, total_cm, platform=Platform.FTDNA, longest=40.0, unweighted=None, segments=()):
    return Match(
        match_id=match_id,
        kit_id="KIT1",
        total_cm=total_cm,
        platform=platform,
        provenance=Provenance(Path("t.csv"), date(2026, 12, 22), platform, "test"),
        total_cm_unweighted=(
            unweighted if unweighted is not None else Missing(Reason.PLATFORM_LACKS_FIELD)
        ),
        segment_count=12,
        longest_segment_cm=longest,
        x_cm=0.0,
        segments=tuple(segments),
    )


# -------------------------------------------------------- ingest assertions


def test_ingest_reads_every_fixture_format(fixtures, config, audit, tmp_path):
    for name in ("gedmatch_one_to_many.csv", "ftdna_family_finder.csv",
                 "ftdna_chromosome_browser.csv", "ftdna_advanced_matching.csv",
                 "bigy_match_list.csv", "pedigree.ged"):
        shutil.copy(fixtures / name, tmp_path / name)
    dataset = ingest_directory(tmp_path, config, audit, kit_id="KIT1")
    assert dataset.matches and dataset.ystr and dataset.bigy
    assert dataset.meta["gedcom_files"]
    assert dataset.meta["ingest"]["files_recognised"] == 6


def test_segment_data_is_attached_to_its_match(fixtures, config, audit, tmp_path):
    shutil.copy(fixtures / "ftdna_family_finder.csv", tmp_path / "ff.csv")
    shutil.copy(fixtures / "ftdna_chromosome_browser.csv", tmp_path / "cb.csv")
    dataset = ingest_directory(tmp_path, config, audit, kit_id="KIT1")
    by_id = {m.match_id: m for m in dataset.matches}
    assert len(by_id["FT0001"].segments) == 2
    assert by_id["FT0001"].segments[0].chromosome == 1


def test_self_match_inside_the_window_passes(config, audit, register):
    dataset = Dataset(matches=[mk("KIT2", 3508.0)])
    assert_self_match(dataset, ["KIT1", "KIT2"], config, audit, register=register)
    entries = [e for e in audit.of_kind("ingest_assertion") if e["name"] == "self_match"]
    assert entries and entries[0]["status"] == "PASSED"


@pytest.mark.parametrize("total", [3399.0, 3701.0, 900.0, 7000.0])
def test_self_match_outside_the_window_aborts(config, audit, register, total):
    """Spec 4.1: failure aborts the run with a file-pairing error."""
    dataset = Dataset(matches=[mk("KIT2", total)])
    with pytest.raises(FilePairingError) as exc:
        assert_self_match(dataset, ["KIT1", "KIT2"], config, audit, register=register)
    assert "file-pairing error" in str(exc.value)
    assert any(c.category == Category.FILE_PAIRING for c in register.conflicts)


def test_self_match_boundaries_come_from_configuration(config):
    assert config.float_("ingest.self_match_min_cm") == 3400.0
    assert config.float_("ingest.self_match_max_cm") == 3700.0


def test_a_declared_kit_absent_from_every_match_list_aborts(config, audit, register):
    dataset = Dataset(matches=[mk("SOMEONE_ELSE", 200.0)])
    with pytest.raises(FilePairingError) as exc:
        assert_self_match(dataset, ["KIT1", "KIT2"], config, audit, register=register)
    assert "cannot be evaluated" in str(exc.value)


def test_a_kits_own_row_in_its_own_list_is_checked(config, audit, register):
    """Spec 4.1, the case real exports actually supply.

    GEDmatch puts the subject's own kit at the top of his own one-to-many, so
    a single-kit run still carries a self-total. That is not the two-kit
    pairing assertion -- a kit trivially matches itself -- but a self-total
    outside the parent/child window means the export is not his.
    """
    assert_self_match(Dataset(matches=[mk("MYKIT", 3570.7)]), (), config, audit, kit_id="MYKIT")
    entries = [e for e in audit.of_kind("ingest_assertion") if e["name"] == "self_row"]
    assert entries and entries[0]["status"] == "PASSED"


@pytest.mark.parametrize("total", [1800.0, 3399.0, 3701.0, 5400.0])
def test_a_kits_own_row_outside_the_window_aborts(config, audit, register, total):
    """A check that cannot fail protects nothing, so prove this one fails."""
    dataset = Dataset(matches=[mk("MYKIT", total)])
    with pytest.raises(FilePairingError) as exc:
        assert_self_match(dataset, (), config, audit, kit_id="MYKIT", register=register)
    assert "own row" in str(exc.value)
    assert any(c.category == Category.FILE_PAIRING for c in register.conflicts)


def test_a_single_kit_skips_the_assertion(config, audit):
    assert_self_match(Dataset(), ["KIT1"], config, audit)
    entries = [e for e in audit.of_kind("ingest_assertion") if e["name"] == "self_match"]
    assert entries and entries[0]["status"] == "NOT_APPLICABLE"


# ------------------------------------------------------------- normalise


def test_cross_platform_pooling_raises(config):
    """Spec 4.3: platform totals are not comparable and must never be pooled."""
    pool = [mk("A", 200.0, Platform.FTDNA), mk("B", 200.0, Platform.ANCESTRY)]
    with pytest.raises(CrossPlatformPooling) as exc:
        assert_single_platform(pool, config, where="test")
    assert "not comparable" in str(exc.value)
    assert "Timber" in str(exc.value)


def test_cross_platform_pooling_can_be_overridden_explicitly(config):
    config.data["normalise"]["allow_cross_platform_pooling"] = True
    pool = [mk("A", 200.0, Platform.FTDNA), mk("B", 200.0, Platform.ANCESTRY)]
    assert assert_single_platform(pool, config, where="test") in set(Platform)


def test_ancestry_unweighted_total_is_preferred(config, audit, register):
    """Spec 4.3: Timber depresses Ancestry totals; prefer the unweighted figure."""
    dataset = Dataset(matches=[mk("A", 198.3, Platform.ANCESTRY, unweighted=241.7)])
    normalise(dataset, config, audit, register)
    assert dataset.matches[0].total_cm == pytest.approx(241.7)
    assert dataset.matches[0].total_cm_used == "total_cm_unweighted"
    choices = audit.of_kind("normalise_total_choice")
    assert choices and "Timber" in choices[0]["note"]


def test_a_platform_without_an_unweighted_total_keeps_its_own(config, audit, register):
    dataset = Dataset(matches=[mk("F", 205.6, Platform.FTDNA)])
    normalise(dataset, config, audit, register)
    assert dataset.matches[0].total_cm == pytest.approx(205.6)
    assert dataset.matches[0].total_cm_used == "total_cm"


def test_divergent_longest_segment_across_platforms_is_a_conflict(config, audit, register):
    """Longest segment is near-invariant across chips, so a large delta is a conflict."""
    dataset = Dataset(
        matches=[
            mk("SAME", 200.0, Platform.FTDNA, longest=46.9),
            mk("SAME", 160.0, Platform.MYHERITAGE, longest=21.0),
        ]
    )
    normalise(dataset, config, audit, register)
    conflicts = [c for c in register.conflicts if c.category == Category.PLATFORM_DISAGREEMENT]
    assert len(conflicts) == 1
    assert "invariant" in conflicts[0].detail


def test_a_chip_effect_within_the_envelope_is_not_a_conflict(config, audit, register):
    """15 to 35 per cent in total with under 2 per cent in longest is expected."""
    dataset = Dataset(
        matches=[
            mk("SAME", 200.0, Platform.FTDNA, longest=46.9),
            mk("SAME", 140.0, Platform.MYHERITAGE, longest=46.5),
        ]
    )
    normalise(dataset, config, audit, register)
    assert not [c for c in register.conflicts if c.category == Category.PLATFORM_DISAGREEMENT]
    comparisons = audit.of_kind("platform_comparison")
    assert comparisons and comparisons[0]["status"] == "WITHIN_ENVELOPE"


def test_per_platform_thresholds_are_configured(config):
    for platform in Platform:
        assert config.float_(f"normalise.platform_min_segment_cm.{platform.value}") > 0


# --------------------------------------------------------------- clustering


def test_three_overlapping_matches_form_a_provisional_group(config, audit):
    pool = [
        mk("A", 200.0, segments=[Segment(5, 120_000_000, 140_000_000, 22.6)]),
        mk("B", 200.0, segments=[Segment(5, 122_000_000, 143_000_000, 21.4)]),
        mk("C", 200.0, segments=[Segment(5, 121_000_000, 141_500_000, 19.9)]),
    ]
    clusters = cluster_by_overlap(pool, config, audit)
    assert len(clusters) == 1
    group = clusters[0]
    assert sorted(group.members) == ["A", "B", "C"]
    assert group.is_triangulation_candidate
    assert group.status is ClusterStatus.PROVISIONAL
    assert "different chromosome copies" in group.caveat


def test_two_overlapping_matches_are_a_candidate_but_not_a_triangulation(config, audit):
    """Subject + two matches on one window is a three-person group, so it DOES form -
    the subject shares every segment in it. What it is not, without the segment the two
    matches share with EACH OTHER, is a triangulation: they could sit on opposite
    parental copies. It forms as a candidate and stays PROVISIONAL.

    This replaces an earlier test that asserted no group formed at all. That rule used
    a membership count of three MATCHES as a crude stand-in for rigour, which silently
    discarded the commonest real triangulation there is. The rigour now comes from
    confirm_triangulations requiring the third leg, which is the actual evidence."""
    from ajdna.clustering import confirm_triangulations
    from ajdna.types import ClusterStatus

    pool = [
        mk("A", 200.0, segments=[Segment(5, 120_000_000, 140_000_000, 22.6)]),
        mk("B", 200.0, segments=[Segment(5, 122_000_000, 143_000_000, 21.4)]),
    ]
    clusters = cluster_by_overlap(pool, config, audit)
    assert len(clusters) == 1
    assert set(clusters[0].members) == {"A", "B"}
    assert clusters[0].status is ClusterStatus.PROVISIONAL

    # and with no cross-match segment supplied it must NOT be upgraded
    out = confirm_triangulations(clusters, [], config, audit)
    assert out[0].status is ClusterStatus.PROVISIONAL


def test_segments_below_the_overlap_threshold_do_not_cluster(config, audit):
    pool = [
        mk("A", 200.0, segments=[Segment(5, 120_000_000, 121_000_000, 5.0)]),
        mk("B", 200.0, segments=[Segment(5, 120_000_000, 121_000_000, 5.0)]),
        mk("C", 200.0, segments=[Segment(5, 120_000_000, 121_000_000, 5.0)]),
    ]
    assert cluster_by_overlap(pool, config, audit) == []


def test_the_x_chromosome_is_excluded_from_clustering(config, audit):
    pool = [
        mk(name, 200.0, segments=[Segment(23, 10_000_000, 30_000_000, 18.2)])
        for name in ("A", "B", "C")
    ]
    assert cluster_by_overlap(pool, config, audit) == []


def test_autoclustering_is_refused_with_its_numbers(config, audit):
    """Spec 6.4: refused, and the quantitative basis is printed."""
    text = refusal_text(config, "autocluster")
    assert "REFUSED" in text
    assert "0.545" in text and "0.008" in text
    assert "mutual matching does not imply recent common ancestry" in text


def test_every_refused_method_is_named_with_a_reason(config):
    text = all_refusals(config)
    for label in ("What Are The Odds", "Leeds Method", "Mutual-match autoclustering"):
        assert label in text
    assert text.count("REFUSED") == 3


# ------------------------------------------------------------------ Y-DNA


def test_str_levels_separate_outside_threshold_from_not_tested(fixtures, config, audit):
    from ajdna.parsers import MATCH_PARSERS
    from ajdna.ydna import str_report

    parsed = MATCH_PARSERS["ftdna_advanced_matching"](
        fixtures / "ftdna_advanced_matching.csv", "KIT1", config
    )
    report = str_report(parsed.ystr, config, audit)
    twelve = next(level for level in report.levels if level.level == 12)
    assert "Y0001" in twelve.outside_threshold
    assert "Y0004" in twelve.not_tested
    assert twelve.threshold == config.int_("ydna.str_thresholds.12")


def test_the_resolving_power_caveat_is_on_every_str_report(fixtures, config, audit):
    """Spec 7.2: printed on every STR report."""
    from ajdna.parsers import MATCH_PARSERS
    from ajdna.ydna import str_report

    parsed = MATCH_PARSERS["ftdna_advanced_matching"](
        fixtures / "ftdna_advanced_matching.csv", "KIT1", config
    )
    caveat = str_report(parsed.ystr, config, audit).caveat
    assert "low STR distance does not imply close relationship" in caveat
    assert "SNP branch position is the resolving instrument" in caveat


def test_the_systematic_level_pattern_is_detected(config, audit):
    """All outside threshold at 12 while some are within one step at 25."""
    from ajdna.types import YSTRMatch
    from ajdna.ydna import str_report

    matches = [
        YSTRMatch(
            match_id="Y1",
            distances={
                12: Missing(Reason.OUTSIDE_THRESHOLD),
                25: 1,
                37: 4,
                67: 7,
                111: Missing(Reason.NOT_TESTED),
            },
        ),
        YSTRMatch(
            match_id="Y2",
            distances={
                12: Missing(Reason.OUTSIDE_THRESHOLD),
                25: 1,
                37: 5,
                67: 9,
                111: 12,
            },
        ),
    ]
    pattern = str_report(matches, config, audit).pattern
    assert pattern.detected is True
    assert "outside the vendor threshold" in pattern.description
    assert "only by SNP data" in pattern.resolution


def test_haplogroup_discriminating_power_is_printed(reference, config, audit):
    from ajdna.ydna import haplogroup_assessment

    assessment = haplogroup_assessment("R", reference, config, audit)
    assert "essentially no power" in assessment.statement
    assert assessment.discriminating_power_bits == pytest.approx(1.737, abs=0.01)


def test_the_terminal_branch_is_blank_without_a_haplotree(reference, config, audit):
    """Spec 7.3: no branch-to-clade mapping is hard-coded."""
    from ajdna.ydna import haplogroup_assessment

    assessment = haplogroup_assessment("R1a1", reference, config, audit)
    assert is_missing(assessment.terminal_branch)
    assert reason_of(assessment.terminal_branch) == Reason.NOT_RESOLVED.value
    assert "never hard-coded" in str(assessment.terminal_branch.detail)


def test_tmrca_is_blank_without_a_variant_count(config, audit):
    from ajdna.types import BigYMatch
    from ajdna.ydna import bigy_assessment

    result = bigy_assessment(
        [BigYMatch("B1", shared_variants=17, non_matching_variants=Missing(Reason.NOT_SUPPLIED))],
        "R-Y2619",
        config,
        audit,
    )
    assert is_missing(result[0].tmrca_years)


def test_surname_absence_is_labelled_as_an_argument_from_absence(
    fixtures, config, audit, annotator
):
    """Spec 7.5: absence from a Y match list is an argument from absence."""
    from ajdna.parsers import MATCH_PARSERS
    from ajdna.ydna import surname_test

    parsed = MATCH_PARSERS["ftdna_advanced_matching"](
        fixtures / "ftdna_advanced_matching.csv", "KIT1", config
    )
    identities = {i.match_id: i for i in parsed.identities}
    absent = surname_test(
        "Gurwitz", parsed.ystr, identities, config, audit, stem_fn=annotator.stemmer.stem
    )
    assert absent.total_men_with_stem == 0
    assert absent.strong_positive is False
    assert "ARGUMENT FROM ABSENCE" in absent.interpretation
    assert "not evidence of exclusion" in absent.interpretation
    assert "never the arbiter" not in absent.interpretation


def test_a_close_surname_match_is_strong_positive_evidence(
    fixtures, config, audit, annotator
):
    from ajdna.parsers import MATCH_PARSERS
    from ajdna.ydna import surname_test

    parsed = MATCH_PARSERS["ftdna_advanced_matching"](
        fixtures / "ftdna_advanced_matching.csv", "KIT1", config
    )
    identities = {i.match_id: i for i in parsed.identities}
    present = surname_test(
        "Saiger", parsed.ystr, identities, config, audit, stem_fn=annotator.stemmer.stem
    )
    assert present.strong_positive is True
    assert "never the arbiter" in present.interpretation


# ----------------------------------------------------------------- Litvak


def test_every_pair_starts_at_not_done(config):
    module = LitvakModule.load(config)
    plan = module.plan(["Saiger"], ["Tilsit"])
    assert plan and all(entry.state is SearchState.NOT_DONE for entry in plan)
    assert len(plan) == len(module.required_systems())


def test_the_three_null_states_are_distinct(config, audit, fixtures):
    module = LitvakModule.load(config)
    plan = module.plan(["Saiger"], ["Tilsit", "Memel"])
    entries = module.apply_log(plan, fixtures / "litvak_search_log.yaml", audit)
    states = {e.state for e in entries}
    assert SearchState.NOT_DONE in states
    assert SearchState.NOT_AVAILABLE in states
    assert SearchState.NO_RESULT in states
    assert SearchState.RESULT in states
    assert len({s.value for s in SearchState}) == 4


def test_a_null_revision_list_result_prints_the_omission_caveat(config, audit, fixtures):
    """Spec 10.2: absence from a revision list is not evidence of absence."""
    module = LitvakModule.load(config)
    entries = module.apply_log(
        module.plan(["Saiger"], ["Tilsit"]), fixtures / "litvak_search_log.yaml", audit
    )
    caveats = module.null_result_caveats(entries)
    assert any("deliberately omitted from revision lists" in c for c in caveats)
    assert any("not evidence of absence from the town" in c for c in caveats)


def test_a_one_sided_search_is_flagged(config, audit, tmp_path):
    """Spec 10.3: the border is permeable for persons, not for record systems."""
    module = LitvakModule.load(config)
    log = tmp_path / "log.yaml"
    log.write_text(
        "searches:\n"
        "  - surname: Saiger\n    place: Tilsit\n    system_id: standesamt\n"
        "    state: RESULT\n    detail: 1881 marriage\n",
        encoding="utf-8",
    )
    entries = module.apply_log(module.plan(["Saiger"], ["Tilsit"]), log, audit)
    gaps = module.assert_both_sides(entries, audit)
    assert len(gaps) == 1
    assert "russian_empire_lithuania" in gaps[0]
    assert "one-sided search is incomplete" in gaps[0]


def test_a_two_sided_search_is_not_flagged(config, audit, fixtures):
    module = LitvakModule.load(config)
    entries = module.apply_log(
        module.plan(["Saiger"], ["Tilsit", "Memel"]), fixtures / "litvak_search_log.yaml", audit
    )
    assert module.assert_both_sides(entries, audit) == []


def test_the_counter_evidence_is_carried_with_its_scope_limit(config):
    """Spec 10.3: counter-evidence must be carried alongside, not suppressed."""
    module = LitvakModule.load(config)
    text = module.counter_evidence_text()
    assert "102" in text and "4.9%" in text
    assert "predominantly West Prussian in origin, not Lithuanian" in text
    assert "SCOPE LIMIT" in text
    assert "must be investigated separately" in text
    assert module.counter_evidence()["must_not_be_suppressed"] is True


def test_an_origin_hypothesis_set_is_emitted_not_a_single_origin(config, audit, fixtures):
    module = LitvakModule.load(config)
    entries = module.apply_log(
        module.plan(["Saiger"], ["Tilsit", "Memel"]), fixtures / "litvak_search_log.yaml", audit
    )
    hypotheses = module.origin_hypotheses(entries, audit)
    assert len(hypotheses) == 2
    assert {h.jurisdiction for h in hypotheses} == {
        "german_east_prussian", "russian_empire_lithuania"
    }
    assert all(h.evidence_against for h in hypotheses)


def test_no_result_anywhere_does_not_establish_an_origin(config, audit):
    module = LitvakModule.load(config)
    hypotheses = module.origin_hypotheses(module.plan(["Saiger"], ["Tilsit"]), audit)
    assert len(hypotheses) == 1
    assert hypotheses[0].state == "NOT_ESTABLISHED"
    assert "not evidence of an origin elsewhere" in hypotheses[0].evidence_against[0]


def test_the_surname_era_warning_names_1816(config, audit):
    module = LitvakModule.load(config)
    warnings = module.surname_era_warnings(module.plan(["Saiger"], ["Tilsit"]))
    assert any("1816" in w for w in warnings)
    assert any("patronymic" in w for w in warnings)


def test_lithuania_minor_is_defined_with_its_districts(config):
    module = LitvakModule.load(config)
    region = module.registry["region_definition"]["lithuania_minor"]
    assert region["capital"] == "Tilsit"
    assert set(region["districts"]) == {"Memel", "Heydekrug", "Tilsit", "Ragnit"}


# ------------------------------------------------------------- annotation


def test_place_aliases_resolve_across_eras_and_languages(annotator):
    for name in ("Tilsit", "Sovetsk", "Til\u017e\u0117", "Tilsit, Kreis Tilsit, East Prussia"):
        assert annotator.places.canonical(name) == "Tilsit"
    assert annotator.places.canonical("Klaip\u0117da") == "Memel"
    assert annotator.places.canonical("Schlossberg") == "Pillkallen"   # 1938 renaming


def test_an_unknown_place_is_blank_not_guessed(annotator):
    value = annotator.places.canonical("Somewhere Else")
    assert is_missing(value)
    assert reason_of(value) == Reason.NOT_RESOLVED.value


def test_given_name_equivalence_sets(annotator):
    assert annotator.given_names.same("Zvi", "Hirsch")
    assert annotator.given_names.same("Hirsch", "Herman")
    assert annotator.given_names.same("Rivka", "Rebecca")
    assert annotator.given_names.same("Yetta", "Henrietta")
    assert annotator.given_names.same("Ray", "Rachel")
    assert not annotator.given_names.same("Zvi", "Rachel")


@pytest.mark.parametrize(
    "a,b",
    [
        ("Kaplanski", "Kaplansky"),
        ("Mendelsohn", "Mendelson"),
        ("Schwartz", "Schwarz"),
        ("Weiss", "Veiss"),
        ("Gr\u00fcn", "Gruen"),
        ("Hoffmann", "Hoffman"),
        ("Stoecker", "Stocker"),
    ],
)
def test_surname_stems_fold_the_specified_variants(annotator, a, b):
    assert annotator.stemmer.same(a, b), f"{a} and {b} should share a stem"


def test_exact_string_matching_would_fail_where_stemming_succeeds(annotator):
    assert "Kaplanski" != "Kaplansky"
    assert annotator.stemmer.same("Kaplanski", "Kaplansky")


def test_the_standard_run_banner_says_identity_did_not_score(annotator):
    assert "has not influenced any numeric score" in annotator.mode_banner()


def test_the_surname_weighted_banner_is_explicit(config):
    from ajdna.annotate import Annotator

    config.data["annotate"]["surname_weighted_mode"] = True
    banner = Annotator.from_config(config).mode_banner()
    assert "SURNAME-WEIGHTED RUN" in banner
    assert "not comparable with a standard run" in banner


# -------------------------------------------------------------- checkpoints


def test_a_checkpoint_round_trips_absence_with_its_reason(tmp_path):
    dataset = Dataset(matches=[mk("M1", 200.0)])
    save(dataset, tmp_path, "ingest")
    back = load(tmp_path, "ingest")
    value = back.matches[0].total_cm_unweighted
    assert is_missing(value)
    assert reason_of(value) == Reason.PLATFORM_LACKS_FIELD.value


def test_loading_a_stage_that_did_not_run_raises(tmp_path):
    with pytest.raises(FileNotFoundError) as exc:
        load(tmp_path, "score")
    assert "does not reconstruct a stage it did not run" in str(exc.value)


def test_a_checkpoint_of_the_wrong_schema_is_refused(tmp_path):
    (tmp_path / "ingest.json").write_text('{"schema": "0", "matches": []}', encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        load(tmp_path, "ingest")
    assert "re-run the earlier stages" in str(exc.value)


def test_annotation_does_not_overwrite_the_verdict_reason(tmp_path, config, reference, audit, register, annotator):
    """An annotation field must not collide with a scored row's own fields."""
    from datetime import date as _date

    from ajdna.hypothesis import DescentPath, Hypothesis, Prediction
    from ajdna.report import write_hypotheses
    from ajdna.scoring import TableBackend, score_hypothesis
    from ajdna.types import IdentityRecord

    match = mk("T1", 272.04)
    match = match.with_derived(confidence_band=Band.RELIABLE)
    hypothesis = Hypothesis("H1", (DescentPath(("A1", "A2"), 3, 3),), (Prediction("T1"),))
    score = score_hypothesis(
        hypothesis, [match], TableBackend(reference=reference, audit=audit), config, audit, register
    )
    identities = {"T1": IdentityRecord("T1", display_name="Zvi Saiger", surnames=("Saiger",))}
    path = write_hypotheses(tmp_path, [score], [match], annotator, identities)
    with path.open(newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    assert row["reason"] == score.reason
    assert "likelihood" in row["reason"]
    assert row["display_name"] == "Zvi Saiger"
    assert row["surname_stems"] == "saiger"


def test_annotation_keys_do_not_shadow_scored_row_keys(annotator):
    from ajdna.report import HYPOTHESIS_COLUMNS

    labelled = set(annotator.label("T1", {})) - {"match_id"}
    assert not labelled & set(HYPOTHESIS_COLUMNS), (
        f"annotation keys collide with scored columns: {labelled & set(HYPOTHESIS_COLUMNS)}"
    )
