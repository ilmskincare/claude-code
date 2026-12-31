"""Stage 6, score (spec section 6).

Two backends. ``table`` looks up and interpolates the empirical Ashkenazi
distribution; ``simulate`` wraps Ped-sim and returns an empirical distribution
for the exact pedigree, handling multiple paths, collapse and removal. The
backend used is recorded on every output row.

The identity firewall is asserted on entry: nothing with a name, surname, place
or tree field reaches a score (spec 1.2).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from enum import Enum
from typing import Any, Mapping, Sequence

from .audit import AuditLog
from .conflicts import ConflictRegister
from .external import PedsimRequest, run_pedsim
from .genedrop import BACKEND as GENEDROP_BACKEND
from .genedrop import DESCRIPTION as GENEDROP_DESCRIPTION
from .genedrop import GeneDropResult
from .hypothesis import DescentPath, Hypothesis
from .identity import assert_all_identity_free
from .missing import Missing, Reason, is_missing, render
from .normalise import assert_single_platform
from .pedigree import Pedigree, PedigreeError
from .reference import Distribution, EmpiricalDistribution, ReferenceSet
from .types import Band, Match, Sex, Verdict, Platform, Side


class NoteCode(str, Enum):
    """Why a scored row carries a note. One code per rule, so a reader can filter."""

    # An excess component held at scoring.oversharing_component_floor: at or
    # beyond a published maximum, or (on a simulated distribution, which has no
    # bound) wherever the empirical upper tail falls under the floor.
    OVERSHARING_FLOORED = "OVERSHARING_FLOORED"
    # The simulated distribution has a point mass at zero (replicates sharing
    # nothing above the segment threshold) and the lower tail includes it.
    ZERO_INFLATED = "ZERO_INFLATED"
    # A component below scoring.component_veto stood alone.
    COMPONENT_VETO = "COMPONENT_VETO"
    # The primary statistic was BLANK on the observation or the distribution.
    PRIMARY_STATISTIC_BLANK = "PRIMARY_STATISTIC_BLANK"
    # The simulated distribution counts segments above a different length from
    # the one the observed figure's platform reports above.
    SEGMENT_THRESHOLD_MISMATCH = "SEGMENT_THRESHOLD_MISMATCH"
    # Direction and exponent of the primary statistic.
    PENALTY = "PENALTY"
    # A published row built on fewer than scoring.hard_bounds_min_n submissions:
    # its minimum is the smallest of a handful, so a shortfall tail is held at
    # the resolution limit 1 / (n + 1) instead of scoring a fatal 0.0.
    SMALL_SAMPLE_BOUND = "SMALL_SAMPLE_BOUND"
    # The observed total was rebuilt by the filter from segments at or above
    # filter.min_segment_cm, and is scored against a table collected at the
    # vendors' own, lower thresholds.
    RETAINED_SEGMENT_TOTAL = "RETAINED_SEGMENT_TOTAL"
    # The simulated longest segment runs systematically long for a close relative.
    LONGEST_NOT_COMPARABLE = "LONGEST_NOT_COMPARABLE"
    # The analytic expectation is the half-identical figure, not 2 x kinship.
    ANALYTIC_HALF_IDENTICAL = "ANALYTIC_HALF_IDENTICAL"


@dataclass(frozen=True)
class RowNote:
    code: NoteCode
    text: str


@dataclass(frozen=True)
class TesterScore:
    tester_id: str
    observed_total_cm: float
    observed_longest_cm: float | Missing
    expected_total: Distribution | Missing
    expected_longest: Distribution | Missing
    percentile_total: float | Missing
    percentile_longest: float | Missing
    component_total: float | Missing
    component_longest: float | Missing
    score: float | Missing
    band: Band
    weight: float
    # One direction per statistic. PREDICTED_ABOVE_OBSERVED means the hypothesis
    # requires the tester to share more than was observed.
    direction_total: str
    direction_longest: str
    penalty_applied: float | Missing
    backend: str
    path_model: str
    analytic_expected_cm: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="analytic expectation not computed"
    )
    relationship_read: str = "BLANK"
    note: str = ""
    # True where that statistic's excess component is
    # scoring.oversharing_component_floor, not a tail (see NoteCode.OVERSHARING_FLOORED).
    excess_floored_total: bool = False
    excess_floored_longest: bool = False
    # The same score with every excess-side component (floored or a measured
    # tail) replaced by the component the same statistic earns exactly at the
    # distribution mean, so an excess set aside never counts as better support
    # than a perfect fit.
    # It answers "would this row be excluded if the excess were set aside?",
    # which is how spec 6.2 is enforced at the verdict; it is never reported as
    # the score.
    score_excluding_excess: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="not computed for this row"
    )
    # Every note on the row with its code. ``note`` is the same text joined.
    notes: tuple[RowNote, ...] = ()
    # The one-sided tail probability of each statistic BEFORE the penalty
    # exponent: a calibrated probability under the path model. The component is
    # this raised to the exponent, which is a ranking weight and not a
    # probability, so the verdict thresholds are applied to these (see
    # ``_verdict``). A floored excess carries the floor here too.
    tail_total: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="not computed for this row"
    )
    tail_longest: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="not computed for this row"
    )
    # ``score`` and ``score_excluding_excess`` recomputed from the tails.
    tail_score: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="not computed for this row"
    )
    tail_score_excluding_excess: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="not computed for this row"
    )

    @property
    def excess_floored(self) -> bool:
        return self.excess_floored_total or self.excess_floored_longest

    def has_note(self, code: NoteCode) -> bool:
        return any(n.code is code for n in self.notes)

    @property
    def direction(self) -> str:
        """The direction of the primary statistic, which is longest segment."""
        return (
            self.direction_longest
            if self.direction_longest != "BLANK"
            else self.direction_total
        )

    @property
    def delta_total_cm(self) -> float | Missing:
        if is_missing(self.expected_total):
            return Missing(Reason.NOT_COMPUTABLE, detail="no expected distribution")
        return self.observed_total_cm - self.expected_total.mean


@dataclass(frozen=True)
class HypothesisScore:
    hypothesis_id: str
    likelihood: float | Missing
    verdict: Verdict
    reason: str
    testers: tuple[TesterScore, ...]
    backend: str
    path_model: str
    expected_range: str
    conflicts: tuple[str, ...]
    sex_completeness: dict[str, Any]
    # The likelihood recomputed from the unpenalised tails. This, not the
    # penalised likelihood, is what the verdict thresholds are compared with.
    tail_likelihood: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="not recorded for this row"
    )


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BackendResult:
    """What a backend returns, including which backend actually produced it.

    ``backend_used`` is not always the backend that was asked for: where Ped-sim
    is absent the simulate backend may substitute the table. Spec 6.3 requires
    the backend used to be recorded on every output row, so it travels with the
    distributions rather than only reaching the audit log.
    """

    total: Distribution | Missing
    longest: Distribution | Missing
    label: str
    backend_used: str
    # Set only by a backend that simulates segments itself: the length above
    # which it counted them, and the config key that length came from. The
    # scorer compares it with the observed figure's platform threshold.
    simulated_min_segment_cm: float | None = None
    simulated_min_segment_key: str = ""
    longest_basis: str = ""


class Backend:
    name = "abstract"

    def distributions(
        self, paths: Sequence[DescentPath], *, label: str, tester_id: str | None = None
    ) -> BackendResult:
        raise NotImplementedError


@dataclass
class TableBackend(Backend):
    """Lookup and interpolation against the empirical Ashkenazi survey.

    Endogamic sharing is already inside these figures, so the background floor
    is NOT added on top: that would count it twice. The analytic expectation of
    spec 6.1, which does add a baseline, is reported alongside for comparison
    and is not the figure scored against.
    """

    reference: ReferenceSet
    audit: AuditLog
    name: str = "table"

    def distributions(self, paths, *, label, tester_id=None):
        coefficient = sum(p.coefficient for p in paths)
        if coefficient <= 0:
            reason = Missing(Reason.NOT_COMPUTABLE, detail="path coefficients sum to zero")
            return BackendResult(reason, reason, "no paths", self.name)

        if len(paths) == 1:
            # A single path has a generation pair, so read the table by that pair
            # rather than by coefficient: the coefficient alone is degenerate
            # between, for example, 2C and 1C2R.
            only = paths[0]
            result = self.reference.relationships.interpolate(
                only.subject_generations, only.match_generations, half=only.half
            )
            self.audit.lookup(
                self.reference.relationships.source_file.name,
                f"g{only.subject_generations}+g{only.match_generations}"
                + (" half" if only.half else ""),
                {
                    "relationship": result["relationship"],
                    "method": result["method"],
                    "total_mean": (
                        round(result["total"].mean, 2)
                        if not is_missing(result["total"])
                        else "BLANK"
                    ),
                },
                source=self.reference.relationships.citation,
            )
            return BackendResult(
                total=result["total"],
                longest=result["longest"],
                label=str(result["relationship"]),
                backend_used=self.name,
            )

        # Several paths. Their coefficients are additive, so the table is read
        # at the equivalent single-path position. This is an approximation:
        # it keeps the endogamic baseline from being counted once per path, but
        # it understates the variance that several independent paths produce.
        # Ped-sim handles multiple paths, collapse and removal exactly, and is
        # the correct instrument where a pedigree is available (spec 6.3).
        equivalent = math.log2(coefficient) - 1
        total_generations = -equivalent
        g1 = int(total_generations // 2)
        g2 = int(total_generations) - g1
        residual = total_generations - int(total_generations)
        result = self.reference.relationships.interpolate(g1, g2)
        if residual > 1e-9 and not is_missing(result["total"]):
            # Blend toward the next whole step so a non-integer equivalent
            # (which multiple paths usually produce) is not silently rounded.
            nxt = self.reference.relationships.interpolate(g1, g2 + 1)
            if not is_missing(nxt["total"]):
                result = {
                    "relationship": f"{result['relationship']}~{residual:.2f}",
                    "total": _blend(result["total"], nxt["total"], residual, "total_cm"),
                    "longest": _blend(result["longest"], nxt["longest"], residual, "longest_segment_cm"),
                    "method": "log_linear_within_table+residual_blend",
                    "coefficient": coefficient,
                }
        self.audit.record(
            "multi_path_approximation",
            paths=len(paths),
            combined_coefficient=coefficient,
            equivalent_generation_pair=[g1, g2],
            note=(
                "the table was read at the equivalent single-path position; it "
                "understates multi-path variance, and simulate handles multiple "
                "paths exactly"
            ),
        )
        self.audit.lookup(
            self.reference.relationships.source_file.name,
            f"coefficient={coefficient:.6g} (g{g1}+g{g2})",
            {
                "relationship": result["relationship"],
                "method": result["method"],
                "total_mean": (
                    round(result["total"].mean, 2) if not is_missing(result["total"]) else "BLANK"
                ),
            },
            source=self.reference.relationships.citation,
        )
        return BackendResult(
            total=result["total"],
            longest=result["longest"],
            label=f"{result['relationship']} [equivalent single path for {len(paths)} paths]",
            backend_used=self.name,
        )


def _blend(a: Distribution, b: Distribution, w: float, kind: str) -> Distribution:
    return Distribution(
        minimum=a.minimum + w * (b.minimum - a.minimum),
        mean=a.mean + w * (b.mean - a.mean),
        maximum=a.maximum + w * (b.maximum - a.maximum),
        n=Missing(Reason.NOT_COMPUTABLE, detail="blended row"),
        label=f"{a.label}~{b.label}",
        kind=kind,
        source=a.source,
        approximation="log_linear_interpolation_within_table",
    )


@dataclass
class SimulateBackend(Backend):
    """Ped-sim. Falls back to no answer, never to an internal substitute."""

    reference: ReferenceSet
    audit: AuditLog
    config: Any
    work_dir: Path
    name: str = "simulate"
    _fallback: TableBackend | None = None

    def distributions(self, paths, *, label, tester_id=None):
        request = PedsimRequest(
            def_text=_pedsim_def(paths, label, self.config),
            replicates=self.config.int_("simulate.replicates"),
            map_file=self.config.get("simulate.map_file"),
            interference_file=self.config.get("simulate.interference_file"),
            seed=self.config.int_("scoring.random_seed"),
            label=label,
        )
        outcome = run_pedsim(request, self.config, self.work_dir)
        if isinstance(outcome, Missing):
            self.audit.external(
                "pedsim",
                status="UNAVAILABLE",
                detail=outcome.detail,
            )
            if self._fallback is None:
                reason = Missing(
                    Reason.TOOL_ABSENT,
                    detail=(
                        f"{outcome.detail}. No internal substitute is used for a "
                        f"simulation (spec 11); re-run with --model table to score "
                        f"against the empirical table instead."
                    ),
                )
                return BackendResult(reason, reason, "simulate unavailable", self.name)
            fallback = self._fallback.distributions(paths, label=label)
            self.audit.record(
                "backend_substitution",
                requested="simulate",
                used=fallback.backend_used,
                reason=outcome.detail,
                note="recorded on every affected row as simulate->table",
            )
            return BackendResult(
                total=fallback.total,
                longest=fallback.longest,
                label=f"{fallback.label} [table backend substituted for simulate]",
                backend_used=f"{self.name}->{fallback.backend_used}",
            )

        values = sorted(outcome)
        self.audit.external("pedsim", status="RAN", detail={"replicates": len(values)})
        # The replicates are kept and the row is scored from them. Summarised to
        # min/mean/max, the smallest and largest replicate became published
        # bounds: a shortfall below the smallest of N replicates scored 0.0 and
        # EXCLUDED, which docs/deviations.md says a sample extreme never does.
        dist = _empirical(
            values,
            label=label,
            kind="total_cm",
            source="Ped-sim (Caballero et al., PLoS Genetics 15(12):e1007979, 2019)",
            approximation="empirical_simulation",
        )
        return BackendResult(
            total=dist,
            longest=Missing(
                Reason.NOT_COMPUTABLE,
                detail="longest-segment distribution requires per-segment Ped-sim output",
            ),
            label=label,
            backend_used=self.name,
        )


def _empirical(values: Sequence[float], *, label: str, kind: str, source: str,
               approximation: str) -> EmpiricalDistribution:
    """Keep the replicates: the row is scored from them, not from min/mean/max."""
    return EmpiricalDistribution.from_replicates(
        values, label=label, kind=kind, source=source, approximation=approximation
    )


def _path_signature(paths: Sequence[DescentPath]) -> tuple[tuple[int, int, int], ...]:
    """A path set as sorted ``(g1, g2, single-ancestor lines)`` triples.

    A full-couple path is two single-ancestor lines of the same shape, so a
    set declared merged and the same set declared unmerged compare equal.
    """
    lines: dict[tuple[int, int], int] = {}
    for p in paths:
        key = (p.subject_generations, p.match_generations)
        lines[key] = lines.get(key, 0) + (1 if p.half else 2)
    return tuple(sorted((g1, g2, count) for (g1, g2), count in lines.items()))


def _swap_signature(signature):
    return tuple(sorted((g2, g1, count) for g1, g2, count in signature))


@dataclass
class GeneDropBackend(Backend):
    """The exploratory gene drop, as an explicitly named scoring backend.

    NOT the simulate backend and never a substitute for it: ``SimulateBackend``
    still returns BLANK (or the recorded table substitution) where Ped-sim is
    absent, and ``make_backend`` does not construct this class. It is used only
    where a caller hands it a finished ``GeneDropResult`` and says which
    simulated pair each tester is. Every row it scores carries the backend name
    ``genedrop_exploratory``.

    Unlike the Ped-sim wrapper, which returns totals only, the gene drop keeps
    the longest segment of every replicate, so both statistics get an empirical
    distribution here and the primary one (spec 4.3) is scored.

    The distribution comes from the pedigree that was simulated, not from the
    descent paths the hypothesis declares. The two must therefore be the same
    relationship or the row means nothing: the declared paths are compared with
    the pedigree's own descent paths for the simulated pair (generation counts
    and number of lines, either orientation), and where they differ, or where
    no pedigree was handed over to compare against, the row is BLANK with the
    reason. ``pedigree`` must be the pedigree ``result`` was simulated from;
    the result does not carry it, so that is the caller's statement.

    Both distributions keep their replicates and are scored from them
    (``EmpiricalDistribution``): the smallest and largest replicate are sample
    extremes, never bounds.

    Founders are unrelated in the gene drop, so both distributions are the
    PEDIGREE component only and no endogamous background is added to them.
    """

    result: GeneDropResult
    pair_for: Mapping[str, tuple[str, str]]
    audit: AuditLog
    name: str = GENEDROP_BACKEND
    min_segment_key: str = "genedrop.min_segment_cm"
    pedigree: Pedigree | None = None

    def _path_mismatch(self, paths, pair) -> str | None:
        """Why the declared paths cannot be scored against ``pair``, or None."""
        if self.pedigree is None:
            return (
                f"no pedigree was supplied with the gene drop, so the declared paths "
                f"cannot be checked against the simulated pair {pair[0]}:{pair[1]}; a "
                f"path model the simulation may not have modelled is not scored"
            )
        try:
            simulated = self.pedigree.descent_paths(*pair)
        except PedigreeError as exc:
            return f"the simulated pair {pair[0]}:{pair[1]} is not in the pedigree supplied: {exc}"
        declared_sig = _path_signature(paths)
        simulated_sig = _path_signature(simulated)
        if declared_sig in (simulated_sig, _swap_signature(simulated_sig)):
            return None

        def show(signature):
            return (
                ", ".join(f"g{g1}+g{g2} x{count} line(s)" for g1, g2, count in signature)
                or "no path"
            )

        return (
            f"the declared paths ({show(declared_sig)}) are not the descent paths of the "
            f"simulated pair {pair[0]}:{pair[1]} ({show(simulated_sig)}); the gene drop "
            f"modelled the pedigree pair, not the declared path model, so this row is "
            f"not scored against it"
        )

    def distributions(self, paths, *, label, tester_id=None):
        pair = self.pair_for.get(tester_id) if tester_id is not None else None
        if pair is None:
            reason = Missing(
                Reason.NOT_COMPUTABLE,
                detail=(
                    f"no simulated pedigree pair was supplied for tester {tester_id!r}; "
                    f"the gene drop scores only the pairs it simulated"
                ),
            )
            return BackendResult(reason, reason, "pair not simulated", self.name)
        try:
            dist = self.result.for_pair(*pair)
        except KeyError as exc:
            reason = Missing(Reason.NOT_COMPUTABLE, detail=str(exc.args[0]))
            return BackendResult(reason, reason, "pair not simulated", self.name)

        mismatch = self._path_mismatch(paths, pair)
        if mismatch is not None:
            self.audit.model(
                self.name,
                hypothesis=label,
                detail={
                    "tester": tester_id,
                    "pedigree_pair": f"{pair[0]}:{pair[1]}",
                    "declared_paths": "; ".join(p.describe() for p in paths),
                    "declared_paths_match_simulated_pair": False,
                    "note": mismatch,
                },
            )
            reason = Missing(Reason.NOT_COMPUTABLE, detail=mismatch)
            return BackendResult(
                reason, reason, f"{pair[0]}:{pair[1]} [declared paths not simulated]", self.name
            )

        source = f"{GENEDROP_BACKEND}: {GENEDROP_DESCRIPTION}"
        approximation = f"empirical_{GENEDROP_BACKEND}"
        threshold = self.result.min_segment_cm
        basis = (
            f"empirical, from {self.result.replicates} replicates of the exploratory "
            f"gene drop ({GENEDROP_BACKEND}) counting segments of at least "
            f"{threshold:g} cM ({self.min_segment_key}); seed {self.result.seed}; "
            f"scored from the replicates with tails (k+1)/(n+1), the smallest and "
            f"largest replicate being sample extremes and not bounds"
        )
        total = _empirical(
            dist.totals, label=label, kind="total_cm", source=source, approximation=approximation
        )
        longest = _empirical(
            dist.longests, label=label, kind="longest_segment_cm", source=source,
            approximation=approximation,
        )
        self.audit.model(
            self.name,
            hypothesis=label,
            detail={
                "tester": tester_id,
                "pedigree_pair": f"{pair[0]}:{pair[1]}",
                "description": self.result.description,
                "spec_6_3_compliant": False,
                "replicates": self.result.replicates,
                "seed": self.result.seed,
                "total_distribution": basis,
                "longest_distribution": basis,
                self.min_segment_key: threshold,
                "share_zero_total": dist.share_zero,
                "share_zero_longest": dist.share_zero_longest,
                "declared_paths": "; ".join(p.describe() for p in paths),
                "declared_paths_match_simulated_pair": True,
                "note": (
                    "the distribution is that of the simulated pedigree pair, whose "
                    "descent paths the declared paths were checked against; pedigree "
                    "sharing only, no endogamous background is included"
                ),
            },
        )
        return BackendResult(
            total=total,
            longest=longest,
            label=f"{pair[0]}:{pair[1]} [{GENEDROP_BACKEND}]",
            backend_used=self.name,
            simulated_min_segment_cm=threshold,
            simulated_min_segment_key=self.min_segment_key,
            longest_basis=basis,
        )


def _pedsim_def(paths: Sequence[DescentPath], label: str, config) -> str:
    """A Ped-sim definition for one path set.

    Sexes are written out because the descent path's sex composition matters
    measurably: 12.8 per cent of all-female-descent sixth cousins share any IBD
    against 9.05 per cent for male descent (spec 6.3).
    """
    replicates = config.int_("simulate.replicates")
    lines = [f"# {label}: {len(paths)} path(s)"]
    for index, path in enumerate(paths, start=1):
        generations = max(path.subject_generations, path.match_generations) + 1
        lines.append(f"def {label}_p{index} {replicates} {generations}")
        for g in range(1, generations + 1):
            branches = 2 if g == 2 else 1
            sexes = [s for s in path.sexes if not is_missing(s)]
            sex_token = ""
            if len(sexes) >= g:
                sex_token = f" {str(sexes[g - 1].value).lower()}"
            lines.append(f"{g} {branches}{sex_token}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------


def analytic_baseline(reference: ReferenceSet, config, audit: AuditLog) -> float:
    """The endogamy baseline of the spec 6.1 analytic expectation, as configured.

    Which baseline is meant is ``scoring.analytic_baseline``; it is read here and
    written to the audit log, so the convention in force is stated rather than
    inferred from whichever figure a caller happened to pass. The result feeds
    ``analytic_expected_cm`` only. No backend adds it to a distribution.
    """
    method = config.str_("scoring.analytic_baseline")
    detail: dict[str, Any] = {}
    if method == "survey_residual":
        genome = config.float_("genome.total_cm")
        max_coefficient = config.float_("scoring.endogamy_residual_max_coefficient")
        value = reference.relationships.endogamy_baseline(genome, max_coefficient)
        detail = {
            "genome_cm": genome,
            "max_coefficient": max_coefficient,
            "table": reference.relationships.source_file.name,
        }
    elif method == "coalescent_floor":
        threshold = config.float_("filter.min_segment_cm")
        value = reference.background.floor(threshold).coalescent_cm
        detail = {"threshold_cm": threshold}
    elif method == "none":
        value = 0.0
    else:
        raise ValueError(
            f"scoring.analytic_baseline is {method!r}; choose survey_residual, "
            f"coalescent_floor or none"
        )
    audit.record(
        "analytic_baseline",
        method=method,
        baseline_cm=round(value, 6),
        parameters=detail,
        note=(
            "added to coefficient x genome to give analytic_expected_cm, which is "
            "reported for comparison; it is not added to the table or to any "
            "simulated distribution"
        ),
    )
    return value


def _resolution_limit(distribution: Distribution, config) -> float | None:
    """``1 / (n + 1)`` for a published row too small for its minimum to be a bound.

    A row's minimum is the smallest of ``n`` survey submissions. With nine
    submissions about one genuine pair in ten falls below it, so treating it as
    an absolute bound scores real relatives as impossible. ``n`` submissions
    cannot show a tail to be smaller than ``1 / (n + 1)``, which is the same
    resolution limit an empirical distribution uses. Rows with at least
    ``scoring.hard_bounds_min_n`` submissions, and rows with no ``n`` at all
    (interpolated or blended), keep their published minimum as a bound.
    """
    if not distribution.hard_bounds:
        return None
    n = distribution.n
    if n is None or is_missing(n):
        return None
    if int(n) >= config.int_("scoring.hard_bounds_min_n"):
        return None
    return 1.0 / (int(n) + 1)


def _component_and_tail(
    distribution: Distribution,
    observed: float,
    config,
) -> tuple[float, float, str, float, bool, float, bool]:
    """``_component`` plus ``(tail, small_sample)``: the tail before the exponent."""
    pct = distribution.percentile(observed)
    above = config.float_("scoring.penalty_predicted_above_observed")
    below = config.float_("scoring.penalty_predicted_below_observed")
    if observed < distribution.mean:
        tail = distribution.lower_tail(observed)
        limit = _resolution_limit(distribution, config)
        small = limit is not None and tail < limit
        if small:
            tail = limit
        component = tail ** above if tail > 0 else 0.0
        return pct, component, "PREDICTED_ABOVE_OBSERVED", above, False, tail, small
    tail = distribution.upper_tail(observed)
    direction = "PREDICTED_BELOW_OBSERVED"
    floor = _oversharing_floor(config)
    if distribution.hard_bounds:
        if tail > 0:
            return pct, tail ** below, direction, below, False, tail, False
        return pct, floor, direction, below, True, floor, False
    component = tail ** below
    if component < floor:
        return pct, floor, direction, below, True, floor, False
    return pct, component, direction, below, False, tail, False


def _component(
    distribution: Distribution,
    observed: float,
    config,
) -> tuple[float, float, str, float, bool]:
    """Return ``(percentile, component, direction, penalty, floored)`` for one statistic.

    The component is a one-sided tail probability raised to a configurable
    power. Below the mean the tail is the probability of sharing this little or
    less; at or above it, the probability of sharing this much or more. Raising
    a tail in [0, 1] to a power above 1 shrinks it, so the penalty multiplier is
    the exponent and the asymmetry is a single configured pair of numbers.

    PUBLISHED distributions (``distribution.hard_bounds``). A tail of exactly
    zero means the observation lies at or beyond a published bound, and the two
    bounds are not treated alike (docs/asymmetry.md):

    * SHORTFALL, at or below the published minimum: the component is 0.0. It is
      not nudged to a small positive number. Endogamy adds sharing, so nothing
      explains too little of it. The exception is a row built on fewer than
      ``scoring.hard_bounds_min_n`` submissions, whose minimum is the smallest
      of a handful and not a bound: there the tail is never below the
      resolution limit ``1 / (n + 1)`` (see ``_resolution_limit``).
    * EXCESS, at or beyond the published maximum: the component is
      ``scoring.oversharing_component_floor`` and ``floored`` is True.
      Background relatedness and undiscovered paths only add sharing (spec 6.2,
      spec 6.5 item 5), so an excess is not evidence the path model is wrong;
      it is evidence the path model is not the whole story.

    SIMULATED distributions have no bound: the smallest and largest replicate
    depend on how many replicates were run. Their tails are the empirical
    ``(k + 1) / (n + 1)``, which is never zero, so a shortfall is never the
    fatal 0.0 (it is as small as the replicates can show), and the excess
    component is ``max(tail ** penalty, floor)`` over the whole excess side, so
    neither depends on where the sample extreme happened to fall.
    """
    return _component_and_tail(distribution, observed, config)[:5]


def _at_mean_tail(distribution: Distribution, config) -> float:
    """The unpenalised tail this statistic has observed exactly at the mean."""
    return _component_and_tail(distribution, distribution.mean, config)[5]


def _tail_set_aside(distribution: Distribution, tail: float, direction: str, config) -> float:
    """``_excess_set_aside`` for the unpenalised tail."""
    if direction != "PREDICTED_BELOW_OBSERVED":
        return tail
    return max(tail, _at_mean_tail(distribution, config))


def _at_mean_component(distribution: Distribution, config) -> float:
    """The component this statistic earns observed exactly at the distribution mean."""
    return _component(distribution, distribution.mean, config)[1]


def _excess_set_aside(distribution: Distribution, component: float, direction: str, config) -> float:
    """``component`` with any excess set aside: the statistic taken at its mean.

    Applies to every component on the excess side (PREDICTED_BELOW_OBSERVED),
    floored or not, and never lowers one. An in-range observation on a
    published distribution cannot earn more than the at-mean component, so a
    tester who over-shares is never counted as better support than one who
    fits the path model exactly. A shortfall is returned untouched.
    """
    if direction != "PREDICTED_BELOW_OBSERVED":
        return component
    return max(component, _at_mean_component(distribution, config))


def _oversharing_floor(config) -> float:
    floor = config.float_("scoring.oversharing_component_floor")
    if not 0.0 < floor <= 1.0:
        raise ValueError(
            f"scoring.oversharing_component_floor is {floor!r}; a component is a "
            f"probability, and a floor of zero would exclude on an excess (spec 6.2)"
        )
    at_mean = 0.5 ** config.float_("scoring.penalty_predicted_below_observed")
    if floor > at_mean:
        raise ValueError(
            f"scoring.oversharing_component_floor is {floor!r}, above {at_mean:g}, the "
            f"component of an observation exactly at the mean "
            f"(0.5 ** scoring.penalty_predicted_below_observed): an excess would score "
            f"better than a perfect fit"
        )
    return floor


def _oversharing_cap(config) -> Verdict:
    raw = config.str_("scoring.oversharing_verdict_cap")
    try:
        cap = Verdict(raw)
    except ValueError:
        raise ValueError(
            f"scoring.oversharing_verdict_cap is {raw!r}, which is not a verdict"
        ) from None
    if cap in (Verdict.CONSISTENT, Verdict.EXCLUDED):
        raise ValueError(
            f"scoring.oversharing_verdict_cap is {cap.value}; the cap must be a verdict "
            f"that is neither CONSISTENT nor EXCLUDED"
        )
    return cap


def _combine(
    comp_total: float,
    comp_longest: float,
    *,
    floored_total: bool,
    floored_longest: bool,
    config,
    tail_total: float | None = None,
    tail_longest: float | None = None,
) -> tuple[float, float | None]:
    """Combine the two components into a tester score.

    Returns ``(score, vetoing_component)``; the second is None unless the veto
    fired. A component flagged ``floored_*`` is never the one that vetoes.

    ``scoring.component_veto`` is a TAIL PROBABILITY and is compared with each
    statistic's tail before the penalty exponent (``tail_*``; the components
    themselves where none is given). Compared with the penalised component it
    vetoed any shortfall in the lowest ``veto ** (1 / exponent)`` of its own
    distribution: 27 per cent with the shipped 0.02 and exponent 3, which is
    the rate at which a TRUE hypothesis was being excluded.
    """
    w_longest = config.float_("scoring.weight_longest_cm")
    w_total = config.float_("scoring.weight_total_cm")
    if comp_total <= 0.0 or comp_longest <= 0.0:
        return 0.0, None
    score = math.exp(
        (w_total * math.log(comp_total) + w_longest * math.log(comp_longest))
        / (w_total + w_longest)
    )
    # A geometric mean lets a typical value on one statistic rescue an
    # impossible value on the other. 600 cM against a fourth-cousin mean of
    # 52.76 scored 0.0109 on the total, was paired with 0.90 on a perfectly
    # ordinary longest segment, and came out 0.2444 CONSISTENT. A statistic
    # that says the hypothesis is impossible cannot be outvoted: below the
    # veto the worse component stands alone.
    #
    # A floored excess component is not such a statistic. It says the tester
    # shares more than the path model alone produces, which spec 6.2 forbids
    # rejecting on, so it can never be the component that vetoes, whatever
    # the floor and the veto are configured to.
    veto = config.float_("scoring.component_veto")
    candidates = [
        (tail, comp)
        for tail, comp, floored in (
            (comp_total if tail_total is None else tail_total, comp_total, floored_total),
            (comp_longest if tail_longest is None else tail_longest, comp_longest, floored_longest),
        )
        if not floored
    ]
    if candidates:
        tail, comp = min(candidates)
        if tail < veto:
            return comp, comp
    return score, None


def _floor_note(statistic: str, observed: float, distribution: Distribution, config) -> RowNote:
    instead_of = "0.0" if distribution.hard_bounds else "as that tail"
    tail_of = (
        f"the component is floored at scoring.oversharing_component_floor="
        f"{_oversharing_floor(config):g} rather than scored {instead_of}, and the "
        f"component veto does not apply to it: an excess is not grounds for rejection "
        f"(spec 6.2, spec 6.5 item 5)"
    )
    where = distribution.label or "the path model"
    if distribution.hard_bounds:
        return RowNote(
            NoteCode.OVERSHARING_FLOORED,
            f"observed {statistic} {observed:g} cM is at or beyond the published maximum "
            f"{distribution.maximum:g} cM for {where}; {tail_of}",
        )
    n = distribution.n
    return RowNote(
        NoteCode.OVERSHARING_FLOORED,
        f"observed {statistic} {observed:g} cM has an empirical upper tail of "
        f"{distribution.upper_tail(observed):.4g} ((k+1)/(n+1)) for {where}, under the "
        f"floor; the simulated maximum of {n} replicates is {distribution.maximum:g} cM, "
        f"a sample extreme and not a bound; {tail_of}",
    )


def _share_zero(distribution: Distribution | Missing) -> float | str:
    """The point mass at zero for the audit log: a number, or BLANK where not known."""
    if is_missing(distribution) or is_missing(distribution.share_zero):
        return "BLANK"
    return distribution.share_zero


def _zero_note(statistic: str, distribution: Distribution) -> RowNote | None:
    share = distribution.share_zero
    if is_missing(share) or share <= 0.0:
        return None
    return RowNote(
        NoteCode.ZERO_INFLATED,
        f"{share:.4g} of the {distribution.n} simulated replicates have a {statistic} of "
        f"zero (nothing above the segment threshold) for "
        f"{distribution.label or 'the path model'}; that point mass is part of the lower "
        f"tail, which is taken over all replicates and is not conditioned on the pair "
        f"being a match",
    )


def _longest_caveat(result: BackendResult, paths: Sequence[DescentPath], config) -> str:
    """Close relatives: the simulated longest segment is longer than a match list's.

    Applies to a backend that simulated segments itself (the gene drop). It has
    whole, uninterrupted chromosomes of up to 286 cM. A match list breaks a
    long segment at coverage gaps and uses a somewhat shorter map, so for a
    close relative its longest segment is shorter than the simulated one: the
    survey mean is 16 cM under the simulated mean for parent and child, 12 for
    full siblings, 11 for an aunt or uncle, 6 for a first cousin, although
    background sharing can only lengthen a segment. From second cousins outward
    the sign is right. An observed longest segment therefore reads as a low
    percentile for a close relationship even when the relationship is right;
    the row is scored and says so.
    """
    if result.simulated_min_segment_cm is None:
        return ""
    limit = config.float_("genedrop.longest_comparable_max_coefficient")
    coefficient = sum(p.coefficient for p in paths)
    if coefficient <= limit:
        return ""
    return (
        f"the path coefficient {coefficient:.6g} is above "
        f"genedrop.longest_comparable_max_coefficient={limit:g} (closer than second "
        f"cousins): the gene drop simulates whole uninterrupted chromosomes, so its "
        f"longest segment runs systematically longer than a match list reports for a "
        f"close relative, and the observed longest segment will read as a low "
        f"percentile even where the relationship is right. Totals are unaffected"
    )


def _small_sample_note(
    statistic: str, observed: float, distribution: Distribution, config
) -> RowNote:
    return RowNote(
        NoteCode.SMALL_SAMPLE_BOUND,
        f"observed {statistic} {observed:g} cM is at or near the published minimum "
        f"{distribution.minimum:g} cM for {distribution.label or 'the path model'}, a row "
        f"built on {distribution.n} submissions (fewer than scoring.hard_bounds_min_n="
        f"{config.int_('scoring.hard_bounds_min_n')}); the smallest of so few is not a "
        f"bound, so the tail is held at the resolution limit 1/(n+1) = "
        f"{1.0 / (int(distribution.n) + 1):.4g} rather than scored below it",
    )


def _analytic_fraction(paths: Sequence[DescentPath]) -> tuple[float, RowNote | None]:
    """The genome fraction of the spec 6.1 analytic expectation, and a note if adjusted.

    The sum of path coefficients is 2 x kinship: the RELATEDNESS scale, on which
    a stretch identical on both copies counts twice. A match list reports the
    half-identical total, which counts it once. The two agree for every pair
    that cannot be identical on both copies. Full siblings are the one
    single-path relationship that can: a quarter of the genome is identical on
    both copies, so the half-identical expectation is 0.75 of one copy, i.e.
    0.375 of the two-copy genome, not 0.5 (2,550 cM, not 3,400, on 6,800).
    """
    fraction = sum(p.coefficient for p in paths)
    if (
        len(paths) == 1
        and not paths[0].half
        and paths[0].subject_generations == 1
        and paths[0].match_generations == 1
    ):
        return 0.375, RowNote(
            NoteCode.ANALYTIC_HALF_IDENTICAL,
            "analytic_expected_cm is the half-identical expectation for full siblings, "
            "0.375 x genome.total_cm plus the baseline: the path coefficient 0.5 counts "
            "the quarter of the genome identical on both copies twice, which a match "
            "list does not",
        )
    return fraction, None


def score_tester(
    match: Match,
    paths: Sequence[DescentPath],
    backend: Backend,
    config,
    audit: AuditLog,
    *,
    hypothesis_id: str,
    endogamy_baseline: float = 0.0,
) -> TesterScore:
    assert_all_identity_free([match], where=f"score_tester({hypothesis_id})")

    band = match.confidence_band if not is_missing(match.confidence_band) else Band.DEGRADED
    weight = 1.0 if band is Band.RELIABLE else config.float_("bands.degraded_weight")
    path_model = "; ".join(p.describe() for p in paths)
    # Spec 6.1, the analytic expectation. Reported for comparison; it is not the
    # figure scored against under the table backend, whose empirical
    # distribution already contains endogamic sharing.
    analytic_fraction, analytic_note = _analytic_fraction(paths)
    analytic = analytic_fraction * config.float_("genome.total_cm") + endogamy_baseline

    result = backend.distributions(
        paths, label=f"{hypothesis_id}_{match.match_id}", tester_id=match.match_id
    )
    total_dist, longest_dist = result.total, result.longest
    label, backend_used = result.label, result.backend_used

    def unscored(why: Missing, cells: str, row_notes: Sequence[RowNote] = ()) -> TesterScore:
        blank = Missing(why.reason, detail=cells)
        text = " | ".join(f"{n.code.value}: {n.text}" for n in row_notes)
        return TesterScore(
            tester_id=match.match_id,
            observed_total_cm=match.total_cm,
            observed_longest_cm=match.longest_segment_cm,
            expected_total=total_dist,
            expected_longest=longest_dist,
            percentile_total=blank,
            percentile_longest=blank,
            component_total=blank,
            component_longest=blank,
            score=Missing(why.reason, detail=why.detail),
            band=band,
            weight=weight,
            direction_total="BLANK",
            direction_longest="BLANK",
            penalty_applied=blank,
            backend=backend_used,
            path_model=path_model,
            analytic_expected_cm=analytic,
            relationship_read=label,
            note=text or str(why.detail),
            notes=tuple(row_notes),
        )

    if is_missing(total_dist):
        return unscored(
            Missing(Reason.NOT_COMPUTABLE, detail=total_dist.detail), "no distribution"
        )

    notes: list[RowNote] = []
    if analytic_note is not None:
        notes.append(analytic_note)
    used = match.total_cm_used
    if (
        total_dist.hard_bounds
        and isinstance(used, str)
        and used.startswith("retained_segments_min_")
    ):
        notes.append(
            RowNote(
                NoteCode.RETAINED_SEGMENT_TOTAL,
                f"the observed total {match.total_cm:g} cM is the sum of the segments the "
                f"filter retained ({used}); the published distribution it is scored "
                f"against was collected at the vendors' own, lower segment thresholds, "
                f"so the observed figure can only read low against it",
            )
        )
    zero_total = _zero_note("total", total_dist)
    if zero_total is not None:
        notes.append(zero_total)
    if match.total_cm < total_dist.mean and total_dist.lower_tail_inside_zero_mass(
        match.total_cm
    ):
        # The only replicates at or below the observation are the ones sharing
        # nothing at all: the lower tail is the point mass, not a measured tail.
        why = Missing(
            Reason.ZERO_INFLATED,
            detail=(
                f"observed total {match.total_cm:g} cM is below every simulated replicate "
                f"that shares anything; the only replicates at or below it are the "
                f"{total_dist.share_zero:.4g} sharing nothing above the segment threshold, "
                f"so its lower tail lies inside the point mass at zero and is not scored"
            ),
        )
        audit.model(
            backend_used,
            hypothesis=hypothesis_id,
            detail={
                "tester": match.match_id,
                "relationship_read": label,
                "observed_total_cm": match.total_cm,
                "score": "BLANK",
                "reason": why.reason.value,
                "share_zero_total": _share_zero(total_dist),
                "notes": [n.code.value for n in notes],
                "note": why.detail,
            },
        )
        return unscored(why, "total lower tail inside the zero mass", notes)
    (
        pct_total, comp_total, direction_total, penalty, floored_total, tail_total, small_total,
    ) = _component_and_tail(total_dist, match.total_cm, config)
    if floored_total:
        notes.append(_floor_note("total", match.total_cm, total_dist, config))
    if small_total:
        notes.append(_small_sample_note("total", match.total_cm, total_dist, config))
    tail_longest: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="longest segment not scored on this row"
    )
    direction_longest = "BLANK"
    floored_longest = False

    longest_blank: Missing | None = None
    if is_missing(longest_dist) or is_missing(match.longest_segment_cm):
        longest_blank = Missing(
            Reason.NOT_COMPUTABLE,
            detail=(
                "longest segment is BLANK on the observation or the distribution, so "
                "the primary statistic cannot be used and the total carries the whole "
                "weight for this tester"
            ),
        )
    else:
        zero_longest = _zero_note("longest segment", longest_dist)
        if zero_longest is not None:
            notes.append(zero_longest)
        observed_longest = float(match.longest_segment_cm)
        if observed_longest < longest_dist.mean and longest_dist.lower_tail_inside_zero_mass(
            observed_longest
        ):
            longest_blank = Missing(
                Reason.ZERO_INFLATED,
                detail=(
                    f"observed longest segment {observed_longest:g} cM is below every "
                    f"simulated replicate that has a segment; the only replicates at or "
                    f"below it are the {longest_dist.share_zero:.4g} with none above the "
                    f"segment threshold, so its lower tail lies inside the point mass at "
                    f"zero, the primary statistic cannot be used and the total carries "
                    f"the whole weight for this tester"
                ),
            )

    if longest_blank is not None:
        pct_longest: float | Missing = longest_blank
        comp_longest: float | Missing = pct_longest
        # The total used to carry the whole weight here, which made a BLANK primary
        # statistic RAISE the likelihood: a hypothesis with no longest segment
        # measured outscored the same hypothesis with one, and flipped EXCLUDED to
        # CONSISTENT. An absent measurement must never improve a hypothesis.
        # bands.degraded_weight exists for exactly this and, consumed only in the
        # cross-tester geometric mean, cancelled out entirely for a single tester.
        degraded = config.float_("bands.degraded_weight")
        score = comp_total * degraded
        score_excluding_excess = (
            _excess_set_aside(total_dist, comp_total, direction_total, config) * degraded
        )
        tail_score = tail_total * degraded
        tail_score_excluding_excess = (
            _tail_set_aside(total_dist, tail_total, direction_total, config) * degraded
        )
        notes.append(
            RowNote(
                NoteCode.PRIMARY_STATISTIC_BLANK,
                f"{pct_longest.detail}. The score is scaled by "
                f"bands.degraded_weight={degraded} so that an "
                f"absent primary statistic cannot raise this hypothesis above one measured "
                f"on both (spec 4.3, spec 3.3).",
            )
        )
    else:
        (
            pct_longest, comp_longest_value, direction_longest, penalty_l, floored_longest,
            tail_longest_value, small_longest,
        ) = _component_and_tail(longest_dist, float(match.longest_segment_cm), config)
        comp_longest = comp_longest_value
        tail_longest = tail_longest_value
        if small_longest:
            notes.append(
                _small_sample_note(
                    "longest segment", float(match.longest_segment_cm), longest_dist, config
                )
            )
        if floored_longest:
            notes.append(
                _floor_note(
                    "longest segment", float(match.longest_segment_cm), longest_dist, config
                )
            )
        score, vetoed_by = _combine(
            comp_total, comp_longest_value,
            floored_total=floored_total, floored_longest=floored_longest, config=config,
            tail_total=tail_total, tail_longest=tail_longest_value,
        )
        # The same two combinations from the tails before the penalty exponent:
        # what the verdict thresholds are compared with.
        tail_score, _ = _combine(
            tail_total, tail_longest_value,
            floored_total=floored_total, floored_longest=floored_longest, config=config,
        )
        tail_score_excluding_excess, _ = _combine(
            _tail_set_aside(total_dist, tail_total, direction_total, config),
            _tail_set_aside(longest_dist, tail_longest_value, direction_longest, config),
            floored_total=direction_total == "PREDICTED_BELOW_OBSERVED",
            floored_longest=direction_longest == "PREDICTED_BELOW_OBSERVED",
            config=config,
        )
        # The same row with every excess set aside. An excess-side component
        # is flagged so it cannot veto here either: what is left is what the
        # shortfalls alone say.
        score_excluding_excess, _ = _combine(
            _excess_set_aside(total_dist, comp_total, direction_total, config),
            _excess_set_aside(longest_dist, comp_longest_value, direction_longest, config),
            floored_total=direction_total == "PREDICTED_BELOW_OBSERVED",
            floored_longest=direction_longest == "PREDICTED_BELOW_OBSERVED",
            config=config,
            tail_total=_tail_set_aside(total_dist, tail_total, direction_total, config),
            tail_longest=_tail_set_aside(
                longest_dist, tail_longest_value, direction_longest, config
            ),
        )
        if vetoed_by is not None:
            notes.append(
                RowNote(
                    NoteCode.COMPONENT_VETO,
                    f"component {vetoed_by:.4g} has a tail below scoring.component_veto="
                    f"{config.float_('scoring.component_veto')}, so it "
                    f"stands alone rather than being averaged with the other statistic: "
                    f"one observation the path model cannot produce is not offset by "
                    f"another it can.",
                )
            )
        notes.append(
            RowNote(
                NoteCode.PENALTY,
                f"longest direction {direction_longest}, penalty exponent {penalty_l:g}",
            )
        )
        caveat = _longest_caveat(result, paths, config)
        if caveat:
            notes.append(RowNote(NoteCode.LONGEST_NOT_COMPARABLE, caveat))

    # A backend that simulated segments itself counted them above its own length.
    # The observed figure was reported above the platform's. Both are written
    # down side by side; where they differ the row says so rather than refusing.
    threshold_detail: dict[str, Any] = {}
    if result.simulated_min_segment_cm is not None:
        platform_thresholds = config.get("normalise.platform_min_segment_cm")
        platform_name = match.platform.value
        platform_threshold = (
            float(platform_thresholds[platform_name])
            if isinstance(platform_thresholds, dict) and platform_name in platform_thresholds
            else Missing(
                Reason.NOT_SUPPLIED,
                detail=f"normalise.platform_min_segment_cm has no entry for {platform_name}",
            )
        )
        simulated = result.simulated_min_segment_cm
        threshold_detail = {
            "longest_distribution": result.longest_basis,
            result.simulated_min_segment_key or "simulated_min_segment_cm": simulated,
            "observed_platform": platform_name,
            f"normalise.platform_min_segment_cm.{platform_name}": render(platform_threshold),
            "segment_thresholds_agree": (
                "BLANK" if is_missing(platform_threshold) else simulated == platform_threshold
            ),
        }
        if is_missing(platform_threshold):
            notes.append(
                RowNote(
                    NoteCode.SEGMENT_THRESHOLD_MISMATCH,
                    f"the expected distributions count segments of at least {simulated:g} cM "
                    f"({result.simulated_min_segment_key}); the platform threshold for "
                    f"{platform_name} is BLANK ({platform_threshold.reason.value}), so "
                    f"whether the observed figures are on the same footing is not known",
                )
            )
        elif simulated != platform_threshold:
            notes.append(
                RowNote(
                    NoteCode.SEGMENT_THRESHOLD_MISMATCH,
                    f"the expected distributions count segments of at least {simulated:g} cM "
                    f"({result.simulated_min_segment_key}) but {platform_name} reports "
                    f"segments of at least {platform_threshold:g} cM "
                    f"(normalise.platform_min_segment_cm.{platform_name}): the observed and "
                    f"expected figures are not on the same footing, and the row is scored "
                    f"with that stated rather than refused",
                )
            )

    note = " | ".join(f"{n.code.value}: {n.text}" for n in notes)

    audit.model(
        backend_used,
        hypothesis=hypothesis_id,
        detail={
            "tester": match.match_id,
            "relationship_read": label,
            "expected_total_range": total_dist.range_text(),
            "expected_longest_range": (
                longest_dist.range_text() if not is_missing(longest_dist) else "BLANK"
            ),
            "observed_total_cm": match.total_cm,
            "observed_longest_cm": render(match.longest_segment_cm),
            "percentile_total": round(pct_total, 4),
            "component_total": round(comp_total, 6),
            "percentile_longest": (
                round(pct_longest, 4) if not is_missing(pct_longest) else "BLANK"
            ),
            "component_longest": (
                round(comp_longest, 6) if not is_missing(comp_longest) else "BLANK"
            ),
            "excess_floored_total": floored_total,
            "excess_floored_longest": floored_longest,
            "share_zero_total": _share_zero(total_dist),
            "share_zero_longest": _share_zero(longest_dist),
            "score_excluding_excess": round(score_excluding_excess, 6),
            "tail_total": round(tail_total, 6),
            "tail_longest": (
                round(tail_longest, 6) if not is_missing(tail_longest) else "BLANK"
            ),
            "tail_score": round(tail_score, 6),
            "tail_score_excluding_excess": round(tail_score_excluding_excess, 6),
            "notes": [n.code.value for n in notes],
            **threshold_detail,
            "score": round(score, 6) if not is_missing(score) else "BLANK",
            "band": band.value,
            "weight": weight,
            "direction_total": direction_total,
            "direction_longest": direction_longest,
            "path_model": path_model,
            "analytic_expected_cm": round(analytic, 2),
            "approximation": total_dist.approximation,
        },
    )

    return TesterScore(
        tester_id=match.match_id,
        observed_total_cm=match.total_cm,
        observed_longest_cm=match.longest_segment_cm,
        expected_total=total_dist,
        expected_longest=longest_dist,
        percentile_total=pct_total,
        percentile_longest=pct_longest,
        component_total=comp_total,
        component_longest=comp_longest,
        score=score,
        band=band,
        weight=weight,
        direction_total=direction_total,
        direction_longest=direction_longest,
        penalty_applied=penalty,
        backend=backend_used,
        path_model=path_model,
        analytic_expected_cm=analytic,
        relationship_read=label,
        note=note,
        excess_floored_total=floored_total,
        excess_floored_longest=floored_longest,
        score_excluding_excess=score_excluding_excess,
        notes=tuple(notes),
        tail_total=tail_total,
        tail_longest=tail_longest,
        tail_score=tail_score,
        tail_score_excluding_excess=tail_score_excluding_excess,
    )


def score_hypothesis(
    hypothesis: Hypothesis,
    pool: Sequence[Match],
    backend: Backend,
    config,
    audit: AuditLog,
    register: ConflictRegister,
    *,
    endogamy_baseline: float = 0.0,
) -> HypothesisScore:
    assert_all_identity_free(pool, where=f"score_hypothesis({hypothesis.hypothesis_id})")

    by_id = {m.match_id: m for m in pool}
    # Spec 4.3: platform totals are never pooled. A hypothesis's likelihood combines
    # the totals of the testers it names, so those testers must be one platform's.
    # Checked on the testers actually combined, before anything is scored: a pool
    # may hold several platforms' matches without a hypothesis mixing them.
    assert_single_platform(
        [
            by_id[p.tester_id]
            for p in hypothesis.predictions
            if not p.is_cross_pair
            and p.tester_id in by_id
            and by_id[p.tester_id].confidence_band is not Band.NOISE
        ],
        config,
        where=f"score_hypothesis({hypothesis.hypothesis_id})",
    )
    tester_scores: list[TesterScore] = []
    skipped: list[str] = []

    for prediction in hypothesis.predictions:
        if prediction.is_cross_pair:
            # A claim about two people other than the subject. There is no row
            # for such a pair in the subject's own match list, so one is built
            # from the figure given. It is banded DEGRADED because a figure
            # quoted from a shared-match list carries no longest segment, and
            # spec 3.3 forbids inventing one.
            left, right = prediction.between or (prediction.tester_id, "?")
            tester_scores.append(
                score_tester(
                    Match(
                        match_id=prediction.tester_id,
                        kit_id=prediction.tester_id,
                        provenance=None,
                        platform=Platform.ANCESTRY,
                        total_cm=float(prediction.observed_total_cm),
                        longest_segment_cm=Missing(
                            Reason.PLATFORM_LACKS_FIELD,
                            detail="a cross-pair figure carries no longest segment",
                        ),
                        confidence_band=Band.DEGRADED,
                        side=Side.UNASSIGNED,
                    ),
                    prediction.effective_paths(hypothesis.paths),
                    backend,
                    config,
                    audit,
                    hypothesis_id=hypothesis.hypothesis_id,
                    endogamy_baseline=endogamy_baseline,
                )
            )
            audit.record(
                "cross_pair_scored",
                hypothesis=hypothesis.hypothesis_id,
                pair=f"{left} x {right}",
                observed_total_cm=float(prediction.observed_total_cm),
                note="pair does not include the subject",
            )
            continue
        match = by_id.get(prediction.tester_id)
        if match is None:
            skipped.append(f"{prediction.tester_id}: not in the paternal pool")
            audit.rejection(
                prediction.tester_id,
                reason="tester absent from the pool being scored",
                path_model=hypothesis.path_model(),
                stage="score",
            )
            continue
        if match.confidence_band is Band.NOISE:
            skipped.append(f"{prediction.tester_id}: NOISE, excluded from scoring (spec 5.4)")
            audit.rejection(
                prediction.tester_id,
                reason=f"NOISE band, total {match.total_cm:g} cM",
                path_model=hypothesis.path_model(),
                stage="score",
            )
            continue
        tester_scores.append(
            score_tester(
                match,
                prediction.effective_paths(hypothesis.paths),
                backend,
                config,
                audit,
                hypothesis_id=hypothesis.hypothesis_id,
                endogamy_baseline=endogamy_baseline,
            )
        )

    usable = [t for t in tester_scores if not is_missing(t.score)]
    # A row a backend declined to score must not vanish from the reason: the
    # verdict then rests on fewer testers than the hypothesis names.
    unscored_rows = [
        f"{t.tester_id}: {t.score.detail}" for t in tester_scores if is_missing(t.score)
    ]
    tail_likelihood: float | Missing = Missing(
        Reason.NOT_COMPUTABLE, detail="no tester produced a score"
    )
    if not usable:
        likelihood: float | Missing = Missing(
            Reason.NOT_COMPUTABLE,
            detail=(
                "no tester produced a score: "
                + (
                    "; ".join(skipped + unscored_rows)
                    if skipped or unscored_rows
                    else "every expected distribution was BLANK"
                )
            ),
        )
        verdict = Verdict.STRAINED
        reason = (
            "not scored. " + str(likelihood.detail)
        )
    else:
        weight_sum = sum(t.weight for t in usable)
        if any(float(t.score) <= 0.0 for t in usable):
            likelihood = 0.0
        else:
            likelihood = math.exp(
                sum(t.weight * math.log(float(t.score)) for t in usable) / weight_sum
            )
        # The same likelihood with every floored excess component set aside, so
        # the verdict can tell an exclusion that rests on a real shortfall from
        # one that rests on an excess alone (spec 6.2).
        sans = [
            t.score if is_missing(t.score_excluding_excess) else t.score_excluding_excess
            for t in usable
        ]
        if any(float(v) <= 0.0 for v in sans):
            likelihood_excluding_excess = 0.0
        else:
            likelihood_excluding_excess = math.exp(
                sum(t.weight * math.log(float(v)) for t, v in zip(usable, sans)) / weight_sum
            )

        def pooled(values: Sequence[float]) -> float:
            if any(float(v) <= 0.0 for v in values):
                return 0.0
            return math.exp(
                sum(t.weight * math.log(float(v)) for t, v in zip(usable, values)) / weight_sum
            )

        # The verdict is decided on the tails before the penalty exponent, which
        # are probabilities under the path model; the penalised likelihood above
        # ranks the hypotheses (see ``_verdict``).
        tail_likelihood = pooled(
            [t.score if is_missing(t.tail_score) else t.tail_score for t in usable]
        )
        tail_likelihood_excluding_excess = pooled(
            [
                (t.score if is_missing(t.score_excluding_excess) else t.score_excluding_excess)
                if is_missing(t.tail_score_excluding_excess)
                else t.tail_score_excluding_excess
                for t in usable
            ]
        )
        verdict, reason = _verdict(
            likelihood, usable, config, likelihood_excluding_excess=likelihood_excluding_excess,
            tail_likelihood=tail_likelihood,
            tail_likelihood_excluding_excess=tail_likelihood_excluding_excess,
        )

    # A conflict about one match bears on the hypotheses that name that match,
    # not on every hypothesis in the file (report.match_scoped_conflict_categories).
    named = {p.tester_id for p in hypothesis.predictions}
    for p in hypothesis.predictions:
        named.update(p.between or ())
    conflicts = register.unresolved_for_testers(
        hypothesis.hypothesis_id,
        named,
        tuple(config.get("report.match_scoped_conflict_categories")),
    )
    if conflicts and config.bool_("report.conflict_blocks_consistent"):
        if verdict is Verdict.CONSISTENT:
            categories = ", ".join(sorted({c.category for c in conflicts}))
            verdict = Verdict.STRAINED
            reason = (
                f"{reason} capped from CONSISTENT: {len(conflicts)} unresolved conflict(s) "
                f"[{categories}] (spec 8.3)"
            ).strip()

    ranges = []
    for t in usable:
        if not is_missing(t.expected_total):
            ranges.append(f"{t.tester_id} total {t.expected_total.range_text()}")
        if not is_missing(t.expected_longest):
            ranges.append(f"{t.tester_id} longest {t.expected_longest.range_text()}")

    backends_used = sorted({t.backend for t in tester_scores}) or [backend.name]
    return HypothesisScore(
        hypothesis_id=hypothesis.hypothesis_id,
        likelihood=likelihood,
        verdict=verdict,
        reason=reason
        + (f" Skipped: {'; '.join(skipped)}." if skipped else "")
        + (f" Not scored: {'; '.join(unscored_rows)}." if usable and unscored_rows else ""),
        testers=tuple(tester_scores),
        backend=";".join(backends_used),
        path_model=hypothesis.path_model(),
        expected_range="; ".join(ranges) if ranges else "BLANK",
        conflicts=tuple(f"{c.category}:{c.subject}" for c in conflicts),
        sex_completeness=hypothesis.sex_completeness(),
        tail_likelihood=tail_likelihood,
    )


def _verdict(
    likelihood: float,
    testers: Sequence[TesterScore],
    config,
    *,
    likelihood_excluding_excess: float | None = None,
    tail_likelihood: float | None = None,
    tail_likelihood_excluding_excess: float | None = None,
) -> tuple[Verdict, str]:
    """The verdict and its reason.

    The two thresholds are TAIL PROBABILITIES and are compared with
    ``tail_likelihood``: the likelihood recomputed from each statistic's tail
    before the penalty exponent. The penalised ``likelihood`` ranks hypotheses
    against one another; it is not a probability, and comparing it with a
    probability threshold made the verdict depend on the exponent. With the
    shipped exponent 3 a shortfall anywhere in the lowest 27 per cent of its
    own distribution was EXCLUDED (0.271 ** 3 = 0.02) and no observation below
    the mean could read CONSISTENT (0.5 ** 3 = 0.125, under 0.20), so a TRUE
    hypothesis was excluded a quarter to a half of the time. On the tail scale
    a true hypothesis is excluded on a shortfall about
    ``verdict_excluded_max_likelihood`` of the time per statistic.

    The asymmetry of spec 6.5 item 5 is untouched in the verdict as well as in
    the ranking: a shortfall can exclude and an excess never does.
    """
    consistent_min = config.float_("scoring.verdict_consistent_min_likelihood")
    excluded_max = config.float_("scoring.verdict_excluded_max_likelihood")
    if tail_likelihood is None:
        tail_likelihood = likelihood
    outside = [
        t
        for t in testers
        if not is_missing(t.expected_total) and not t.expected_total.contains(t.observed_total_cm)
    ]
    floored = [t for t in testers if t.excess_floored]
    # An over-sharing tester is the cause of an exclusion only if setting its
    # excess aside actually raises its score. One vetoed on its other statistic,
    # or excluded by a shortfall, scores the same either way and is not blamed.
    # This covers every excess, not only one at or beyond a published maximum:
    # a small measured upper tail just inside the maximum is an excess too.
    lifted = [
        t
        for t in testers
        if not is_missing(t.score_excluding_excess)
        and float(t.score_excluding_excess) > float(t.score)
    ]
    over = [
        t
        for t in testers
        if "PREDICTED_BELOW_OBSERVED" in (t.direction_total, t.direction_longest)
    ]
    scored = [t for t in testers if not is_missing(t.expected_total)]
    if likelihood_excluding_excess is None:
        likelihood_excluding_excess = likelihood
    if tail_likelihood_excluding_excess is None:
        tail_likelihood_excluding_excess = likelihood_excluding_excess
    # Where the penalty changed nothing the two figures are the same number and
    # the reason reads as it always did; where it did, both are printed.
    penalised = abs(tail_likelihood - likelihood) > 1e-12
    figure = (
        f"tail likelihood {tail_likelihood:.4g} (likelihood {likelihood:.4g} after the "
        f"asymmetric penalty, which ranks and does not decide the verdict)"
        if penalised
        else f"likelihood {likelihood:.4g}"
    )
    if tail_likelihood <= excluded_max:
        if lifted and tail_likelihood_excluding_excess > excluded_max:
            # Excluded only because of an excess: put those statistics on the
            # mean instead and the hypothesis is not excluded. Spec 6.2 forbids
            # rejecting on that ground alone, whatever the floor and veto are.
            cap = _oversharing_cap(config)
            return (
                cap,
                f"{figure} is at or below the exclusion threshold "
                f"{excluded_max:g} only because {_names(lifted)} {_excess_phrase(lifted)}; "
                f"with that excess set aside (the statistic taken at its mean) it is "
                f"{tail_likelihood_excluding_excess:.4g}. A hypothesis is not rejected merely "
                f"because observed sharing exceeds expectation (spec 6.2), so the verdict "
                f"is {cap.value} (scoring.oversharing_verdict_cap), not EXCLUDED.",
            )
        detail = (
            f"{figure} at or below the exclusion threshold "
            f"{excluded_max:g}."
        )
        if over and tail_likelihood_excluding_excess > tail_likelihood:
            detail += (
                f" The excess of {_names(over)} is not the cause: with it set aside "
                f"(the statistic taken at its mean) the likelihood is "
                f"{tail_likelihood_excluding_excess:.4g}, still at or below the threshold."
            )
        if outside:
            detail += (
                f" Observed sharing for {_names(outside)} lies outside the "
                f"{_range_word(outside)} range for the path model assumed."
            )
        return Verdict.EXCLUDED, detail
    if tail_likelihood >= consistent_min:
        if floored:
            cap = _oversharing_cap(config)
            return (
                cap,
                f"{figure} is at or above {consistent_min:g}, but "
                f"{_names(floored)} {_excess_phrase(floored)} for the "
                f"path model assumed, and that component is a configured floor "
                f"(scoring.oversharing_component_floor), not a measured tail. An excess "
                f"does not reject the hypothesis (spec 6.2) and cannot confirm it either: "
                f"the verdict is capped at {cap.value} (scoring.oversharing_verdict_cap).",
            )
        return (
            Verdict.CONSISTENT,
            f"{figure} at or above {consistent_min:g} with every "
            f"observation inside the {_range_word(scored)} range for the path model assumed.",
        )
    reason = (
        f"{figure} between {excluded_max:g} and {consistent_min:g}: "
        f"the path model is not excluded but requires sharing toward the edge of the "
        f"{_range_word(scored)} distribution."
    )
    if floored:
        # Without this the sentence above reads as an in-range observation near an
        # edge, when the tester is in fact beyond the published maximum.
        reason += " " + " ".join(_floored_sentence(t) for t in floored)
    return Verdict.STRAINED, reason


def _floored_sentence(tester: TesterScore) -> str:
    """Which observation of ``tester`` was floored, and against what."""
    parts = []
    for flag, name, observed, distribution in (
        (tester.excess_floored_total, "total", tester.observed_total_cm, tester.expected_total),
        (
            tester.excess_floored_longest, "longest segment", tester.observed_longest_cm,
            tester.expected_longest,
        ),
    ):
        if not flag or is_missing(distribution) or is_missing(observed):
            continue
        bound = (
            f"at or beyond the published maximum {distribution.maximum:g} cM"
            if distribution.hard_bounds
            else f"above all but a floor-sized fraction of the simulated replicates "
            f"(largest {distribution.maximum:g} cM, a sample extreme)"
        )
        parts.append(f"observed {name} {float(observed):g} cM is {bound}")
    return (
        f"{tester.tester_id}: {'; '.join(parts)}; that component is the configured "
        f"oversharing floor, not a measured tail."
    )


def _names(testers: Sequence[TesterScore]) -> str:
    return ", ".join(t.tester_id for t in testers)


def _range_word(testers: Sequence[TesterScore]) -> str:
    """"published", "simulated", or both, for the distributions these rows used."""
    kinds = {t.expected_total.hard_bounds for t in testers if not is_missing(t.expected_total)}
    if kinds == {False}:
        return "simulated"
    if kinds == {True, False}:
        return "published or simulated"
    return "published"


def _excess_phrase(testers: Sequence[TesterScore]) -> str:
    """What the over-sharing of these rows consists of, for a verdict reason."""
    parts = []
    if any(t.excess_floored and t.expected_total.hard_bounds for t in testers):
        parts.append("shares at or beyond the published maximum")
    if any(t.excess_floored and not t.expected_total.hard_bounds for t in testers):
        parts.append(
            "shares more than all but a floor-sized fraction of the simulated replicates "
            "(a sample, with no maximum that is a bound)"
        )
    if any(not t.excess_floored for t in testers):
        parts.append(
            f"shares more than the mean of the {_range_word(testers)} distribution, in "
            f"its upper tail"
        )
    return ", or ".join(parts)


def rank(scores: Sequence[HypothesisScore]) -> list[HypothesisScore]:
    """Rank by likelihood, with unscorable hypotheses last rather than dropped."""
    return sorted(
        scores,
        key=lambda s: (-1.0 if is_missing(s.likelihood) else float(s.likelihood)),
        reverse=True,
    )


def probabilities(scores: Sequence[HypothesisScore]) -> dict[str, float | Missing]:
    """Normalise likelihoods into probabilities across the emitted set.

    Spec 8.4: the engine emits ranked hypotheses with probabilities, never a
    single predicted relationship label. These are relative to the hypotheses
    supplied, not to every pedigree position that exists.
    """
    usable = [s for s in scores if not is_missing(s.likelihood)]
    total = sum(float(s.likelihood) for s in usable)
    out: dict[str, float | Missing] = {}
    for s in scores:
        if is_missing(s.likelihood):
            out[s.hypothesis_id] = Missing(
                Reason.NOT_COMPUTABLE, detail="hypothesis produced no likelihood"
            )
        elif total <= 0:
            out[s.hypothesis_id] = Missing(
                Reason.NOT_COMPUTABLE, detail="every likelihood is zero; nothing to normalise"
            )
        else:
            out[s.hypothesis_id] = float(s.likelihood) / total
    return out


def make_backend(name: str, reference: ReferenceSet, config, audit: AuditLog, work_dir: Path) -> Backend:
    if name == "table":
        return TableBackend(reference=reference, audit=audit)
    if name == "simulate":
        return SimulateBackend(
            reference=reference,
            audit=audit,
            config=config,
            work_dir=work_dir,
            _fallback=TableBackend(reference=reference, audit=audit),
        )
    raise ValueError(f"unknown scoring backend {name!r}; choose table or simulate")
