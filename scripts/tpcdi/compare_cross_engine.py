#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from benchbox.core.tpcdi.ci_cells import (
    REFERENCE_PLATFORM,
    CiCell,
    admitted_ci_cells,
    mirrored_image_variables,
    seed_matrix,
    sync_extras,
)
from benchbox.core.tpcdi.platform_profile import tpcdi_profiles
from benchbox.core.tpcdi.step_timings import TIMINGS_FILE
from benchbox.utils.clock import elapsed_seconds, mono_time

COMPARE = Path(__file__).with_name("compare_warehouses.py")


def qualified_requirements() -> list[str]:
    return sorted(
        {
            requirement
            for profile in tpcdi_profiles().values()
            if profile.admitted
            for requirement in profile.qualified_requirements
        }
    )


def cells_for(engine: str | None = None) -> list[CiCell]:
    cells = admitted_ci_cells()
    if engine is None:
        return cells
    if engine not in {cell.run_platform for cell in cells}:
        raise ValueError(f"{engine!r} is not an admitted TPC-DI engine")
    return [cell for cell in cells if cell.run_platform in (REFERENCE_PLATFORM, engine)]


def own_job_engines() -> list[str]:
    return [cell.run_platform for cell in admitted_ci_cells() if cell.needs_own_job]


def compared_engines() -> list[str]:
    return [cell.run_platform for cell in admitted_ci_cells() if cell.run_platform != REFERENCE_PLATFORM]


def cell_lines(engine: str | None = None) -> list[str]:
    return [
        f"{cell.run_platform} {cell.compose_file or '-'} {','.join(cell.platform_options) or '-'} {cell.mode or '-'}"
        for cell in cells_for(engine)
    ]


def report_versions() -> None:
    for (platform, _), profile in tpcdi_profiles().items():
        if not profile.admitted:
            continue
        for package, qualified in sorted(profile.qualified_packages.items()):
            try:
                installed = metadata.version(package)
            except metadata.PackageNotFoundError:
                continue
            print(f"{platform}: {package} qualified {qualified}, installed {installed}")


def load_reference(export: Path, database: Path) -> Path:
    spec = importlib.util.spec_from_file_location("compare_warehouses", COMPARE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.load_export(export, database)


def record_comparison(export: Path, seconds: float) -> None:
    path = export / TIMINGS_FILE
    if not path.is_file():
        return
    entries = json.loads(path.read_text(encoding="utf-8"))
    entries.append({"phase": "comparison", "step": "warehouse", "part": "comparison", "seconds": seconds})
    path.write_text(json.dumps(entries, indent=1) + "\n", encoding="utf-8")


def compare_exports(reference: Path, others: list[Path]) -> int:
    failed = []
    with tempfile.TemporaryDirectory() as scratch:
        database = load_reference(reference, Path(scratch) / "reference.duckdb")
        for other in others:
            started = mono_time()
            status = subprocess.run(
                [
                    sys.executable,
                    str(COMPARE),
                    str(database),
                    str(other),
                    "--left-name",
                    reference.name,
                    "--right-name",
                    other.name,
                ],
                check=False,
            ).returncode
            seconds = elapsed_seconds(started)
            record_comparison(other, seconds)
            print(
                f"{reference.name} vs {other.name}: {'identical' if status == 0 else f'FAILED ({status})'} {seconds:.1f}s"
            )
            if status:
                failed.append(other.name)
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if argv == ["--requirements"]:
        print("\n".join(qualified_requirements()))
        return 0
    if argv[:1] == ["--cells"] and len(argv) <= 2:
        print("\n".join(cell_lines(*argv[1:])))
        return 0
    if argv[:1] == ["--extras"] and len(argv) <= 2:
        print(" ".join(sync_extras(cells_for(*argv[1:]))))
        return 0
    if argv[:1] == ["--seed-options"] and len(argv) == 2:
        (cell,) = [cell for cell in admitted_ci_cells() if cell.run_platform == argv[1]]
        print(" ".join(cell.platform_options))
        return 0
    if argv == ["--seed-matrix"]:
        print(json.dumps(seed_matrix(admitted_ci_cells())))
        return 0
    if argv == ["--mirror-env"]:
        print("\n".join(mirrored_image_variables(Path(__file__).resolve().parents[2])))
        return 0
    if argv == ["--engines"]:
        print(json.dumps(compared_engines()))
        return 0
    if argv[:1] == ["--needs-jvm"] and len(argv) == 2:
        print(json.dumps(any(cell.needs_jvm for cell in cells_for(argv[1]))))
        return 0
    if argv == ["--own-job-engines"]:
        print(json.dumps(own_job_engines()))
        return 0
    if len(argv) < 2:
        print("usage: compare_cross_engine.py REFERENCE_EXPORT OTHER_EXPORT...", file=sys.stderr)
        return 2
    report_versions()
    return compare_exports(Path(argv[0]), [Path(item) for item in argv[1:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
