"""Wrappers for the external dependencies (spec section 11: wrap, do not reimplement).

Every wrapper reports availability before it reports a result. Where a tool is
not installed the wrapper returns ``Missing(TOOL_ABSENT)`` and the calling stage
emits BLANK with that reason; it does not substitute an internal approximation
and call it the tool's answer. The one native implementation in this file is the
segment-union phasing fallback, which the spec names as a fallback rather than
as a reimplementation of DRUID.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .missing import Missing, Reason

#: Role -> default executable name. Overridable from configuration.
TOOLS: dict[str, str] = {
    "ibis": "ibis",
    "refined_ibd": "refined-ibd",
    "hap_ibd": "hap-ibd",
    "germline": "germline",
    "ersa": "ersa",
    "druid": "druid",
    "pedsim": "ped-sim",
    "bonsai": "bonsai",
    "haploscore": "haploscore",
}

ROLES: dict[str, str] = {
    "ibis": "IBD detection, unphased consumer data (default); phase-free",
    "refined_ibd": "IBD detection where phasing is available",
    "hap_ibd": "IBD detection where phasing is available",
    "germline": "IBD detection at cohort scale; apply the spec 5.3 filtering",
    "ersa": "relatedness estimation",
    "druid": "ungenotyped-ancestor reconstruction, pipeline stage 2",
    "pedsim": "pedigree simulation, the scoring simulate backend",
    "bonsai": "background IBD and descent-path identification",
    "haploscore": "segment quality metric for short-segment false positives",
}


@dataclass(frozen=True)
class ToolStatus:
    role: str
    executable: str
    available: bool
    path: str | None
    reason: Missing | None = None

    def require(self) -> str:
        if not self.available:
            raise FileNotFoundError(
                f"{self.role} ({self.executable}) is not installed. "
                f"{ROLES.get(self.role, '')}. Install it rather than substituting "
                f"an internal approximation (spec 11)."
            )
        assert self.path is not None
        return self.path


def probe(role: str, executable: str | None = None) -> ToolStatus:
    exe = executable or TOOLS.get(role, role)
    found = shutil.which(exe)
    return ToolStatus(
        role=role,
        executable=exe,
        available=found is not None,
        path=found,
        reason=(
            None
            if found
            else Missing(Reason.TOOL_ABSENT, detail=f"{exe} not on PATH ({ROLES.get(role, '')})")
        ),
    )


def probe_all(overrides: dict[str, str] | None = None) -> dict[str, ToolStatus]:
    overrides = overrides or {}
    return {role: probe(role, overrides.get(role)) for role in TOOLS}


def run(status: ToolStatus, args: Sequence[str], *, cwd: Path | None = None, timeout: int = 3600):
    """Run a wrapped tool, returning its completed process or ``Missing``."""
    if not status.available:
        return status.reason
    try:
        return subprocess.run(
            [status.require(), *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Missing(Reason.NOT_COMPUTABLE, detail=f"{status.executable} failed: {exc}")


# --------------------------------------------------------------------------
# Ped-sim
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PedsimRequest:
    """One Ped-sim definition.

    ``map_file`` and ``interference_file`` are mandatory by configuration:
    sex-averaged maps mis-state the distribution for a male-line hypothesis
    (spec 6.3), so the wrapper refuses to run without them rather than
    silently producing a sex-averaged answer.
    """

    def_text: str
    replicates: int
    map_file: str | Missing
    interference_file: str | Missing
    seed: int
    label: str


def pedsim_preflight(request: PedsimRequest, config) -> Missing | None:
    """Return the reason Ped-sim cannot run, or ``None`` if it can."""
    status = probe("pedsim", config.str_("simulate.pedsim_binary"))
    if not status.available:
        return status.reason
    if config.bool_("simulate.require_sex_specific_map") and isinstance(request.map_file, Missing):
        return Missing(
            Reason.NOT_AVAILABLE,
            detail=(
                "simulate.map_file is BLANK and require_sex_specific_map is true. "
                "A sex-averaged map would mis-state a male-line hypothesis (spec 6.3)."
            ),
        )
    if config.bool_("simulate.require_interference_model") and isinstance(
        request.interference_file, Missing
    ):
        return Missing(
            Reason.NOT_AVAILABLE,
            detail=(
                "simulate.interference_file is BLANK and require_interference_model "
                "is true. Crossover interference reduces the standard deviation of "
                "pairwise IBD by about 10.4 per cent (spec 6.3)."
            ),
        )
    return None


def run_pedsim(request: PedsimRequest, config, work_dir: Path):
    """Run Ped-sim for one pedigree definition, or return ``Missing``.

    Returns ``(pairwise_total_cm, detail)`` where the first element is a list of
    simulated pairwise totals, or ``Missing`` with the reason it could not run.
    """
    blocked = pedsim_preflight(request, config)
    if blocked is not None:
        return blocked

    work_dir.mkdir(parents=True, exist_ok=True)
    def_path = work_dir / f"{request.label}.def"
    def_path.write_text(request.def_text, encoding="utf-8")
    out_prefix = work_dir / request.label
    status = probe("pedsim", config.str_("simulate.pedsim_binary"))
    args = [
        "-d", str(def_path),
        "-m", str(request.map_file),
        "--intf", str(request.interference_file),
        "-o", str(out_prefix),
        "--seed", str(request.seed),
    ]
    completed = run(status, args, cwd=work_dir)
    if isinstance(completed, Missing):
        return completed
    if completed.returncode != 0:
        return Missing(
            Reason.NOT_COMPUTABLE,
            detail=f"ped-sim exited {completed.returncode}: {completed.stderr.strip()[:200]}",
        )
    seg_file = Path(f"{out_prefix}.seg")
    if not seg_file.is_file():
        return Missing(
            Reason.NOT_COMPUTABLE, detail=f"ped-sim produced no .seg file at {seg_file.name}"
        )
    totals: dict[tuple[str, str], float] = {}
    for line in seg_file.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) < 8:
            continue
        key = (fields[0], fields[1])
        try:
            totals[key] = totals.get(key, 0.0) + float(fields[7])
        except ValueError:
            continue
    return list(totals.values())


# --------------------------------------------------------------------------
# DRUID
# --------------------------------------------------------------------------


def run_druid(relatives: Sequence[str], segment_file: Path, config, work_dir: Path):
    """Reconstruct an ungenotyped parent with DRUID, or return ``Missing``."""
    status = probe("druid")
    if not status.available:
        return status.reason
    if len(relatives) < config.int_("phasing.min_relatives_for_druid"):
        return Missing(
            Reason.NOT_COMPUTABLE,
            detail=(
                f"{len(relatives)} relative(s) of known side; DRUID needs at least "
                f"{config.int_('phasing.min_relatives_for_druid')} to reconstruct a parent"
            ),
        )
    completed = run(
        status,
        ["--segments", str(segment_file), "--out", str(work_dir / "druid")],
        cwd=work_dir,
    )
    if isinstance(completed, Missing):
        return completed
    if completed.returncode != 0:
        return Missing(
            Reason.NOT_COMPUTABLE,
            detail=f"druid exited {completed.returncode}: {completed.stderr.strip()[:200]}",
        )
    return Path(work_dir / "druid")


# --------------------------------------------------------------------------
# HaploScore
# --------------------------------------------------------------------------


def haploscore_available(config=None) -> ToolStatus:
    return probe("haploscore")


def haploscore_note() -> str:
    return (
        "HaploScore, or an equivalent haplotype-based quality metric, improves "
        "segment accuracy for any detection method given genotyping and switch "
        "error estimates (Durand, Eriksson & McLean 2014). Where it is not "
        "installed, short-segment quality is BLANK with reason TOOL_ABSENT and "
        "the spec 5.4 bands carry the whole burden of excluding noise."
    )
