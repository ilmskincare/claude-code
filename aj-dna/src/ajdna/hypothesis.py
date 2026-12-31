"""Hypothesis definition (spec section 6.2).

A hypothesis is a SET OF PATHS, not a relationship label. In an endogamous
population with multiple relationships, exceeding a single-path expectation is
the modal case, so a hypothesis is never rejected for doing so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import yaml

from .missing import Missing, Reason, is_missing
from .types import Sex


class HypothesisError(ValueError):
    pass


@dataclass(frozen=True)
class DescentPath:
    """One line of descent from one common ancestral couple."""

    common_ancestors: tuple[str, ...]
    subject_generations: int
    match_generations: int
    sexes: tuple[Sex | Missing, ...] = ()
    half: bool = False

    @property
    def coefficient(self) -> float:
        """Expected shared fraction for this path. ``2 ** (1 - (g1 + g2))``."""
        coeff = 2.0 ** (1 - (self.subject_generations + self.match_generations))
        return coeff / 2.0 if self.half else coeff

    def expected_cm(self, genome_cm: float) -> float:
        return self.coefficient * genome_cm

    @property
    def meioses(self) -> int:
        return self.subject_generations + self.match_generations

    @property
    def sexes_complete(self) -> bool:
        expected = self.subject_generations + self.match_generations
        return len(self.sexes) == expected and not any(is_missing(s) for s in self.sexes)

    @property
    def all_female_descent(self) -> bool:
        return self.sexes_complete and all(s is Sex.F for s in self.sexes)

    @property
    def all_male_descent(self) -> bool:
        return self.sexes_complete and all(s is Sex.M for s in self.sexes)

    def describe(self) -> str:
        ancestors = "+".join(self.common_ancestors) if self.common_ancestors else "BLANK"
        # "half couple" was the old wording and read as a couple of some kind.
        # A half path descends from one ancestor, so say so.
        kind = "half, single ancestor" if self.half else "full couple"
        return (
            f"{ancestors} ({kind}) g_subject={self.subject_generations} "
            f"g_match={self.match_generations} coeff={self.coefficient:.6g}"
        )


@dataclass(frozen=True)
class Prediction:
    """A tester this hypothesis makes a claim about.

    Normally the claim is about the subject and one match, and the observed
    sharing is read from that match's row. ``observed_total_cm`` instead states
    the sharing between TWO OTHER people, named in ``between``, so a hypothesis
    can be tested on a pair the subject is not part of.

    That matters under endogamy, where a pedigree has to fit every pair in it,
    not only the pairs the subject sits in. A documented pedigree that predicts
    1C1R between two of its own members, who in fact share a quarter of that,
    is wrong whatever it predicts about the subject -- and nothing about the
    subject's own matches would show it.
    """

    tester_id: str
    paths: tuple[DescentPath, ...] = ()
    observed_total_cm: float | None = None
    between: tuple[str, str] | None = None

    @property
    def is_cross_pair(self) -> bool:
        return self.observed_total_cm is not None

    def effective_paths(self, hypothesis_paths: Sequence[DescentPath]) -> tuple[DescentPath, ...]:
        return self.paths if self.paths else tuple(hypothesis_paths)


@dataclass(frozen=True)
class Hypothesis:
    hypothesis_id: str
    paths: tuple[DescentPath, ...]
    predictions: tuple[Prediction, ...]
    description: str | Missing = Missing(Reason.NOT_SUPPLIED, detail="no description given")

    def combined_coefficient(self, tester_id: str | None = None) -> float:
        """Sum of path coefficients. Sharing is additive across distinct paths."""
        paths = self.paths_for(tester_id) if tester_id else self.paths
        return sum(p.coefficient for p in paths)

    def paths_for(self, tester_id: str) -> tuple[DescentPath, ...]:
        for prediction in self.predictions:
            if prediction.tester_id == tester_id:
                return prediction.effective_paths(self.paths)
        raise HypothesisError(f"{self.hypothesis_id} makes no prediction for {tester_id!r}")

    def expected_cm(self, genome_cm: float, endogamy_baseline: float = 0.0) -> float:
        """Spec 6.1: sum over paths, plus the endogamy baseline.

        The baseline belongs here because this is the ANALYTIC expectation. The
        table backend reads an empirical Ashkenazi distribution in which
        endogamic sharing is already present, and must not add it twice.
        """
        return self.combined_coefficient() * genome_cm + endogamy_baseline

    @property
    def has_male_line_terminus(self) -> bool:
        return any(p.all_male_descent for p in self.paths)

    def path_model(self, tester_id: str | None = None) -> str:
        paths = self.paths_for(tester_id) if tester_id else self.paths
        return "; ".join(p.describe() for p in paths)

    def sex_completeness(self) -> dict[str, Any]:
        missing = [p.describe() for p in self.paths if not p.sexes_complete]
        return {
            "complete": not missing,
            "incomplete_paths": missing,
            "note": (
                "Pedigree sexes are mandatory input to the simulate backend: the "
                "terminal steps of a paternity hypothesis are male-line, and a "
                "sex-averaged map will mis-state the distribution (spec 6.3)."
            ),
        }


def _generations(raw: dict[str, Any], key: str, hypothesis_id: str) -> int:
    """A generation count: a whole number, zero or more. Never truncated to one."""
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HypothesisError(
            f"{hypothesis_id}: {key} is {value!r}; a generation count is a whole number"
        )
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        raise HypothesisError(
            f"{hypothesis_id}: {key} is {value!r}; a generation count is a whole number "
            "and is not rounded to one"
        )
    if value < 0:
        raise HypothesisError(f"{hypothesis_id}: {key} is {value!r}; it cannot be negative")
    return int(value)


def _path_from_dict(raw: dict[str, Any], hypothesis_id: str) -> DescentPath:
    if not isinstance(raw, dict):
        raise HypothesisError(f"{hypothesis_id}: a path must be a mapping, got {raw!r}")
    for key in ("subject_generations", "match_generations"):
        if key not in raw:
            raise HypothesisError(f"{hypothesis_id}: a path is missing {key!r}")
    subject_generations = _generations(raw, "subject_generations", hypothesis_id)
    match_generations = _generations(raw, "match_generations", hypothesis_id)
    if subject_generations + match_generations < 1:
        raise HypothesisError(
            f"{hypothesis_id}: a path of 0 + 0 generations relates a person to "
            "themselves; a descent path has at least one meiosis"
        )
    declared_sexes = raw.get("sexes", [])
    if not isinstance(declared_sexes, (list, tuple)):
        raise HypothesisError(f"{hypothesis_id}: sexes must be a list, got {declared_sexes!r}")
    if declared_sexes and len(declared_sexes) != subject_generations + match_generations:
        raise HypothesisError(
            f"{hypothesis_id}: a path of {subject_generations} + {match_generations} "
            f"generations has {subject_generations + match_generations} meioses but "
            f"{len(declared_sexes)} sexes are listed. Give one per meiosis, or none."
        )
    sexes_raw = raw.get("sexes", [])
    sexes: list[Sex | Missing] = []
    for item in sexes_raw:
        text = str(item).strip().upper()
        if text in ("M", "F"):
            sexes.append(Sex(text))
        else:
            sexes.append(Missing(Reason.NOT_SUPPLIED, detail=f"sex {item!r} not M or F"))
    ancestors = tuple(str(a) for a in raw.get("common_ancestors", ()))
    half = bool(raw.get("half", False))
    # ``half`` is an explicit flag, not inferred from how many ancestors are
    # named, so the two can disagree. They must not: a half relationship is
    # descent from ONE shared ancestor and a full one from a couple. Left
    # unchecked, a path naming one ancestor without half: true is scored at
    # twice its coefficient and printed as a couple with one name in it, which
    # is how an earlier run of this engine ranked a half hypothesis level with
    # its full counterpart.
    if ancestors:
        if len(ancestors) == 1 and not half:
            raise HypothesisError(
                f"{hypothesis_id}: a path names one common ancestor "
                f"({ancestors[0]}) but does not set half: true. One ancestor is "
                "not a couple; scoring it as one doubles the coefficient. Add "
                "half: true, or name the second ancestor."
            )
        if len(ancestors) == 2 and half:
            raise HypothesisError(
                f"{hypothesis_id}: a path sets half: true but names "
                f"{len(ancestors)} common ancestors ({', '.join(ancestors)}). A "
                "half relationship descends from a single shared ancestor. Drop "
                "one, or drop half: true."
            )
        if len(ancestors) > 2:
            raise HypothesisError(
                f"{hypothesis_id}: a path names {len(ancestors)} common ancestors "
                f"({', '.join(ancestors)}). A descent path takes one (half) or "
                "two (full couple)."
            )
    return DescentPath(
        common_ancestors=ancestors,
        subject_generations=subject_generations,
        match_generations=match_generations,
        sexes=tuple(sexes),
        half=half,
    )


def _cross_pair_cm(raw: dict, hypothesis_id: str) -> float | None:
    """The sharing between two people other than the subject, if stated."""
    if "observed_total_cm" not in raw:
        return None
    try:
        value = float(raw["observed_total_cm"])
    except (TypeError, ValueError):
        raise HypothesisError(
            f"{hypothesis_id}: observed_total_cm is {raw['observed_total_cm']!r}, "
            "which is not a number"
        ) from None
    if not math.isfinite(value):
        raise HypothesisError(
            f"{hypothesis_id}: observed_total_cm is {raw['observed_total_cm']!r}; "
            "shared DNA is a finite number of cM"
        )
    if value < 0:
        raise HypothesisError(
            f"{hypothesis_id}: observed_total_cm is {value:g}; shared DNA is not negative"
        )
    if "between" not in raw:
        raise HypothesisError(
            f"{hypothesis_id}: a prediction gives observed_total_cm without "
            "`between`. A figure for a pair must name the pair, or the report "
            "cannot say whose relationship was tested."
        )
    return value


def _cross_pair_between(raw: dict, hypothesis_id: str) -> tuple[str, str] | None:
    if "between" not in raw:
        return None
    pair = raw["between"]
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise HypothesisError(
            f"{hypothesis_id}: `between` takes exactly two names, got {pair!r}"
        )
    if "observed_total_cm" not in raw:
        raise HypothesisError(
            f"{hypothesis_id}: a prediction names `between` without "
            "observed_total_cm, so there is no figure to test it against."
        )
    return (str(pair[0]), str(pair[1]))


def _reject_repeated_paths(paths: Sequence[DescentPath], hypothesis_id: str) -> None:
    """The same line of descent listed twice is one path, not two.

    Coefficients add across paths, so a repeated entry doubles the expectation:
    a second cousin written twice is read as a first cousin once removed. Two
    paths of the same shape through DIFFERENT ancestors are a double
    relationship and are legitimate, so only a repeat that names the same
    ancestors is refused; unnamed paths cannot be told apart and are left.
    """
    seen: set[tuple] = set()
    for path in paths:
        if not path.common_ancestors:
            continue
        key = (
            frozenset(path.common_ancestors), path.subject_generations,
            path.match_generations, path.half,
        )
        if key in seen:
            raise HypothesisError(
                f"{hypothesis_id}: the path through {'+'.join(path.common_ancestors)} "
                f"({path.subject_generations} + {path.match_generations} generations) is "
                "listed twice. Sharing is summed over paths, so a repeated path doubles "
                "the expectation. List each line of descent once."
            )
        seen.add(key)


def load_hypotheses(path: Path) -> list[Hypothesis]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise HypothesisError(f"{path.name}: not valid YAML: {exc}") from None
    if raw is None:
        raise HypothesisError(f"{path.name}: the file is empty; it lists no hypothesis")
    if isinstance(raw, dict) and "hypotheses" in raw:
        items = raw["hypotheses"]
    elif isinstance(raw, list):
        items = raw
    else:
        items = [raw]
    if not isinstance(items, list) or not items:
        raise HypothesisError(f"{path.name}: the file lists no hypothesis")

    out: list[Hypothesis] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise HypothesisError(
                f"{path.name}: a hypothesis must be a mapping with hypothesis_id, paths "
                f"and predictions, got {item!r}"
            )
        hid = str(item.get("hypothesis_id") or item.get("id") or "")
        if not hid:
            raise HypothesisError(f"{path.name}: a hypothesis has no hypothesis_id")
        if hid in seen_ids:
            raise HypothesisError(
                f"{path.name}: hypothesis_id {hid!r} is used twice. Scores, ranks and "
                "probabilities are keyed on the id, so two hypotheses cannot share one."
            )
        seen_ids.add(hid)
        paths = tuple(_path_from_dict(p, hid) for p in item.get("paths") or ())
        if not paths:
            raise HypothesisError(f"{hid}: a hypothesis is a set of paths and this one has none")
        _reject_repeated_paths(paths, hid)
        for p in item.get("predictions") or ():
            if not isinstance(p, dict) or "tester_id" not in p:
                raise HypothesisError(f"{hid}: a prediction needs a tester_id, got {p!r}")
            _reject_repeated_paths(
                tuple(_path_from_dict(q, hid) for q in p.get("paths") or ()), hid
            )
        testers = [str(p["tester_id"]) for p in item.get("predictions") or ()]
        repeated = sorted({t for t in testers if testers.count(t) > 1})
        if repeated:
            raise HypothesisError(
                f"{hid}: tester {', '.join(repeated)} is predicted more than once, which "
                "would count that one observation several times in the likelihood."
            )
        predictions = tuple(
            Prediction(
                tester_id=str(p["tester_id"]),
                paths=tuple(_path_from_dict(q, hid) for q in p.get("paths") or ()),
                observed_total_cm=_cross_pair_cm(p, hid),
                between=_cross_pair_between(p, hid),
            )
            for p in item.get("predictions") or ()
        )
        if not predictions:
            raise HypothesisError(f"{hid}: no predictions, so nothing can be scored")
        out.append(
            Hypothesis(
                hypothesis_id=hid,
                paths=paths,
                predictions=predictions,
                description=item.get("description")
                or Missing(Reason.NOT_SUPPLIED, detail="no description given"),
            )
        )
    return out
