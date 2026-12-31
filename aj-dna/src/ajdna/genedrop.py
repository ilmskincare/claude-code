"""Exploratory gene-drop simulation over an explicit pedigree.

NOT the simulate backend of spec 6.3. That backend is Ped-sim with
sex-specific genetic maps and a crossover-interference model, and where
Ped-sim is absent it returns BLANK; it does not fall back to this. What is
here is a plain gene drop -- Poisson crossovers on a sex-averaged map, no
interference -- and every result it returns carries the name
``genedrop_exploratory`` and that description, so it cannot be mistaken for
the specified instrument. Its published-effect consequences (spec 6.3:
interference narrows the distribution by about a tenth, a sex-specific map
widens it by a few per cent) are not modelled.

It exists because it answers something no table can. A table gives one
relationship at a time. A pedigree in which the same people are related
several ways, or in which several relatives of the subject are also related to
each other, has a JOINT distribution: if the subject drew a long share of one
grandparent's genome, every relative on that side is high together. Scoring
those relatives as independent observations counts the same luck several
times and produces confident probabilities that the data do not support.
Each replicate here drops founder genomes through the whole pedigree at once
and measures every requested pair in that same replicate, so the correlation
is kept.

No endogamous background is simulated: founders are unrelated. The figures
are therefore the PEDIGREE component of sharing only, and sit below what a
match list reports for an Ashkenazi pair.

Deterministic for a given seed (spec 12.4), and stable under growth of the
pedigree: every person draws from a private substream keyed on the seed, the
replicate, the chromosome and their own id (``_rng_for``), never on their
position in the pedigree. Adding somebody therefore leaves every figure already
computed for everybody else bit-identical. Standard library only.
"""

from __future__ import annotations

import hashlib
import math
import random
from bisect import bisect_right
from dataclasses import dataclass
from typing import Sequence

from .audit import AuditLog
from .config import Config
from .missing import Missing, Reason
from .pedigree import Pedigree, PedigreeError

BACKEND = "genedrop_exploratory"
DESCRIPTION = (
    "gene drop, sex-averaged map, Poisson crossovers without interference, "
    "unrelated founders; exploratory, not the spec 6.3 Ped-sim backend"
)

Haplotype = list[tuple[float, int]]  # sorted (start_cm, founder_label), first start 0


def _meiosis(h0: Haplotype, h1: Haplotype, length: float, rng: random.Random) -> Haplotype:
    """One gamete from a parent's two haplotypes."""
    current = rng.getrandbits(1)
    pair = (h0, h1)
    out: Haplotype = []
    pos = 0.0
    while True:
        nxt = pos + rng.expovariate(0.01)  # one crossover per 100 cM on average
        if nxt > length:
            nxt = length
        hap = pair[current]
        i = bisect_right(hap, (pos, math.inf)) - 1
        label = hap[i][1]
        if not out or out[-1][1] != label:
            out.append((pos, label))
        i += 1
        while i < len(hap) and hap[i][0] < nxt:
            if out[-1][1] != hap[i][1]:
                out.append(hap[i])
            i += 1
        if nxt >= length:
            return out
        pos = nxt
        current ^= 1


def _rng_for(seed: int, replicate: int, chrom_index: int, person_id: str) -> random.Random:
    """The private random stream for one person's two gametes on one chromosome.

    Keyed on identity, not on position in ``pedigree.order()``. A single stream
    consumed person by person moves every later draw when anybody is inserted
    ahead, so a figure would change because the pedigree grew and not because
    the evidence did. The key is hashed with BLAKE2b rather than ``hash()``,
    which Python salts per process and which would break spec 12.4.
    """
    key = f"{seed}\x1f{replicate}\x1f{chrom_index}\x1f{person_id}".encode("utf-8")
    return random.Random(int.from_bytes(hashlib.blake2b(key, digest_size=8).digest(), "big"))


def _shared_intervals(a: Haplotype, b: Haplotype, length: float, into: list) -> None:
    """Append the stretches where two haplotypes carry the same founder label."""
    i = j = 0
    pos = 0.0
    while pos < length and i < len(a) and j < len(b):
        end_a = a[i + 1][0] if i + 1 < len(a) else length
        end_b = b[j + 1][0] if j + 1 < len(b) else length
        end = end_a if end_a < end_b else end_b
        if a[i][1] == b[j][1]:
            into.append((pos, end))
        pos = end
        if end_a <= end:
            i += 1
        if end_b <= end:
            j += 1


