"""Parser tests: a fixture for every supported export format (spec 12.2)."""

from __future__ import annotations

import csv
import io

import pytest

from ajdna.csvsafe import parse_fixed_tail
from ajdna.gedcom import parse_gedcom
from ajdna.missing import Missing, Reason, is_missing, reason_of
from ajdna.parsers import (
    MATCH_PARSERS,
    SEGMENT_PARSERS,
    SIGNATURES,
    UnknownFormat,
    detect_format,
    parse_bigy_match_list_ftdna,
)
from ajdna.types import Platform, Sex

EXPECTED_FORMATS = {
    "gedmatch_one_to_many.csv": "gedmatch_one_to_many",
    "gedmatch_one_to_one.csv": "gedmatch_one_to_one",
    "ancestry_match_export.csv": "ancestry_match_export",
    "myheritage_export.csv": "myheritage_export",
    "ftdna_family_finder.csv": "ftdna_family_finder",
    "ftdna_chromosome_browser.csv": "ftdna_chromosome_browser",
    "myheritage_chromosome_browser.csv": "myheritage_chromosome_browser",
    "ftdna_advanced_matching.csv": "ftdna_advanced_matching",
    "bigy_match_list.csv": "bigy_match_list",
    "bigy_match_list_ftdna.csv": "bigy_match_list_ftdna",
    "bigy_private_variants.csv": "bigy_private_variants",
    "ftdna_snp_results.csv": "ftdna_snp_results",
    "ftdna_ystr_panel.csv": "ftdna_ystr_panel",
    "pedigree.ged": "gedcom",
}


def test_every_signature_has_a_fixture(fixtures):
    """Spec 12.2: fixtures for every supported export format."""
    covered = set(EXPECTED_FORMATS.values()) - {"gedcom"}
    assert set(SIGNATURES) == covered, (
        f"formats without a fixture: {set(SIGNATURES) - covered}; "
        f"fixtures without a signature: {covered - set(SIGNATURES)}"
    )
    for name in EXPECTED_FORMATS:
        assert (fixtures / name).is_file(), f"missing fixture {name}"


def test_ftdna_bigy_export_parses_without_a_shared_variant_count(fixtures, config):
    """FTDNA's own Big Y export has no shared-variant column at all, so the
    generic signature could never match it and real files were skipped."""
    result = parse_bigy_match_list_ftdna(
        fixtures / "bigy_match_list_ftdna.csv", "KIT1", config
    )
    assert len(result.bigy) == 3
    assert all(is_missing(m.shared_variants) for m in result.bigy)
    assert [str(m.terminal_haplogroup) for m in result.bigy] == [
        "R-TEST1001", "R-TEST1002", "R-TEST2000"
    ]


def test_the_non_matching_column_is_a_list_and_is_counted_not_read(fixtures, config):
    """Non_Matching_Known_SNPs names the SNPs; it is not already a number.
    "X" means not available, and must not become a count at all."""
    result = parse_bigy_match_list_ftdna(
        fixtures / "bigy_match_list_ftdna.csv", "KIT1", config
    )
    counts = [m.non_matching_variants for m in result.bigy]
    # "X" is FTDNA for not available, not zero: reading it as 0 would make that
    # man the closest match in the set at a TMRCA of 0 years.
    assert is_missing(counts[0])
    assert counts[1:] == [3, 5]


def test_the_raw_count_caveat_is_recorded(fixtures, config):
    """The subject's own private variants sit in every match's list, so the
    counts are raw. Saying so is the difference between a number and a lie."""
    result = parse_bigy_match_list_ftdna(
        fixtures / "bigy_match_list_ftdna.csv", "KIT1", config
    )
    assert any("private variants" in n for n in result.notes)


@pytest.mark.parametrize("filename,expected", sorted(EXPECTED_FORMATS.items()))
def test_format_detection(fixtures, filename, expected):
    assert detect_format(fixtures / filename) == expected


def test_unknown_format_is_refused_not_guessed(tmp_path):
    path = tmp_path / "mystery.csv"
    path.write_text("alpha,beta,gamma\n1,2,3\n", encoding="utf-8")
    with pytest.raises(UnknownFormat) as exc:
        detect_format(path)
    assert "rather than guessing" in str(exc.value)


# ------------------------------------------------------------------ commas


def test_comma_in_surname_is_recovered_by_right_to_left_parsing():
    """Spec 4.1: surname fields may contain commas; parse from the right."""
    unquoted = "A100001,Saiger, MD,one@example.invalid,48.2,212.4,3.2,465000,2024-05-01,FTDNA"
    quoted = '''A100001,"Saiger, MD",one@example.invalid,48.2,212.4,3.2,465000,2024-05-01,FTDNA'''
    a = parse_fixed_tail(unquoted, leading=1, trailing=7)
    b = parse_fixed_tail(quoted, leading=1, trailing=7)
    assert a.middle == "Saiger, MD"
    assert a.middle == b.middle
    assert a.trailing == b.trailing
    assert a.rejoined is True and b.rejoined is False


