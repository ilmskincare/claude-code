"""Stage 1, ingest (spec section 4.1).

Auto-detects each source file by header signature, parses it, attaches
segment-level data to the match-level records, and runs the ingest assertions.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Iterable, Sequence

from .audit import AuditLog
from .conflicts import Category, ConflictRegister
from .missing import Missing, Reason, is_missing
from .parsers import (
    MATCH_PARSERS,
    SEGMENT_PARSERS,
    SUBJECT_PARSERS,
    parse_bigy_private_variants,
    parse_ftdna_snp_results,
    parse_ftdna_ystr_panel,
    UnknownFormat,
    detect_format,
)
from .store import Dataset
from .types import IdentityRecord, Match, Segment


class FilePairingError(RuntimeError):
    """Raised when a subject's own kits do not self-match (spec 4.1)."""


class IngestError(RuntimeError):
    """Raised when the input directory gives the pipeline nothing to work on."""


def ingest_directory(
    in_dir: Path,
    config,
    audit: AuditLog,
    *,
    kit_id: str = "SUBJECT",
    subject_kit_ids: Sequence[str] = (),
    register: ConflictRegister | None = None,
) -> Dataset:
    dataset = Dataset()
    segment_maps: list[dict[str, list[Segment]]] = []
    if not in_dir.is_dir():
        raise IngestError(f"input directory {in_dir} does not exist or is not a directory")
    files = sorted(p for p in in_dir.iterdir() if p.is_file())
    recognised = 0

    for path in files:
        try:
            fmt = detect_format(path)
        except UnknownFormat as exc:
            audit.record("ingest_skip", file=path.name, reason=str(exc))
            continue
        recognised += 1
        audit.record("ingest_file", file=path.name, format=fmt)
        if fmt in MATCH_PARSERS:
            result = MATCH_PARSERS[fmt](path, kit_id, config)
            dataset.matches.extend(result.matches)
            dataset.ystr.extend(result.ystr)
            dataset.bigy.extend(result.bigy)
            for identity in result.identities:
                dataset.identities.setdefault(identity.match_id, identity)
            for note in result.notes:
                audit.record("ingest_note", file=path.name, note=note)
        elif fmt in SEGMENT_PARSERS:
            segment_maps.append(SEGMENT_PARSERS[fmt](path, kit_id, config))
        elif fmt == "ftdna_ystr_panel":
            markers, provenance = parse_ftdna_ystr_panel(path, kit_id=kit_id)
            null = [k for k, v in markers.items() if isinstance(v, Missing)]
            dataset.meta.setdefault("subject", {})["ystr_panel"] = {
                "markers": len(markers),
                "null_markers": null,
                "values": {
                    k: list(v) for k, v in markers.items() if not isinstance(v, Missing)
                },
                "source_file": provenance.source_file.name,
                "kit_id": kit_id,
            }
            audit.record(
                "subject_ystr_panel", file=path.name, markers=len(markers), null=len(null)
            )
        elif fmt == "ftdna_snp_results":
            calls, provenance = parse_ftdna_snp_results(path, kit_id=kit_id)
            positive = sorted(k for k, v in calls.items() if v.lower() == "positive")
            dataset.meta.setdefault("subject", {})["snp_calls"] = {
                "called": len(calls),
                "positive": positive,
                # Absence is not a negative: FTDNA exports derived calls only.
                "absence_means": "NOT_POSITIVE",
                "source_file": provenance.source_file.name,
                "kit_id": kit_id,
            }
            audit.record(
                "subject_snp_calls", file=path.name, called=len(calls), positive=len(positive)
            )
        elif fmt in SUBJECT_PARSERS:
            variants, provenance = parse_bigy_private_variants(path, kit_id=kit_id)
            dataset.meta.setdefault("subject", {})[SUBJECT_PARSERS[fmt]] = {
                "count": len(variants),
                "variants": [
                    {"position": v.position, "ancestral": v.ancestral, "derived": v.derived}
                    for v in variants
                ],
                "source_file": provenance.source_file.name,
                "kit_id": kit_id,
            }
            audit.record(
                "subject_private_variants", file=path.name, count=len(variants), kit=kit_id
            )
        elif fmt == "gedcom":
            dataset.meta.setdefault("gedcom_files", []).append(str(path))
        else:  # pragma: no cover - SIGNATURES and parsers are kept in step
            raise UnknownFormat(f"{fmt} has a signature but no parser")

    if recognised == 0:
        # Every later stage would otherwise run to completion on nothing and exit 0.
        message = (
            f"no file in {in_dir} was recognised ({len(files)} seen). Nothing was "
            f"ingested, so there is nothing to phase, filter or score. See the "
            f"ingest_skip entries in the audit log for the headers each file carried."
        )
        audit.record("ingest_assertion", name="files_recognised", status="FAILED", detail=message)
        raise IngestError(message)

    dataset.matches = _drop_repeated_ids(dataset.matches, audit, register)
    dataset.matches = list(
        _attach_segments(dataset.matches, segment_maps, audit, config, register)
    )
    dataset.meta["ingest"] = {
        "files_seen": len(files),
        "files_recognised": recognised,
        "matches": len(dataset.matches),
        "ystr": len(dataset.ystr),
        "bigy": len(dataset.bigy),
    }

    assert_self_match(
        dataset, subject_kit_ids, config, audit, kit_id=kit_id, register=register
    )
    _remove_subject_rows(dataset, subject_kit_ids, kit_id, audit)
    dataset.meta["ingest"]["matches"] = len(dataset.matches)
    if not dataset.matches and not dataset.ystr and not dataset.bigy:
        audit.record(
            "ingest_warning",
            name="no_records",
            detail=(
                f"{recognised} file(s) recognised but they hold no match, Y-STR or Big Y "
                f"row (header-only files?)"
            ),
        )
    audit.stage("ingest", inputs=str(in_dir), outputs=dataset.meta["ingest"])
    return dataset


