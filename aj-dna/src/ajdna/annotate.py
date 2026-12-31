"""Stage 8, metadata annotation (spec section 9).

Executed only after scoring and the Y-DNA module are complete. Identity
metadata may not alter any score; it is attached solely to label results.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

from .audit import AuditLog
from .missing import Missing, Reason, is_missing
from .types import IdentityRecord


class SurnameWeightedMode(RuntimeError):
    """Raised if a surname-weighted run is attempted without being flagged."""


# --------------------------------------------------------------------------
# Surname stemming (spec 9.2)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Stemmer:
    """Fold a surname to a stem before matching.

    Transliteration from Hebrew, Cyrillic, German, Polish and Lithuanian
    sources is inherently inconsistent, so exact-string matching is a defect.
    """

    rules: tuple[tuple[str, str], ...]
    umlauts: tuple[tuple[str, str], ...]
    collapse_doubled: bool = False

    @classmethod
    def from_config(cls, config) -> "Stemmer":
        rules = tuple(
            (str(pair[0]), str(pair[1])) for pair in config.get("annotate.stemming_rules")
        )
        umlauts = tuple((str(k), str(v)) for k, v in config.get("annotate.umlaut_map").items())
        return cls(
            rules=rules,
            umlauts=umlauts,
            collapse_doubled=config.bool_("annotate.collapse_doubled_consonants"),
        )

    def stem(self, surname: str) -> str:
        text = surname.strip().lower()
        if not text:
            return ""
        for src, dst in self.umlauts:
            text = text.replace(src, dst)
        # Suffix rules are applied at the end of the name; the rest anywhere.
        for src, dst in self.rules:
            if text.endswith(src) and src in ("ski", "sky", "mann", "sohn", "son"):
                text = text[: -len(src)] + dst
        for src, dst in self.rules:
            if src in ("ski", "sky", "mann", "sohn", "son"):
                continue
            text = text.replace(src, dst)
        if self.collapse_doubled:
            collapsed = []
            for ch in text:
                if collapsed and ch == collapsed[-1] and ch.isalpha() and ch not in "aeiou":
                    continue
                collapsed.append(ch)
            text = "".join(collapsed)
        return "".join(ch for ch in text if ch.isalnum())

    def same(self, a: str, b: str) -> bool:
        return self.stem(a) == self.stem(b)


# --------------------------------------------------------------------------
# Place-name aliasing (spec 9.3)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    canonical: str
    aliases: tuple[str, ...]
    admin: tuple[dict[str, str], ...]
    region: str | Missing

    def entity_for(self, period: str) -> str | Missing:
        for record in self.admin:
            if record.get("period") == period:
                return record.get("entity", "")
        return Missing(
            Reason.NOT_SUPPLIED, detail=f"{self.canonical} has no entry for period {period!r}"
        )


@dataclass(frozen=True)
class PlaceIndex:
    places: tuple[Place, ...]
    lookup: dict[str, str]
    source_file: Path

    @classmethod
    def load(cls, path: Path) -> "PlaceIndex":
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        places: list[Place] = []
        lookup: dict[str, str] = {}
        for entry in raw.get("places", ()):
            place = Place(
                canonical=str(entry["canonical"]),
                aliases=tuple(str(a) for a in entry.get("aliases", ())),
                admin=tuple(dict(a) for a in entry.get("admin", ())),
                region=entry.get("region") or Missing(Reason.NOT_SUPPLIED, detail="no region"),
            )
            places.append(place)
            for name in (place.canonical, *place.aliases):
                lookup[_fold_place(name)] = place.canonical
        return cls(places=tuple(places), lookup=lookup, source_file=path)

    def canonical(self, name: str) -> str | Missing:
        key = _fold_place(name)
        if key in self.lookup:
            return self.lookup[key]
        # A compound place string such as "Tilsit, Kreis Tilsit, East Prussia"
        # is resolved on its leading element.
        head = _fold_place(name.split(",")[0])
        if head in self.lookup:
            return self.lookup[head]
        return Missing(
            Reason.NOT_RESOLVED,
            detail=f"{name!r} is not in {self.source_file.name}; add an alias set rather than guessing",
        )

    def get(self, canonical: str) -> Place | None:
        for place in self.places:
            if place.canonical == canonical:
                return place
        return None

    def in_region(self, region: str) -> tuple[str, ...]:
        return tuple(
            p.canonical for p in self.places if not is_missing(p.region) and p.region == region
        )


def _fold_place(name: str) -> str:
    text = name.strip().lower()
    for src, dst in (("\u00f6", "o"), ("\u00fc", "u"), ("\u00e4", "a"), ("\u0117", "e"), ("\u017e", "z")):
        text = text.replace(src, dst)
    return "".join(ch for ch in text if ch.isalnum())


# --------------------------------------------------------------------------
# Given-name equivalence (spec 10.4)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GivenNameIndex:
    sets: tuple[tuple[str, ...], ...]
    source_file: Path

    @classmethod
    def load(cls, path: Path) -> "GivenNameIndex":
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls(
            sets=tuple(tuple(str(n) for n in s) for s in raw.get("equivalence_sets", ())),
            source_file=path,
        )

    def equivalents(self, name: str) -> tuple[str, ...]:
        key = name.strip().lower()
        out: list[str] = []
        for group in self.sets:
            if any(key == member.strip().lower() for member in group):
                out.extend(group)
        return tuple(dict.fromkeys(out))

    def same(self, a: str, b: str) -> bool:
        if a.strip().lower() == b.strip().lower():
            return True
        return b.strip().lower() in {n.strip().lower() for n in self.equivalents(a)}


# --------------------------------------------------------------------------
# Annotation
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Annotator:
    stemmer: Stemmer
    places: PlaceIndex
    given_names: GivenNameIndex
    surname_weighted: bool

    @classmethod
    def from_config(cls, config) -> "Annotator":
        return cls(
            stemmer=Stemmer.from_config(config),
            places=PlaceIndex.load(config.reference_file("place_aliases")),
            given_names=GivenNameIndex.load(config.reference_file("given_names")),
            surname_weighted=config.bool_("annotate.surname_weighted_mode"),
        )

    def label(self, match_id: str, identities: dict[str, IdentityRecord]) -> dict[str, Any]:
        """A label for one scored row. Labels only; no score is touched here."""
        identity = identities.get(match_id)
        if identity is None:
            return {
                "match_id": match_id,
                "display_name": "BLANK",
                "surname_stems": "BLANK",
                "places_canonical": "BLANK",
                "annotation_reason": Reason.NOT_SUPPLIED.value,
            }
        stems = sorted({self.stemmer.stem(s) for s in identity.surnames if s.strip()})
        canonical: list[str] = []
        unresolved: list[str] = []
        for place in identity.places:
            resolved = self.places.canonical(place)
            if is_missing(resolved):
                unresolved.append(place)
            else:
                canonical.append(str(resolved))
        return {
            "match_id": match_id,
            "display_name": identity.display_name or "BLANK",
            "surname_stems": ";".join(stems) if stems else "BLANK",
            "places_canonical": ";".join(sorted(set(canonical))) if canonical else "BLANK",
            "places_unresolved": ";".join(unresolved) if unresolved else "",
            # Deliberately not "reason": a scored row already has one, and a
            # collision would silently overwrite the verdict's reason.
            "annotation_reason": "" if (stems or canonical) else Reason.NOT_SUPPLIED.value,
        }

    def mode_banner(self) -> str:
        if self.surname_weighted:
            return (
                "SURNAME-WEIGHTED RUN. Identity metadata has influenced the ranking on "
                "this page. This is a separate, explicitly flagged mode and its output "
                "is not comparable with a standard run (spec 9.1)."
            )
        return (
            "Standard run: identity metadata was joined after scoring and has not "
            "influenced any numeric score (spec 1.2)."
        )


def annotate(
    rows: Iterable[dict[str, Any]],
    identities: dict[str, IdentityRecord],
    annotator: Annotator,
    audit: AuditLog,
) -> list[dict[str, Any]]:
    audit.record(
        "annotate",
        surname_weighted_mode=annotator.surname_weighted,
        note=annotator.mode_banner(),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        merged = dict(row)
        merged.update(annotator.label(str(row.get("match_id", "")), identities))
        out.append(merged)
    return out
