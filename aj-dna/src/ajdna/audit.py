"""The audit trail (spec section 8.1, ``audit.log``).

Every threshold applied, every reference lookup, every model invocation and
every rejection is recorded with the path model assumed, so that an exclusion
can be read back and argued with. The random seed is recorded here too
(spec 12.4).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class AuditLog:
    path: Path | None = None
    entries: list[dict[str, Any]] = field(default_factory=list)
    _fh: Any = field(default=None, repr=False)

    def open(self) -> "AuditLog":
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a", encoding="utf-8")
        return self

    def close(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "AuditLog":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    def record(self, kind: str, **fields: Any) -> dict[str, Any]:
        entry = {"ts": _now(), "kind": kind, **fields}
        self.entries.append(entry)
        if self._fh is not None:
            self._fh.write(json.dumps(entry, default=str, sort_keys=False) + "\n")
            self._fh.flush()
        return entry

    # Named recorders, so the vocabulary of the log stays fixed.

    def threshold(self, name: str, value: Any, *, stage: str, applied_to: str) -> None:
        self.record("threshold", name=name, value=value, stage=stage, applied_to=applied_to)

    def lookup(self, table: str, key: str, result: Any, *, source: str) -> None:
        self.record("lookup", table=table, key=key, result=result, source=source)

    def model(self, backend: str, *, hypothesis: str, detail: Any) -> None:
        self.record("model", backend=backend, hypothesis=hypothesis, detail=detail)

    def rejection(self, subject: str, *, reason: str, path_model: Any, stage: str) -> None:
        self.record(
            "rejection", subject=subject, reason=reason, path_model=path_model, stage=stage
        )

    def refusal(self, method: str, *, reason: str, basis: Any = None) -> None:
        self.record("refusal", method=method, reason=reason, basis=basis)

    def seed(self, value: int) -> None:
        self.record("seed", value=value)

    def stage(self, name: str, *, inputs: Any = None, outputs: Any = None) -> None:
        self.record("stage", name=name, inputs=inputs, outputs=outputs)

    def external(self, tool: str, *, status: str, detail: Any = None) -> None:
        self.record("external", tool=tool, status=status, detail=detail)

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.entries if e["kind"] == kind]