def test_left_to_right_parsing_of_the_same_row_is_wrong():
    """The defect the right-to-left rule exists to prevent."""
    unquoted = "A100001,Saiger, MD,one@example.invalid,48.2,212.4,3.2,465000,2024-05-01,FTDNA"
    naive = next(csv.reader(io.StringIO(unquoted)))
    safe = parse_fixed_tail(unquoted, leading=1, trailing=7)
    assert len(naive) == 10 and len(safe.leading) + 1 + len(safe.trailing) == 9
    # Left to right, the total-cM column lands on the wrong field.
    assert naive[4] != safe.trailing[2]
    assert safe.trailing[2] == "212.4"


def test_gedmatch_one_to_many_recovers_both_comma_cases(fixtures, config):
    result = MATCH_PARSERS["gedmatch_one_to_many"](
        fixtures / "gedmatch_one_to_many.csv", "KIT1", config
    )
    names = {i.match_id: i.display_name for i in result.identities}
    totals = {m.match_id: m.total_cm for m in result.matches}
    assert names["A100001"] == "Saiger, MD"      # unquoted comma
    assert names["A100004"] == "Levin, Jr"       # quoted comma
    assert totals["A100001"] == pytest.approx(212.4)
    assert totals["A100004"] == pytest.approx(41.0)
    assert any("rejoined" in note for note in result.notes)


# ------------------------------------------------------------------ fields


def test_ancestry_carries_both_weighted_and_unweighted(fixtures, config):
    result = MATCH_PARSERS["ancestry_match_export"](
        fixtures / "ancestry_match_export.csv", "KIT1", config
    )
    first = result.matches[0]
    assert first.platform is Platform.ANCESTRY
    assert first.total_cm == pytest.approx(198.3)
    assert first.total_cm_unweighted == pytest.approx(241.7)


def test_platform_without_a_field_emits_blank_with_a_reason(fixtures, config):
    """Spec 3.3: a field the platform does not publish is BLANK, never zero."""
    result = MATCH_PARSERS["myheritage_export"](
        fixtures / "myheritage_export.csv", "KIT1", config
    )
    value = result.matches[0].total_cm_unweighted
    assert is_missing(value)
    assert reason_of(value) == Reason.PLATFORM_LACKS_FIELD.value
    assert value != 0.0


def test_ftdna_x_match_is_read(fixtures, config):
    result = MATCH_PARSERS["ftdna_family_finder"](
        fixtures / "ftdna_family_finder.csv", "KIT1", config
    )
    by_id = {m.match_id: m for m in result.matches}
    assert by_id["FT0002"].x_cm == pytest.approx(18.2)
    assert by_id["FT0001"].x_cm == pytest.approx(0.0)


def test_segment_parser_maps_x_to_chromosome_23(fixtures, config):
    segments = SEGMENT_PARSERS["ftdna_chromosome_browser"](
        fixtures / "ftdna_chromosome_browser.csv", "KIT1", config
    )
    x = [s for s in segments["FT0002"] if s.is_x]
    assert len(x) == 1 and x[0].chromosome == 23
    assert all(not s.is_x for s in segments["FT0001"])


def test_ystr_distinguishes_outside_threshold_from_not_tested(fixtures, config):
    """Spec 7.1: ``x`` and ``-`` are different facts."""
    result = MATCH_PARSERS["ftdna_advanced_matching"](
        fixtures / "ftdna_advanced_matching.csv", "KIT1", config
    )
    by_id = {m.match_id: m for m in result.ystr}
    assert reason_of(by_id["Y0001"].distances[12]) == Reason.OUTSIDE_THRESHOLD.value
    assert reason_of(by_id["Y0001"].distances[111]) == Reason.NOT_TESTED.value
    assert by_id["Y0001"].distances[25] == 1
    assert all(
        reason_of(d) == Reason.NOT_TESTED.value for d in by_id["Y0004"].distances.values()
    )


def test_bigy_fields(fixtures, config):
    result = MATCH_PARSERS["bigy_match_list"](fixtures / "bigy_match_list.csv", "KIT1", config)
    first = result.bigy[0]
    assert first.shared_variants == 17 and first.non_matching_variants == 3
    assert first.terminal_haplogroup == "R-Y2619"


# ------------------------------------------------------------------ gedcom


def test_gedcom_reads_structure_and_keeps_identity_separate(fixtures):
    pedigree, identities = parse_gedcom(fixtures / "pedigree.ged")
    assert pedigree.parents("I1") == ("I2", "I3")
    assert pedigree.meioses("I1", "I4") == 2
    assert pedigree.individuals["I1"].sex is Sex.M
    # Pedigree structure carries no names; identity does.
    assert not hasattr(pedigree.individuals["I1"], "display_name")
    assert any(i.places for i in identities)


