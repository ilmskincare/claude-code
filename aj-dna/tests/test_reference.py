"""Reference-table tests: assert values against the versioned source files (spec 12.2)."""

from __future__ import annotations

import csv
import hashlib

import pytest
import yaml

from ajdna.missing import Missing, Reason, is_missing, reason_of
from ajdna.reference import Distribution, RelationshipTable

# The figures the specification prints, which the shipped data files must carry.
PUBLISHED_RELATIONSHIPS = {
    "parent_child": (246, 3377, 3730, 3508.86, 31, 287, 270.44),
    "full_siblings": (245, 2206, 3866, 2655.64, 19.2, 284.3, 184.73),
    "half_siblings": (36, 1286, 2167, 1836.71, 79.4, 253.7, 146.83),
    "grandparent_grandchild": (41, 1368, 2312, 1849.89, 92.4, 263.7, 178.14),
    "great_grandparent_grandchild": (9, 618, 1091, 843.32, 67, 135, 98.72),
    "aunt_uncle_niece_nephew": (285, 671, 2303, 1785.19, 35, 268.8, 125.79),
    "great_aunt_uncle_grandniece_nephew": (52, 42, 2034.6, 866.44, 27, 237.6, 90.04),
    "1C": (471, 54, 1610, 922.24, 18, 221, 84.22),
    "1C1R": (693, 7, 1878, 485.14, 15, 157, 60.79),
    "1C2R": (129, 0, 537, 248.93, 0, 108, 44.96),
    "2C": (1081, 6.8, 698, 272.04, 6, 423, 48.62),
    "2C1R": (1007, 0, 446, 163.5, 0, 122, 36.63),
    "3C": (529, 0, 361, 113.1, 0, 91, 27.77),
    "4C": (260, 0, 664, 52.76, 0, 55.6, 13.31),
    "5C": (39, 0, 169, 47.55, 0, 33, 8.97),
}


def test_relationship_table_matches_the_published_figures(reference):
    table = reference.relationships
    assert set(table.rows) == set(PUBLISHED_RELATIONSHIPS)
    for name, (n, t_min, t_max, t_mean, l_min, l_max, l_mean) in PUBLISHED_RELATIONSHIPS.items():
        row = table.get(name)
        assert row.n == n, name
        assert row.total.minimum == pytest.approx(t_min), name
        assert row.total.maximum == pytest.approx(t_max), name
        assert row.total.mean == pytest.approx(t_mean), name
        assert row.longest.minimum == pytest.approx(l_min), name
        assert row.longest.maximum == pytest.approx(l_max), name
        assert row.longest.mean == pytest.approx(l_mean), name


def test_relationship_table_data_point_count_matches_its_citation(reference):
    table = reference.relationships
    assert table.source["data_points"] == 6455
    assert "Lara Diamond" in table.citation
    assert table.source["population"] == "ashkenazi"
    assert table.source["retrieved"]


def test_table_checksum_is_of_the_file_on_disk(reference):
    table = reference.relationships
    assert table.checksum == hashlib.sha256(table.source_file.read_bytes()).hexdigest()


def test_segment_distribution_matches_paull(reference):
    bands = reference.segments.bands
    assert bands["3to5"]["delta_cm"] == pytest.approx(19.4)
    assert bands["5to8"]["delta_cm"] == pytest.approx(15.6)
    assert bands["ge15"]["delta_cm"] == pytest.approx(-9.1)
    assert bands["total"]["delta_cm"] == pytest.approx(36.4)
    published = reference.segments.source["derived"]["share_of_cm_difference_in_3_to_8_bands"]
    computed = reference.segments.share_of_difference(("3to5", "5to8"))
    assert computed == pytest.approx(published, abs=0.01)


def test_sign_inverts_at_fifteen_cm(reference):
    """Spec 5.2: at 15 cM and above Ashkenazi pairs share LESS."""
    assert reference.segments.sign_inverts_at_cm() == pytest.approx(15.0)
    # The 12 to 15 band's -0.1 cM is within rounding of zero, not an inversion.
    assert reference.segments.sign_inverts_at_cm(tolerance_cm=0) == pytest.approx(12.0)


