"""Source-file parsers with header-signature auto-detection (spec section 4.1).

Each parser returns ``(matches, identities, segments_by_match)`` or, for the
Y-DNA formats, their own record types. Identity metadata is returned alongside
the genetic data but in a separate structure, so that nothing downstream has to
remember to drop it (spec 1.2).
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable

from .csvsafe import header_tokens, normalise_header, parse_fixed_tail, sniff_delimiter
from .missing import Missing, Reason, parse_optional_float, parse_optional_int
from .types import (
    BigYMatch,
    IdentityRecord,
    Individual,
    Match,
    Platform,
    PrivateVariant,
    Provenance,
    Segment,
    Sex,
    YSTRMatch,
)


class FormatError(ValueError):
    pass


class UnknownFormat(FormatError):
    pass


@dataclass(frozen=True)
class ParseResult:
    matches: tuple[Match, ...] = ()
    identities: tuple[IdentityRecord, ...] = ()
    ystr: tuple[YSTRMatch, ...] = ()
    bigy: tuple[BigYMatch, ...] = ()
    individuals: tuple[Individual, ...] = ()
    fmt: str = ""
    source_file: Path | None = None
    notes: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# Format signatures
# --------------------------------------------------------------------------

SIGNATURES: dict[str, dict[str, Any]] = {
    "gedmatch_one_to_many": {
        "required": {"kit", "totalcm"},
        "any": {"largestseg", "largestcm", "largest"},
        "platform": Platform.GEDMATCH_UPLOAD,
        "level": "match",
    },
    "gedmatch_one_to_one": {
        "required": {"chr", "cm"},
        "any": {"b37start", "start", "startlocation"},
        "platform": Platform.GEDMATCH_UPLOAD,
        "level": "segment",
    },
    "ancestry_match_export": {
        "required": {"shareddnacm"},
        "any": {"unweightedshareddnacm", "unweightedshareddna", "parentside"},
        "platform": Platform.ANCESTRY,
        "level": "match",
    },
    "myheritage_export": {
        "required": {"shareddnacm", "largestsegmentcm"},
        "any": set(),
        "platform": Platform.MYHERITAGE,
        "level": "match",
    },
    "ftdna_family_finder": {
        "required": {"sharedcm", "longestblock"},
        "any": {"xmatch", "xsharedcm", "matchdate"},
        "platform": Platform.FTDNA,
        "level": "match",
    },
    "ftdna_chromosome_browser": {
        "required": {"chromosome", "centimorgans"},
        "any": {"startlocation", "matchingsnps"},
        "platform": Platform.FTDNA,
        "level": "segment",
    },
    # MyHeritage's chromosome browser uses the same column names as FTDNA's and would
    # otherwise be detected as FTDNA, silently mislabelling the platform and defeating the
    # spec 4.3 rule that platform totals are never pooled. The RSID columns are MyHeritage's
    # alone, so they are required here to break the tie.
    "myheritage_chromosome_browser": {
        "required": {"chromosome", "centimorgans", "startrsid"},
        "any": {"endrsid", "startlocation", "endlocation", "snps"},
        "platform": Platform.MYHERITAGE,
        "level": "segment",
    },
    "ftdna_advanced_matching": {
        "required": {"gd12"},
        "any": {"gd25", "gd37", "gd67", "gd111"},
        "platform": Platform.FTDNA,
        "level": "ystr",
    },
    "bigy_match_list": {
        "required": {"sharedvariants"},
        "any": {"nonmatchingvariants", "terminalhaplogroup", "matchhaplogroup"},
        "platform": Platform.FTDNA,
        "level": "bigy",
    },
    # FTDNA's own Big Y match export, as the website hands it over. It carries
    # no shared-variant count at all -- only the SNPs a match differs on -- so
    # the signature above could never match it and a real 60-match file was
    # skipped as unrecognised. Kept separate rather than loosening that one.
    "bigy_match_list_ftdna": {
        "required": {"haplogroup", "nonmatchingknownsnps"},
        "any": {"bigystrdifference", "paternalancestor", "y111geneticdistance"},
        "platform": Platform.FTDNA,
        "level": "bigy",
    },
    "ftdna_ystr_panel": {
        # The subject's OWN haplotype, markers as columns and one value row.
        # A null marker is exported as "-": that is a failed read, not a zero
        # repeat count, and the two must never be conflated.
        "required": {"dys393", "dys390", "dys19", "dys391"},
        "any": {"dys385", "dys389i", "dys389ii", "dys392", "dys426", "dys388"},
        "platform": Platform.FTDNA,
        "level": "subject",
    },
    "ftdna_snp_results": {
        # The subject's own SNP calls. FTDNA exports DERIVED calls only, so a
        # SNP's absence means "not positive", never "negative": the engine must
        # not read an absence as counter-evidence.
        "required": {"snpname", "testresults"},
        "any": {"testtype"},
        "platform": Platform.FTDNA,
        "level": "subject",
    },
    "bigy_private_variants": {
        # The subject's own un-named terminal variants, not a match list.
        "required": {"position", "ancestral", "derived"},
        "any": set(),
        "platform": Platform.FTDNA,
        "level": "subject",
    },
}


def detect_format(path: Path) -> str:
    """Identify a source file by header signature, or by GEDCOM structure."""
    if path.suffix.lower() in (".ged", ".gedcom"):
        return "gedcom"
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        head = fh.read(512)
    if "0 HEAD" in head and "GEDC" in head:
        return "gedcom"

    tokens = set(header_tokens(path, sniff_delimiter(path)))
    best: tuple[int, str] | None = None
    for name, sig in SIGNATURES.items():
        if not sig["required"] <= tokens:
            continue
        score = len(sig["required"]) + len(sig["any"] & tokens)
        if best is None or score > best[0]:
            best = (score, name)
    if best is None:
        raise UnknownFormat(
            f"{path.name}: no header signature matched. Headers seen: "
            f"{sorted(tokens)}. Add a signature rather than guessing a layout."
        )
    return best[1]


def _provenance(path: Path, platform: Platform, method: str, notes: str | None = None) -> Provenance:
    return Provenance(
        source_file=path,
        read_date=date.today(),
        platform=platform,
        parse_method=method,
        notes=notes,
    )


def _col(row: dict[str, str], *names: str) -> str | None:
    for name in names:
        if name in row and row[name] is not None:
            return row[name]
    return None


def _normalised_rows(path: Path) -> list[dict[str, str]]:
    delimiter = sniff_delimiter(path)
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh, delimiter=delimiter)
        rows = list(reader)
    if not rows:
        return []
    header = [normalise_header(h) for h in rows[0]]
    out = []
    for raw in rows[1:]:
        if not any(cell.strip() for cell in raw):
            continue
        out.append({header[i]: raw[i].strip() for i in range(min(len(header), len(raw)))})
    return out


# --------------------------------------------------------------------------
# Match-level parsers
# --------------------------------------------------------------------------


def parse_gedmatch_one_to_many(path: Path, kit_id: str, config) -> ParseResult:
    """GEDmatch one-to-many. Name may contain commas; parsed right-to-left."""
    trailing = config.int_("ingest.fixed_tail_columns.gedmatch_one_to_many")
    tokens = header_tokens(path)
    matches: list[Match] = []
    identities: list[IdentityRecord] = []
    rejoined = 0
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        lines = [ln for ln in fh if ln.strip()]
    for line in lines[1:]:
        row = parse_fixed_tail(line, leading=1, trailing=trailing)
        rejoined += 1 if row.rejoined else 0
        match_id = row.leading[0]
        # Tail layout: email, largest_seg, total_cm, gen, overlap, date, source
        largest = parse_optional_float(row.trailing[1])
        total = parse_optional_float(row.trailing[2])
        if isinstance(total, Missing):
            raise FormatError(f"{path.name}: total cM is {total.reason.value} for kit {match_id}")
        matches.append(
            Match(
                match_id=match_id,
                kit_id=kit_id,
                total_cm=float(total),
                platform=Platform.GEDMATCH_UPLOAD,
                provenance=_provenance(
                    path,
                    Platform.GEDMATCH_UPLOAD,
                    "gedmatch_one_to_many;right_to_left_tail",
                    notes=f"source column: {row.trailing[6]}",
                ),
                total_cm_unweighted=Missing(
                    Reason.PLATFORM_LACKS_FIELD, detail="GEDmatch does not publish an unweighted total"
                ),
                segment_count=Missing(
                    Reason.PLATFORM_LACKS_FIELD, detail="one-to-many carries no segment count"
                ),
                longest_segment_cm=largest,
                x_cm=Missing(Reason.PLATFORM_LACKS_FIELD, detail="not in one-to-many"),
                stated_relationship=parse_optional_float(row.trailing[3]),
            )
        )
        identities.append(IdentityRecord(match_id=match_id, display_name=row.middle))
    return ParseResult(
        matches=tuple(matches),
        identities=tuple(identities),
        fmt="gedmatch_one_to_many",
        source_file=path,
        notes=(f"{rejoined} row(s) had a delimiter inside the name field and were rejoined",),
    )


def _simple_match_parser(
    fmt: str,
    platform: Platform,
    total_keys: tuple[str, ...],
    longest_keys: tuple[str, ...],
    count_keys: tuple[str, ...],
    name_keys: tuple[str, ...],
    unweighted_keys: tuple[str, ...] = (),
    x_keys: tuple[str, ...] = (),
    relationship_keys: tuple[str, ...] = (),
    parent_side_keys: tuple[str, ...] = (),
) -> Callable[[Path, str, Any], ParseResult]:
    def parser(path: Path, kit_id: str, config) -> ParseResult:
        matches: list[Match] = []
        identities: list[IdentityRecord] = []
        for index, row in enumerate(_normalised_rows(path)):
            total = parse_optional_float(_col(row, *total_keys))
            if isinstance(total, Missing):
                raise FormatError(
                    f"{path.name} row {index + 2}: shared total is {total.reason.value}"
                )
            name = _col(row, *name_keys) or ""
            match_id = _col(row, "matchid", "kit", "kitid") or f"{fmt}:{index + 1:05d}"
            matches.append(
                Match(
                    match_id=match_id,
                    kit_id=kit_id,
                    total_cm=float(total),
                    platform=platform,
                    provenance=_provenance(path, platform, fmt),
                    total_cm_unweighted=(
                        parse_optional_float(_col(row, *unweighted_keys))
                        if unweighted_keys
                        else Missing(
                            Reason.PLATFORM_LACKS_FIELD,
                            detail=f"{platform.value} publishes no unweighted total",
                        )
                    ),
                    segment_count=parse_optional_int(_col(row, *count_keys)),
                    longest_segment_cm=parse_optional_float(_col(row, *longest_keys)),
                    x_cm=(
                        parse_optional_float(_col(row, *x_keys))
                        if x_keys
                        else Missing(
                            Reason.PLATFORM_LACKS_FIELD,
                            detail=f"{platform.value} export carries no X total",
                        )
                    ),
                    stated_relationship=(
                        _col(row, *relationship_keys)
                        if relationship_keys and _col(row, *relationship_keys)
                        else Missing(Reason.NOT_SUPPLIED, detail="no stated relationship")
                    ),
                    reported_parent_side=(
                        _col(row, *parent_side_keys)
                        if parent_side_keys and _col(row, *parent_side_keys)
                        else Missing(
                            Reason.PLATFORM_LACKS_FIELD
                            if not parent_side_keys
                            else Reason.NOT_SUPPLIED,
                            detail=(
                                f"{platform.value} publishes no parent-side column"
                                if not parent_side_keys
                                else "parent side column present but empty for this row"
                            ),
                        )
                    ),
                )
            )
            identities.append(IdentityRecord(match_id=match_id, display_name=name))
        return ParseResult(
            matches=tuple(matches),
            identities=tuple(identities),
            fmt=fmt,
            source_file=path,
        )

    return parser


parse_ancestry_match_export = _simple_match_parser(
    "ancestry_match_export",
    Platform.ANCESTRY,
    total_keys=("shareddnacm", "shareddna"),
    longest_keys=("longestsegmentcm", "longestsegment"),
    count_keys=("sharedsegments", "segments"),
    name_keys=("matchname", "name"),
    unweighted_keys=("unweightedshareddnacm", "unweightedshareddna"),
    relationship_keys=("predictedrelationship", "relationship"),
    # SideView. Ancestry assigns each match to a parent from genetics alone,
    # which is the same determination stage 2 makes; spec 11 says wrap it.
    parent_side_keys=("parentside", "parent", "side", "sideview"),
)

parse_myheritage_export = _simple_match_parser(
    "myheritage_export",
    Platform.MYHERITAGE,
    total_keys=("shareddnacm", "shareddna"),
    longest_keys=("largestsegmentcm", "largestsegment"),
    count_keys=("sharedsegments", "segments"),
    name_keys=("name", "matchname"),
    relationship_keys=("estimatedrelationship", "relationship"),
)

parse_ftdna_family_finder = _simple_match_parser(
    "ftdna_family_finder",
    Platform.FTDNA,
    total_keys=("sharedcm", "shareddnacm"),
    longest_keys=("longestblock", "longestsegmentcm"),
    count_keys=("sharedsegments", "segments", "matchingsegments"),
    name_keys=("fullname", "name", "matchname"),
    x_keys=("xmatch", "xsharedcm", "xcm"),
    relationship_keys=("relationshiprange", "linkedrelationship"),
)


# --------------------------------------------------------------------------
# Segment-level parsers
# --------------------------------------------------------------------------


def _segment_parser(fmt: str, platform: Platform) -> Callable[[Path, str, Any], dict[str, list[Segment]]]:
    def parser(path: Path, kit_id: str, config) -> dict[str, list[Segment]]:
        out: dict[str, list[Segment]] = {}
        for index, row in enumerate(_normalised_rows(path)):
            match_id = _col(row, "matchname", "name", "kit", "matchid") or kit_id
            chrom_raw = (_col(row, "chr", "chromosome") or "").strip()
            chrom = 23 if chrom_raw.upper() == "X" else int(float(chrom_raw))
            start = parse_optional_int(_col(row, "b37start", "start", "startlocation"))
            end = parse_optional_int(_col(row, "b37end", "end", "endlocation"))
            cm = parse_optional_float(_col(row, "cm", "centimorgans"))
            if isinstance(start, Missing) or isinstance(end, Missing) or isinstance(cm, Missing):
                raise FormatError(
                    f"{path.name} row {index + 2}: a segment needs chromosome, start, end and cM"
                )
            out.setdefault(match_id, []).append(
                Segment(
                    chromosome=chrom,
                    start_bp=int(start),
                    end_bp=int(end),
                    cm=float(cm),
                    snp_count=parse_optional_int(_col(row, "snps", "matchingsnps", "snpcount")),
                    is_fir=(_col(row, "fir", "fullyidentical") or "").strip().lower()
                    in ("true", "yes", "1", "fir"),
                    fir_reported=_col(row, "fir", "fullyidentical") is not None,
                )
            )
        return out

    return parser


parse_gedmatch_one_to_one = _segment_parser("gedmatch_one_to_one", Platform.GEDMATCH_UPLOAD)
parse_ftdna_chromosome_browser = _segment_parser("ftdna_chromosome_browser", Platform.FTDNA)
parse_myheritage_chromosome_browser = _segment_parser(
    "myheritage_chromosome_browser", Platform.MYHERITAGE
)


# --------------------------------------------------------------------------
# Y-DNA parsers
# --------------------------------------------------------------------------

MARKER_LEVELS: tuple[int, ...] = (12, 25, 37, 67, 111)


def parse_ftdna_advanced_matching(path: Path, kit_id: str, config) -> ParseResult:
    """Y-STR genetic distance by marker level.

    ``x`` means tested but outside the vendor threshold at that level; ``-``
    means not tested at that level. The two are different facts and are kept
    apart as OUTSIDE_THRESHOLD and NOT_TESTED (spec 7.1).
    """
    out: list[YSTRMatch] = []
    identities: list[IdentityRecord] = []
    for index, row in enumerate(_normalised_rows(path)):
        match_id = _col(row, "matchid", "kit", "kitnumber") or f"Y{index + 1:04d}"
        distances: dict[int, int | Missing] = {}
        for level in MARKER_LEVELS:
            raw = (_col(row, f"gd{level}", f"gd{level}markers") or "").strip()
            if raw == "" or raw == "-":
                distances[level] = Missing(Reason.NOT_TESTED, detail=f"{level} markers")
            elif raw.lower() == "x":
                distances[level] = Missing(
                    Reason.OUTSIDE_THRESHOLD, detail=f"tested at {level}, outside threshold"
                )
            else:
                distances[level] = int(float(raw))
        out.append(
            YSTRMatch(
                match_id=match_id,
                distances=distances,
                terminal_haplogroup=(
                    _col(row, "terminalhaplogroup", "haplogroup")
                    or Missing(Reason.NOT_TESTED, detail="no SNP result")
                ),
                provenance=_provenance(path, Platform.FTDNA, "ftdna_advanced_matching"),
            )
        )
        identities.append(
            IdentityRecord(
                match_id=match_id,
                display_name=_col(row, "name", "fullname") or "",
                surnames=tuple(
                    s.strip()
                    for s in (_col(row, "ancestralsurnames", "surnames") or "").split(",")
                    if s.strip()
                ),
            )
        )
    return ParseResult(
        ystr=tuple(out), identities=tuple(identities), fmt="ftdna_advanced_matching", source_file=path
    )


def parse_bigy_match_list(path: Path, kit_id: str, config) -> ParseResult:
    out: list[BigYMatch] = []
    identities: list[IdentityRecord] = []
    for index, row in enumerate(_normalised_rows(path)):
        match_id = _col(row, "matchid", "kit", "kitnumber") or f"BY{index + 1:04d}"
        out.append(
            BigYMatch(
                match_id=match_id,
                shared_variants=parse_optional_int(_col(row, "sharedvariants")),
                non_matching_variants=parse_optional_int(_col(row, "nonmatchingvariants")),
                terminal_haplogroup=(
                    _col(row, "terminalhaplogroup", "matchhaplogroup", "haplogroup")
                    or Missing(Reason.NOT_RESOLVED, detail="no terminal haplogroup in export")
                ),
                provenance=_provenance(path, Platform.FTDNA, "bigy_match_list"),
            )
        )
        identities.append(
            IdentityRecord(
                match_id=match_id,
                display_name=_col(row, "name", "fullname") or "",
                surnames=tuple(
                    s.strip()
                    for s in (_col(row, "ancestralsurnames", "surnames") or "").split(",")
                    if s.strip()
                ),
            )
        )
    return ParseResult(
        bigy=tuple(out), identities=tuple(identities), fmt="bigy_match_list", source_file=path
    )


def parse_bigy_match_list_ftdna(path: Path, kit_id: str, config) -> ParseResult:
    """FTDNA's Big Y match export.

    Two differences from the generic layout. There is no shared-variant count,
    so it stays Missing rather than being inferred. And ``Non_Matching_Known_SNPs``
    is a LIST of SNP names, not a number: the count is derived by splitting it.
    "X" in that column means no named differences.

    The subject's own private variants appear at the end of every match's list,
    because a variant unique to him differs from everyone. They inflate each
    count by the same constant and are subtracted at the ydna stage, where the
    private-variant file is in scope; the note below records that.
    """
    out: list[BigYMatch] = []
    identities: list[IdentityRecord] = []
    for index, row in enumerate(_normalised_rows(path)):
        name = _col(row, "fullname", "name") or ""
        match_id = _col(row, "matchid", "kit", "kitnumber") or f"BY{index + 1:04d}"
        raw = (_col(row, "nonmatchingknownsnps") or "").strip()
        if not raw or raw.upper() == "X":
            # "X" is FTDNA for not available, NOT for zero. The same export
            # writes "X" in Y111_Genetic_Distance for a man who has no Y111
            # test, and the one row carrying it here also reports a STR
            # difference of 9 of 629 -- nobody's idea of an identical match.
            # Reading it as 0 made that man the closest match in the set at a
            # TMRCA of 0 years, which is a fabricated number, not a cautious
            # one (spec 3.3).
            non_matching: int | Missing = Missing(
                Reason.NOT_SUPPLIED,
                detail=(
                    "FTDNA wrote 'X' for the non-matching SNP list, which means "
                    "not available, not zero"
                ),
            )
        else:
            non_matching = len([s for s in raw.split(",") if s.strip()])
        out.append(
            BigYMatch(
                match_id=match_id,
                shared_variants=Missing(
                    Reason.PLATFORM_LACKS_FIELD,
                    detail="FTDNA's Big Y match export carries no shared-variant count",
                ),
                non_matching_variants=non_matching,
                terminal_haplogroup=(
                    _col(row, "haplogroup", "terminalhaplogroup")
                    or Missing(Reason.NOT_RESOLVED, detail="no haplogroup in export")
                ),
                provenance=_provenance(path, Platform.FTDNA, "bigy_match_list_ftdna"),
            )
        )
        identities.append(
            IdentityRecord(
                match_id=match_id,
                display_name=name,
                surnames=tuple(
                    s.strip()
                    for s in (_col(row, "paternalancestor") or "").split(",")
                    if s.strip()
                ),
            )
        )
    return ParseResult(
        bigy=tuple(out),
        identities=tuple(identities),
        fmt="bigy_match_list_ftdna",
        source_file=path,
        notes=(
            "non-matching counts are raw: the subject's own private variants "
            "appear in every match's list and are not subtracted here",
        ),
    )


MATCH_PARSERS: dict[str, Callable[[Path, str, Any], ParseResult]] = {
    "gedmatch_one_to_many": parse_gedmatch_one_to_many,
    "ancestry_match_export": parse_ancestry_match_export,
    "myheritage_export": parse_myheritage_export,
    "ftdna_family_finder": parse_ftdna_family_finder,
    "ftdna_advanced_matching": parse_ftdna_advanced_matching,
    "bigy_match_list": parse_bigy_match_list,
    "bigy_match_list_ftdna": parse_bigy_match_list_ftdna,
}

SEGMENT_PARSERS: dict[str, Callable[[Path, str, Any], dict[str, list[Segment]]]] = {
    "gedmatch_one_to_one": parse_gedmatch_one_to_one,
    "ftdna_chromosome_browser": parse_ftdna_chromosome_browser,
    "myheritage_chromosome_browser": parse_myheritage_chromosome_browser,
}

#: Files that describe the subject rather than a relationship. They produce no
#: match and must not be mistaken for one: a private-variant list looks like Y
#: data but says nothing about who anyone is related to.
SUBJECT_PARSERS: dict[str, str] = {
    "bigy_private_variants": "private_variants",
    "ftdna_snp_results": "snp_calls",
    "ftdna_ystr_panel": "ystr_panel",
}


def parse_bigy_private_variants(
    path: Path, *, kit_id: str
) -> tuple[tuple[PrivateVariant, ...], Provenance]:
    """Read the subject's own unnamed terminal Y variants.

    This is not a match list: it describes one man, so it carries no shared or
    non-matching variant counts and cannot place him against anyone. What it
    supports is a branch-age reading, and only a weak one (see ydna.py).
    """
    provenance = _provenance(
        path, Platform.FTDNA, "bigy_private_variants", notes=f"subject kit {kit_id}"
    )
    variants: list[PrivateVariant] = []
    for row in _normalised_rows(path):
        pos = (_col(row, "position") or "").strip()
        if not pos:
            continue  # a trailing blank line is not a variant
        variants.append(
            PrivateVariant(
                position=int(pos),
                ancestral=(_col(row, "ancestral") or "").strip(),
                derived=(_col(row, "derived") or "").strip(),
            )
        )
    return tuple(variants), provenance


def parse_ftdna_snp_results(
    path: Path, *, kit_id: str
) -> tuple[dict[str, str], Provenance]:
    """Read the subject's own Y-SNP calls.

    Returns SNP name -> result as stated. FTDNA exports only derived calls, so
    callers must treat a missing SNP as absence of a positive call, with a
    reason, and never as a negative. Nothing here infers a tree position: spec 7
    forbids a hard-coded branch-to-clade mapping, so placement is left to the
    Y-DNA stage, which reads it off the subject's matches.
    """
    provenance = _provenance(
        path, Platform.FTDNA, "ftdna_snp_results", notes=f"subject kit {kit_id}"
    )
    calls: dict[str, str] = {}
    for row in _normalised_rows(path):
        name = (_col(row, "snpname") or "").strip()
        if not name:
            continue
        calls[name] = (_col(row, "testresults") or "").strip()
    return calls, provenance


def parse_ftdna_ystr_panel(
    path: Path, *, kit_id: str
) -> tuple[dict[str, tuple[int, ...] | Missing], Provenance]:
    """Read the subject's own Y-STR haplotype from a wide one-row export.

    Markers are columns and there is a single value row, so this is the one
    format the engine reads across rather than down. Values come in three
    shapes and the difference matters:

      "13"           a single repeat count
      "15-15-17-17"  a multi-copy marker: several values at one locus
      "-"            a NULL marker: the assay failed or the region is deleted

    A null is recorded as Missing, never as 0. A zero would be a real repeat
    count and would corrupt any genetic distance computed from it, so the
    distinction is enforced rather than left to a convention.
    """
    provenance = _provenance(
        path, Platform.FTDNA, "ftdna_ystr_panel", notes=f"subject kit {kit_id}"
    )
    delimiter = sniff_delimiter(path)
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh, delimiter=delimiter))
    if len(rows) < 2:
        raise FormatError(f"{path.name}: a Y-STR panel needs a header row and a value row")

    markers: dict[str, tuple[int, ...] | Missing] = {}
    for name, raw in zip(rows[0], rows[1]):
        name = name.strip()
        value = (raw or "").strip()
        if not name:
            continue
        if value in ("", "-"):
            markers[name] = Missing(Reason.NOT_SUPPLIED, "null marker: no repeat count read")
            continue
        try:
            markers[name] = tuple(int(part) for part in value.split("-"))
        except ValueError:
            markers[name] = Missing(Reason.UNPARSEABLE, f"unreadable repeat value {value!r}")
    return markers, provenance


def load_cross_matches(path) -> list["CrossMatch"]:
    """Read match-to-match segments: the third leg of every triangle.

    Columns: Match A, Match B, Chromosome, Start, End, cM. Neither party is the
    subject. Without these the engine can group matches that co-locate on the
    subject's own segments, but it cannot tell a triangulation from two people
    sitting on opposite parental copies.
    """
    from pathlib import Path

    from .types import CrossMatch, Segment

    path = Path(path)
    out: list[CrossMatch] = []
    for index, row in enumerate(_normalised_rows(path)):
        a = _col(row, "matcha", "a", "kit1", "person1")
        b = _col(row, "matchb", "b", "kit2", "person2")
        chrom = _col(row, "chromosome", "chr")
        start = _col(row, "start", "b37start", "startlocation")
        end = _col(row, "end", "b37end", "endlocation")
        cm = _col(row, "cm", "centimorgans")
        if not all((a, b, chrom, start, end, cm)):
            raise FormatError(
                f"{path.name} row {index + 2}: a cross-match needs two match ids, "
                f"chromosome, start, end and cM"
            )
        out.append(
            CrossMatch(
                match_a=str(a),
                match_b=str(b),
                segment=Segment(
                    chromosome=23 if str(chrom).strip().upper() == "X" else int(chrom),
                    start_bp=int(float(start)),
                    end_bp=int(float(end)),
                    cm=float(cm),
                ),
            )
        )
    return out
