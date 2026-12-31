"""Stage 9, report (spec section 8).

Every row carries provenance. Every figure that cannot be computed is BLANK
with a reason. No single predicted relationship label is ever emitted: the
output is a ranked set of hypotheses with probabilities and the non-genetic
discriminators actually used.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from .annotate import Annotator
from .audit import AuditLog
from .clustering import Cluster, all_refusals
from .conflicts import ConflictRegister
from .hypothesis import Hypothesis
from .litvak import LitvakModule
from .missing import Missing, is_missing, reason_of, render
from .reference import BackgroundFloor, ReferenceSet
from .scoring import HypothesisScore, probabilities
from .types import Band, IdentityRecord, Match, Verdict
from .ydna import BigYAssessment, HaplogroupAssessment, STRReport, SurnameTestResult


#: A cell beginning with one of these is run as a formula by a spreadsheet.
FORMULA_LEADERS = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: Any) -> Any:
    """Neutralise a text cell a spreadsheet would execute as a formula.

    Display names, surnames and places come from other people's profiles and
    are written to CSV verbatim. One beginning ``=``, ``+``, ``-`` or ``@`` is
    a formula to a spreadsheet, so it is prefixed with a single quote, which
    makes it text. A plain number (a negative delta, say) is left alone.
    """
    if not isinstance(value, str) or not value.startswith(FORMULA_LEADERS):
        return value
    try:
        float(value)
    except ValueError:
        return "'" + value
    return value


def _write_csv(path: Path, rows: Sequence[dict[str, Any]], columns: Sequence[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: csv_safe(row.get(c, "BLANK")) for c in columns})
    return path


PATERNAL_POOL_COLUMNS = (
    "match_id", "kit_id", "platform", "total_cm", "total_cm_used", "total_cm_unweighted",
    "segment_count", "longest_segment_cm", "mean_segment_cm", "x_cm", "endogamy_signature",
    "side", "confidence_band", "fir_count", "fir_total_cm", "provenance",
    # Spec 3.3: BLANK with a reason code. One ``field=REASON`` per BLANK cell of the row.
    "blank_reasons",
)

#: The Match fields behind the columns that can be BLANK.
_BLANKABLE = (
    "total_cm_used", "total_cm_unweighted", "segment_count", "longest_segment_cm",
    "mean_segment_cm", "x_cm", "endogamy_signature", "confidence_band", "fir_count",
    "fir_total_cm",
)


def blank_reasons(match: Match) -> str:
    """``field=REASON`` for every BLANK field of ``match``, or ``none``."""
    parts = [
        f"{name}={reason_of(getattr(match, name))}"
        for name in _BLANKABLE
        if is_missing(getattr(match, name))
    ]
    return "; ".join(parts) or "none"


def match_row(match: Match) -> dict[str, Any]:
    return {
        "match_id": match.match_id,
        "kit_id": match.kit_id,
        "platform": match.platform.value,
        "total_cm": render(match.total_cm, places=2),
        "total_cm_used": render(match.total_cm_used),
        "total_cm_unweighted": render(match.total_cm_unweighted, places=2),
        "segment_count": render(match.segment_count),
        "longest_segment_cm": render(match.longest_segment_cm, places=2),
        "mean_segment_cm": render(match.mean_segment_cm, places=3),
        "x_cm": render(match.x_cm, places=2),
        "endogamy_signature": render(match.endogamy_signature),
        "side": match.side.value,
        "confidence_band": render(match.confidence_band.value if not is_missing(match.confidence_band) else match.confidence_band),
        "fir_count": render(match.fir_count),
        "fir_total_cm": render(match.fir_total_cm, places=2),
        "provenance": match.provenance.as_field(),
        "blank_reasons": blank_reasons(match),
    }


def write_paternal_pool(
    out_dir: Path, pool: Sequence[Match], *, name: str = "paternal_pool.csv"
) -> Path:
    return _write_csv(out_dir / name, [match_row(m) for m in pool], PATERNAL_POOL_COLUMNS)


BACKGROUND_COLUMNS = PATERNAL_POOL_COLUMNS + (
    "background_floor_cm", "floor_method", "floor_parameters", "floor_citations",
)


def write_background(out_dir: Path, background: Sequence[Match], floor: BackgroundFloor) -> Path:
    rows = []
    for match in background:
        row = match_row(match)
        row.update(
            {
                "background_floor_cm": f"{floor.coalescent_cm:.4f}",
                "floor_method": floor.method,
                "floor_parameters": "; ".join(f"{k}={v}" for k, v in floor.parameters.items()),
                "floor_citations": "; ".join(floor.citations),
            }
        )
        rows.append(row)
    return _write_csv(out_dir / "background.csv", rows, BACKGROUND_COLUMNS)


CLUSTER_COLUMNS = (
    "cluster_id", "chromosome", "start_bp", "end_bp", "overlap_bp", "members",
    "member_count", "sum_of_member_cm", "status", "triangulation_candidate", "caveat",
)


def write_clusters(out_dir: Path, clusters: Sequence[Cluster]) -> Path:
    rows = [
        {
            "cluster_id": c.cluster_id,
            "chromosome": c.chromosome,
            "start_bp": c.start_bp,
            "end_bp": c.end_bp,
            "members": ";".join(c.members),
            "member_count": len(c.members),
            # The SUM of the members' pairwise cM, not the length of the shared block.
            # Named so it cannot be mistaken for a segment length and scored as one.
            "sum_of_member_cm": f"{c.total_cm:.2f}",
            "overlap_bp": c.end_bp - c.start_bp,
            "status": c.status.value,
            "triangulation_candidate": "true" if c.is_triangulation_candidate else "false",
            "caveat": c.caveat,
        }
        for c in clusters
    ]
    return _write_csv(out_dir / "clusters.csv", rows, CLUSTER_COLUMNS)


HYPOTHESIS_COLUMNS = (
    "hypothesis_id", "rank", "likelihood", "tail_likelihood", "probability", "verdict",
    "reason", "backend",
    "path_model", "relationship_read", "tester_id", "band", "weight", "observed_total_cm", "expected_total_range",
    "observed_longest_cm", "expected_longest_range", "delta_total_cm", "analytic_expected_cm",
    "percentile_total", "percentile_longest", "direction_total", "direction_longest",
    "penalty_exponent", "excess_floored", "tail_total", "tail_longest",
    "tester_score", "tester_note", "approximation", "conflicts", "sexes_complete", "provenance",
)


def hypothesis_rows(
    scores: Sequence[HypothesisScore],
    pool: Sequence[Match],
    probs: dict[str, float | Missing],
) -> list[dict[str, Any]]:
    provenance = {m.match_id: m.provenance.as_field() for m in pool}
    rows: list[dict[str, Any]] = []
    for rank_index, score in enumerate(scores, start=1):
        if not score.testers:
            rows.append(
                {
                    "hypothesis_id": score.hypothesis_id,
                    "rank": rank_index,
                    "likelihood": render(score.likelihood, places=6),
                    "tail_likelihood": render(score.tail_likelihood, places=6),
                    "probability": render(probs.get(score.hypothesis_id), places=4),
                    "verdict": score.verdict.value,
                    "reason": score.reason,
                    "backend": score.backend,
                    "path_model": score.path_model,
                    "conflicts": ";".join(score.conflicts) if score.conflicts else "",
                    "sexes_complete": "true" if score.sex_completeness["complete"] else "false",
                }
            )
            continue
        for tester in score.testers:
            rows.append(
                {
                    "hypothesis_id": score.hypothesis_id,
                    "rank": rank_index,
                    "likelihood": render(score.likelihood, places=6),
                    "tail_likelihood": render(score.tail_likelihood, places=6),
                    "probability": render(probs.get(score.hypothesis_id), places=4),
                    "verdict": score.verdict.value,
                    "reason": score.reason,
                    "backend": tester.backend,
                    "path_model": tester.path_model,
                    "relationship_read": tester.relationship_read,
                    "tester_id": tester.tester_id,
                    "band": tester.band.value,
                    "weight": f"{tester.weight:g}",
                    "observed_total_cm": f"{tester.observed_total_cm:.2f}",
                    "expected_total_range": (
                        tester.expected_total.range_text()
                        if not is_missing(tester.expected_total)
                        else "BLANK"
                    ),
                    "observed_longest_cm": render(tester.observed_longest_cm, places=2),
                    "expected_longest_range": (
                        tester.expected_longest.range_text()
                        if not is_missing(tester.expected_longest)
                        else "BLANK"
                    ),
                    "delta_total_cm": render(tester.delta_total_cm, places=2),
                    "analytic_expected_cm": render(tester.analytic_expected_cm, places=2),
                    "percentile_total": render(tester.percentile_total, places=4),
                    "percentile_longest": render(tester.percentile_longest, places=4),
                    "direction_total": tester.direction_total,
                    "direction_longest": tester.direction_longest,
                    "penalty_exponent": render(tester.penalty_applied, places=2),
                    "excess_floored": ";".join(
                        name
                        for name, flag in (
                            ("total", tester.excess_floored_total),
                            ("longest", tester.excess_floored_longest),
                        )
                        if flag
                    ) or "none",
                    "tail_total": render(tester.tail_total, places=6),
                    "tail_longest": render(tester.tail_longest, places=6),
                    "tester_score": render(tester.score, places=6),
                    "tester_note": tester.note,
                    "approximation": (
                        tester.expected_total.approximation
                        if not is_missing(tester.expected_total)
                        else "BLANK"
                    ),
                    "conflicts": ";".join(score.conflicts) if score.conflicts else "",
                    "sexes_complete": "true" if score.sex_completeness["complete"] else "false",
                    "provenance": provenance.get(tester.tester_id, "BLANK"),
                }
            )
    return rows


def write_hypotheses(
    out_dir: Path,
    scores: Sequence[HypothesisScore],
    pool: Sequence[Match],
    annotator: Annotator | None = None,
    identities: dict[str, IdentityRecord] | None = None,
) -> Path:
    probs = probabilities(scores)
    rows = hypothesis_rows(scores, pool, probs)
    columns = list(HYPOTHESIS_COLUMNS)
    if annotator is not None and identities is not None:
        for row in rows:
            row.update(annotator.label(str(row.get("tester_id", "")), identities))
        columns += ["display_name", "surname_stems", "places_canonical", "annotation_reason"]
    return _write_csv(out_dir / "hypotheses.csv", rows, columns)


CONFLICT_COLUMNS = ("category", "subject", "detail", "stage", "bears_on", "resolved", "resolution")


def write_conflicts(out_dir: Path, register: ConflictRegister) -> Path:
    return _write_csv(out_dir / "conflicts.csv", register.rows(), CONFLICT_COLUMNS)


# --------------------------------------------------------------------------
# Y-DNA report
# --------------------------------------------------------------------------


def write_ydna_report(
    out_dir: Path,
    str_report: STRReport | None,
    haplogroup: HaplogroupAssessment | None,
    bigy: Sequence[BigYAssessment],
    surnames: Sequence[SurnameTestResult],
) -> Path:
    lines = [
        "# Y-DNA report",
        "",
        "This module is independent of autosomal scoring and is never averaged into "
        "an autosomal likelihood. It answers one question: is the subject's "
        "father-to-son line consistent with a given male line?",
        "",
    ]

    if haplogroup is not None:
        lines += [
            "## Haplogroup and discriminating power",
            "",
            f"- Haplogroup: {render(haplogroup.haplogroup)}",
            f"- Frequency among Ashkenazi men: {render(haplogroup.frequency, places=3)}",
            f"- Discriminating power: {render(haplogroup.discriminating_power_bits, places=2)} bits",
            f"- Terminal branch: {render(haplogroup.terminal_branch)}",
            "",
            haplogroup.statement,
            "",
        ]

    if str_report is not None:
        lines += ["## Y-STR distances by marker level", "", 
                  "| Markers | Threshold | Within | Closest | Outside threshold | Not tested |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for level in str_report.levels:
            closest = (
                f"{level.closest[0]} at {level.closest[1]}"
                if not is_missing(level.closest)
                else "BLANK"
            )
            lines.append(
                f"| {level.level} | {level.threshold} | {len(level.within_threshold)} | "
                f"{closest} | {len(level.outside_threshold)} | {len(level.not_tested)} |"
            )
        lines += [
            "",
            "`x` in the source means tested but outside the vendor threshold; `-` means "
            "not tested at that level. The two are reported separately and are not "
            "interchangeable.",
            "",
            "### Pattern across levels",
            "",
            f"- Detected: {'yes' if str_report.pattern.detected else 'no'}",
            f"- {str_report.pattern.description}",
            f"- {str_report.pattern.resolution}",
            "",
            "### Resolving-power caveat (printed on every STR report)",
            "",
            "> " + " ".join(str_report.caveat.split()),
            "",
        ]

    if bigy:
        lines += [
            "## Big Y",
            "",
            "| Match | Shared variants | Non-matching | Terminal haplogroup | TMRCA (years) | Branch position |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for item in bigy:
            lines.append(
                f"| {item.match_id} | {render(item.shared_variants)} | "
                f"{render(item.non_matching_variants)} | {render(item.terminal_haplogroup)} | "
                f"{render(item.tmrca_years, places=0)} | {item.position_relative_to_subject} |"
            )
        lines.append("")

    if surnames:
        lines += ["## Surname test", "",
                  "Executed as substring matching against stems, not as inspection. "
                  "Output is counts.", ""]
        for result in surnames:
            lines += [
                f"### {result.stem}",
                "",
                f"- Men carrying this stem in the Y match list: {result.total_men_with_stem}",
                f"- Within the strong-evidence threshold: {len(result.matches_at_or_below_threshold)}",
                f"- Strong positive: {'yes' if result.strong_positive else 'no'}",
                "",
                result.interpretation,
                "",
            ]

    path = out_dir / "ydna_report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Genealogical Proof Standard (spec 8.2)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GPSAssessment:
    hypothesis_id: str
    exhaustive_research: dict[str, Any]
    citation: str
    analysis_and_correlation: str
    conflict_resolution: str
    written_conclusion: str

    def as_markdown(self) -> str:
        research = self.exhaustive_research
        return "\n".join(
            [
                f"### {self.hypothesis_id}",
                "",
                "**1. Reasonably exhaustive research.**",
                "",
                f"- Searched: {research['searched'] or 'BLANK'}",
                f"- Not searched: {research['not_searched'] or 'none recorded'}",
                f"- NOT DONE: {research['not_done'] or 'none'}",
                f"- NOT AVAILABLE: {research['not_available'] or 'none'}",
                "",
                f"**2. Complete and accurate citation.** {self.citation}",
                "",
                f"**3. Analysis and correlation of evidence.** {self.analysis_and_correlation}",
                "",
                f"**4. Resolution of conflicting evidence.** {self.conflict_resolution}",
                "",
                f"**5. Soundly reasoned written conclusion.** {self.written_conclusion}",
                "",
            ]
        )


def gps_assessment(
    score: HypothesisScore,
    register: ConflictRegister,
    litvak_entries: Sequence[Any],
    litvak: LitvakModule | None,
    *,
    ydna_summary: str = "BLANK",
) -> GPSAssessment:
    from .litvak import SearchState  # local import keeps the module boundary clean

    searched: list[str] = []
    not_done: list[str] = []
    not_available: list[str] = []
    for entry in litvak_entries:
        label = (
            litvak.systems[entry.system_id].label if litvak is not None else entry.system_id
        )
        tag = f"{entry.surname}/{entry.place}/{label}"
        if entry.state in (SearchState.RESULT, SearchState.NO_RESULT):
            searched.append(tag)
        elif entry.state is SearchState.NOT_AVAILABLE:
            not_available.append(tag)
        else:
            not_done.append(tag)

    # The unresolved conflicts are the ones the score stage attached to this
    # hypothesis (a conflict about one match bears on the hypotheses naming it).
    attached = set(score.conflicts)
    conflicts = [
        c
        for c in register.bearing_on(score.hypothesis_id)
        if c.resolved or c.bears_on or f"{c.category}:{c.subject}" in attached
    ]
    unresolved = [c for c in conflicts if not c.resolved]
    if unresolved:
        resolution = (
            f"{len(unresolved)} unresolved: "
            + "; ".join(f"{c.category} on {c.subject}" for c in unresolved)
            + ". A hypothesis carrying an unresolved conflict may not be emitted as "
            "CONSISTENT, whatever its likelihood (spec 8.3)."
        )
    elif conflicts:
        resolution = (
            f"{len(conflicts)} conflict(s), all resolved: "
            + "; ".join(f"{c.category} on {c.subject} - {render(c.resolution)}" for c in conflicts)
        )
    else:
        resolution = "No conflict was detected at any stage that bears on this hypothesis."

    autosomal = (
        f"Autosomal: {len(score.testers)} tester(s) scored on the {score.backend} backend "
        f"against the path model {score.path_model}. Expected ranges used: "
        f"{score.expected_range}."
    )
    correlation = (
        f"{autosomal} Y-DNA: {ydna_summary} Documentary: "
        f"{len(searched)} record system/place pair(s) searched. "
        f"Where the three agree they are reported as consistent, which is weaker than "
        f"corroborating: consistency means no line of evidence excludes the hypothesis, "
        f"not that each independently supports it."
    )

    conclusion = (
        f"Verdict {score.verdict.value}. {score.reason} "
        f"This conclusion would be overturned by: a tester in the paternal pool sharing "
        f"outside the published range for the path model assumed; a Y-SNP branch "
        f"placement inconsistent with the proposed male line; or a documentary record "
        f"placing the proposed ancestor elsewhere at a dated event. "
        f"Pedigree sexes complete: "
        f"{'yes' if score.sex_completeness['complete'] else 'no, so the simulate backend would mis-state the distribution'}."
    )

    return GPSAssessment(
        hypothesis_id=score.hypothesis_id,
        exhaustive_research={
            "searched": "; ".join(searched[:20]) + (" ..." if len(searched) > 20 else ""),
            "not_searched": "; ".join(not_done[:20]) + (" ..." if len(not_done) > 20 else ""),
            "not_done": len(not_done),
            "not_available": "; ".join(not_available) if not_available else "",
        },
        citation="Every figure in this report carries the provenance field of its source file; every reference table carries its citation and retrieval date.",
        analysis_and_correlation=correlation,
        conflict_resolution=resolution,
        written_conclusion=conclusion,
    )


# --------------------------------------------------------------------------
# Report header and the range-overlap statement
# --------------------------------------------------------------------------


def range_overlap_statement(reference: ReferenceSet) -> str:
    """The range-overlap statement, built from the reference table in use.

    It used to be a sentence of figures written into this module (a second
    cousin at "about 229 cM over about 41 to 592 cM"), which matched no row of
    the table the same report then scored against. Every figure below is read
    from that table, so the statement cannot contradict the scores.
    """
    table = reference.relationships
    anchor = table.get(str(table.source.get("range_overlap_anchor", "2C")))
    mean = anchor.total.mean
    others = [
        row.relationship
        for row in table.rows.values()
        if row.relationship != anchor.relationship and row.total.contains(mean)
    ]
    overlap = (
        f"A match at {mean:g} cM also lies inside the published range of "
        f"{len(others)} other relationship(s) in the same table "
        f"({', '.join(others)})."
        if others
        else f"No other row of the table contains {mean:g} cM."
    )
    return (
        f"No single figure identifies a relationship. In the reference table used here "
        f"({table.source_file.name}) {anchor.relationship} averages {mean:g} cM over a "
        f"published range of {anchor.total.minimum:g} to {anchor.total.maximum:g} cM. "
        f"{overlap} This engine therefore emits ranked hypotheses with probabilities "
        f"and never a single predicted relationship label."
    )


#: What each reference table actually feeds, so a caveat about one of them
#: does not read as a caveat about everything. An unscoped warning is ignored.
AFFECTED_BY = {
    "haplogroup_frequency": (
        "the Y-DNA haplogroup information-content figures only. No autosomal "
        "relationship estimate uses this table."
    ),
    "background_model": (
        "the background sharing floor and the coalescent cross-check only. "
        "Relationship estimates from the survey table do not use it."
    ),
    "relationship_table": "every autosomal relationship estimate in this report.",
    "segment_distribution": "the segment-size banding and the 15 cM sign inversion.",
}


def _verification_caveat(reference: ReferenceSet) -> list[str]:
    """State, at the top of the report, which tables nobody has checked.

    A citation says where a figure is supposed to come from. It is not evidence
    that anyone compared the figure against the source. Because the engine
    refuses general-population fallback on these tables' authority (spec 5.1),
    an unchecked table makes every estimate below provisional, and a reader who
    is about to act on a conclusion needs to know that before they read it,
    not in a footnote.
    """
    unverified = reference.unverified()
    if not unverified:
        return []
    verified = [
        name for name, table in reference.tables().items() if table.verification == "verified"
    ]
    lines = [
        f"> **Some reference data is unverified: "
        f"{', '.join(n for n, _s, _f, _n in unverified)}.**",
        "> These tables carry a citation, but no one has confirmed that their",
        "> numbers match the cited work, so any figure derived from them may be",
        "> wrong by an unknown amount. The caveat is scoped deliberately: it",
        "> applies to what these tables feed, not to the whole report.",
        ">",
    ]
    for name, state, filename, note in unverified:
        lines.append(f"> - `{name}` ({filename}): {state}")
        if not is_missing(note):
            lines.append(f">   {note}")
        affected = AFFECTED_BY.get(name)
        if affected:
            lines.append(f">   Affects: {affected}")
    if verified:
        lines += [
            ">",
            f"> Checked cell by cell against their published sources: "
            f"{', '.join(verified)}. The relationship estimates below rest on these.",
        ]
    lines.append("")
    return lines


def report_header(config, reference: ReferenceSet, annotator: Annotator, seed: int) -> str:
    return "\n".join(
        [
            "# AJ-DNA report",
            "",
            f"Configuration: {config.source_file.name} version {config.str_('version')}. "
            f"Random seed {seed}, recorded in audit.log.",
            "",
            f"Reference table: {reference.relationships.citation}",
            f"Checksum: {reference.relationships.checksum[:16]}",
            "",
            *_verification_caveat(reference),
            annotator.mode_banner(),
            "",
            "## Methods this engine refuses",
            "",
            "```",
            all_refusals(config),
            "```",
            "",
            "## Relationship ranges overlap",
            "",
            range_overlap_statement(reference),
            "",
        ]
    )


def write_report(
    out_dir: Path,
    header: str,
    gps: Sequence[GPSAssessment],
    scores: Sequence[HypothesisScore],
    discriminators: Sequence[str],
) -> Path:
    probs = probabilities(scores)
    lines = [header, "## Ranked hypotheses", "",
             "| Rank | Hypothesis | Likelihood | Probability | Verdict | Unresolved conflicts |",
             "| --- | --- | --- | --- | --- | --- |"]
    for index, score in enumerate(scores, start=1):
        lines.append(
            f"| {index} | {score.hypothesis_id} | {render(score.likelihood, places=6)} | "
            f"{render(probs.get(score.hypothesis_id), places=4)} | {score.verdict.value} | "
            f"{len(score.conflicts)} |"
        )
    lines += [
        "",
        "Probabilities are relative to the hypotheses supplied, not to every pedigree "
        "position that exists. The figure is each likelihood divided by the sum of the "
        "likelihoods in this table: a normalised score built from penalised tail areas, "
        "not a posterior probability, and it must not be quoted as the chance that a "
        "hypothesis is true. The asymmetric penalty (docs/asymmetry.md) scores an "
        "observation just under a relationship's mean well below one just over it, so "
        "the ranking leans toward the more distant of two neighbouring relationships; "
        "the verdict is decided separately, on the unpenalised tails.",
        "",
        "## Non-genetic discriminators used",
        "",
    ]
    lines += [f"- {d}" for d in discriminators] if discriminators else [
        "- None. No age, place or documented event was used to separate these hypotheses."
    ]
    lines += ["", "## Genealogical Proof Standard assessment", ""]
    if gps:
        lines += [item.as_markdown() for item in gps]
    else:
        # An empty heading would read as "assessed, nothing to say". Spec 8.2
        # requires the five-element assessment, so its absence is stated.
        lines += [
            "NOT DONE. The five-element assessment required by spec 8.2 was suppressed "
            "with --no-gps. This is not a finding that the standard is met, nor that it "
            "is unmet: the assessment was not carried out."
        ]

    path = out_dir / "report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