def test_haplogroup_frequencies_match_the_compilation(reference):
    freq = reference.haplogroups.frequencies
    assert freq["R"] == pytest.approx(0.30)
    assert freq["J2"] == pytest.approx(0.232)
    assert freq["E3b"] == pytest.approx(0.182)
    assert freq["J1"] == pytest.approx(0.146)
    assert freq["R1a1"] == pytest.approx(0.12)


def test_haplogroup_rows_are_not_a_partition(reference):
    """The rows nest, so they must not be treated as exclusive categories."""
    assert sum(reference.haplogroups.frequencies.values()) > 1.0
    assert reference.haplogroups.parents["R1a1"] == "R"
    assert "not a partition" in " ".join(reference.haplogroups.source["notes"])


def test_discriminating_power_of_a_common_haplogroup_is_negligible(reference):
    """Spec 7.3: a haplogroup held by about 30 per cent carries essentially none."""
    bits_r = reference.haplogroups.discriminating_power_bits("R")
    bits_r1a1 = reference.haplogroups.discriminating_power_bits("R1a1")
    assert bits_r == pytest.approx(1.737, abs=0.01)
    assert bits_r1a1 > bits_r
    unknown = reference.haplogroups.discriminating_power_bits("R-FGC99999")
    assert is_missing(unknown)
    assert reason_of(unknown) == Reason.NOT_RESOLVED.value


# ------------------------------------------------------------- interpolation


@pytest.mark.parametrize(
    "g1,g2,expected",
    [
        (1, 1, "full_siblings"),
        (1, 2, "aunt_uncle_niece_nephew"),
        (1, 3, "great_aunt_uncle_grandniece_nephew"),
        (2, 2, "1C"),
        (2, 3, "1C1R"),
        (2, 4, "1C2R"),
        (3, 3, "2C"),
        (3, 4, "2C1R"),
        (4, 4, "3C"),
        (5, 5, "4C"),
        (6, 6, "5C"),
    ],
)
def test_generation_pair_resolves_to_the_right_row(reference, g1, g2, expected):
    """A coefficient alone is degenerate: 2C and 1C2R share one."""
    result = reference.relationships.interpolate(g1, g2)
    assert result["relationship"] == expected
    assert result["method"] == "exact_table_row"


def test_degenerate_coefficients_resolve_to_different_rows(reference):
    two_c = reference.relationships.interpolate(3, 3)
    one_c_two_r = reference.relationships.interpolate(2, 4)
    assert two_c["coefficient"] == pytest.approx(one_c_two_r["coefficient"])
    assert two_c["total"].mean != one_c_two_r["total"].mean


def test_interpolation_stays_between_the_bracketing_rows(reference):
    result = reference.relationships.interpolate(4, 5)   # 3C1R
    assert result["method"] == "log_linear_within_table"
    assert set(result["between"]) == {"3C", "4C"}
    three_c = reference.relationships.get("3C").total.mean
    four_c = reference.relationships.get("4C").total.mean
    assert four_c < result["total"].mean < three_c


def test_out_of_table_is_refused_not_extrapolated(reference):
    """Spec 5.1: general-population fallback is prohibited."""
    result = reference.relationships.interpolate(9, 9)
    assert result["method"] == "refused_out_of_table"
    assert is_missing(result["total"])
    assert reason_of(result["total"]) == Reason.OUT_OF_TABLE.value
    assert "prohibited" in str(result["total"].detail)


def test_general_population_fallback_is_off_by_configuration(config, reference):
    assert config.bool_("reference.allow_general_population_fallback") is False
    assert reference.relationships.allow_general_population_fallback is False


def test_fallback_if_enabled_raises_rather_than_returning_a_figure(reference):
    import dataclasses

    table = dataclasses.replace(reference.relationships, allow_general_population_fallback=True)
    with pytest.raises(RuntimeError) as exc:
        table.interpolate(9, 9)
    assert "prohibits" in str(exc.value)


def test_direct_line_rows_have_no_path_coefficient(reference):
    """Parent/child is not a couple-descent path, so its coefficient is BLANK."""
    value = reference.relationships.get("parent_child").coefficient
    assert is_missing(value)
    assert reason_of(value) == Reason.NOT_COMPUTABLE.value