def _drop_repeated_ids(
    matches: Sequence[Match], audit: AuditLog, register: ConflictRegister | None
) -> list[Match]:
    """One row per match id per platform; a repeat is a conflict, not a second match.

    Every later stage keys on the match id, so two rows with one id are one
    match with two contradictory sets of figures, and whichever happened to be
    read last was the one scored. The first row is kept, the repeat is set
    aside, and the contradiction is registered against that match so no
    hypothesis naming it can read CONSISTENT until it is resolved.
    """
    seen: dict[tuple[str, str], Match] = {}
    out: list[Match] = []
    for match in matches:
        key = (match.platform.value, match.match_id)
        first = seen.get(key)
        if first is None:
            seen[key] = match
            out.append(match)
            continue
        detail = (
            f"match id {match.match_id} appears more than once on {match.platform.value}: "
            f"{first.total_cm:g} cM kept (first row read), {match.total_cm:g} cM set aside. "
            f"Remove the stale row or correct the id."
        )
        audit.record(
            "ingest_duplicate_match_id",
            match_id=match.match_id,
            platform=match.platform.value,
            kept_total_cm=first.total_cm,
            set_aside_total_cm=match.total_cm,
        )
        if register is not None:
            register.add(Category.DUPLICATE_MATCH, match.match_id, detail, stage="ingest")
    return out


