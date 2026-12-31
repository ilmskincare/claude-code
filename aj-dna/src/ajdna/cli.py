"""Command-line interface (spec section 12.3).

Stages run in order and each writes a checkpoint, so each is independently
re-runnable and independently testable. ``--help`` states the methods the
engine refuses and why (spec 6.4).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any, Sequence

from .annotate import Annotator
from .audit import AuditLog
from .clustering import (
    Cluster, all_refusals, cluster_by_overlap, confirm_triangulations, refuse_autocluster,
)
from .config import Config, default_config_path
from .conflicts import ConflictRegister
from .filtering import apply_filter
from .genedrop import simulate_from_config
from .hypothesis import HypothesisError, load_hypotheses
from .ingest import FilePairingError, IngestError, ingest_directory
from .litvak import LitvakModule, SearchState
from .missing import Missing, Reason, is_missing, reason_of, render
from .normalise import CrossPlatformPooling, normalise
from .pedigree import PedigreeError, load_pedigree, parse_pairs
from .phasing import paternal_pool, phase
from .reference import ReferenceSet
from .report import (
    gps_assessment,
    report_header,
    write_background,
    write_clusters,
    write_conflicts,
    write_hypotheses,
    write_paternal_pool,
    write_report,
    write_ydna_report,
)
from .scoring import analytic_baseline, make_backend, rank, score_hypothesis
from .parsers import FormatError
from .store import Dataset, checkpoint_path, load, save
from .types import Band, ClusterStatus, Conflict, Side
from .ydna import (
    bigy_assessment,
    derive_terminal_branch,
    haplogroup_assessment,
    str_report,
    surname_test,
)

STAGES = (
    "ingest", "phasing", "normalise", "filter", "cluster", "score", "ydna", "annotate", "report",
)

EPILOG = """
Methods this engine refuses (spec 6.4):

{refusals}

