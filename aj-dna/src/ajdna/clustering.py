"""Stage 5, cluster (spec section 4.5).

Segment-overlap clustering only. Mutual-match autoclustering is disabled by
default and refused with its quantitative basis (spec 6.4).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import combinations
from typing import Sequence

from .audit import AuditLog
from .conflicts import Category, ConflictRegister
from .types import ClusterStatus, CrossMatch, Match, Segment


class RefusedMethod(RuntimeError):
    """Raised when a method the engine refuses is invoked (spec 6.4)."""


@dataclass(frozen=True)
class Cluster:
    cluster_id: str
    chromosome: int
    start_bp: int
    end_bp: int
    members: tuple[str, ...]
    total_cm: float
    status: ClusterStatus
    caveat: str
    min_members: int = 3
    contradicted: bool = False

    @property
    def is_triangulation_candidate(self) -> bool:
        # A group shown to sit on opposite parental copies is not a candidate for
        # anything; publishing it as one invites it to be scored as a triangulation.
        if self.contradicted:
            return False
        # +1 for the subject, who shares every segment in the group.
        return len(self.members) + 1 >= self.min_members

    @property
    def is_triangulated(self) -> bool:
        """True only once every pair has been shown to share the window."""
        return self.status is ClusterStatus.TRIANGULATED


CO_LOCATION_CAVEAT = (
    "Co-located segments may lie on different chromosome copies. This group is "
    "PROVISIONAL until phase is established; it is a candidate triangulation "
    "group, not a confirmed one (spec 4.5)."
)


def _birth_status(config) -> ClusterStatus:
    """A cluster is born PROVISIONAL, whatever the config says.

    cluster.default_status was read straight into the Cluster, so setting it to
    TRIANGULATED in config made every group arrive triangulated without a single
    cross-match leg ever being examined. A status that records evidence cannot be
    settable as a default.
    """
    stated = ClusterStatus(config.str_("cluster.default_status"))
    if stated is not ClusterStatus.PROVISIONAL:
        raise ValueError(
            f"cluster.default_status is {stated.value}; a cluster is born PROVISIONAL "
            f"and reaches {ClusterStatus.TRIANGULATED.value} only by evidence"
        )
    return stated


def cluster_by_overlap(matches: Sequence[Match], config, audit: AuditLog) -> list[Cluster]:
    """Group matches by overlapping chromosome coordinates above the threshold."""
    min_cm = config.float_("cluster.min_overlap_cm")
    min_members = config.int_("cluster.min_members_for_triangulation")
    min_fraction = config.float_("cluster.min_overlap_fraction")
    audit.threshold("cluster.min_overlap_cm", min_cm, stage="cluster", applied_to="segments")
    audit.threshold(
        "cluster.min_members_for_triangulation", min_members, stage="cluster", applied_to="groups"
    )

    entries: list[tuple[str, Segment]] = [
        (m.match_id, s)
        for m in matches
        for s in m.segments
        if not s.is_x and s.cm >= min_cm
    ]
    entries.sort(key=lambda pair: (pair[1].chromosome, pair[1].start_bp))

    def grow(seed: int, pool: set[int]) -> tuple[set[str], int, int, float, list[int]]:
        """Build the group a seed supports, considering EVERY free segment.

        The old scan only looked forward from the seed, so which groups formed at
        all depended on where each segment happened to sort - and a short segment
        could pair off with a long one and consume it before the group that long
        segment really belonged to was ever built.
        """
        _, seg = entries[seed]
        members = {entries[seed][0]}
        start, end, total, group = seg.start_bp, seg.end_bp, seg.cm, [seed]
        for j in sorted(pool, key=lambda k: entries[k][1].start_bp):
            if j == seed:
                continue
            other_id, other = entries[j]
            if other.chromosome != seg.chromosome:
                continue
            overlap = min(end, other.end_bp) - max(start, other.start_bp)
            shorter = min(end - start, other.end_bp - other.start_bp)
            if shorter > 0 and overlap / shorter >= min_fraction:
                members.add(other_id)
                start = max(start, other.start_bp)
                end = min(end, other.end_bp)
                total += other.cm
                group.append(j)
        # A segment CONTAINING the window shares the whole region with every member,
        # the strongest overlap there is, and cannot narrow the window further.
        for k in sorted(pool):
            if k in group or entries[k][1].chromosome != seg.chromosome:
                continue
            if entries[k][1].start_bp <= start and entries[k][1].end_bp >= end:
                members.add(entries[k][0])
                total += entries[k][1].cm
                group.append(k)
        return members, start, end, total, group

    clusters: list[Cluster] = []
    index = 0
    free: set[int] = set(range(len(entries)))

    # Take the BEST group each round rather than the leftmost one: largest membership
    # first, then the tightest window. A greedy left-to-right pass lets an accidental
    # small pair claim a segment that a larger, genuine group needs.
    while free:
        best = None
        for seed in sorted(free):
            members, start, end, total, group = grow(seed, free)
            key = (len(members), -(end - start))
            if best is None or key > best[0]:
                best = (key, members, start, end, total, group)
        if best is None:
            break
        _, members, start, end, total, group = best
        if len(members) + 1 < min_members:
            break
        free -= set(group)
        index += 1
        clusters.append(
            Cluster(
                cluster_id=f"C{index:03d}",
                chromosome=entries[group[0]][1].chromosome,
                start_bp=start,
                end_bp=end,
                members=tuple(sorted(members)),
                total_cm=total,
                status=_birth_status(config),
                min_members=min_members,
                caveat=CO_LOCATION_CAVEAT,
            )
        )
    audit.record(
        "cluster_result",
        groups=len(clusters),
        candidates=[c.cluster_id for c in clusters if c.is_triangulation_candidate],
        status=config.str_("cluster.default_status"),
        caveat=CO_LOCATION_CAVEAT,
    )
    return clusters


def refuse_autocluster(config, audit: AuditLog) -> str:
    """Refuse mutual-match autoclustering and state why, with the numbers."""
    basis = config.get("refused_methods.autocluster.quantitative_basis")
    reason = config.str_("refused_methods.autocluster.reason")
    audit.refusal("autocluster", reason=reason, basis=basis)
    return refusal_text(config, "autocluster")


def refusal_text(config, method: str) -> str:
    label = config.str_(f"refused_methods.{method}.label")
    reason = config.str_(f"refused_methods.{method}.reason")
    lines = [f"{label}: REFUSED. {reason}"]
    try:
        basis = config.get(f"refused_methods.{method}.quantitative_basis")
    except Exception:
        basis = None
    if isinstance(basis, dict):
        lines.append("  Quantitative basis:")
        for key, value in basis.items():
            if key == "statement":
                continue
            lines.append(f"    {key}: {value}")
        if "statement" in basis:
            lines.append(f"  {' '.join(str(basis['statement']).split())}")
    return "\n".join(lines)


def all_refusals(config) -> str:
    return "\n".join(
        refusal_text(config, method) for method in sorted(config.get("refused_methods"))
    )


TRIANGULATED_CAVEAT = (
    "Every pair in this group shares this window with EACH OTHER, not only with "
    "the subject, so the members sit on one parental copy here. Triangulated on "
    "cross-match segments; phase itself is still not established (spec 4.5)."
)

PARTIAL_CAVEAT = (
    "Co-located on the subject's segments, and no cross-match segment was "
    "supplied for every pair, so this remains a candidate group and not a "
    "confirmed triangulation (spec 3.3: absent data is not evidence of absence)."
)


def confirm_triangulations(
    clusters: Sequence[Cluster],
    cross_matches: Sequence[CrossMatch],
    config,
    audit: AuditLog,
    register: ConflictRegister | None = None,
    *,
    exhaustive: bool = False,
) -> list[Cluster]:
    """Upgrade candidate groups to TRIANGULATED using match-to-match segments.

    A group found by ``cluster_by_overlap`` is only a co-location: its members
    each share the window with the SUBJECT, which they would also do if they sat
    on opposite parental copies. Confirming it needs the third leg of every
    triangle - the segment the two MATCHES share with each other.

    ``exhaustive`` says whether the supplied cross-match data lists every pair.
    When it is False a pair with no record is UNKNOWN and the group stays
    PROVISIONAL, because spec 3.3 forbids reading absent data as a measurement.
    Only when the caller states the data is complete does a missing pair become
    a contradiction - two people who share the window with the subject but not
    with each other are on different copies, and that is a real conflict.
    """
    min_frac = config.float_("cluster.triangulation_min_overlap_fraction")
    min_leg_cm = config.float_("cluster.min_cross_match_cm")
    audit.threshold(
        "cluster.min_cross_match_cm", min_leg_cm, stage="cluster", applied_to="cross_match_legs"
    )
    audit.threshold(
        "cluster.triangulation_min_overlap_fraction", min_frac,
        stage="cluster", applied_to="cross_match_legs",
    )

    by_pair: dict[tuple[frozenset[str], int], list[Segment]] = {}
    for cm in cross_matches:
        # A leg below the floor is not evidence of anything. Confirming a group on a
        # 0.1 cM cross-match would make TRIANGULATED a weaker claim than PROVISIONAL.
        if cm.segment.cm < min_leg_cm:
            audit.record(
                "cross_match_leg_below_floor", pair=sorted(cm.pair),
                chromosome=cm.segment.chromosome, cm=cm.segment.cm, floor=min_leg_cm,
            )
            continue
        by_pair.setdefault((cm.pair, cm.segment.chromosome), []).append(cm.segment)

    out: list[Cluster] = []
    for c in clusters:
        if not c.is_triangulation_candidate:
            out.append(c)
            continue
        window = c.end_bp - c.start_bp
        confirmed: list[tuple[str, str]] = []
        contradicted: list[tuple[str, str]] = []
        unknown: list[tuple[str, str]] = []
        for a, b in combinations(sorted(c.members), 2):
            segs = by_pair.get((frozenset({a, b}), c.chromosome))
            if not segs:
                (contradicted if exhaustive else unknown).append((a, b))
                continue
            best = max(
                min(c.end_bp, s.end_bp) - max(c.start_bp, s.start_bp) for s in segs
            )
            if window > 0 and best / window >= min_frac:
                confirmed.append((a, b))
            else:
                contradicted.append((a, b))

        audit.record(
            "triangulation_check", cluster_id=c.cluster_id,
            confirmed=len(confirmed), contradicted=len(contradicted),
            unknown=len(unknown), exhaustive=exhaustive,
        )
        if contradicted and register is not None:
            for a, b in contradicted:
                register.add(
                    Category.TRIANGULATION_CONTRADICTED, f"{a}+{b}",
                    f"{a} and {b} both share {c.cluster_id} "
                    f"(chr{c.chromosome} {c.start_bp}-{c.end_bp}) with the subject, but no "
                    f"segment between the two of them covers it. They are on different "
                    f"parental copies here, so this is a co-location and not a triangulation.",
                    stage="cluster",
                )
        if confirmed and not contradicted and not unknown:
            out.append(replace(c, status=ClusterStatus.TRIANGULATED, caveat=TRIANGULATED_CAVEAT))
        elif contradicted:
            # Shown to be a co-location on opposite copies. Force it back to
            # PROVISIONAL even if it arrived otherwise, and stop it advertising
            # itself as a triangulation candidate.
            out.append(replace(
                c, status=ClusterStatus.PROVISIONAL, contradicted=True,
                caveat=(
                    "At least one pair here shares this window with the subject but NOT "
                    "with each other, so the members are on different parental copies. "
                    "This is a co-location and not a triangulation."
                ),
            ))
        else:
            out.append(replace(c, caveat=PARTIAL_CAVEAT))
    audit.record(
        "triangulation_result",
        triangulated=[c.cluster_id for c in out if c.is_triangulated],
        groups=len(out),
    )
    return out
