"""Reference data, interpolation and the population background floor.

Spec sections 5.1 to 5.6. All tables are loaded from the versioned data files
with their citations; nothing in this module hard-codes a published figure.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .missing import BLANK, Missing, Reason, is_missing

# --------------------------------------------------------------------------
# Verification state of a reference table
# --------------------------------------------------------------------------

#: A table's `verification` field says whether its figures were actually taken
#: from the cited source. A citation is a claim about where a figure came from;
#: it is not evidence that anyone checked. The engine refuses general-population
#: fallback on the authority of these tables (spec 5.1), so an unverified table
#: makes every downstream figure provisional, and the report must say so.
VERIFIED = "verified"
UNVERIFIED = "unverified"
UNKNOWN = "unknown"


def verification_of(source: dict[str, Any]) -> str:
    """Read a sidecar's verification state, defaulting to unknown, never verified.

    A missing field means nobody recorded a check, which is not the same as a
    check having passed. Spec 3.3 forbids defaulting absence to a value; the
    same logic applies to defaulting it to a reassurance.
    """
    raw = str(source.get("verification", "")).strip().lower()
    return raw if raw in (VERIFIED, UNVERIFIED) else UNKNOWN


def verification_note(source: dict[str, Any]) -> str | Missing:
    note = str(source.get("verification_note", "")).strip()
    return note or Missing(Reason.NOT_SUPPLIED, detail="no verification note recorded")


# --------------------------------------------------------------------------
# Distributions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Distribution:
    """An empirical distribution summarised by minimum, mean and maximum.

    The survey publishes min, max and mean per relationship, not a full density.
    The CDF used here is piecewise linear through (min, 0), (mean, 0.5) and
    (max, 1.0). That is an approximation and is recorded as such on every row
    that uses it; where a pedigree is supplied the simulate backend replaces it
    with an empirical distribution from Ped-sim.
    """

    minimum: float
    mean: float
    maximum: float
    n: int | Missing | None = None
    label: str = ""
    kind: str = "total_cm"
    source: str = ""
    approximation: str = "piecewise_linear_min_mean_max"

    def __post_init__(self) -> None:
        if not (self.minimum <= self.mean <= self.maximum):
            raise ValueError(
                f"{self.label} {self.kind}: min {self.minimum} / mean {self.mean} "
                f"/ max {self.maximum} are not ordered"
            )

    def percentile(self, observed: float) -> float:
        """Fraction of the distribution at or below ``observed``, in [0, 1]."""
        if observed <= self.minimum:
            return 0.0
        if observed >= self.maximum:
            return 1.0
        if observed <= self.mean:
            span = self.mean - self.minimum
            if span == 0:
                return 0.5
            return 0.5 * (observed - self.minimum) / span
        span = self.maximum - self.mean
        if span == 0:
            return 0.5
        return 0.5 + 0.5 * (observed - self.mean) / span

    def density(self, observed: float) -> float:
        """Piecewise-constant density at ``observed``, per cM."""
        if observed < self.minimum or observed > self.maximum:
            return 0.0
        if observed <= self.mean:
            span = self.mean - self.minimum
            return 0.5 / span if span > 0 else 0.0
        span = self.maximum - self.mean
        return 0.5 / span if span > 0 else 0.0

    def contains(self, observed: float) -> bool:
        return self.minimum <= observed <= self.maximum

    def range_text(self) -> str:
        return f"{self.minimum:g}-{self.maximum:g} cM (mean {self.mean:g})"

    # ---- what the scorer asks of any distribution ----

    @property
    def hard_bounds(self) -> bool:
        """True where ``minimum`` and ``maximum`` are bounds a source published.

        A summary of simulated replicates has a smallest and a largest replicate,
        which move with the replicate count and the seed and bound nothing.
        """
        return True

    @property
    def range_name(self) -> str:
        """How the range is to be named in a note or a verdict reason."""
        return "published"

    def lower_tail(self, observed: float) -> float:
        """Probability of ``observed`` or less."""
        return self.percentile(observed)

    def upper_tail(self, observed: float) -> float:
        """Probability of ``observed`` or more."""
        return 1.0 - self.percentile(observed)

    @property
    def share_zero(self) -> float | Missing:
        """Size of the point mass at exactly zero; not known for a published summary."""
        return Missing(Reason.NOT_COMPUTABLE, detail="a min/mean/max summary has no point mass")

    def lower_tail_inside_zero_mass(self, observed: float) -> bool:
        return False


@dataclass(frozen=True)
class EmpiricalDistribution(Distribution):
    """A distribution scored from its replicates, not from min/mean/max.

    ``minimum``, ``mean`` and ``maximum`` are kept because the row prints them,
    but they are SAMPLE figures: the smallest and largest of ``n`` replicates
    are not bounds, and nothing here treats them as bounds.

    Tail probabilities are the Monte Carlo estimate ``(k + 1) / (n + 1)``, where
    ``k`` is the number of replicates at least as extreme as the observation.
    It is never zero: ``n`` replicates cannot show that a probability is below
    ``1 / (n + 1)``, so an observation outside every replicate gets that
    resolution limit rather than an impossible 0.0, and the figure tightens
    smoothly as ``n`` grows instead of switching at the sample extreme.

    Replicates at exactly zero (a pair sharing nothing above the segment
    threshold) are a point mass. ``share_zero`` reports it, and
    ``lower_tail_inside_zero_mass`` says when a lower tail consists of nothing
    else, which the scorer returns as ``Missing(ZERO_INFLATED)``.
    """

    replicates: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.replicates:
            raise ValueError(f"{self.label} {self.kind}: an empirical distribution needs replicates")
        if any(a > b for a, b in zip(self.replicates, self.replicates[1:])):
            raise ValueError(f"{self.label} {self.kind}: replicates must be sorted")

    @classmethod
    def from_replicates(
        cls, values, *, label: str, kind: str, source: str, approximation: str
    ) -> "EmpiricalDistribution":
        ordered = tuple(sorted(float(v) for v in values))
        if not ordered:
            raise ValueError(f"{label} {kind}: an empirical distribution needs replicates")
        return cls(
            minimum=ordered[0],
            mean=math.fsum(ordered) / len(ordered),
            maximum=ordered[-1],
            n=len(ordered),
            label=label,
            kind=kind,
            source=source,
            approximation=approximation,
            replicates=ordered,
        )

    @property
    def hard_bounds(self) -> bool:
        return False

    @property
    def range_name(self) -> str:
        return f"simulated ({len(self.replicates)} replicates)"

    def percentile(self, observed: float) -> float:
        """Share of replicates at or below ``observed``, in [0, 1]."""
        return bisect.bisect_right(self.replicates, observed) / len(self.replicates)

    def density(self, observed: float) -> float:
        raise NotImplementedError("an empirical distribution is scored by its tails")

    def lower_tail(self, observed: float) -> float:
        k = bisect.bisect_right(self.replicates, observed)
        return (k + 1) / (len(self.replicates) + 1)

    def upper_tail(self, observed: float) -> float:
        k = len(self.replicates) - bisect.bisect_left(self.replicates, observed)
        return (k + 1) / (len(self.replicates) + 1)

    @property
    def tail_resolution(self) -> float:
        """The smallest tail these replicates can report."""
        return 1.0 / (len(self.replicates) + 1)

    @property
    def share_zero(self) -> float:
        return bisect.bisect_right(self.replicates, 0.0) / len(self.replicates)

    def lower_tail_inside_zero_mass(self, observed: float) -> bool:
        """True where no replicate above zero is at or below ``observed``."""
        zeros = bisect.bisect_right(self.replicates, 0.0)
        return zeros > 0 and bisect.bisect_right(self.replicates, observed) <= zeros


# --------------------------------------------------------------------------
# Relationship table
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RelationshipRow:
    relationship: str
    n: int
    total: Distribution
    longest: Distribution
    subject_generations: int | Missing
    match_generations: int | Missing
    half: bool | Missing

    @property
    def coefficient(self) -> float | Missing:
        """Expected shared fraction for one path from a full ancestral couple.

        ``2 ** (1 - (g1 + g2))``: full siblings 0.5, first cousins 0.125,
        second cousins 0.03125. Halved where the common ancestry is a single
        ancestor rather than a couple.
        """
        if is_missing(self.subject_generations) or is_missing(self.match_generations):
            return Missing(
                Reason.NOT_COMPUTABLE,
                detail=f"{self.relationship} is not a couple-descent path",
            )
        coeff = 2.0 ** (1 - (int(self.subject_generations) + int(self.match_generations)))
        if self.half is True:
            coeff /= 2.0
        return coeff


def _cell(raw: str, reason: Reason = Reason.NOT_SUPPLIED):
    text = raw.strip()
    if text == "" or text == BLANK:
        return Missing(reason, detail="table cell BLANK")
    return text


@dataclass(frozen=True)
class RelationshipTable:
    rows: dict[str, RelationshipRow]
    source: dict[str, Any]
    source_file: Path
    checksum: str
    allow_general_population_fallback: bool = False

    @classmethod
    def load(cls, csv_path: Path, *, allow_general_population_fallback: bool = False):
        side = csv_path.with_suffix(".source.yaml")
        source = yaml.safe_load(side.read_text(encoding="utf-8")) if side.is_file() else {}
        raw = csv_path.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        rows: dict[str, RelationshipRow] = {}
        with csv_path.open(newline="", encoding="utf-8") as fh:
            for rec in csv.DictReader(fh):
                name = rec["relationship"].strip()
                citation = str(source.get("citation", "")).strip()
                rows[name] = RelationshipRow(
                    relationship=name,
                    n=int(rec["n"]),
                    total=Distribution(
                        minimum=float(rec["total_cm_min"]),
                        mean=float(rec["total_cm_mean"]),
                        maximum=float(rec["total_cm_max"]),
                        n=int(rec["n"]),
                        label=name,
                        kind="total_cm",
                        source=citation,
                    ),
                    longest=Distribution(
                        minimum=float(rec["longest_min"]),
                        mean=float(rec["longest_mean"]),
                        maximum=float(rec["longest_max"]),
                        n=int(rec["n"]),
                        label=name,
                        kind="longest_segment_cm",
                        source=citation,
                    ),
                    subject_generations=(
                        int(rec["subject_generations"])
                        if _cell(rec["subject_generations"]) is not None
                        and not is_missing(_cell(rec["subject_generations"]))
                        else Missing(Reason.NOT_COMPUTABLE, detail="direct line")
                    ),
                    match_generations=(
                        int(rec["match_generations"])
                        if not is_missing(_cell(rec["match_generations"]))
                        else Missing(Reason.NOT_COMPUTABLE, detail="direct line")
                    ),
                    half=(
                        rec["half"].strip().lower() == "true"
                        if not is_missing(_cell(rec["half"]))
                        else Missing(Reason.NOT_COMPUTABLE, detail="direct line")
                    ),
                )
        return cls(
            rows=rows,
            source=source,
            source_file=csv_path,
            checksum=checksum,
            allow_general_population_fallback=allow_general_population_fallback,
        )

    @property
    def citation(self) -> str:
        return str(self.source.get("citation", "")).strip()

    @property
    def verification(self) -> str:
        return verification_of(self.source)

    @property
    def verification_note(self) -> str | Missing:
        return verification_note(self.source)

    def endogamy_baseline(self, genome_cm: float, max_coefficient: float) -> float:
        """Background sharing between two Ashkenazim, fitted from this table.

        The coalescent floor is a sanity bound and reads 1.4 cM at an 8 cM
        threshold, orders of magnitude under what Ashkenazi pairs actually share.
        This instead measures the background the survey itself contains: for every
        relationship, the published mean minus the pedigree-only expectation
        ``coefficient * genome_cm``. That residual is roughly flat across the table -
        72, 60, 36, 60, 57, 60, 39, 44 cM for 1C, 1C1R, 1C2R, 2C, 2C1R, 3C, 4C, 5C -
        which is what an additive background independent of the pedigree path must
        look like (1C2R, on 129 submissions, is the low one).

        It is fitted on the ANALYTIC scale (``genome_cm``, no segment cut). The
        gene drop runs on its own, slightly longer map with a segment threshold,
        so added to gene-drop output the figure is a few cM low (about 53 against
        56 refitted at 7 cM); pedigree_paths.csv states the basis beside it.

        Rows at or below ``max_coefficient`` are used: close relationships are
        dominated by pedigree sharing, so their residual is mostly noise in the
        published mean, while distant ones are almost all background.

        Needed only where pedigree sharing is modelled on its own, as the gene drop
        does. It must NOT be added to a table lookup, whose figures already contain
        it (docs/deviations.md section 2).
        """
        num = den = 0.0
        used: list[str] = []
        for name, row in self.rows.items():
            if is_missing(row.coefficient) or row.coefficient > max_coefficient:
                continue
            residual = row.total.mean - row.coefficient * genome_cm
            num += residual * row.n
            den += row.n
            used.append(name)
        if den == 0.0:
            raise ValueError(
                f"no relationship row at or below coefficient {max_coefficient} "
                f"from which to fit the endogamy baseline"
            )
        return num / den

    def get(self, relationship: str) -> RelationshipRow:
        try:
            return self.rows[relationship]
        except KeyError as exc:
            raise KeyError(
                f"{relationship!r} is not in {self.source_file.name}. Use "
                f"interpolate() to derive it within this table; falling back to "
                f"general-population figures is prohibited (spec 5.1)."
            ) from exc

    def _anchors(self) -> list[tuple[float, RelationshipRow]]:
        out = []
        for row in self.rows.values():
            coeff = row.coefficient
            if not is_missing(coeff) and coeff > 0:
                out.append((float(coeff), row))
        return sorted(out, key=lambda pair: pair[0])

    def by_generations(
        self, subject_generations: int, match_generations: int, *, half: bool = False
    ) -> RelationshipRow | None:
        """The row for this exact generation pair, if the table holds one.

        The path coefficient alone is degenerate: a second cousin (3 + 3) and a
        first cousin twice removed (2 + 4) share a coefficient of 0.03125 but
        have materially different empirical distributions in this survey, so a
        coefficient-only lookup would silently return whichever row happened to
        sort first. The generation pair is checked in both orders, because the
        table does not distinguish which side is removed.
        """
        for row in self.rows.values():
            if is_missing(row.subject_generations) or is_missing(row.match_generations):
                continue
            g1, g2 = int(row.subject_generations), int(row.match_generations)
            same_half = (row.half is True) == bool(half)
            if same_half and {g1, g2} == {subject_generations, match_generations}:
                return row
        return None

    def interpolate(self, subject_generations: int, match_generations: int, *, half: bool = False):
        """Derive a distribution for a relationship absent from the table.

        An exact generation pair is read straight from the table. Otherwise
        interpolation is log-linear on the path coefficient, between the two
        bracketing rows of this table. Outside the table's own coefficient range
        the result is ``Missing(OUT_OF_TABLE)``: the engine does not extrapolate
        and does not reach for a general-population figure (spec 5.1).
        """
        coeff = 2.0 ** (1 - (subject_generations + match_generations))
        if half:
            coeff /= 2.0
        anchors = self._anchors()
        row = self.by_generations(subject_generations, match_generations, half=half)
        if row is not None:
            return {
                "relationship": row.relationship,
                "total": row.total,
                "longest": row.longest,
                "method": "exact_table_row",
                "coefficient": coeff,
            }
        lower = [(c, r) for c, r in anchors if c < coeff]
        upper = [(c, r) for c, r in anchors if c > coeff]
        if not lower or not upper:
            if not self.allow_general_population_fallback:
                return {
                    "relationship": f"g{subject_generations}+g{match_generations}",
                    "total": Missing(
                        Reason.OUT_OF_TABLE,
                        detail=(
                            f"coefficient {coeff:.3e} lies outside the range of "
                            f"{self.source_file.name}; general-population "
                            f"fallback is prohibited"
                        ),
                    ),
                    "longest": Missing(Reason.OUT_OF_TABLE, detail="see total"),
                    "method": "refused_out_of_table",
                    "coefficient": coeff,
                }
            raise RuntimeError(
                "allow_general_population_fallback is true, which spec 5.1 "
                "prohibits for an Ashkenazi subject"
            )
        c_lo, r_lo = lower[-1]
        c_hi, r_hi = upper[0]
        w = (math.log(coeff) - math.log(c_lo)) / (math.log(c_hi) - math.log(c_lo))

        def blend(a: Distribution, b: Distribution, kind: str) -> Distribution:
            return Distribution(
                minimum=a.minimum + w * (b.minimum - a.minimum),
                mean=a.mean + w * (b.mean - a.mean),
                maximum=a.maximum + w * (b.maximum - a.maximum),
                n=Missing(Reason.NOT_COMPUTABLE, detail="interpolated row"),
                label=f"interp({r_lo.relationship},{r_hi.relationship})",
                kind=kind,
                source=self.citation,
                approximation="log_linear_interpolation_within_table",
            )

        return {
            "relationship": f"interp({r_lo.relationship}..{r_hi.relationship})",
            "total": blend(r_lo.total, r_hi.total, "total_cm"),
            "longest": blend(r_lo.longest, r_hi.longest, "longest_segment_cm"),
            "method": "log_linear_within_table",
            "coefficient": coeff,
            "between": (r_lo.relationship, r_hi.relationship),
        }


# --------------------------------------------------------------------------
# Segment distribution (Paull et al.)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SegmentDistribution:
    bands: dict[str, dict[str, Any]]
    source: dict[str, Any]
    source_file: Path

    @property
    def verification(self) -> str:
        return verification_of(self.source)

    @property
    def verification_note(self) -> str | Missing:
        return verification_note(self.source)

    @classmethod
    def load(cls, csv_path: Path) -> "SegmentDistribution":
        side = csv_path.with_suffix(".source.yaml")
        source = yaml.safe_load(side.read_text(encoding="utf-8")) if side.is_file() else {}
        bands: dict[str, dict[str, Any]] = {}
        with csv_path.open(newline="", encoding="utf-8") as fh:
            for rec in csv.DictReader(fh):
                bands[rec["band"]] = {
                    k: (
                        Missing(Reason.NOT_SUPPLIED, detail="band is open-ended")
                        if v.strip() == BLANK
                        else float(v)
                    )
                    for k, v in rec.items()
                    if k != "band"
                }
        return cls(bands=bands, source=source, source_file=csv_path)

    def sign_inverts_at_cm(self, *, tolerance_cm: float = 0.5) -> float | Missing:
        """The segment length at or above which Ashkenazi pairs share LESS.

        The 12 to 15 cM band carries a delta of -0.1 cM, which is within
        rounding of zero rather than a real inversion; ``tolerance_cm`` excludes
        such a band so that the answer is the 15 cM boundary the spec names.
        Call with ``tolerance_cm=0`` to see the first nominally negative band.
        """
        for name, row in self.bands.items():
            if name == "total":
                continue
            delta = row["delta_cm"]
            if not is_missing(delta) and float(delta) < -abs(tolerance_cm):
                return float(row["band_min_cm"])
        return Missing(Reason.NOT_COMPUTABLE, detail="no band with a material negative delta")

    def share_of_difference(self, band_names: tuple[str, ...]) -> float:
        total = float(self.bands["total"]["delta_cm"])
        part = sum(float(self.bands[b]["delta_cm"]) for b in band_names)
        return part / total


# --------------------------------------------------------------------------
# Haplogroup frequencies
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class HaplogroupFrequencies:
    frequencies: dict[str, float]
    parents: dict[str, str | Missing]
    notes: dict[str, str | Missing]
    source: dict[str, Any]
    source_file: Path

    @property
    def verification(self) -> str:
        return verification_of(self.source)

    @property
    def verification_note(self) -> str | Missing:
        return verification_note(self.source)

    @classmethod
    def load(cls, csv_path: Path) -> "HaplogroupFrequencies":
        side = csv_path.with_suffix(".source.yaml")
        source = yaml.safe_load(side.read_text(encoding="utf-8")) if side.is_file() else {}
        freq: dict[str, float] = {}
        parents: dict[str, str | Missing] = {}
        notes: dict[str, str | Missing] = {}
        with csv_path.open(newline="", encoding="utf-8") as fh:
            for rec in csv.DictReader(fh):
                name = rec["haplogroup"].strip()
                freq[name] = float(rec["frequency"])
                parents[name] = _cell(rec["parent"], Reason.NOT_SUPPLIED)
                notes[name] = _cell(rec["note"], Reason.NOT_SUPPLIED)
        return cls(frequencies=freq, parents=parents, notes=notes, source=source, source_file=csv_path)

    def discriminating_power_bits(self, haplogroup: str) -> float | Missing:
        """Information carried by membership of this haplogroup, in bits.

        ``-log2(frequency)``. A haplogroup held by about 30 per cent of the
        population carries about 1.7 bits, which is essentially no power to
        distinguish one Ashkenazi man from another. Signal resides in the
        terminal branch.
        """
        freq = self.frequencies.get(haplogroup)
        if freq is None:
            return Missing(
                Reason.NOT_RESOLVED,
                detail=(
                    f"{haplogroup!r} is not in {self.source_file.name}; terminal "
                    f"branch placement is resolved at run time against a haplotree, "
                    f"never hard-coded (spec 7.3)"
                ),
            )
        if freq <= 0:
            return Missing(Reason.NOT_COMPUTABLE, detail="frequency is zero")
        return -math.log2(freq)


# --------------------------------------------------------------------------
# Population background floor (spec 5.6)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BackgroundFloor:
    threshold_cm: float
    coalescent_cm: float
    panel_coverage_cm: float | Missing
    agreement_ratio: float | Missing
    parameters: dict[str, Any]
    method: str
    citations: list[str]

    def as_text(self) -> str:
        parts = [
            f"floor at >={self.threshold_cm:g} cM: {self.coalescent_cm:.2f} cM "
            f"expected between two random members of the population"
        ]
        if not is_missing(self.panel_coverage_cm):
            parts.append(f"panel-coverage cross-check {float(self.panel_coverage_cm):.2f} cM")
        return "; ".join(parts)


@dataclass(frozen=True)
class BackgroundModel:
    params: dict[str, Any]
    source_file: Path

    @classmethod
    def load(cls, yaml_path: Path) -> "BackgroundModel":
        return cls(params=yaml.safe_load(yaml_path.read_text(encoding="utf-8")), source_file=yaml_path)

    @property
    def verification(self) -> str:
        return verification_of(self.params)

    @property
    def verification_note(self) -> str | Missing:
        return verification_note(self.params)

    @property
    def genome_cm(self) -> float:
        return float(self.params["genome_cm"])

    def floor(
        self,
        threshold_cm: float,
        *,
        effective_size: float | None = None,
        generations: float | None = None,
        max_generations: int = 2000,
    ) -> BackgroundFloor:
        """Expected IBD above ``threshold_cm`` between two random members.

        Coalescent model. Two haploid genomes drawn from a population that
        passed through a founder bottleneck of effective size ``N`` ``g_b``
        generations ago can coalesce only at or after the bottleneck. The
        probability of coalescence in generation ``g`` is geometric with
        parameter ``1 / (2N)``, and a segment inherited from a common ancestor
        ``g`` generations back has length exponentially distributed with mean
        ``1 / (2g)`` Morgans, so survives a threshold ``u`` Morgans with
        probability ``exp(-2 g u)``:

            E[fraction >= u] = sum_g  (1/2N) (1 - 1/2N)^(g - g_b) exp(-2 g u)

        This is deliberately independent of the empirical relationship table,
        so that it works as a sanity floor rather than a restatement of it.
        """
        founder = self.params["founder"]
        n_eff = float(effective_size if effective_size is not None else founder["effective_size_min"])
        g_b = float(
            generations
            if generations is not None
            else founder["generations_before_present_min"]
        )
        u_morgans = threshold_cm / 100.0
        p = 1.0 / (2.0 * n_eff)
        total = 0.0
        for g in range(int(g_b), int(g_b) + max_generations):
            total += p * ((1.0 - p) ** (g - g_b)) * math.exp(-2.0 * g * u_morgans)
        coalescent_cm = total * self.genome_cm

        coverage = self.params.get("genome_coverage", {})
        panel_cm: float | Missing = Missing(
            Reason.NOT_COMPUTABLE,
            detail=f"no published coverage figure at >{threshold_cm:g} cM",
        )
        key = {3.0: "gt_3_cm", 5.0: "gt_5_cm"}.get(float(threshold_cm))
        if key and key in coverage:
            panel_cm = (
                self.genome_cm
                * float(coverage[key])
                / float(coverage["reference_panel_individuals"])
            )
        ratio: float | Missing = (
            Missing(Reason.NOT_COMPUTABLE, detail="no cross-check available")
            if is_missing(panel_cm) or coalescent_cm == 0
            else float(panel_cm) / coalescent_cm
        )
        citations = [str(founder.get("citation", ""))]
        if coverage.get("citation"):
            citations.append(str(coverage["citation"]))
        return BackgroundFloor(
            threshold_cm=threshold_cm,
            coalescent_cm=coalescent_cm,
            panel_coverage_cm=panel_cm,
            agreement_ratio=ratio,
            parameters={
                "effective_size": n_eff,
                "generations_before_present": g_b,
                "genome_cm": self.genome_cm,
                "ibd_ratio_vs_european_cohort": self.params.get("ibd_ratio_vs_european_cohort"),
            },
            method="bottleneck_coalescent_exponential_segment_length",
            citations=[c for c in citations if c],
        )


@dataclass(frozen=True)
class ReferenceSet:
    relationships: RelationshipTable
    segments: SegmentDistribution
    haplogroups: HaplogroupFrequencies
    background: BackgroundModel

    @classmethod
    def load(cls, config) -> "ReferenceSet":
        return cls(
            relationships=RelationshipTable.load(
                config.reference_file("relationship_table"),
                allow_general_population_fallback=config.bool_(
                    "reference.allow_general_population_fallback"
                ),
            ),
            segments=SegmentDistribution.load(config.reference_file("segment_distribution")),
            haplogroups=HaplogroupFrequencies.load(
                config.reference_file("haplogroup_frequency")
            ),
            background=BackgroundModel.load(config.reference_file("background_model")),
        )


    def tables(self) -> dict[str, Any]:
        """Each reference source by name, for verification and provenance reporting."""
        return {
            "relationship_table": self.relationships,
            "segment_distribution": self.segments,
            "haplogroup_frequency": self.haplogroups,
            "background_model": self.background,
        }

    def unverified(self) -> list[tuple[str, str, str, str | Missing]]:
        """Every table not confirmed against its cited source.

        Returns (name, state, file name, note) for each table whose verification
        is not VERIFIED, so a caller can refuse to run, warn, or print a caveat.
        A table is listed when nobody recorded a check, as well as when a check
        failed: the engine cannot tell those apart and must not imply it can.
        """
        out: list[tuple[str, str, str, str | Missing]] = []
        for name, table in self.tables().items():
            state = table.verification
            if state != VERIFIED:
                out.append((name, state, table.source_file.name, table.verification_note))
        return out

    @property
    def fully_verified(self) -> bool:
        return not self.unverified()
