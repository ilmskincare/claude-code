"""Delimiter-safe CSV reading (spec section 4.1, parser requirement).

Surname fields may contain commas, for example ``Saiger, MD``. Where a vendor
writes such a field unquoted, left-to-right parsing silently shifts every
column after the name by one and the file still parses. All fixed-width-tail
CSVs are therefore parsed right-to-left from the known trailing column count.
Left-to-right parsing of these files is a defect.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Iterator


@dataclass(frozen=True)
class TailRow:
    leading: tuple[str, ...]
    middle: str
    trailing: tuple[str, ...]
    rejoined: bool
    raw: str

    def field(self, index: int) -> str:
        """Trailing field by index, counted from the left of the tail block."""
        return self.trailing[index]


def _split_respecting_quotes(line: str, delimiter: str) -> list[str]:
    reader = csv.reader(StringIO(line), delimiter=delimiter, skipinitialspace=False)
    for row in reader:
        return row
    return []


def parse_fixed_tail(
    line: str,
    *,
    leading: int,
    trailing: int,
    delimiter: str = ",",
) -> TailRow:
    """Split ``line`` into fixed leading fields, a free-text middle and a fixed tail.

    The middle may contain the delimiter. It is reconstructed by taking the
    fields between the leading block and the trailing block and joining them
    back with the delimiter, which recovers ``Saiger, MD`` as one value.
    """
    fields = _split_respecting_quotes(line.rstrip("\r\n"), delimiter)
    if len(fields) < leading + trailing:
        raise ValueError(
            f"row has {len(fields)} fields, fewer than the {leading} leading plus "
            f"{trailing} trailing this format declares: {line.rstrip()!r}"
        )
    head = tuple(f.strip() for f in fields[:leading])
    tail = tuple(f.strip() for f in fields[len(fields) - trailing:])
    middle_fields = fields[leading: len(fields) - trailing]
    rejoined = len(middle_fields) > 1
    middle = delimiter.join(middle_fields).strip().strip('"')
    return TailRow(
        leading=head,
        middle=middle,
        trailing=tail,
        rejoined=rejoined,
        raw=line.rstrip("\r\n"),
    )


def read_fixed_tail(
    path: Path,
    *,
    leading: int,
    trailing: int,
    delimiter: str = ",",
    skip_header: bool = True,
) -> Iterator[TailRow]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for number, line in enumerate(fh):
            if not line.strip():
                continue
            if number == 0 and skip_header:
                continue
            yield parse_fixed_tail(line, leading=leading, trailing=trailing, delimiter=delimiter)


def normalise_header(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


def header_tokens(path: Path, delimiter: str = ",") -> tuple[str, ...]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for line in fh:
            if line.strip():
                return tuple(
                    normalise_header(f) for f in _split_respecting_quotes(line.rstrip("\r\n"), delimiter)
                )
    return ()


def sniff_delimiter(path: Path) -> str:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        first = ""
        for line in fh:
            if line.strip():
                first = line
                break
    if not first:
        return ","
    counts = {d: first.count(d) for d in (",", "\t", ";")}
    return max(counts, key=lambda d: counts[d]) if max(counts.values()) else ","