def test_known_coefficients(reference):
    assert reference.relationships.get("full_siblings").coefficient == pytest.approx(0.5)
    assert reference.relationships.get("half_siblings").coefficient == pytest.approx(0.25)
    assert reference.relationships.get("1C").coefficient == pytest.approx(0.125)
    assert reference.relationships.get("2C").coefficient == pytest.approx(0.03125)


def test_first_cousin_path_yields_the_published_expectation(reference, config):
    """Spec 6.1: a single first-cousin path yields 0.125 x 6800, about 850 cM."""
    coefficient = reference.relationships.get("1C").coefficient
    assert coefficient * config.float_("genome.total_cm") == pytest.approx(850.0)


def test_endogamic_inflation_is_not_multiplicative(reference):
    """Spec 5.1: inflation is relationship-dependent, not a flat multiplier.

    The published comparison is 3C at 113 cM against about 73 in a general
    population and 4C at 52.8 against about 35: both inflate by about half
    again, while a second cousin inflates by under a fifth. The distant
    relationships are proportionally far more inflated than the close one, and
    no single multiplier reproduces the set.
    """
    general_population = {"2C": 229.0, "3C": 73.0, "4C": 35.0}
    ratios = {
        name: reference.relationships.get(name).total.mean / value
        for name, value in general_population.items()
    }
    assert ratios["3C"] > ratios["2C"]
    assert ratios["4C"] > ratios["2C"]
    assert ratios["3C"] == pytest.approx(1.55, abs=0.05)
    assert ratios["4C"] == pytest.approx(1.51, abs=0.05)
    assert ratios["2C"] == pytest.approx(1.19, abs=0.05)
    # A flat multiplier would make every ratio equal; the spread rules that out.
    assert max(ratios.values()) - min(ratios.values()) > 0.3


def test_close_degree_inflation_is_bounded_in_absolute_terms(reference):
    """Spec 5.1: on the order of 150 cM maximum at close degrees."""
    one_c = reference.relationships.get("1C").total.mean
    assert one_c - 850.0 < 150.0


# ------------------------------------------------------------ distributions


def test_distribution_percentile_bounds():
    d = Distribution(minimum=0.0, mean=100.0, maximum=400.0)
    assert d.percentile(-5) == 0.0
    assert d.percentile(0.0) == 0.0
    assert d.percentile(100.0) == pytest.approx(0.5)
    assert d.percentile(400.0) == 1.0
    assert d.percentile(500.0) == 1.0
    assert d.percentile(50.0) == pytest.approx(0.25)
    assert d.percentile(250.0) == pytest.approx(0.75)


def test_distribution_rejects_unordered_summary():
    with pytest.raises(ValueError):
        Distribution(minimum=10.0, mean=5.0, maximum=20.0)


def test_distribution_records_its_approximation(reference):
    assert reference.relationships.get("2C").total.approximation == (
        "piecewise_linear_min_mean_max"
    )


# --------------------------------------------------------------- background


def test_background_floor_is_independent_of_the_relationship_table(reference):
    """Spec 5.6: a sanity floor from demographic parameters, not from the table."""
    floor = reference.background.floor(3.0)
    assert floor.method == "bottleneck_coalescent_exponential_segment_length"
    assert floor.coalescent_cm > 0
    assert floor.parameters["effective_size"] == pytest.approx(300.0)
    assert floor.parameters["generations_before_present"] == pytest.approx(25.0)
    assert any("Carmi" in c for c in floor.citations)


def test_background_floor_falls_with_the_threshold(reference):
    low = reference.background.floor(3.0).coalescent_cm
    mid = reference.background.floor(5.0).coalescent_cm
    high = reference.background.floor(15.0).coalescent_cm
    assert low > mid > high
    # A 15 cM segment is comparatively rare in this population, so the floor at
    # the default threshold is close to nothing.
    assert high < 1.0


def test_two_independent_derivations_of_the_floor_agree_at_three_cm(reference):
    """The coalescent model and the published panel coverage are within a factor of two."""
    floor = reference.background.floor(3.0)
    assert not is_missing(floor.panel_coverage_cm)
    assert 0.5 < float(floor.agreement_ratio) < 2.0


