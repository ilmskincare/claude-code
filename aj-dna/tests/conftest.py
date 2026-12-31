from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ajdna.annotate import Annotator          # noqa: E402
from ajdna.audit import AuditLog              # noqa: E402
from ajdna.config import Config               # noqa: E402
from ajdna.conflicts import ConflictRegister  # noqa: E402
from ajdna.reference import ReferenceSet      # noqa: E402


@pytest.fixture(scope="session")
def project_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def fixtures(project_root: Path) -> Path:
    return project_root / "fixtures"


@pytest.fixture
def config(project_root: Path) -> Config:
    return Config.load(project_root / "config.yaml")


@pytest.fixture
def reference(config: Config) -> ReferenceSet:
    return ReferenceSet.load(config)


@pytest.fixture
def audit() -> AuditLog:
    return AuditLog()


@pytest.fixture
def register() -> ConflictRegister:
    return ConflictRegister()


@pytest.fixture
def annotator(config: Config) -> Annotator:
    return Annotator.from_config(config)