def _pair_ibd(
    one: tuple[Haplotype, Haplotype],
    two: tuple[Haplotype, Haplotype],
    length: float,
    min_segment_cm: float,
) -> tuple[float, float]:
    """Half-identical total and longest segment on one chromosome.

    A stretch identical on both copies is counted once, as match lists do.
    That is a convention with a consequence for full siblings and double
    cousins: the full-sibling total here is 0.75 of the map (about 2,650 cM on
    3,536), comparable with a vendor total that counts a fully identical region
    once, and NOT with one that counts it twice (which reads about 3,540 cM for
    the same pair). For every pair that cannot be identical on both copies the
    two conventions give the same figure.
    """
    intervals: list[tuple[float, float]] = []
    for a in one:
        for b in two:
            _shared_intervals(a, b, length, intervals)
    if not intervals:
        return 0.0, 0.0
    intervals.sort()
    total = longest = 0.0
    start, end = intervals[0]
    for nxt_start, nxt_end in intervals[1:] + [(math.inf, math.inf)]:
        if nxt_start <= end + 1e-9:
            if nxt_end > end:
                end = nxt_end
            continue
        span = end - start
        if span >= min_segment_cm:
            total += span
            if span > longest:
                longest = span
        start, end = nxt_start, nxt_end
    return total, longest


@dataclass(frozen=True)
class PairDistribution:
    """What the replicates say about one pair."""

    pair: tuple[str, str]
    totals: tuple[float, ...]
    longests: tuple[float, ...]

    @staticmethod
    def _mean(values: Sequence[float]) -> float:
        return math.fsum(values) / len(values)

    @property
    def mean_total(self) -> float:
        return self._mean(self.totals)

    @property
    def sd_total(self) -> float:
        m = self.mean_total
        return math.sqrt(math.fsum((v - m) ** 2 for v in self.totals) / len(self.totals))

    @property
    def mean_longest(self) -> float:
        return self._mean(self.longests)

    @property
    def share_zero(self) -> float:
        """How often the pair share nothing above the segment threshold."""
        return sum(1 for v in self.totals if v == 0.0) / len(self.totals)

    @property
    def sd_longest(self) -> float:
        m = self.mean_longest
        return math.sqrt(math.fsum((v - m) ** 2 for v in self.longests) / len(self.longests))

    @property
    def share_zero_longest(self) -> float:
        """How often the pair have no segment at all above the segment threshold."""
        return sum(1 for v in self.longests if v == 0.0) / len(self.longests)

    @staticmethod
    def _quantile(values: Sequence[float], q: float) -> float | Missing:
        """Type-7 quantile of ``values``, or ``Missing(ZERO_INFLATED)``.

        Linear interpolation between order statistics (Hyndman and Fan type 7:
        ``h = (n - 1) q``), which is what a reader checking the figure against
        any standard package will get.

        Where the share of replicates at exactly zero exceeds ``q`` the quantile
        lies inside the point mass at zero. Returning 0.0 there reads as a lower
        bound and makes any screen built on it impossible to fail, so it is
        returned as ``Missing(ZERO_INFLATED)`` instead: the caller has to handle
        it, and the share at zero says how large the point mass is.
        """
        if not 0.0 <= q <= 1.0:
            raise ValueError(f"a quantile is taken at a probability in [0, 1], not {q!r}")
        zero = sum(1 for v in values if v == 0.0) / len(values)
        if zero > q:
            return Missing(
                Reason.ZERO_INFLATED,
                detail=(
                    f"{zero:.4g} of {len(values)} replicates share nothing above "
                    f"the segment threshold, which exceeds q={q:g}: the quantile lies "
                    f"inside the point mass at zero and is not a bound"
                ),
            )
        ordered = sorted(values)
        h = (len(ordered) - 1) * q
        lower = math.floor(h)
        if lower + 1 >= len(ordered):
            return ordered[-1]
        return ordered[lower] + (h - lower) * (ordered[lower + 1] - ordered[lower])

    def quantile_total(self, q: float) -> float | Missing:
        """The ``q`` quantile of the simulated totals, or ``Missing`` with a reason.

        See ``_quantile``: type 7, and ``Missing(ZERO_INFLATED)`` where the
        quantile lies inside the point mass at zero (``share_zero``).
        """
        return self._quantile(self.totals, q)

    def percentile_of_total(self, observed: float) -> float:
        """Share of replicates at or below ``observed``, in per cent."""
        return 100.0 * sum(1 for v in self.totals if v <= observed) / len(self.totals)

    def quantile_longest(self, q: float) -> float | Missing:
        """The ``q`` quantile of the simulated longest segments, or ``Missing``.

        Same conventions as ``quantile_total``. The longest segment is the
        longest single half-identical stretch at or above the segment threshold
        in the replicate; a replicate with none contributes 0.0, and that point
        mass is reported by ``share_zero_longest``.
        """
        return self._quantile(self.longests, q)

    def percentile_of_longest(self, observed: float) -> float:
        """Share of replicates whose longest segment is at or below ``observed``, in per cent."""
        return 100.0 * sum(1 for v in self.longests if v <= observed) / len(self.longests)