def test_floor_has_no_panel_cross_check_above_five_cm(reference):
    floor = reference.background.floor(15.0)
    assert is_missing(floor.panel_coverage_cm)
    assert reason_of(floor.panel_coverage_cm) == Reason.NOT_COMPUTABLE.value


def test_background_model_carries_the_alternative_dating(reference):
    params = reference.background.params
    assert params["alternative_founder"]["generations_before_present"] == 46
    assert params["alternative_founder"]["effective_size"] == 627
    assert "not averaged" in params["alternative_founder"]["note"]
    assert params["ibd_ratio_vs_european_cohort"] == pytest.approx(7.9)


# ---------------------------------------------------------------------------
# Verification state (a citation is not evidence that anyone checked)
# ---------------------------------------------------------------------------


def test_an_unrecorded_check_reads_as_unknown_not_verified():
    """Absence of a check must never default to reassurance."""
    from ajdna.reference import UNKNOWN, verification_of

    assert verification_of({}) == UNKNOWN
    assert verification_of({"citation": "a real paper"}) == UNKNOWN
    assert verification_of({"verification": "probably fine"}) == UNKNOWN
    assert verification_of({"verification": "VERIFIED"}) == "verified"
    assert verification_of({"verification": "unverified"}) == "unverified"


def test_every_shipped_reference_table_declares_its_verification(reference):
    """A table with no verification field would silently pass as trustworthy."""
    for name, table in reference.tables().items():
        assert table.verification in ("verified", "unverified"), (
            f"{name} declares {table.verification!r}; every shipped table must "
            f"state whether it was checked against its source"
        )


def test_which_tables_are_verified_is_pinned(reference):
    """Guards the honesty of the present state.

    The relationship and segment tables have been checked cell by cell against
    their published sources; the other two have not. Flipping either direction
    must be deliberate and visible in a diff, never a silent drift.
    """
    assert not reference.fully_verified
    unverified = {name for name, _state, _f, _n in reference.unverified()}
    assert unverified == {"haplogroup_frequency", "background_model"}
    assert reference.relationships.verification == "verified"
    assert reference.segments.verification == "verified"


def test_each_unverified_table_explains_itself(reference):
    from ajdna.missing import is_missing

    for name, _state, _filename, note in reference.unverified():
        assert not is_missing(note), f"{name} is unverified with no explanation"
        assert len(str(note)) > 40, f"{name} explanation is too thin to be useful"


def test_verification_notes_survive_yaml_folding_without_broken_words(reference):
    """A folded YAML scalar joins its lines with spaces.

    Wrapping a note at a fixed byte count rather than a word boundary produces
    text like "No r etrieval was performed" once folded, which reads as
    carelessness in the one place the report is asking to be believed.
    """
    import re

    for name, _state, _filename, note in reference.unverified():
        text = str(note)
        # A single letter alone between spaces is the signature of a bad wrap.
        assert not re.search(r"\s[b-hj-z]\s", text), (
            f"{name}: a word looks split by line wrapping -> {text[:120]!r}"
        )
        assert "  " not in text, f"{name}: double space from folding"


# ---------------------------------------------------------------------------
# Re-verification against the stored published figures, offline
# ---------------------------------------------------------------------------

PUBLISHED_NAME = {
    "parent_child": "Parent/Child",
    "full_siblings": "Siblings",
    "half_siblings": "Half Siblings",
    "grandparent_grandchild": "Grandparent/Grandchild",
    "great_grandparent_grandchild": "Great Grandparent/Great Grandchild",
    "aunt_uncle_niece_nephew": "Uncle or Aunt / Niece or Nephew",
    "great_aunt_uncle_grandniece_nephew": (
        "Great-Aunt or Great-Uncle / Great-Niece or Great-Nephew"
    ),
    "1C": "First cousins",
    "1C1R": "First cousins once removed",
    "1C2R": "First cousins twice removed",
    "2C": "Second cousins",
    "2C1R": "Second cousins once removed",
    "3C": "Third cousins",
    "4C": "Fourth cousins",
    "5C": "Fifth cousins",
}


