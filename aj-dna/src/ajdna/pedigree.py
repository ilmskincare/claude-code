"""An explicit pedigree, and every line of descent between two people in it.

Spec 6.2 says a hypothesis is a SET OF PATHS. Until now the set had to be
written out by hand, and under endogamy that is where the error goes in: a
family in which two first cousins marry gives their child two lines to every
relative on that side, and a hand-written hypothesis that lists one of them
predicts half the sharing and is then "rejected" by the data for exceeding it.

This module removes the hand step. A pedigree is stated once, as who each
person's parents are, and the paths between any two people are enumerated
from it:

* every pair of upward lineages that meet at a common ancestor and share no
  other individual is one path (the classical path-counting rule);
* two such paths that differ only in reaching the father and the mother of the
  same pair of children are ONE path through a couple, counted once;
* a direct line (parent, grandparent ...) is a path with zero steps on one
  side, which a relationship label cannot express.

The sum of path coefficients is checked against an independent recursive
kinship calculation, so an enumeration error cannot pass silently.

No name, surname or place is read here: identifiers are opaque keys, and the
only attributes a person has are two parents and, optionally, a sex.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from .hypothesis import DescentPath
from .missing import Missing, Reason
from .types import Sex


class PedigreeError(ValueError):
    pass


def _implicit_parent(child: str, role: str) -> str:
    """A founder nobody named. Distinct per child, so never a shared ancestor."""
    return f"?{role}_of:{child}"


@dataclass(frozen=True)
class Pedigree:
    """``parents[child] = (father, mother)``. Anyone without an entry is a founder."""

    parents: Mapping[str, tuple[str, str]]
    sexes: Mapping[str, Sex] = field(default_factory=dict)
    # People listed with no parents who are nobody's parent either: in the file,
    # but connected to no one in it.
    isolated: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ build

    @classmethod
    def build(
        cls,
        parents: Mapping[str, tuple[str | None, str | None]],
        sexes: Mapping[str, Sex] | None = None,
    ) -> "Pedigree":
        full: dict[str, tuple[str, str]] = {}
        sex: dict[str, Sex] = dict(sexes or {})
        for child, (father, mother) in parents.items():
            if father is None and mother is None:
                continue
            father = father or _implicit_parent(child, "father")
            mother = mother or _implicit_parent(child, "mother")
            if father == mother:
                raise PedigreeError(f"{child}: father and mother are the same person ({father})")
            if child in (father, mother):
                raise PedigreeError(f"{child} is listed as their own parent")
            for parent, expected in ((father, Sex.M), (mother, Sex.F)):
                stated = sex.get(parent)
                if stated is not None and stated is not expected:
                    role = "father" if expected is Sex.M else "mother"
                    raise PedigreeError(
                        f"{parent} is given as the {role} of {child} but is recorded "
                        f"as sex {stated.value}"
                    )
                sex[parent] = expected
            full[child] = (father, mother)
        connected = set(full)
        for father, mother in full.values():
            connected.update((father, mother))
        ped = cls(
            parents=full,
            sexes=sex,
            isolated=frozenset(person for person in parents if person not in connected),
        )
        ped.order()  # raises on a cycle
        return ped

    # --------------------------------------------------------------- queries

    def people(self) -> list[str]:
        seen: dict[str, None] = {}
        for child, (father, mother) in self.parents.items():
            seen.setdefault(father)
            seen.setdefault(mother)
            seen.setdefault(child)
        return list(seen)

    def is_founder(self, person: str) -> bool:
        return person not in self.parents

    def order(self) -> list[str]:
        """Parents before children. Raises if anyone is their own ancestor."""
        done: dict[str, None] = {}
        active: set[str] = set()

        def visit(person: str, trail: tuple[str, ...]) -> None:
            if person in done:
                return
            if person in active:
                loop = " -> ".join(trail + (person,))
                raise PedigreeError(f"the pedigree contains a cycle: {loop}")
            active.add(person)
            for parent in self.parents.get(person, ()):
                visit(parent, trail + (person,))
            active.discard(person)
            done[person] = None

        for person in self.people():
            visit(person, ())
        return list(done)

    def lineages(self, person: str) -> list[tuple[str, ...]]:
        """Every upward chain from ``person``, the person first, the ancestor last.

        The chain of length one is the person alone, which is what makes a
        direct line (the other party IS the ancestor) an ordinary case.
        """
        out: list[tuple[str, ...]] = []

        def climb(chain: tuple[str, ...]) -> None:
            out.append(chain)
            for parent in self.parents.get(chain[-1], ()):
                climb(chain + (parent,))

        climb((person,))
        return out

    # --------------------------------------------------------------- kinship

    def kinship(self, a: str, b: str) -> float:
        """The kinship coefficient, by recursion on the later-born of the two.

        Independent of the path enumeration below, and exact for any pedigree
        including inbred ancestors, so it serves as the check on it.
        """
        rank = {p: i for i, p in enumerate(self.order())}

        @lru_cache(maxsize=None)
        def phi(x: str, y: str) -> float:
            if x == y:
                if x not in self.parents:
                    return 0.5
                father, mother = self.parents[x]
                return 0.5 * (1.0 + phi(*sorted((father, mother))))
            # Recurse on whichever was born later: it cannot be an ancestor of
            # the other, which is what makes the recursion valid.
            if rank[x] < rank[y]:
                x, y = y, x
            if x not in self.parents:
                return 0.0
            father, mother = self.parents[x]
            return 0.5 * (phi(*sorted((father, y))) + phi(*sorted((mother, y))))

        for person in (a, b):
            if person not in rank:
                raise PedigreeError(f"{person!r} is not in the pedigree")
        return phi(*sorted((a, b)))

    def inbreeding(self, person: str) -> float:
        if person not in self.parents:
            return 0.0
        father, mother = self.parents[person]
        return self.kinship(father, mother)

    # ----------------------------------------------------------------- paths

    def descent_paths(
        self, subject: str, match: str, *, merge_couples: bool = True
    ) -> tuple[DescentPath, ...]:
        """Every line of descent connecting ``subject`` and ``match``.

        With ``merge_couples`` the two lines through a husband and wife who are
        both ancestors of the same two children are returned as one full path,
        which is how a relationship is normally stated (first cousins share one
        grandparental couple, not two half-paths). Without it every path is a
        single-ancestor path and carries the sex of every transmitting parent,
        which is what a sex-specific simulation needs.
        """
        known = set(self.people())
        for person in (subject, match):
            if person not in known:
                if person in self.isolated:
                    raise PedigreeError(
                        f"{person!r} is listed in the pedigree file but has no parent and "
                        f"no child in it, so no line of descent connects them to anyone"
                    )
                raise PedigreeError(f"{person!r} is not in the pedigree")
        if subject == match:
            raise PedigreeError("a path set is between two different people")

        by_apex: dict[str, list[tuple[str, ...]]] = {}
        for chain in self.lineages(match):
            by_apex.setdefault(chain[-1], []).append(chain)

        singles: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        for up in self.lineages(subject):
            for down in by_apex.get(up[-1], ()):
                # The two lineages may meet only at the apex. A second shared
                # individual means this "path" passes through a nearer common
                # ancestor and is already counted there.
                if set(up[:-1]).isdisjoint(down):
                    singles.append((up, down))

        if not merge_couples:
            return tuple(self._single(up, down) for up, down in singles)

        # Group by everything below the apex. Two entries in a group are the
        # father and the mother of the same pair of children: one couple.
        groups: dict[tuple[tuple[str, ...], tuple[str, ...]], list[str]] = {}
        for up, down in singles:
            groups.setdefault((up[:-1], down[:-1]), []).append(up[-1])

        out: list[DescentPath] = []
        for (up_below, down_below), apexes in groups.items():
            g1, g2 = len(up_below), len(down_below)
            if len(apexes) == 2 and g1 >= 1 and g2 >= 1:
                father, mother = sorted(apexes, key=lambda p: self.sexes.get(p) is not Sex.M)
                out.append(
                    DescentPath(
                        common_ancestors=(father, mother),
                        subject_generations=g1,
                        match_generations=g2,
                        sexes=self._couple_sexes(up_below, down_below),
                        half=False,
                    )
                )
            else:
                for apex in apexes:
                    out.append(self._single(up_below + (apex,), down_below + (apex,)))
        return tuple(out)

    def _sex(self, person: str) -> Sex | Missing:
        return self.sexes.get(person) or Missing(
            Reason.NOT_SUPPLIED, detail=f"sex of {person} not stated"
        )

    def _single(self, up: tuple[str, ...], down: tuple[str, ...]) -> DescentPath:
        # One entry per meiosis: the transmitting parent at each step, from the
        # apex down to the subject, then from the apex down to the match.
        sexes = tuple(self._sex(p) for p in reversed(up[1:])) + tuple(
            self._sex(p) for p in reversed(down[1:])
        )
        return DescentPath(
            common_ancestors=(up[-1],),
            subject_generations=len(up) - 1,
            match_generations=len(down) - 1,
            sexes=sexes,
            half=True,
        )

    def _couple_sexes(
        self, up_below: tuple[str, ...], down_below: tuple[str, ...]
    ) -> tuple[Sex | Missing, ...]:
        # At the top of a couple path the transmission is from the father on
        # one line and the mother on the other, so no single sex describes it.
        # It is left BLANK with its reason rather than given either value.
        apex = Missing(
            Reason.NOT_COMPUTABLE,
            detail="apex step of a couple path is transmitted by both sexes; "
            "use merge_couples=False for sex-specific work",
        )
        return (
            (apex,)
            + tuple(self._sex(p) for p in reversed(up_below[1:]))
            + (apex,)
            + tuple(self._sex(p) for p in reversed(down_below[1:]))
        )

    def path_report(self, subject: str, match: str) -> "PathReport":
        paths = self.descent_paths(subject, match)
        exact = 2.0 * self.kinship(subject, match)
        inbred = sorted(
            {
                apex
                for path in paths
                for apex in path.common_ancestors
                if self.inbreeding(apex) > 0
            }
        )
        return PathReport(
            subject=subject,
            match=match,
            paths=paths,
            coefficient_from_paths=sum(p.coefficient for p in paths),
            coefficient_exact=exact,
            inbred_apexes=tuple(inbred),
        )


@dataclass(frozen=True)
class PathReport:
    """The path set for one pair, with the independent check beside it."""

    subject: str
    match: str
    paths: tuple[DescentPath, ...]
    coefficient_from_paths: float
    coefficient_exact: float
    inbred_apexes: tuple[str, ...] = ()

    @property
    def consistent(self) -> bool:
        """Do the enumerated paths account for all of the expected sharing?

        They must, unless a common ancestor is themself inbred: the path
        coefficient ``2 ** -(meioses)`` omits the factor ``1 + F`` for an
        inbred apex, and the difference is then real and is reported, not
        hidden.
        """
        return abs(self.coefficient_from_paths - self.coefficient_exact) < 1e-12

    def describe(self) -> str:
        if not self.paths:
            return "no line of descent in this pedigree"
        return "; ".join(p.describe() for p in self.paths)

    def as_hypothesis_paths(self) -> list[dict[str, Any]]:
        """The path set in the form ``hypotheses.yaml`` takes."""
        out = []
        for path in self.paths:
            entry: dict[str, Any] = {
                "common_ancestors": list(path.common_ancestors),
                "subject_generations": path.subject_generations,
                "match_generations": path.match_generations,
            }
            if path.half:
                entry["half"] = True
            out.append(entry)
        return out


def load_pedigree(path: Path) -> Pedigree:
    """Read a pedigree from YAML.

    ::

        individuals:
          - {id: C, father: F, mother: M, sex: F}
          - {id: F, sex: M}

    Only ``id`` is required. A person with no parents given is a founder.
    """
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    items = raw.get("individuals") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise PedigreeError(f"{Path(path).name}: expected a list of individuals")
    parents: dict[str, tuple[str | None, str | None]] = {}
    sexes: dict[str, Sex] = {}
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            raise PedigreeError(f"{Path(path).name}: every individual needs an id")
        pid = str(item["id"])
        if pid in parents:
            raise PedigreeError(f"{Path(path).name}: {pid} is listed twice")
        father = item.get("father")
        mother = item.get("mother")
        parents[pid] = (
            str(father) if father is not None else None,
            str(mother) if mother is not None else None,
        )
        if item.get("sex") is not None:
            text = str(item["sex"]).strip().upper()
            if text not in ("M", "F"):
                raise PedigreeError(f"{pid}: sex {item['sex']!r} is not M or F")
            sexes[pid] = Sex(text)
    return Pedigree.build(parents, sexes)


def parse_pairs(text: str | Iterable[str]) -> list[tuple[str, str]]:
    """``"A:B,C:D"`` to ``[("A", "B"), ("C", "D")]``."""
    parts = text.split(",") if isinstance(text, str) else list(text)
    out: list[tuple[str, str]] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if part.count(":") != 1:
            raise PedigreeError(f"a pair is written A:B, got {part!r}")
        a, b = (side.strip() for side in part.split(":"))
        if not a or not b:
            raise PedigreeError(f"a pair is written A:B, got {part!r}")
        out.append((a, b))
    return out