def test_gedcom_absent_path_is_blank_with_a_reason(fixtures):
    pedigree, _ = parse_gedcom(fixtures / "pedigree.ged")
    value = pedigree.meioses("I1", "I99")
    assert is_missing(value)
    assert reason_of(value) == Reason.NOT_COMPUTABLE.value


# ---------------------------------------------------------------------------
# Big Y private variants (the subject's own unnamed terminal variants)
# ---------------------------------------------------------------------------


def test_private_variants_are_detected_and_not_confused_with_a_match_list(fixtures):
    """Both are Big Y exports; only one describes a relationship."""
    from ajdna.parsers import detect_format

    assert detect_format(fixtures / "bigy_private_variants.csv") == "bigy_private_variants"
    assert detect_format(fixtures / "bigy_match_list.csv") == "bigy_match_list"


def test_private_variants_parse_with_provenance(fixtures):
    from ajdna.parsers import parse_bigy_private_variants

    variants, provenance = parse_bigy_private_variants(
        fixtures / "bigy_private_variants.csv", kit_id="KITY"
    )
    assert len(variants) == 3
    assert variants[0].position == 14112980
    assert variants[0].ancestral == "C" and variants[0].derived == "A"
    assert provenance.parse_method == "bigy_private_variants"
    assert "KITY" in provenance.notes


def test_a_trailing_blank_line_is_not_read_as_a_variant(fixtures):
    """FTDNA's export ends with a blank line; counting it would inflate the count.

    The count is the whole point of this file, so an off-by-one here would feed
    a wrong branch-age reading downstream.
    """
    from ajdna.parsers import parse_bigy_private_variants

    text = (fixtures / "bigy_private_variants.csv").read_text(encoding="utf-8")
    assert text.endswith("\n\n"), "the fixture must keep the trailing blank line"
    variants, _ = parse_bigy_private_variants(
        fixtures / "bigy_private_variants.csv", kit_id="KITY"
    )
    assert len(variants) == 3


def test_snp_results_are_read_as_derived_calls_only(fixtures):
    """FTDNA exports positives only, so absence must never read as a negative.

    Reading a missing SNP as "negative" would turn silence into counter-evidence
    and could exclude a true branch, so the distinction is load-bearing.
    """
    from ajdna.parsers import detect_format, parse_ftdna_snp_results

    path = fixtures / "ftdna_snp_results.csv"
    assert detect_format(path) == "ftdna_snp_results"
    calls, provenance = parse_ftdna_snp_results(path, kit_id="KITY")
    assert calls["A10876"] == "Positive"
    assert "A10503" not in calls, "an untested SNP must simply be absent"
    assert provenance.parse_method == "ftdna_snp_results"


def test_snp_results_are_not_mistaken_for_a_match_list(fixtures):
    """They describe the subject, so they must not reach the match path."""
    from ajdna.parsers import MATCH_PARSERS, SEGMENT_PARSERS, SUBJECT_PARSERS

    assert "ftdna_snp_results" in SUBJECT_PARSERS
    assert "ftdna_snp_results" not in MATCH_PARSERS
    assert "ftdna_snp_results" not in SEGMENT_PARSERS


def test_a_null_str_marker_is_missing_and_never_zero(fixtures):
    """"-" means the assay failed. Zero is a real repeat count.

    Conflating them would feed a false repeat value into any genetic distance
    computed from the haplotype, so the two are kept apart explicitly.
    """
    from ajdna.missing import Missing
    from ajdna.parsers import parse_ftdna_ystr_panel

    markers, _ = parse_ftdna_ystr_panel(fixtures / "ftdna_ystr_panel.csv", kit_id="KITY")
    assert isinstance(markers["DYS425"], Missing)
    assert markers["DYS393"] == (99,)


def test_multi_copy_markers_keep_every_value(fixtures):
    """A locus with several copies is not a single number, nor their sum."""
    from ajdna.parsers import detect_format, parse_ftdna_ystr_panel

    path = fixtures / "ftdna_ystr_panel.csv"
    assert detect_format(path) == "ftdna_ystr_panel"
    markers, _ = parse_ftdna_ystr_panel(path, kit_id="KITY")
    assert markers["DYS385"] == (90, 91)
    assert markers["DYS464"] == (80, 80, 81, 81)


def test_the_subject_panel_is_not_treated_as_a_match(fixtures):
    """It is one man's haplotype, so it must not reach the match path."""
    from ajdna.parsers import MATCH_PARSERS, SEGMENT_PARSERS, SUBJECT_PARSERS

    assert "ftdna_ystr_panel" in SUBJECT_PARSERS
    assert "ftdna_ystr_panel" not in MATCH_PARSERS
    assert "ftdna_ystr_panel" not in SEGMENT_PARSERS
