"""Stage 5, cluster (spec section 4.5).

Segment-overlap clustering only. Mutual-match autoclustering is disabled by
default and refused with its quantitative basis (spec 6.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .audit import AuditLog
from .types import ClusterStatus, Match, Segment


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

    @property
    def is_triangulation_candidate(self) -> bool:
        return len(self.members) >= 3


CO_LOCATION_CAVEAT = (
    "Co-located segments may lie on different chromosome copies. This group is "
    "PROVISIONAL until phase is established; it is a candidate triangulation "
    "group, not a confirmed one (spec 4.5)."
)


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

    clusters: list[Cluster] = []
    index = 0
    used: set[int] = set()

    for i, (match_id, seg) in enumerate(entries):
        if i in used:
            continue
        members = {match_id}
        start, end = seg.start_bp, seg.end_bp
        total = seg.cm
        group = [i]
        for j in range(i + 1, len(entries)):
            other_id, other = entries[j]
            if other.chromosome != seg.chromosome or other.start_bp >= end:
                continue
            if j in used:
                continue
            overlap = min(end, other.end_bp) - max(start, other.start_bp)
            shorter = min(end - start, other.end_bp - other.start_bp)
            if shorter > 0 and overlap / shorter >= min_fraction:
                members.add(other_id)
                start = max(start, other.start_bp)
                end = min(end, other.end_bp)
                total += other.cm
                group.append(j)
        if len(members) >= min_members:
            # The scan above only looks forward from the seed, so a segment that sorts
            # earlier can never be offered to a group seeded later - even one that spans
            # the whole window. A segment CONTAINING the window shares the entire region
            # with every member, which is the strongest overlap there is, so excluding it
            # from its own triangulation group is wrong. Admit it here. Containment cannot
            # narrow the window, so no member already admitted is invalidated by this.
            for k, (other_id, other) in enumerate(entries):
                if k in used or k in group or other.chromosome != seg.chromosome:
                    continue
                if other.start_bp <= start and other.end_bp >= end:
                    members.add(other_id)
                    total += other.cm
                    group.append(k)
            used.update(group)
            index += 1
            clusters.append(
                Cluster(
                    cluster_id=f"C{index:03d}",
                    chromosome=seg.chromosome,
                    start_bp=start,
                    end_bp=end,
                    members=tuple(sorted(members)),
                    total_cm=total,
                    status=ClusterStatus(config.str_("cluster.default_status")),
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
