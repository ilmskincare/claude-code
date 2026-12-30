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
from typing import Any, Sequence

from .audit import AuditLog
from .conflicts import ConflictRegister
from .external import PedsimRequest, run_pedsim
from .hypothesis import DescentPath, Hypothesis
from .identity import assert_all_identity_free
from .missing import Missing, Reason, is_missing, render
from .normalise import assert_single_platform
from .reference import Distribution, ReferenceSet
from .types import Band, Match, Sex, Verdict, Platform, Side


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


class Backend:
    name = "abstract"

    def distributions(self, paths: Sequence[DescentPath], *, label: str) -> BackendResult:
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

    def distributions(self, paths, *, label):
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

    def distributions(self, paths, *, label):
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

        values = sorted(outcome)  # pragma: no cover - needs Ped-sim installed
        self.audit.external("pedsim", status="RAN", detail={"replicates": len(values)})
        dist = Distribution(
            minimum=values[0],
            mean=sum(values) / len(values),
            maximum=values[-1],
            n=len(values),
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


def _component(
    distribution: Distribution,
    observed: float,
    config,
) -> tuple[float, float, str, float]:
    """Return ``(percentile, component, direction, penalty)`` for one statistic.

    The component is a one-sided tail probability raised to a configurable
    power. Below the mean the tail is the probability of sharing this little or
    less; at or above it, the probability of sharing this much or more. Raising
    a tail in [0, 1] to a power above 1 shrinks it, so the penalty multiplier is
    the exponent and the asymmetry is a single configured pair of numbers.
    """
    pct = distribution.percentile(observed)
    above = config.float_("scoring.penalty_predicted_above_observed")
    below = config.float_("scoring.penalty_predicted_below_observed")
    if observed < distribution.mean:
        tail = pct
        direction = "PREDICTED_ABOVE_OBSERVED"
        penalty = above
    else:
        tail = 1.0 - pct
        direction = "PREDICTED_BELOW_OBSERVED"
        penalty = below
    # A tail of exactly zero means the observation lies outside the published
    # range. That is reported as zero, not nudged to a small positive number.
    component = tail ** penalty if tail > 0 else 0.0
    return pct, component, direction, penalty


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
    analytic = (
        sum(p.coefficient for p in paths) * config.float_("genome.total_cm") + endogamy_baseline
    )

    result = backend.distributions(paths, label=f"{hypothesis_id}_{match.match_id}")
    total_dist, longest_dist = result.total, result.longest
    label, backend_used = result.label, result.backend_used

    if is_missing(total_dist):
        return TesterScore(
            tester_id=match.match_id,
            observed_total_cm=match.total_cm,
            observed_longest_cm=match.longest_segment_cm,
            expected_total=total_dist,
            expected_longest=longest_dist,
            percentile_total=Missing(Reason.NOT_COMPUTABLE, detail="no distribution"),
            percentile_longest=Missing(Reason.NOT_COMPUTABLE, detail="no distribution"),
            component_total=Missing(Reason.NOT_COMPUTABLE, detail="no distribution"),
            component_longest=Missing(Reason.NOT_COMPUTABLE, detail="no distribution"),
            score=Missing(Reason.NOT_COMPUTABLE, detail=total_dist.detail),
            band=band,
            weight=weight,
            direction_total="BLANK",
            direction_longest="BLANK",
            penalty_applied=Missing(Reason.NOT_COMPUTABLE, detail="no distribution"),
            backend=backend_used,
            path_model=path_model,
            analytic_expected_cm=analytic,
            relationship_read=label,
            note=str(total_dist.detail),
        )

    w_longest = config.float_("scoring.weight_longest_cm")
    w_total = config.float_("scoring.weight_total_cm")

    pct_total, comp_total, direction_total, penalty = _component(
        total_dist, match.total_cm, config
    )
    direction_longest = "BLANK"

    if is_missing(longest_dist) or is_missing(match.longest_segment_cm):
        pct_longest: float | Missing = Missing(
            Reason.NOT_COMPUTABLE,
            detail=(
                "longest segment is BLANK on the observation or the distribution, so "
                "the primary statistic cannot be used and the total carries the whole "
                "weight for this tester"
            ),
        )
        comp_longest: float | Missing = pct_longest
        # The total used to carry the whole weight here, which made a BLANK primary
        # statistic RAISE the likelihood: a hypothesis with no longest segment
        # measured outscored the same hypothesis with one, and flipped EXCLUDED to
        # CONSISTENT. An absent measurement must never improve a hypothesis.
        # bands.degraded_weight exists for exactly this and, consumed only in the
        # cross-tester geometric mean, cancelled out entirely for a single tester.
        score = comp_total * config.float_("bands.degraded_weight")
        note = (
            f"{pct_longest.detail}. The score is scaled by "
            f"bands.degraded_weight={config.float_('bands.degraded_weight')} so that an "
            f"absent primary statistic cannot raise this hypothesis above one measured "
            f"on both (spec 4.3, spec 3.3)."
        )
    else:
        pct_longest, comp_longest_value, direction_longest, penalty_l = _component(
            longest_dist, float(match.longest_segment_cm), config
        )
        comp_longest = comp_longest_value
        if comp_total <= 0.0 or comp_longest_value <= 0.0:
            score = 0.0
        else:
            score = math.exp(
                (w_total * math.log(comp_total) + w_longest * math.log(comp_longest_value))
                / (w_total + w_longest)
            )
            # A geometric mean lets a typical value on one statistic rescue an
            # impossible value on the other. 600 cM against a fourth-cousin mean of
            # 52.76 scored 0.0109 on the total, was paired with 0.90 on a perfectly
            # ordinary longest segment, and came out 0.2444 CONSISTENT. A statistic
            # that says the hypothesis is impossible cannot be outvoted: below the
            # veto the worse component stands alone.
            veto = config.float_("scoring.component_veto")
            worst = min(comp_total, comp_longest_value)
            if worst < veto:
                score = worst
                note = (
                    f"component {worst:.4g} is below scoring.component_veto={veto}, so it "
                    f"stands alone rather than being averaged with the other statistic: "
                    f"one observation the path model cannot produce is not offset by "
                    f"another it can."
                )
        note = f"longest direction {direction_longest}, penalty exponent {penalty_l:g}"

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
    if not usable:
        likelihood: float | Missing = Missing(
            Reason.NOT_COMPUTABLE,
            detail=(
                "no tester produced a score: "
                + ("; ".join(skipped) if skipped else "every expected distribution was BLANK")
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
        verdict, reason = _verdict(likelihood, usable, config)

    conflicts = register.unresolved_for(hypothesis.hypothesis_id)
    if conflicts and config.bool_("report.conflict_blocks_consistent"):
        capped, note = register.cap_verdict(hypothesis.hypothesis_id, verdict)
        if note:
            verdict = capped
            reason = f"{reason} {note}".strip()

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
        reason=reason + (f" Skipped: {'; '.join(skipped)}." if skipped else ""),
        testers=tuple(tester_scores),
        backend=";".join(backends_used),
        path_model=hypothesis.path_model(),
        expected_range="; ".join(ranges) if ranges else "BLANK",
        conflicts=tuple(f"{c.category}:{c.subject}" for c in conflicts),
        sex_completeness=hypothesis.sex_completeness(),
    )


def _verdict(likelihood: float, testers: Sequence[TesterScore], config) -> tuple[Verdict, str]:
    consistent_min = config.float_("scoring.verdict_consistent_min_likelihood")
    excluded_max = config.float_("scoring.verdict_excluded_max_likelihood")
    outside = [
        t.tester_id
        for t in testers
        if not is_missing(t.expected_total) and not t.expected_total.contains(t.observed_total_cm)
    ]
    if likelihood <= excluded_max:
        detail = (
            f"likelihood {likelihood:.4g} at or below the exclusion threshold "
            f"{excluded_max:g}."
        )
        if outside:
            detail += (
                f" Observed sharing for {', '.join(outside)} lies outside the published "
                f"range for the path model assumed."
            )
        return Verdict.EXCLUDED, detail
    if likelihood >= consistent_min:
        return (
            Verdict.CONSISTENT,
            f"likelihood {likelihood:.4g} at or above {consistent_min:g} with every "
            f"observation inside the published range for the path model assumed.",
        )
    return (
        Verdict.STRAINED,
        f"likelihood {likelihood:.4g} between {excluded_max:g} and {consistent_min:g}: "
        f"the path model is not excluded but requires sharing toward the edge of the "
        f"published distribution.",
    )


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
