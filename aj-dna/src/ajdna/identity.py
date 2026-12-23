"""The identity firewall (spec section 1.2).

Genetic data is primary; identity metadata is joined last. No name, surname,
place or tree content may influence any numeric score.

The constraint is enforced in code, not by convention. Two mechanisms:

1. ``Match`` and ``ScoringRecord`` do not carry identity fields at all, so
   there is nothing for a scoring function to read.
2. ``assert_identity_free`` inspects whatever is handed to a scoring entry
   point and raises on any field whose name is in ``FORBIDDEN_FIELDS``. The
   scoring modules call it on entry, so a future field added to ``Match`` by
   someone who has not read this file still cannot reach a score.
"""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from typing import Any, Iterable

from .types import IdentityRecord, Match

FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "display_name",
        "name",
        "surname",
        "surnames",
        "given_name",
        "place",
        "places",
        "birthplace",
        "tree_url",
        "tree",
        "ancestor_names",
        "identity",
        "email",
        "administrator",
    }
)


class IdentityLeak(AssertionError):
    """Raised when identity metadata reaches a scoring boundary."""


def _field_names(obj: Any) -> set[str]:
    if is_dataclass(obj):
        return {f.name for f in fields(obj)}
    if isinstance(obj, dict):
        return {str(k) for k in obj}
    return set()


def assert_identity_free(obj: Any, *, where: str) -> None:
    """Raise if ``obj`` exposes any identity field. Called by scoring entry points."""
    leaked = _field_names(obj) & FORBIDDEN_FIELDS
    if leaked:
        raise IdentityLeak(
            f"{where}: identity metadata {sorted(leaked)} reached a scoring "
            f"boundary. Spec 1.2 forbids it; join identity at annotate instead."
        )


def assert_all_identity_free(objs: Iterable[Any], *, where: str) -> None:
    for obj in objs:
        assert_identity_free(obj, where=where)


def strip_identity(records: Iterable[Any]) -> list[dict[str, Any]]:
    """Drop identity columns from a sequence of mappings or dataclasses."""
    out: list[dict[str, Any]] = []
    for record in records:
        if is_dataclass(record):
            row = {f.name: getattr(record, f.name) for f in fields(record)}
        else:
            row = dict(record)
        out.append({k: v for k, v in row.items() if k not in FORBIDDEN_FIELDS})
    return out


def split(
    matches: Iterable[Match], identities: Iterable[IdentityRecord]
) -> tuple[tuple[Match, ...], dict[str, IdentityRecord]]:
    """Return the genetic set and an identity index keyed by ``match_id``."""
    index = {rec.match_id: rec for rec in identities}
    return tuple(matches), index