def _remove_subject_rows(
    dataset: Dataset, subject_kit_ids: Sequence[str], kit_id: str | None, audit: AuditLog
) -> None:
    """Take the subject's own rows out of the match set once they have been checked.

    A subject's second kit matches him at a parent/child-equivalent value. It
    passed the self-match assertion because it IS him; left in the match set it
    was phased, banded RELIABLE and written to the paternal pool as his closest
    paternal relative. The same goes for a kit's own row in its own list.
    """
    own = set(subject_kit_ids)
    if kit_id is not None:
        own.add(kit_id)
    removed = [m for m in dataset.matches if m.match_id in own]
    if not removed:
        return
    dataset.matches = [m for m in dataset.matches if m.match_id not in own]
    for match in removed:
        audit.rejection(
            match.match_id,
            reason=(
                f"the subject's own kit ({match.total_cm:g} cM self-match); checked by the "
                f"self-match assertion and removed from the match set"
            ),
            path_model="not scored; a person is not their own relative",
            stage="ingest",
        )
    dataset.meta.setdefault("ingest", {})["subject_rows_removed"] = [m.match_id for m in removed]


def _attach_segments(
    matches: Iterable[Match],
    segment_maps: Sequence[dict[str, list[Segment]]],
    audit: AuditLog,
    config=None,
    register: ConflictRegister | None = None,
) -> list[Match]:
    merged: dict[str, list[Segment]] = {}
    for mapping in segment_maps:
        for match_id, segs in mapping.items():
            merged.setdefault(match_id, []).extend(segs)
    out: list[Match] = []
    for match in matches:
        segs = merged.pop(match.match_id, None)
        if segs is None:
            out.append(match)
            continue
        complete = config.bool_("ingest.segment_files_are_complete") if config else False
        ordered = tuple(sorted(segs, key=lambda s: (s.chromosome, s.start_bp)))
        x_total = sum(s.cm for s in ordered if s.is_x)
        _check_longest_agrees(match, ordered, config, register, audit)
        out.append(
            replace(
                match,
                segments=ordered,
                # Spec 3.3: these were DERIVED from whatever segment rows happened to
                # be in the file. A one-to-one comparison or a partial browser export
                # lists some chromosomes, not all - so the count became a count of the
                # file, and x_cm became a fabricated 0.0 whenever the export simply had
                # no X rows. That 0.0 then passed the X hard filter as though measured.
                # Derive only when the operator states the segment files are complete.
                segment_count=(
                    len([s for s in ordered if not s.is_x])
                    if is_missing(match.segment_count) and complete
                    else match.segment_count
                ),
                x_cm=(
                    x_total
                    if is_missing(match.x_cm) and (complete or x_total > 0.0)
                    else match.x_cm
                ),
            )
        )
    for orphan, segs in merged.items():
        audit.record(
            "ingest_orphan_segments",
            match_id=orphan,
            segments=len(segs),
            note="segment rows with no match-level record; DISCARDED, not carried forward",
        )
        if register is not None:
            register.add(
                Category.FILE_PAIRING,
                orphan,
                f"{len(segs)} segment row(s) name a match with no match-level record; "
                "they were discarded. Supply the match-level row or correct the id.",
                stage="ingest",
            )
    return out


def _check_longest_agrees(
    match: Match,
    ordered: Sequence[Segment],
    config,
    register: ConflictRegister | None,
    audit: AuditLog,
) -> None:
    """Spec 4.3: longest_segment_cm is the primary statistic, so a stated value that
    disagrees with the segments actually ingested is a contradiction, not a rounding
    difference. The usual cause is a multi-way triangulated overlap recorded as though
    it were a pairwise segment: an intersection shrinks with every person added to it."""
    stated = match.longest_segment_cm
    autosomal = [s for s in ordered if not s.is_x]
    if is_missing(stated) or not autosomal:
        return
    observed = max(s.cm for s in autosomal)
    tolerance = (
        config.float_("ingest.longest_segment_tolerance_cm") if config is not None else 0.5
    )
    if abs(float(stated) - observed) <= tolerance:
        return
    detail = (
        f"stated longest segment {float(stated):.1f} cM but the longest segment ingested "
        f"is {observed:.1f} cM. The smaller figure is usually a triangulated overlap "
        f"across several people, which is an intersection and not this pair's segment."
    )
    audit.record(
        "longest_segment_disagreement",
        match_id=match.match_id,
        stated=float(stated),
        observed=observed,
    )
    if register is not None:
        register.add(Category.SEGMENT_DISAGREEMENT, match.match_id, detail, stage="ingest")