@dataclass(frozen=True)
class GeneDropResult:
    backend: str
    description: str
    seed: int
    replicates: int
    min_segment_cm: float
    map_total_cm: float
    pairs: tuple[PairDistribution, ...]

    def for_pair(self, a: str, b: str) -> PairDistribution:
        for dist in self.pairs:
            if dist.pair in ((a, b), (b, a)):
                return dist
        raise KeyError(f"{a}:{b} was not simulated")

    def correlation(self, first: tuple[str, str], second: tuple[str, str]) -> float:
        """Between-pair correlation of totals: the reason pairs are not independent."""
        x = self.for_pair(*first).totals
        y = self.for_pair(*second).totals
        mx, my = math.fsum(x) / len(x), math.fsum(y) / len(y)
        sxy = math.fsum((a - mx) * (b - my) for a, b in zip(x, y))
        sxx = math.fsum((a - mx) ** 2 for a in x)
        syy = math.fsum((b - my) ** 2 for b in y)
        if sxx == 0 or syy == 0:
            return 0.0
        return sxy / math.sqrt(sxx * syy)


def simulate(
    pedigree: Pedigree,
    pairs: Sequence[tuple[str, str]],
    *,
    chromosome_lengths_cm: Sequence[float],
    min_segment_cm: float,
    replicates: int,
    seed: int,
) -> GeneDropResult:
    if replicates < 1:
        raise ValueError("replicates must be at least 1")
    if not pairs:
        raise ValueError("no pairs to simulate")
    order = pedigree.order()
    known = set(order)
    for a, b in pairs:
        for person in (a, b):
            if person not in known:
                raise PedigreeError(f"{person!r} is not in the pedigree")
        if a == b:
            raise PedigreeError("a pair is two different people")

    totals: list[list[float]] = [[] for _ in pairs]
    longests: list[list[float]] = [[] for _ in pairs]
    for replicate in range(replicates):
        run_total = [0.0] * len(pairs)
        run_longest = [0.0] * len(pairs)
        label = 0
        for chrom_index, length in enumerate(chromosome_lengths_cm):
            haps: dict[str, tuple[Haplotype, Haplotype]] = {}
            for person in order:
                if pedigree.is_founder(person):
                    haps[person] = ([(0.0, label)], [(0.0, label + 1)])
                    label += 2
                else:
                    father, mother = pedigree.parents[person]
                    # Paternal gamete first, then maternal, from this person's own
                    # stream: nobody else's presence can move these draws.
                    rng = _rng_for(seed, replicate, chrom_index, person)
                    haps[person] = (
                        _meiosis(*haps[father], length, rng),
                        _meiosis(*haps[mother], length, rng),
                    )
            for k, (a, b) in enumerate(pairs):
                total, longest = _pair_ibd(haps[a], haps[b], length, min_segment_cm)
                run_total[k] += total
                if longest > run_longest[k]:
                    run_longest[k] = longest
        for k in range(len(pairs)):
            totals[k].append(run_total[k])
            longests[k].append(run_longest[k])

    return GeneDropResult(
        backend=BACKEND,
        description=DESCRIPTION,
        seed=seed,
        replicates=replicates,
        min_segment_cm=min_segment_cm,
        map_total_cm=float(sum(chromosome_lengths_cm)),
        pairs=tuple(
            PairDistribution(pair=tuple(pair), totals=tuple(totals[k]), longests=tuple(longests[k]))
            for k, pair in enumerate(pairs)
        ),
    )


def simulate_from_config(
    pedigree: Pedigree,
    pairs: Sequence[tuple[str, str]],
    config: Config,
    audit: AuditLog,
    *,
    replicates: int | None = None,
) -> GeneDropResult:
    """Run with every setting read from ``config.yaml`` and written to the audit log."""
    lengths = [float(v) for v in config.get("genedrop.chromosome_lengths_cm")]
    min_segment = config.float_("genedrop.min_segment_cm")
    n = replicates if replicates is not None else config.int_("genedrop.replicates")
    seed = config.int_("scoring.random_seed")
    audit.seed(seed)
    audit.threshold("genedrop.min_segment_cm", min_segment, stage="pedigree", applied_to="simulated IBD")
    audit.model(
        BACKEND,
        hypothesis="pedigree",
        detail={
            "description": DESCRIPTION,
            "replicates": n,
            "map_total_cm": sum(lengths),
            "pairs": [f"{a}:{b}" for a, b in pairs],
            "spec_6_3_compliant": False,
        },
    )
    return simulate(
        pedigree,
        pairs,
        chromosome_lengths_cm=lengths,
        min_segment_cm=min_segment,
        replicates=n,
        seed=seed,
    )
