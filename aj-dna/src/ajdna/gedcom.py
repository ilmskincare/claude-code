"""GEDCOM 5.5.1 pedigree input (spec section 4.1).

Only the structure needed to define and simulate a hypothesis is read: the
individual, their sex and their parents. Names, places and events are read into
``IdentityRecord`` and kept out of everything downstream of ingest, so pedigree
structure can reach the simulator while identity cannot (spec 1.2).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .missing import Missing, Reason
from .types import IdentityRecord, Individual, Sex


@dataclass(frozen=True)
class Pedigree:
    individuals: dict[str, Individual]
    source_file: Path

    def parents(self, xref: str) -> tuple[str | None, str | None]:
        person = self.individuals[xref]
        return person.father, person.mother

    def ancestors(self, xref: str, generations: int) -> dict[int, set[str]]:
        """Ancestor xrefs by generation, generation 0 being the person."""
        out: dict[int, set[str]] = {0: {xref}}
        for g in range(1, generations + 1):
            previous = out[g - 1]
            current: set[str] = set()
            for ref in previous:
                person = self.individuals.get(ref)
                if person is None:
                    continue
                for parent in (person.father, person.mother):
                    if parent:
                        current.add(parent)
            out[g] = current
        return out

    def sex_path(self, descendant: str, ancestor: str) -> tuple[Sex | Missing, ...] | None:
        """Sexes along the descent path, or ``None`` where no path exists.

        Pedigree sexes are mandatory input to the simulate backend, because the
        terminal steps of a paternity hypothesis are male-line and a
        sex-averaged map will mis-state the distribution (spec 6.3).
        """
        path = self._path(descendant, ancestor)
        if path is None:
            return None
        return tuple(
            self.individuals[ref].sex
            if self.individuals[ref].sex is not None
            else Missing(Reason.NOT_SUPPLIED, detail=f"{ref} has no SEX record")
            for ref in path
        )

    def _path(self, descendant: str, ancestor: str) -> list[str] | None:
        if descendant == ancestor:
            return [descendant]
        person = self.individuals.get(descendant)
        if person is None:
            return None
        for parent in (person.father, person.mother):
            if not parent:
                continue
            sub = self._path(parent, ancestor)
            if sub is not None:
                return [descendant] + sub
        return None

    def meioses(self, descendant: str, ancestor: str) -> int | Missing:
        path = self._path(descendant, ancestor)
        if path is None:
            return Missing(
                Reason.NOT_COMPUTABLE, detail=f"no descent path from {descendant} to {ancestor}"
            )
        return len(path) - 1


def parse_gedcom(path: Path) -> tuple[Pedigree, tuple[IdentityRecord, ...]]:
    """Read a GEDCOM 5.5.1 file into pedigree structure plus identity records."""
    individuals: dict[str, dict] = {}
    families: dict[str, dict] = {}
    current_kind: str | None = None
    current_id: str | None = None
    pending_tag: str | None = None

    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            parts = line.split(" ", 2)
            try:
                level = int(parts[0])
            except ValueError:
                continue
            rest = parts[1:] 
            if level == 0:
                current_kind, current_id, pending_tag = None, None, None
                if len(rest) >= 2 and rest[0].startswith("@"):
                    tag = rest[1].strip().split(" ")[0].upper()
                    if tag == "INDI":
                        current_kind, current_id = "INDI", rest[0].strip("@")
                        individuals[current_id] = {
                            "xref": current_id,
                            "sex": None,
                            "famc": None,
                            "name": None,
                            "places": [],
                        }
                    elif tag == "FAM":
                        current_kind, current_id = "FAM", rest[0].strip("@")
                        families[current_id] = {"husb": None, "wife": None, "chil": []}
                continue
            if current_kind is None or current_id is None:
                continue
            tag = rest[0].upper() if rest else ""
            value = rest[1].strip() if len(rest) > 1 else ""
            if current_kind == "INDI":
                if tag == "SEX":
                    individuals[current_id]["sex"] = value.strip().upper()[:1]
                elif tag == "FAMC":
                    individuals[current_id]["famc"] = value.strip("@")
                elif tag == "NAME":
                    individuals[current_id]["name"] = value.replace("/", "").strip()
                    pending_tag = "NAME"
                elif tag in ("BIRT", "DEAT", "RESI"):
                    pending_tag = tag
                elif tag == "PLAC" and pending_tag in ("BIRT", "DEAT", "RESI"):
                    individuals[current_id]["places"].append(value.strip())
                    pending_tag = None
            elif current_kind == "FAM":
                if tag == "HUSB":
                    families[current_id]["husb"] = value.strip("@")
                elif tag == "WIFE":
                    families[current_id]["wife"] = value.strip("@")
                elif tag == "CHIL":
                    families[current_id]["chil"].append(value.strip("@"))

    # A child may be linked from the family side (CHIL) as well as from the
    # individual side (FAMC); both are honoured.
    child_to_family: dict[str, str] = {}
    for fam_id, fam in families.items():
        for child in fam["chil"]:
            child_to_family.setdefault(child, fam_id)
    for xref, rec in individuals.items():
        if rec["famc"] is None and xref in child_to_family:
            rec["famc"] = child_to_family[xref]

    built: dict[str, Individual] = {}
    identities: list[IdentityRecord] = []
    for xref, rec in individuals.items():
        fam = families.get(rec["famc"]) if rec["famc"] else None
        sex_raw = rec["sex"]
        sex: Sex | Missing
        if sex_raw in ("M", "F"):
            sex = Sex(sex_raw)
        else:
            sex = Missing(
                Reason.NOT_SUPPLIED,
                detail=f"{xref} has no usable SEX record; the simulate backend requires one",
            )
        built[xref] = Individual(
            xref=xref,
            sex=sex,
            father=fam["husb"] if fam else None,
            mother=fam["wife"] if fam else None,
        )
        identities.append(
            IdentityRecord(
                match_id=xref,
                display_name=rec["name"],
                places=tuple(rec["places"]),
            )
        )
    return Pedigree(individuals=built, source_file=path), tuple(identities)