def assert_self_match(
    dataset: Dataset,
    subject_kit_ids: Sequence[str],
    config,
    audit: AuditLog,
    *,
    kit_id: str | None = None,
    register: ConflictRegister | None = None,
) -> None:
    """Spec 4.1: a subject's own kits must self-match at a parent/child value.

    Below the window the two files are not the same person. Above it they are
    very likely the same file read twice. Either way the run aborts rather than
    scoring a pool whose composition is unknown.
    """
    # A separate, weaker check that real exports do supply. GEDmatch puts the
    # subject's own kit at the top of his own one-to-many, so the file carries
    # a self-total. It is not the two-kit pairing assertion below -- a kit
    # trivially matches itself -- but a self-total outside the parent/child
    # window means the file is not what it claims, and that is worth catching
    # before anything is scored on it.
    own = [(m.match_id, m.total_cm) for m in dataset.matches if m.match_id == kit_id]
    if own:
        low_row = config.float_("ingest.self_match_min_cm")
        high_row = config.float_("ingest.self_match_max_cm")
        bad = [(mid, cm) for mid, cm in own if not (low_row <= cm <= high_row)]
        if bad:
            detail = "; ".join(f"{mid} appears in its own list at {cm:g} cM" for mid, cm in bad)
            message = (
                f"file-pairing error: {detail}. A kit's own row must fall in "
                f"{low_row:g}-{high_row:g} cM (spec 4.1); outside it the export is not "
                f"this subject's."
            )
            audit.record("ingest_assertion", name="self_row", status="FAILED", detail=message)
            if register is not None:
                register.add(
                    Category.FILE_PAIRING, ",".join(m for m, _ in bad), message, stage="ingest"
                )
            raise FilePairingError(message)
        audit.record(
            "ingest_assertion",
            name="self_row",
            status="PASSED",
            detail=[{"kit": mid, "total_cm": cm} for mid, cm in own],
        )

    if len(subject_kit_ids) < 2:
        audit.record(
            "ingest_assertion",
            name="self_match",
            status="NOT_APPLICABLE",
            detail=f"{len(subject_kit_ids)} subject kit(s) declared; the check needs two",
        )
        return

    low = config.float_("ingest.self_match_min_cm")
    high = config.float_("ingest.self_match_max_cm")
    audit.threshold("self_match_window_cm", [low, high], stage="ingest", applied_to="subject kits")

    wanted = set(subject_kit_ids)
    seen: list[tuple[str, float]] = [
        (m.match_id, m.total_cm) for m in dataset.matches if m.match_id in wanted
    ]
    if not seen:
        message = (
            f"none of the declared subject kits {sorted(wanted)} appears in any match "
            f"list, so the self-match assertion cannot be evaluated"
        )
        audit.record("ingest_assertion", name="self_match", status="FAILED", detail=message)
        if register is not None:
            register.add(Category.FILE_PAIRING, ",".join(sorted(wanted)), message, stage="ingest")
        raise FilePairingError(message)

    failures = [(mid, cm) for mid, cm in seen if not (low <= cm <= high)]
    if failures:
        detail = "; ".join(f"{mid} self-matches at {cm:g} cM" for mid, cm in failures)
        message = (
            f"file-pairing error: {detail}. A parent/child-equivalent value of "
            f"{low:g}-{high:g} cM is required for a subject's own kits (spec 4.1)."
        )
        audit.record("ingest_assertion", name="self_match", status="FAILED", detail=message)
        if register is not None:
            register.add(
                Category.FILE_PAIRING, ",".join(mid for mid, _ in failures), message, stage="ingest"
            )
        raise FilePairingError(message)

    audit.record(
        "ingest_assertion",
        name="self_match",
        status="PASSED",
        detail=[{"kit": mid, "total_cm": cm} for mid, cm in seen],
    )