Reference data for an Ashkenazi subject is the Ashkenazic Shared DNA Survey.
General-population tables and general-population tooling are invalid defaults
and are refused in code.
"""


def _latest_stage(
    config: Config, *, require: str | None = None, before: str | None = None
) -> str:
    """The most recent checkpoint on disk, optionally one carrying a meta key.

    Stages carry their predecessors' metadata forward, so the latest checkpoint
    holds the Y-DNA and Litvak results as well as the scores. Reading a fixed
    stage name instead would silently drop whichever stages ran after it.

    ``before`` caps the search below a named stage, and a stage that writes its
    own checkpoint MUST pass its own name. Without it the search runs the whole
    list backwards and finds that stage's output from an EARLIER run, which is
    later in STAGES than its real input: the stage then feeds on itself and a
    re-run cannot shift it. That is not hypothetical. The ydna stage sat on a
    stale 3-record file while every upstream stage was re-run around it with 60.
    """
    stages = STAGES
    if before is not None:
        stages = STAGES[: STAGES.index(before)]
    for stage in reversed(stages):
        path = config.work_dir() / f"{stage}.json"
        if not path.is_file():
            continue
        if require is None:
            return stage
        import json as _json

        if require in _json.loads(path.read_text(encoding="utf-8")).get("meta", {}):
            return stage
    raise FileNotFoundError(
        f"no checkpoint carries {require!r}. Run the stage that produces it first."
    )


def _register_from(dataset: Dataset) -> ConflictRegister:
    register = ConflictRegister()
    register.conflicts = list(dataset.conflicts)
    return register


def _load_reference(config, audit):
    """Load the reference set and warn, on stderr, about anything unchecked.

    Printed every time rather than once, and to stderr so it survives a piped
    run. A caveat that only reaches the report is missed by whoever reads the
    terminal and stops there.
    """
    reference = ReferenceSet.load(config)
    unverified = reference.unverified()
    for name, state, filename, _note in unverified:
        audit.record("reference_verification", table=name, state=state, file=filename)
    if unverified:
        names = ", ".join(n for n, _s, _f, _n in unverified)
        print(
            f"WARNING: reference data not verified against its sources ({names}). "
            f"Every figure produced by this run is provisional. See the report "
            f"header for detail.",
            file=sys.stderr,
        )
    return reference


def _audit_for(config: Config) -> AuditLog:
    return AuditLog(path=config.out_dir() / "audit.log").open()


class InputError(ValueError):
    """Something the user supplied cannot be read or used. Reported in one line."""


class StaleCheckpoint(InputError):
    """A checkpoint was built from an earlier version of the stage before it."""


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_stage(config: Config, stage: str, audit: AuditLog | None = None) -> Dataset:
    """Load a stage's checkpoint, refusing one whose own input has since changed.

    Each checkpoint records the stage it was built from and that file's SHA-256
    (``meta.checkpoint``, written by ``_finish``). Before a stage reads its
    predecessor the whole chain behind it is checked: if any checkpoint on it
    no longer matches the hash its successor recorded, an earlier stage was
    re-run without the ones after it, and everything downstream describes data
    that is no longer the input. Re-running ``ingest`` on changed files and
    then ``score`` used to score the old figures and exit 0.

    A checkpoint with no record (written before this check, or by hand) cannot
    be verified and is read as it is.
    """
    dataset = load(config.work_dir(), stage)
    current, record = stage, dataset.meta.get("checkpoint")
    while isinstance(record, dict) and record.get("stage") == current:
        upstream = record.get("upstream_stage")
        if not upstream:
            break
        upstream_path = checkpoint_path(config.work_dir(), upstream)
        if not upstream_path.is_file():
            raise StaleCheckpoint(
                f"the {current} checkpoint was built from the {upstream} checkpoint, which "
                f"is no longer there. Re-run {upstream} and every stage after it."
            )
        if _sha256(upstream_path) != record.get("upstream_sha256"):
            if audit is not None:
                audit.record("stale_checkpoint", stage=current, upstream=upstream)
                audit.close()
            raise StaleCheckpoint(
                f"the {current} checkpoint is stale: the {upstream} checkpoint it was built "
                f"from has been rewritten since. Re-run every stage after {upstream} "
                f"(starting with {current}) before {stage} is used, or the result "
                f"describes data that is no longer the input."
            )
        current = upstream
        record = json.loads(upstream_path.read_text(encoding="utf-8")).get("meta", {}).get(
            "checkpoint"
        )
    return dataset


def _scoring_pool(dataset: Dataset, audit: AuditLog, *, stage: str) -> tuple[list, bool]:
    """``(pool, is_fallback)``: the paternal pool, or an explicit, audited stand-in.

    Where phasing leaves no paternal candidate the stage used to fall back,
    silently, to EVERY match, including those phased MATERNAL, and to write
    them out as the paternal pool. A match known to be maternal is never a
    paternal candidate. The stand-in is the matches no side could be given
    (UNASSIGNED) and it is flagged: on stderr, in the audit log, in the
    checkpoint, in every hypothesis reason, and by the file it is written to
    (``unphased_pool.csv``; ``paternal_pool.csv`` then holds no row).
    """
    pool = paternal_pool(dataset)
    if pool:
        return pool, False
    stand_in = [m for m in dataset.matches if m.side is Side.UNASSIGNED]
    counts = {
        side.value: sum(1 for m in dataset.matches if m.side is side) for side in Side
    }
    audit.record(
        "pool_fallback",
        stage=stage,
        paternal_candidates=0,
        unassigned_used=len(stand_in),
        sides=counts,
        note=(
            "phasing produced no paternal candidate; the stage ran on the UNASSIGNED "
            "matches only. Matches phased MATERNAL are never used as paternal."
        ),
    )
    print(
        f"WARNING: {stage}: the paternal pool is EMPTY ({counts}). Running on the "
        f"{len(stand_in)} match(es) phasing could not assign to a side; these are NOT "
        f"paternal candidates. Supply relatives of the known side to `phase`.",
        file=sys.stderr,
    )
    return stand_in, True


def _finish(
    dataset: Dataset,
    register: ConflictRegister,
    config: Config,
    stage: str,
    audit: AuditLog,
    *,
    source: str | None = None,
) -> Path:
    dataset.conflicts = list(register.conflicts)
    record: dict[str, Any] = {"stage": stage}
    if source is not None:
        record["upstream_stage"] = source
        record["upstream_sha256"] = _sha256(checkpoint_path(config.work_dir(), source))
    dataset.meta["checkpoint"] = record
    path = save(dataset, config.work_dir(), stage)
    audit.record("checkpoint", stage=stage, file=str(path))
    audit.close()
    return path


# --------------------------------------------------------------------------
# Stage commands
# --------------------------------------------------------------------------


def cmd_ingest(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    audit.seed(config.int_("scoring.random_seed"))
    register = ConflictRegister()
    try:
        dataset = ingest_directory(
            Path(args.in_dir),
            config,
            audit,
            kit_id=args.kit_id,
            subject_kit_ids=tuple(args.subject_kits.split(",")) if args.subject_kits else (),
            register=register,
        )
    except (FilePairingError, IngestError) as exc:
        audit.close()
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    if not dataset.matches:
        print(
            "WARNING: ingest: the recognised files hold no match row; every later stage "
            "will have nothing to work on.",
            file=sys.stderr,
        )
    path = _finish(dataset, register, config, "ingest", audit)
    print(f"ingest: {len(dataset.matches)} match(es), {len(dataset.ystr)} Y-STR, "
          f"{len(dataset.bigy)} Big Y -> {path}")
    return 0


def cmd_phase(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    dataset = _load_stage(config, "ingest", audit)
    register = _register_from(dataset)
    side = Side.MATERNAL if args.side.lower() == "maternal" else Side.PATERNAL_CANDIDATE
    dataset = phase(
        dataset,
        config,
        audit,
        register,
        known_side=side,
        relative_ids=tuple(t for t in args.testers.split(",") if t) if args.testers else (),
        work_dir=config.work_dir(),
        subject_is_male=not args.subject_female,
    )
    path = _finish(dataset, register, config, "phasing", audit, source="ingest")
    pool = paternal_pool(dataset)
    print(f"phase: paternal pool {len(pool)} of {len(dataset.matches)}; "
          f"{len(register)} conflict(s) -> {path}")
    return 0


def cmd_normalise(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    dataset = _load_stage(config, "phasing", audit)
    register = _register_from(dataset)
    dataset = normalise(dataset, config, audit, register)
    path = _finish(dataset, register, config, "normalise", audit, source="phasing")
    print(f"normalise: platforms {dataset.meta['normalise']['platforms']} -> {path}")
    return 0


def cmd_filter(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    reference = _load_reference(config, audit)
    dataset = _load_stage(config, "normalise", audit)
    register = _register_from(dataset)
    if args.min_segment is not None:
        config.data["filter"]["min_segment_cm"] = float(args.min_segment)
        audit.record("config_override", key="filter.min_segment_cm", value=float(args.min_segment))
    scored, degraded, background = apply_filter(
        dataset, config, audit, register, reference, strict=args.strict
    )
    path = _finish(dataset, register, config, "filter", audit, source="normalise")
    print(f"filter: scored {len(scored)}, degraded {len(degraded)}, background "
          f"{len(background)} -> {path}")
    return 0


def cmd_cluster(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    dataset = _load_stage(config, "filter", audit)
    register = _register_from(dataset)
    if args.autocluster:
        print(refuse_autocluster(config, audit), file=sys.stderr)
        audit.close()
        return 2
    cluster_pool, cluster_fallback = _scoring_pool(dataset, audit, stage="cluster")
    clusters = cluster_by_overlap(cluster_pool, config, audit)
    legs = []
    if args.cross_matches:
        from .parsers import load_cross_matches

        legs = load_cross_matches(args.cross_matches)
        audit.record("cross_matches_loaded", count=len(legs), exhaustive=args.exhaustive)
    clusters = confirm_triangulations(
        clusters, legs, config, audit, register, exhaustive=args.exhaustive
    )
    dataset.meta["clusters"] = [
        {
            "cluster_id": c.cluster_id,
            "chromosome": c.chromosome,
            "start_bp": c.start_bp,
            "end_bp": c.end_bp,
            "members": list(c.members),
            "total_cm": c.total_cm,
            "status": c.status.value,
            "caveat": c.caveat,
        }
        for c in clusters
    ]
    path = _finish(dataset, register, config, "cluster", audit, source="filter")
    write_clusters(config.out_dir(), clusters)
    tri = sum(1 for c in clusters if c.is_triangulated)
    print(f"cluster: {len(clusters)} segment-overlap group(s), "
          f"{tri} triangulated on cross-match segments -> {path}")
    return 0


def cmd_score(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    reference = _load_reference(config, audit)
    dataset = _load_stage(config, "cluster", audit)
    register = _register_from(dataset)
    hypotheses_path = Path(args.hypotheses)
    if not hypotheses_path.is_file():
        audit.close()
        raise InputError(f"hypotheses file {hypotheses_path} does not exist")
    try:
        hypotheses = load_hypotheses(hypotheses_path)
    except Exception:
        audit.close()
        raise
    pool, pool_fallback = _scoring_pool(dataset, audit, stage="score")
    backend = make_backend(args.model, reference, config, audit, config.work_dir())
    # The floor is what background.csv is written against. It is NOT the spec 6.1
    # endogamy baseline: at the filter threshold it is a few hundredths of a cM.
    floor = reference.background.floor(config.float_("filter.min_segment_cm"))
    baseline = analytic_baseline(reference, config, audit)
    try:
        scores = rank(
            [
                score_hypothesis(
                    h, pool, backend, config, audit, register, endogamy_baseline=baseline
                )
                for h in hypotheses
            ]
        )
    except CrossPlatformPooling as exc:
        # Spec 4.3. No checkpoint is written: a stage that pooled platforms has no
        # result to resume from.
        audit.record("cross_platform_pooling_refused", stage="score", detail=str(exc))
        audit.close()
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 2
    if pool_fallback:
        flag = (
            " POOL_FALLBACK: phasing left the paternal pool empty, so this was scored on "
            "matches no side could be assigned to; they are not established paternal "
            "candidates."
        )
        scores = [dataclasses.replace(s, reason=s.reason + flag) for s in scores]
    dataset.meta["pool_fallback"] = pool_fallback
    dataset.meta["scores"] = [
        {
            "hypothesis_id": s.hypothesis_id,
            "likelihood": None if is_missing(s.likelihood) else float(s.likelihood),
            "tail_likelihood": (
                None if is_missing(s.tail_likelihood) else float(s.tail_likelihood)
            ),
            "verdict": s.verdict.value,
            "reason": s.reason,
            "backend": s.backend,
            "path_model": s.path_model,
            "expected_range": s.expected_range,
            "conflicts": list(s.conflicts),
            "sex_completeness": s.sex_completeness,
            "testers": [
                {
                    "tester_id": t.tester_id,
                    "observed_total_cm": t.observed_total_cm,
                    "score": None if is_missing(t.score) else float(t.score),
                    "band": t.band.value,
                    "direction_total": t.direction_total,
                    "direction_longest": t.direction_longest,
                }
                for t in s.testers
            ],
        }
        for s in scores
    ]
    dataset.meta["hypotheses_file"] = str(args.hypotheses)
    path = _finish(dataset, register, config, "score", audit, source="cluster")
    annotator = Annotator.from_config(config)
    write_hypotheses(config.out_dir(), scores, pool, annotator, dataset.identities)
    # paternal_pool.csv holds paternal candidates and nothing else. A stand-in
    # pool goes to its own file, so its name cannot be mistaken for the claim.
    write_paternal_pool(config.out_dir(), [] if pool_fallback else pool)
    unphased = config.out_dir() / "unphased_pool.csv"
    if pool_fallback:
        write_paternal_pool(config.out_dir(), pool, name="unphased_pool.csv")
    elif unphased.is_file():
        unphased.unlink()
    write_background(
        config.out_dir(), [m for m in dataset.matches if m.confidence_band is Band.NOISE], floor
    )
    write_conflicts(config.out_dir(), register)
    for s in scores:
        print(f"{s.hypothesis_id}: likelihood {render(s.likelihood, places=6)} "
              f"{s.verdict.value}")
    used = sorted({b for s in scores for b in s.backend.split(";") if b})
    backend_text = args.model
    if used and used != [args.model]:
        # e.g. simulate asked for, Ped-sim absent, the table substituted.
        backend_text = f"{', '.join(used)} (requested {args.model}; substituted)"
    print(f"score: {len(scores)} hypothesis/hypotheses on the {backend_text} backend -> {path}")
    return 0


#: How the background figure added to gene-drop output was obtained. Written to
#: pedigree_paths.csv beside the figure so the two scales are not mistaken for one.
BASELINE_BASIS = (
    "survey mean minus coefficient x genome.total_cm, over table rows at or below "
    "scoring.endogamy_residual_max_coefficient; fitted on the analytic scale, not "
    "against the gene drop's own map or segment threshold"
)


def _genedrop_baseline(config) -> float:
    """The survey-fitted Ashkenazi background added to gene-drop output.

    The gene drop simulates pedigree paths only, so its totals are what the stated
    relationship contributes and nothing else. Two Ashkenazim who are not related
    through that path still share real IBD, so an observed total must be compared
    against pedigree sharing PLUS background. Printing a caveat and leaving a human
    to add the figure by hand is how a wrong constant gets used; the engine adds it.

    The two quantities are NOT on quite the same footing, and this used to say
    they were. The baseline is the survey mean minus ``coefficient x
    genome.total_cm`` (a 6,800 cM genome, no segment cut); the simulation runs on
    the ``genedrop.chromosome_lengths_cm`` map (2 x 3,536 = 7,072 cM) and counts
    segments above ``genedrop.min_segment_cm``. Refitted against gene-drop means
    at 7 cM over the same rows the figure is about 56 cM against 53 here: a
    difference of a few cM, well inside the spread of any one pair, but real.
    The basis is written beside the figure (``endogamy_baseline_basis``).
    """
    from .reference import ReferenceSet

    ref = ReferenceSet.load(config)
    return ref.relationships.endogamy_baseline(
        config.float_("genome.total_cm"),
        config.float_("scoring.endogamy_residual_max_coefficient"),
    )


def _plus_background(quantile, baseline: float, cap: float = math.inf) -> str:
    return render(
        quantile if is_missing(quantile) else min(float(quantile) + baseline, cap), places=1
    )


def _is_half_identical(pedigree, report) -> bool:
    """Whether ``coefficient x genome`` is the half-identical total a match list reports.

    The sum of path coefficients is 2 x kinship, on which a stretch identical on
    BOTH copies counts twice. It equals the half-identical expectation only
    where the pair cannot be identical on both copies and neither is inbred.
    This says True only where that is certain: a single line of descent that is
    not full siblings, through no inbred ancestor, between two people who are
    not themselves inbred. Elsewhere (full siblings 3,400 against a true 2,550
    on 6,800; double first cousins 1,700 against 1,487.5; an inbred child and
    its own parent 3,825 against 3,400) the figure overstates what will be
    seen and the gene-drop columns are the ones to read.
    """
    if report.inbred_apexes:
        return False
    if pedigree.inbreeding(report.subject) > 0 or pedigree.inbreeding(report.match) > 0:
        return False
    if len(report.paths) == 0:
        return True
    if len(report.paths) > 1:
        return False
    (path,) = report.paths
    full_siblings = (
        not path.half and path.subject_generations == 1 and path.match_generations == 1
    )
    return not full_siblings


def _quantile_text(quantile) -> str:
    """A quantile for the console line; an absent one carries its reason code."""
    if is_missing(quantile):
        return f"BLANK ({reason_of(quantile)})"
    return f"{float(quantile):.0f}"


def cmd_pedigree(args) -> int:
    """Enumerate the paths between pairs in a stated pedigree; optionally simulate them.

    Not a numbered stage and it writes no checkpoint: it reads a pedigree and a
    list of pairs, and nothing from the subject's data. Its job is to produce
    the path sets a hypothesis file needs, so they are not written by hand.
    """
    import csv

    config = Config.load(args.config)
    audit = _audit_for(config)
    try:
        pedigree = load_pedigree(Path(args.file))
        pairs = parse_pairs(args.pairs)
        if not pairs:
            raise PedigreeError("no pairs given; write them as A:B,C:D")
        reports = [pedigree.path_report(a, b) for a, b in pairs]
        requested = {frozenset(pair) for pair in pairs}
        observed: dict[frozenset[str], float] = {}
        for item in (args.observed.split(",") if args.observed else ()):
            if not item.strip():
                continue
            pair_text, _, value = item.partition("=")
            (a, b), = parse_pairs(pair_text)
            # The order a pair is typed in is not part of the pair: B:A is A:B.
            if frozenset((a, b)) not in requested:
                raise PedigreeError(
                    f"--observed names {a}:{b}, which is not one of the pairs in --pairs; "
                    f"an observed figure for a pair that is not reported would be dropped"
                )
            try:
                figure = float(value)
            except ValueError:
                raise PedigreeError(
                    f"--observed {a}:{b}={value!r} is not a number of cM"
                ) from None
            if not math.isfinite(figure) or figure < 0:
                raise PedigreeError(
                    f"--observed {a}:{b}={value} is not a shared-DNA figure; it must be "
                    f"a finite number of cM, zero or more"
                )
            observed[frozenset((a, b))] = figure
        result = (
            simulate_from_config(pedigree, pairs, config, audit, replicates=args.replicates)
            if args.simulate
            else None
        )
    except (PedigreeError, ValueError) as exc:
        audit.record("pedigree_error", detail=str(exc))
        audit.close()
        print(f"pedigree: {exc}", file=sys.stderr)
        return 2

    genome = config.float_("genome.total_cm")
    out_dir = config.out_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "pedigree_paths.csv"
    fields = [
        "subject", "match", "n_paths", "path_model", "coefficient_from_paths",
        "coefficient_exact", "paths_account_for_all_sharing", "inbred_common_ancestors",
        "expected_cm_pedigree_only",
        # What scale that figure is on, and whether it is what a match list reports.
        "expected_cm_scale", "expected_cm_is_half_identical",
        "backend", "sim_mean_total_cm", "sim_sd_total_cm",
        "sim_p05_total_cm", "sim_p95_total_cm", "sim_mean_longest_cm", "sim_share_zero",
        # Why a quantile is BLANK, where it is (spec 3.3): empty when it is a figure.
        "sim_p05_total_reason", "sim_p95_total_reason",
        # The gene drop models pedigree sharing alone, so the comparable figure for an
        # observed total is pedigree PLUS the Ashkenazi background fitted from the survey.
        "endogamy_baseline_cm", "sim_mean_total_with_background_cm",
        "sim_p05_total_with_background_cm", "sim_p95_total_with_background_cm",
        "observed_total_cm", "observed_percentile",
        # Spec 3.3, the reason for a BLANK in the two columns above: empty when a figure.
        "observed_total_reason", "observed_percentile_reason",
        # The map the simulated columns are on, and how the background was fitted.
        "sim_map_cm", "sim_min_segment_cm", "endogamy_baseline_basis",
    ]
    sim_map_cm = sum(float(v) for v in config.get("genedrop.chromosome_lengths_cm"))
    scale_text = (
        f"relatedness scale: coefficient_exact (2 x kinship) x genome.total_cm={genome:g}; "
        f"the simulated columns are on the genedrop.chromosome_lengths_cm map "
        f"({sim_map_cm:g} cM per copy, {2 * sim_map_cm:g} cM for two)"
    )
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for report in reports:
            row: dict[str, Any] = {
                "subject": report.subject,
                "match": report.match,
                "n_paths": len(report.paths),
                "path_model": report.describe(),
                "coefficient_from_paths": f"{report.coefficient_from_paths:.6g}",
                "coefficient_exact": f"{report.coefficient_exact:.6g}",
                "paths_account_for_all_sharing": render(bool(report.consistent)),
                "inbred_common_ancestors": ";".join(report.inbred_apexes) or "none",
                "expected_cm_pedigree_only": f"{report.coefficient_exact * genome:.1f}",
                "expected_cm_scale": scale_text,
                "expected_cm_is_half_identical": render(
                    _is_half_identical(pedigree, report)
                ),
            }
            for key in fields[fields.index("backend"):]:
                row[key] = "BLANK"
            # Until a simulation fills them, the quantiles are BLANK because none was run.
            row["sim_p05_total_reason"] = row["sim_p95_total_reason"] = Reason.NOT_DONE.value
            row["sim_map_cm"] = f"{sim_map_cm:g}"
            row["endogamy_baseline_basis"] = BASELINE_BASIS
            obs = observed.get(frozenset((report.subject, report.match)))
            row["observed_total_reason"] = Reason.NOT_SUPPLIED.value
            row["observed_percentile_reason"] = (
                Reason.NOT_SUPPLIED.value if obs is None else Reason.NOT_DONE.value
            )
            if obs is not None:
                row["observed_total_cm"] = f"{obs:g}"
                row["observed_total_reason"] = ""
            line = (
                f"{report.subject}:{report.match}  {len(report.paths)} path(s), "
                f"coefficient {report.coefficient_exact:.6g}"
            )
            if result is not None:
                dist = result.for_pair(report.subject, report.match)
                baseline = _genedrop_baseline(config)
                p05 = dist.quantile_total(0.05)
                p95 = dist.quantile_total(0.95)
                row.update(
                    backend=result.backend,
                    sim_mean_total_cm=f"{dist.mean_total:.1f}",
                    sim_sd_total_cm=f"{dist.sd_total:.1f}",
                    sim_p05_total_cm=render(p05, places=1),
                    sim_p95_total_cm=render(p95, places=1),
                    sim_p05_total_reason=reason_of(p05),
                    sim_p95_total_reason=reason_of(p95),
                    endogamy_baseline_cm=f"{baseline:.1f}",
                    sim_min_segment_cm=f"{result.min_segment_cm:g}",
                    # Capped at one copy of the map: a half-identical total cannot
                    # exceed it, so parent and child do not read 3,536 + 53.
                    sim_mean_total_with_background_cm=(
                        f"{min(dist.mean_total + baseline, sim_map_cm):.1f}"
                    ),
                    # A BLANK quantile stays BLANK: background is not added to an
                    # absent figure to make a present one.
                    sim_p05_total_with_background_cm=_plus_background(p05, baseline, sim_map_cm),
                    sim_p95_total_with_background_cm=_plus_background(p95, baseline, sim_map_cm),
                    sim_mean_longest_cm=f"{dist.mean_longest:.1f}",
                    sim_share_zero=f"{dist.share_zero:.4f}",
                )
                line += (
                    f"; simulated {dist.mean_total:.0f} cM pedigree"
                    f" + {baseline:.0f} background"
                    f" = {min(dist.mean_total + baseline, sim_map_cm):.0f} cM "
                    f"(5%-95%: {_quantile_text(p05)}-{_quantile_text(p95)})"
                )
                if obs is not None:
                    pct = dist.percentile_of_total(obs)
                    row["observed_percentile"] = f"{pct:.1f}"
                    row["observed_percentile_reason"] = ""
                    line += f"; observed {obs:g} is at the {pct:.0f}th percentile"
            if not report.consistent:
                line += (
                    "  [paths understate sharing: inbred common ancestor "
                    f"{', '.join(report.inbred_apexes) or 'present'}]"
                )
            writer.writerow(row)
            print(line)
            for path in report.paths:
                print(f"    {path.describe()}")
            audit.record(
                "pedigree_paths",
                subject=report.subject,
                match=report.match,
                paths=report.describe(),
                coefficient_exact=report.coefficient_exact,
                consistent=report.consistent,
            )

    if args.emit_hypothesis_paths:
        import yaml

        emitted = {
            f"{r.subject}:{r.match}": r.as_hypothesis_paths() for r in reports
        }
        Path(args.emit_hypothesis_paths).write_text(
            yaml.safe_dump(emitted, sort_keys=False), encoding="utf-8"
        )
    if result is not None:
        print(
            f"pedigree: {result.replicates} replicates, seed {result.seed}, backend "
            f"{result.backend} ({result.description}). Pedigree sharing only: no "
            "endogamous background is included."
        )
    audit.close()
    print(f"pedigree: {len(reports)} pair(s) -> {out_path}")
    return 0


def cmd_ydna(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    reference = _load_reference(config, audit)
    stage = _latest_stage(config, before="ydna")
    dataset = _load_stage(config, stage, audit)
    audit.record("ydna_source", stage=stage)
    register = _register_from(dataset)
    annotator = Annotator.from_config(config)

    report = str_report(dataset.ystr, config, audit) if dataset.ystr else None
    # An explicit --haplogroup wins. Failing that, try to derive the branch from
    # the subject's own positive SNP calls and the branches his Big Y matches sit
    # on. That is computed from supplied files on every run, so it is not the
    # hard-coded branch-to-clade mapping spec 7 forbids. Deriving nothing leaves
    # it BLANK rather than guessing (spec 3.3).
    derived = None
    if not args.haplogroup:
        derived = derive_terminal_branch(
            dataset.meta.get("subject", {}).get("snp_calls", {}).get("positive", ()),
            dataset.bigy,
            audit,
        )
    subject_haplogroup: str | Missing
    if args.haplogroup:
        subject_haplogroup = args.haplogroup
    elif derived is not None:
        subject_haplogroup = derived.name
    else:
        subject_haplogroup = Missing(
            Reason.NOT_TESTED,
            detail=(
                "no --haplogroup given, and no branch could be derived: no "
                "branch carried by a Big Y match is named for a SNP the "
                "subject called positive"
            ),
        )
    assessment = haplogroup_assessment(subject_haplogroup, reference, config, audit)
    bigy = bigy_assessment(dataset.bigy, subject_haplogroup, config, audit)
    surnames = [
        surname_test(stem, dataset.ystr, dataset.identities, config, audit,
                     stem_fn=annotator.stemmer.stem)
        for stem in (args.surnames.split(",") if args.surnames else [])
    ]
    path = write_ydna_report(config.out_dir(), report, assessment, bigy, surnames)
    dataset.meta["ydna"] = {
        "haplogroup": render(subject_haplogroup),
        "haplogroup_source": (
            "supplied with --haplogroup" if args.haplogroup
            else derived.basis if derived is not None
            else "BLANK"
        ),
        "discriminating_power_bits": render(assessment.discriminating_power_bits, places=3),
        "str_pattern_detected": report.pattern.detected if report else False,
        "surnames_tested": [s.stem for s in surnames],
        "strong_positive": [s.stem for s in surnames if s.strong_positive],
    }
    _finish(dataset, register, config, "ydna", audit, source=stage)
    print(f"ydna: {len(dataset.ystr)} Y-STR, {len(dataset.bigy)} Big Y -> {path}")
    return 0


def cmd_litvak(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    module = LitvakModule.load(config)
    surnames = [s.strip() for s in Path(args.surnames).read_text(encoding="utf-8").split("\n") if s.strip()]
    places = [p.strip() for p in Path(args.places).read_text(encoding="utf-8").split("\n") if p.strip()]
    plan = module.plan(surnames, places)
    entries = module.apply_log(plan, Path(args.log) if args.log else None, audit)
    gaps = module.assert_both_sides(entries, audit)
    hypotheses = module.origin_hypotheses(entries, audit)
    text = module.report(entries, hypotheses, gaps, audit)
    out = config.out_dir() / "litvak_report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")

    try:
        stage = _latest_stage(config)
    except FileNotFoundError:
        stage = None
    if stage is not None:
        dataset = load(config.work_dir(), stage)
        dataset.meta["litvak"] = {
            "entries": [
                {
                    "surname": e.surname,
                    "place": e.place,
                    "system_id": e.system_id,
                    "state": e.state.value,
                    "detail": None if is_missing(e.detail) else str(e.detail),
                }
                for e in entries
            ],
            "origin_hypotheses": [h.origin_id for h in hypotheses],
            "cross_border_gaps": list(gaps),
        }
        save(dataset, config.work_dir(), stage)
    audit.close()
    counts = {s.value: sum(1 for e in entries if e.state is s) for s in SearchState}
    print(f"litvak: {counts} -> {out}")
    return 0


def cmd_conflicts(args) -> int:
    """List the conflict register, or record the resolution of one entry.

    Spec 8.3 lets a RESOLVED conflict stop capping a verdict, and there was no
    way to resolve one. The resolution is written to the checkpoint the score
    stage reads, so ``score`` has to be re-run for it to reach a verdict; the
    stale-checkpoint check refuses a report built on the old scores until it is.
    """
    config = Config.load(args.config)
    audit = _audit_for(config)
    stage = args.stage
    dataset = _load_stage(config, stage, audit)
    register = _register_from(dataset)
    if args.resolve is None:
        for index, conflict in enumerate(register.conflicts):
            state = (
                f"RESOLVED: {render(conflict.resolution)}" if conflict.resolved else "unresolved"
            )
            print(
                f"{index}: {conflict.category} on {conflict.subject} [{conflict.stage}] "
                f"{state}\n    {conflict.detail}"
            )
        print(f"conflicts: {len(register)} in the {stage} checkpoint")
        audit.close()
        return 0
    text = (args.resolution or "").strip()
    if not 0 <= args.resolve < len(register.conflicts):
        audit.close()
        raise InputError(
            f"there is no conflict {args.resolve} in the {stage} checkpoint; it holds "
            f"{len(register)} (numbered from 0, see `conflicts`)"
        )
    if not text:
        audit.close()
        raise InputError(
            "a resolution needs --resolution with the evidence that settles the conflict; "
            "a conflict is not resolved by saying so"
        )
    resolved = register.resolve(args.resolve, text)
    audit.record(
        "conflict_resolved",
        stage=stage,
        index=args.resolve,
        category=resolved.category,
        subject=resolved.subject,
        resolution=text,
    )
    dataset.conflicts = list(register.conflicts)
    save(dataset, config.work_dir(), stage)
    write_conflicts(config.out_dir(), register)
    audit.close()
    print(
        f"conflicts: {resolved.category} on {resolved.subject} marked resolved in the "
        f"{stage} checkpoint. Re-run the stages after {stage} for it to reach a verdict."
    )
    return 0


def cmd_report(args) -> int:
    config = Config.load(args.config)
    audit = _audit_for(config)
    reference = _load_reference(config, audit)
    stage = _latest_stage(config, require="scores", before="report")
    dataset = _load_stage(config, stage, audit)
    audit.record("report_source", stage=stage, meta_keys=sorted(dataset.meta))
    register = _register_from(dataset)
    annotator = Annotator.from_config(config)
    module = LitvakModule.load(config)

    stored = dataset.meta.get("litvak", {}).get("entries", [])
    from .litvak import SearchEntry

    entries = [
        SearchEntry(
            surname=e["surname"],
            place=e["place"],
            system_id=e["system_id"],
            state=SearchState(e["state"]),
            detail=e.get("detail") or Missing(
                Reason.NOT_SUPPLIED,
                detail="no detail recorded",
            ),
            citation=Missing(
                Reason.NOT_SUPPLIED,
                detail="see litvak_report.md",
            ),
        )
        for e in stored
    ]

    scores = _scores_from_meta(dataset)
    ydna_summary = _ydna_summary(dataset)
    gps = [
        gps_assessment(s, register, entries, module, ydna_summary=ydna_summary) for s in scores
    ] if args.gps else []
    header = report_header(config, reference, annotator, config.int_("scoring.random_seed"))
    discriminators = [d for d in (args.discriminators.split(";") if args.discriminators else []) if d]
    path = write_report(config.out_dir(), header, gps, scores, discriminators)
    write_conflicts(config.out_dir(), register)
    audit.close()
    print(f"report: {len(scores)} hypothesis/hypotheses, {len(register)} conflict(s) -> {path}")
    return 0


def _scores_from_meta(dataset: Dataset):
    """Rebuild the hypothesis scores recorded at the score stage."""
    from .scoring import HypothesisScore, TesterScore
    from .types import Verdict

    out = []
    for raw in dataset.meta.get("scores", []):
        testers = tuple(
            TesterScore(
                tester_id=t["tester_id"],
                observed_total_cm=t["observed_total_cm"],
                observed_longest_cm=Missing(
                    Reason.NOT_SUPPLIED,
                    detail="see hypotheses.csv",
                ),
                expected_total=Missing(
                    Reason.NOT_SUPPLIED,
                    detail="see hypotheses.csv",
                ),
                expected_longest=Missing(
                    Reason.NOT_SUPPLIED,
                    detail="see hypotheses.csv",
                ),
                percentile_total=Missing(
                    Reason.NOT_SUPPLIED, detail=""
                ),
                percentile_longest=Missing(
                    Reason.NOT_SUPPLIED, detail=""
                ),
                component_total=Missing(
                    Reason.NOT_SUPPLIED, detail=""
                ),
                component_longest=Missing(
                    Reason.NOT_SUPPLIED, detail=""
                ),
                score=t["score"] if t["score"] is not None else Missing(
                    Reason.NOT_COMPUTABLE, detail=""
                ),
                band=Band(t["band"]),
                weight=1.0,
                direction_total=t.get("direction_total", "BLANK"),
                direction_longest=t.get("direction_longest", "BLANK"),
                penalty_applied=Missing(
                    Reason.NOT_SUPPLIED, detail=""
                ),
                backend=raw["backend"],
                path_model=raw["path_model"],
            )
            for t in raw.get("testers", [])
        )
        out.append(
            HypothesisScore(
                hypothesis_id=raw["hypothesis_id"],
                likelihood=raw["likelihood"] if raw["likelihood"] is not None else Missing(
                    Reason.NOT_COMPUTABLE,
                    detail="not scored",
                ),
                tail_likelihood=(
                    raw["tail_likelihood"]
                    if raw.get("tail_likelihood") is not None
                    else Missing(Reason.NOT_COMPUTABLE, detail="not recorded")
                ),
                verdict=Verdict(raw["verdict"]),
                reason=raw["reason"],
                testers=testers,
                backend=raw["backend"],
                path_model=raw["path_model"],
                expected_range=raw["expected_range"],
                conflicts=tuple(raw["conflicts"]),
                sex_completeness=raw["sex_completeness"],
            )
        )
    return out


def _ydna_summary(dataset: Dataset) -> str:
    ydna = dataset.meta.get("ydna")
    if not ydna:
        return "BLANK (the ydna stage has not been run)."
    return (
        f"haplogroup {ydna['haplogroup']} carrying "
        f"{ydna['discriminating_power_bits']} bits; surname stems tested "
        f"{ydna['surnames_tested'] or 'none'}; strong positive "
        f"{ydna['strong_positive'] or 'none'}."
    )


# --------------------------------------------------------------------------
# Parser
# --------------------------------------------------------------------------


def build_parser(config_for_help: Config | None = None) -> argparse.ArgumentParser:
    try:
        refusals = all_refusals(config_for_help or Config.load(default_config_path()))
    except Exception:  # pragma: no cover - help must never fail
        refusals = "(refused methods are listed in config.yaml)"
    parser = argparse.ArgumentParser(
        prog="ajdna",
        description=(
            "A relationship-inference engine for autosomal and Y-chromosome DNA in "
            "endogamous Ashkenazi populations. Genetic data is primary; identity "
            "metadata is joined last and influences no numeric score."
        ),
        epilog=EPILOG.format(refusals=refusals),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", default=str(default_config_path()), help="path to config.yaml")
    subs = parser.add_subparsers(dest="command", required=True)

    p = subs.add_parser("ingest", help="stage 1: read source files")
    p.add_argument("--in", dest="in_dir", required=True, help="directory of source exports")
    p.add_argument("--kit-id", default="SUBJECT", help="the subject's kit identifier")
    p.add_argument("--subject-kits", default="", help="comma-separated kit ids for the self-match assertion")
    p.set_defaults(func=cmd_ingest)

    p = subs.add_parser("phase", help="stage 2: parental phasing")
    p.add_argument("--side", default="maternal", choices=["maternal", "paternal"])
    p.add_argument("--testers", default="", help="comma-separated relatives of the known side")
    p.add_argument("--subject-female", action="store_true", help="the X filter as specified applies to a male subject")
    p.set_defaults(func=cmd_phase)

    p = subs.add_parser("normalise", help="stage 3: platform normalisation")
    p.set_defaults(func=cmd_normalise)

    p = subs.add_parser("filter", help="stage 4: thresholds and confidence bands")
    p.add_argument("--min-segment", type=float, default=None)
    p.add_argument("--strict", action="store_true", help="use the strict segment threshold")
    p.set_defaults(func=cmd_filter)

    p = subs.add_parser("cluster", help="stage 5: segment-overlap clustering")
    p.add_argument("--autocluster", action="store_true", help="refused; prints why")
    p.add_argument("--cross-matches", help="CSV of match-to-match segments: the third leg")
    p.add_argument(
        "--exhaustive", action="store_true",
        help="the cross-match file lists EVERY pair, so a pair with no row shares nothing",
    )
    p.set_defaults(func=cmd_cluster)

    p = subs.add_parser("score", help="stage 6: score hypotheses")
    p.add_argument("--model", default="table", choices=["table", "simulate"])
    p.add_argument("--hypotheses", required=True)
    p.set_defaults(func=cmd_score)

    p = subs.add_parser(
        "pedigree",
        help="enumerate every line of descent between pairs in a stated pedigree",
    )
    p.add_argument("--file", required=True, help="pedigree YAML (individuals with father/mother)")
    p.add_argument("--pairs", required=True, help="comma-separated pairs, written A:B,C:D")
    p.add_argument(
        "--simulate",
        action="store_true",
        help="also run the exploratory gene drop (not the spec 6.3 Ped-sim backend)",
    )
    p.add_argument("--replicates", type=int, default=None, help="override genedrop.replicates")
    p.add_argument("--observed", default="", help="observed totals, written A:B=639,C:D=277")
    p.add_argument(
        "--emit-hypothesis-paths",
        default="",
        help="write each pair's path set as YAML, in the form a hypotheses file takes",
    )
    p.set_defaults(func=cmd_pedigree)

    p = subs.add_parser("ydna", help="stage 7: Y-DNA module")
    p.add_argument("--haplogroup", default="", help="the subject's haplogroup")
    p.add_argument("--surnames", default="", help="comma-separated surname stems to test")
    p.set_defaults(func=cmd_ydna)

    p = subs.add_parser("litvak", help="Litvak and Prussian-Lithuanian records module")
    p.add_argument("--surnames", required=True, help="file of surnames, one per line")
    p.add_argument("--places", required=True, help="file of places, one per line")
    p.add_argument("--log", default="", help="researcher search log (YAML)")
    p.set_defaults(func=cmd_litvak)

    p = subs.add_parser(
        "conflicts", help="list the conflict register, or mark one conflict resolved"
    )
    p.add_argument(
        "--stage", default="cluster", choices=[s for s in STAGES if s not in ("annotate", "report")],
        help="the checkpoint to read and write (default: cluster, which score reads)",
    )
    p.add_argument("--resolve", type=int, default=None, help="index of the conflict to resolve")
    p.add_argument("--resolution", default="", help="the evidence that settles it")
    p.set_defaults(func=cmd_conflicts)

    p = subs.add_parser("report", help="stage 9: report")
    p.add_argument(
        "--gps",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "emit the Genealogical Proof Standard assessment (spec 8.2 requires it, so it "
            "is on by default; --no-gps suppresses it and the report says so)"
        ),
    )
    p.add_argument("--discriminators", default="", help="semicolon-separated non-genetic discriminators used")
    p.set_defaults(func=cmd_report)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (HypothesisError, FormatError, IngestError, InputError, UnicodeDecodeError) as exc:
        # What the user supplied cannot be used. One line and a non-zero exit, not
        # a traceback: the fault is in a file, not in the engine. A missing
        # checkpoint is deliberately NOT caught here; it stays a FileNotFoundError.
        if isinstance(exc, UnicodeDecodeError):
            exc = InputError(
                f"an input file is not UTF-8 text ({exc.reason} at byte {exc.start}); "
                f"re-export it as UTF-8"
            )
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