def _published(project_root, name):
    import json

    return json.loads(
        (project_root / "data" / "verification" / name).read_text(encoding="utf-8")
    )


def test_every_shipped_relationship_row_matches_the_published_survey(project_root):
    """The verification claim is re-run on every test run, not taken on trust.

    A sidecar saying "verified" is only as good as the last time anyone looked.
    Diffing against the stored transcription makes the claim continuously true,
    and makes an accidental edit to the table fail loudly.
    """
    import csv

    pub = {r[0]: r for r in _published(project_root, "diamond_2022_published.json")["rows"]}
    cols = [
        "n",
        "total_cm_min",
        "total_cm_max",
        "total_cm_mean",
        "longest_min",
        "longest_max",
        "longest_mean",
    ]
    path = project_root / "data" / "ashkenazi_shared_dna_diamond_2022.csv"
    checked = 0
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            rel = row["relationship"]
            assert rel in PUBLISHED_NAME, f"{rel} has no published counterpart recorded"
            name = PUBLISHED_NAME[rel]
            assert name in pub, f"{name} is absent from the stored published table"
            for i, col in enumerate(cols):
                assert float(row[col]) == float(pub[name][1:][i]), (
                    f"{rel}.{col} is {row[col]}, published value is {pub[name][1:][i]}"
                )
                checked += 1
    assert checked == 105, f"expected 105 cells, checked {checked}"


def test_every_shipped_segment_band_matches_the_published_article(project_root):
    import csv

    pub = {r[0]: r for r in _published(project_root, "paull_2014_published.json")["rows"]}
    band_name = {
        "lt3": "<3",
        "3to5": "3 to >5",
        "5to8": "5 to <8",
        "8to12": "8 to <12",
        "12to15": "12 to <15",
        "ge15": ">=15",
        "total": "Mean Total",
    }
    cols = ["jewish_segments", "non_jewish_segments", "jewish_cm", "non_jewish_cm", "delta_cm"]
    pub_idx = {"jewish_segments": 1, "non_jewish_segments": 2, "jewish_cm": 4,
               "non_jewish_cm": 5, "delta_cm": 6}
    path = project_root / "data" / "segment_distribution_paull_2014.csv"
    checked = 0
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            name = band_name[row["band"]]
            for col in cols:
                assert float(row[col]) == float(pub[name][pub_idx[col]]), (
                    f"{row['band']}.{col} is {row[col]}, published is {pub[name][pub_idx[col]]}"
                )
                checked += 1
    assert checked == 35, f"expected 35 cells, checked {checked}"


def test_the_sign_inversion_the_engine_reports_is_the_published_one(project_root):
    """The >=15 cM band is where non-Jewish sharing exceeds Jewish sharing."""
    pub = {r[0]: r for r in _published(project_root, "paull_2014_published.json")["rows"]}
    assert pub[">=15"][6] < 0, "the published >=15 cM difference must be negative"
    assert pub["3 to >5"][6] > 0, "the published 3-5 cM difference must be positive"


def test_every_consulted_source_records_its_licence(project_root):
    """A source's licence governs what may ship, which its citation does not say."""
    import yaml

    path = project_root / "data" / "verification" / "literature.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["sources"], "no sources recorded"
    for src in doc["sources"]:
        for field in ("id", "citation", "licence", "supports"):
            assert field in src, f"{src.get('id', '?')} is missing {field}"
        assert str(src["licence"]).strip(), f"{src['id']} records no licence"
    # A source that supports nothing must say what it does bear on, so it is
    # not mistaken for corroboration it does not provide.
    for src in doc["sources"]:
        if not src["supports"]:
            assert src.get("bears_on") and src.get("note"), (
                f"{src['id']} verifies nothing and does not say why it is kept"
            )


def test_a_non_commercial_source_is_flagged_as_such(project_root):
    import yaml

    doc = yaml.safe_load(
        (project_root / "data" / "verification" / "literature.yaml").read_text(encoding="utf-8")
    )
    nc = [s for s in doc["sources"] if "NonCommercial" in s["licence"]]
    assert nc, "the NonCommercial source must stay flagged"
    for src in nc:
        assert "not be redistributed" in src["licence_note"]
