"""Configuration loading (spec section 12.1).

Every threshold, weight, rate and rule comes from ``config.yaml``. A lookup for
a key that is absent raises; it does not fall back to a built-in value. That is
the same rule as the imputation guard, applied to configuration: a silent
default is an unrecorded assumption.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .missing import BLANK, Missing, Reason


class ConfigError(KeyError):
    pass


@dataclass(frozen=True)
class Config:
    data: dict[str, Any]
    source_file: Path

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        p = Path(path)
        with p.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        if not isinstance(data, dict):
            raise ConfigError(f"{p} did not parse to a mapping")
        return cls(data=data, source_file=p)

    def get(self, dotted: str) -> Any:
        """Fetch ``a.b.c``. Raises if absent. ``BLANK`` becomes ``Missing``."""
        node: Any = self.data
        for part in dotted.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, dict):
                key: Any = part
                if part.isdigit() and int(part) in node:
                    node = node[int(part)]
                    continue
                raise ConfigError(
                    f"{dotted!r}: {part!r} not in {self.source_file.name} "
                    f"(no default is supplied; add the key)"
                )
            else:
                raise ConfigError(f"{dotted!r}: {part!r} is not a mapping key")
        if node == BLANK:
            return Missing(Reason.NOT_AVAILABLE, detail=f"config {dotted} is BLANK")
        return node

    def float_(self, dotted: str) -> float:
        return float(self.get(dotted))

    def int_(self, dotted: str) -> int:
        return int(self.get(dotted))

    def bool_(self, dotted: str) -> bool:
        value = self.get(dotted)
        if not isinstance(value, bool):
            raise ConfigError(f"{dotted!r} is {value!r}, which is not a boolean")
        return value

    def str_(self, dotted: str) -> str:
        return str(self.get(dotted))

    def data_dir(self) -> Path:
        return (self.source_file.parent / self.str_("paths.data_dir")).resolve()

    def reference_file(self, name: str) -> Path:
        return self.data_dir() / self.str_(f"reference.{name}")

    def out_dir(self) -> Path:
        return (self.source_file.parent / self.str_("paths.out_dir")).resolve()

    def work_dir(self) -> Path:
        return (self.source_file.parent / self.str_("paths.work_dir")).resolve()


def default_config_path() -> Path:
    """The config shipped beside the package root."""
    return Path(__file__).resolve().parents[2] / "config.yaml"
