"""Stage checkpoints (spec section 4: each stage writes a checkpoint).

Serialisation is explicit rather than generic so that an absent value survives
a round trip as an absence with its reason, instead of becoming ``null`` and
then, on the way back, a default.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from .missing import Missing, Reason, is_missing
from .types import (
    Band,
    BigYMatch,
    Conflict,
    IdentityRecord,
    Match,
    Platform,
    Provenance,
    Segment,
    Side,
    YSTRMatch,
)

SCHEMA_VERSION = "1"


def _enc(value: Any) -> Any:
    if isinstance(value, Missing):
        return {"__missing__": value.reason.value, "detail": value.detail}
    if value is None:
        return {"__missing__": Reason.NOT_SUPPLIED.value, "detail": "serialised as None"}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (Platform, Side, Band)):
        return value.value
    if isinstance(value, Segment):
        return {
            "chromosome": value.chromosome,
            "start_bp": value.start_bp,
            "end_bp": value.end_bp,
            "cm": value.cm,
            "snp_count": _enc(value.snp_count),
            "is_fir": value.is_fir,
            "fir_reported": value.fir_reported,
        }
    if isinstance(value, Provenance):
        return {
            "source_file": str(value.source_file),
            "read_date": value.read_date.isoformat(),
            "platform": value.platform.value,
            "parse_method": value.parse_method,
            "notes": value.notes,
        }
    return value


def _dec_scalar(value: Any) -> Any:
    if isinstance(value, dict) and "__missing__" in value:
        return Missing(Reason(value["__missing__"]), detail=value.get("detail"))
    return value


def match_to_json(m: Match) -> dict[str, Any]:
    return {
        "match_id": m.match_id,
        "kit_id": m.kit_id,
        "total_cm": m.total_cm,
        "platform": m.platform.value,
        "provenance": _enc(m.provenance),
        "total_cm_unweighted": _enc(m.total_cm_unweighted),
        "segment_count": _enc(m.segment_count),
        "longest_segment_cm": _enc(m.longest_segment_cm),
        "x_cm": _enc(m.x_cm),
        "segments": [_enc(s) for s in m.segments],
        "stated_relationship": _enc(m.stated_relationship),
        "reported_parent_side": _enc(m.reported_parent_side),
        "mean_segment_cm": _enc(m.mean_segment_cm),
        "endogamy_signature": _enc(m.endogamy_signature),
        "side": m.side.value,
        "confidence_band": _enc(m.confidence_band),
        "fir_count": _enc(m.fir_count),
        "fir_total_cm": _enc(m.fir_total_cm),
        "total_cm_used": _enc(m.total_cm_used),
    }


def match_from_json(d: dict[str, Any]) -> Match:
    prov = d["provenance"]
    return Match(
        match_id=d["match_id"],
        kit_id=d["kit_id"],
        total_cm=float(d["total_cm"]),
        platform=Platform(d["platform"]),
        provenance=Provenance(
            source_file=Path(prov["source_file"]),
            read_date=date.fromisoformat(prov["read_date"]),
            platform=Platform(prov["platform"]),
            parse_method=prov["parse_method"],
            notes=prov.get("notes"),
        ),
        total_cm_unweighted=_dec_scalar(d["total_cm_unweighted"]),
        segment_count=_dec_scalar(d["segment_count"]),
        longest_segment_cm=_dec_scalar(d["longest_segment_cm"]),
        x_cm=_dec_scalar(d["x_cm"]),
        segments=tuple(
            Segment(
                chromosome=s["chromosome"],
                start_bp=s["start_bp"],
                end_bp=s["end_bp"],
                cm=s["cm"],
                snp_count=_dec_scalar(s["snp_count"]),
                is_fir=s["is_fir"],
                fir_reported=s.get("fir_reported", True),
            )
            for s in d["segments"]
        ),
        stated_relationship=_dec_scalar(d["stated_relationship"]),
        reported_parent_side=_dec_scalar(d.get("reported_parent_side")),
        mean_segment_cm=_dec_scalar(d["mean_segment_cm"]),
        endogamy_signature=_dec_scalar(d["endogamy_signature"]),
        side=Side(d["side"]),
        confidence_band=(
            Band(d["confidence_band"])
            if isinstance(d["confidence_band"], str)
            else _dec_scalar(d["confidence_band"])
        ),
        fir_count=_dec_scalar(d["fir_count"]),
        fir_total_cm=_dec_scalar(d["fir_total_cm"]),
        total_cm_used=_dec_scalar(d["total_cm_used"]),
    )


@dataclass
class Dataset:
    """Everything the pipeline carries between stages."""

    matches: list[Match] = field(default_factory=list)
    identities: dict[str, IdentityRecord] = field(default_factory=dict)
    ystr: list[YSTRMatch] = field(default_factory=list)
    bigy: list[BigYMatch] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def by_id(self, match_id: str) -> Match | None:
        for m in self.matches:
            if m.match_id == match_id:
                return m
        return None

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "matches": [match_to_json(m) for m in self.matches],
            "identities": [
                {
                    "match_id": i.match_id,
                    "display_name": i.display_name,
                    "surnames": list(i.surnames),
                    "places": list(i.places),
                    "tree_url": i.tree_url,
                    "notes": i.notes,
                }
                for i in self.identities.values()
            ],
            "ystr": [
                {
                    "match_id": y.match_id,
                    "distances": {str(k): _enc(v) for k, v in y.distances.items()},
                    "terminal_haplogroup": _enc(y.terminal_haplogroup),
                }
                for y in self.ystr
            ],
            "bigy": [
                {
                    "match_id": b.match_id,
                    "shared_variants": _enc(b.shared_variants),
                    "non_matching_variants": _enc(b.non_matching_variants),
                    "terminal_haplogroup": _enc(b.terminal_haplogroup),
                }
                for b in self.bigy
            ],
            "conflicts": [
                {
                    "category": c.category,
                    "subject": c.subject,
                    "detail": c.detail,
                    "stage": c.stage,
                    "bears_on": list(c.bears_on),
                    "resolved": c.resolved,
                    "resolution": _enc(c.resolution),
                }
                for c in self.conflicts
            ],
            "meta": self.meta,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Dataset":
        if str(d.get("schema")) != SCHEMA_VERSION:
            raise ValueError(
                f"checkpoint schema {d.get('schema')!r} is not {SCHEMA_VERSION!r}; "
                f"re-run the earlier stages rather than reading it"
            )
        return cls(
            matches=[match_from_json(m) for m in d["matches"]],
            identities={
                i["match_id"]: IdentityRecord(
                    match_id=i["match_id"],
                    display_name=i.get("display_name"),
                    surnames=tuple(i.get("surnames", ())),
                    places=tuple(i.get("places", ())),
                    tree_url=i.get("tree_url"),
                    notes=i.get("notes"),
                )
                for i in d.get("identities", [])
            },
            ystr=[
                YSTRMatch(
                    match_id=y["match_id"],
                    distances={int(k): _dec_scalar(v) for k, v in y["distances"].items()},
                    terminal_haplogroup=_dec_scalar(y["terminal_haplogroup"]),
                )
                for y in d.get("ystr", [])
            ],
            bigy=[
                BigYMatch(
                    match_id=b["match_id"],
                    shared_variants=_dec_scalar(b["shared_variants"]),
                    non_matching_variants=_dec_scalar(b["non_matching_variants"]),
                    terminal_haplogroup=_dec_scalar(b["terminal_haplogroup"]),
                )
                for b in d.get("bigy", [])
            ],
            conflicts=[
                Conflict(
                    category=c["category"],
                    subject=c["subject"],
                    detail=c["detail"],
                    stage=c["stage"],
                    bears_on=tuple(c.get("bears_on", ())),
                    resolved=c.get("resolved", False),
                    resolution=_dec_scalar(c.get("resolution")),
                )
                for c in d.get("conflicts", [])
            ],
            meta=d.get("meta", {}),
        )


def checkpoint_path(work_dir: Path, stage: str) -> Path:
    return work_dir / f"{stage}.json"


def save(dataset: Dataset, work_dir: Path, stage: str) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    path = checkpoint_path(work_dir, stage)
    # allow_nan=False: NaN and Infinity are not JSON, and a checkpoint holding one
    # is a non-finite figure that got past ingest. Fail here rather than hand it on.
    path.write_text(
        json.dumps(dataset.to_json(), indent=1, default=str, allow_nan=False), encoding="utf-8"
    )
    return path


def load(work_dir: Path, stage: str) -> Dataset:
    path = checkpoint_path(work_dir, stage)
    if not path.is_file():
        raise FileNotFoundError(
            f"no checkpoint for stage {stage!r} at {path}. Run that stage first; "
            f"the pipeline does not reconstruct a stage it did not run."
        )
    return Dataset.from_json(json.loads(path.read_text(encoding="utf-8")))
