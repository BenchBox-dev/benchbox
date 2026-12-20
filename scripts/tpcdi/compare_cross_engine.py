#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from benchbox.core.tpcdi.crosscheck import CiCell, admitted_ci_cells, selected_candidate_cells
from benchbox.core.tpcdi.platform_profile import tpcdi_profiles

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


def cell_lines(cells: list[CiCell] | None = None) -> list[str]:
    return [
        f"{cell.run_platform} {cell.compose_file or '-'} {','.join(cell.platform_options) or '-'}"
        for cell in (admitted_ci_cells() if cells is None else cells)
    ]


def report_versions() -> None:
    for platform, profile in tpcdi_profiles().items():
        if not profile.admitted:
            continue
        packages = {profile.engine_package: profile.qualified_version, **profile.companion_packages}
        for package, qualified in sorted(packages.items()):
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


def compare_exports(reference: Path, others: list[Path]) -> int:
    failed = []
    with tempfile.TemporaryDirectory() as scratch:
        database = load_reference(reference, Path(scratch) / "reference.duckdb")
        for other in others:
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
            print(f"{reference.name} vs {other.name}: {'identical' if status == 0 else f'FAILED ({status})'}")
            if status:
                failed.append(other.name)
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if argv == ["--requirements"]:
        print("\n".join(qualified_requirements()))
        return 0
    if argv == ["--cells"]:
        print("\n".join(cell_lines()))
        return 0
    if len(argv) == 3 and argv[:2] == ["--cells", "--candidates"]:
        print("\n".join(cell_lines(selected_candidate_cells(argv[2].split(",")))))
        return 0
    if len(argv) < 2:
        print("usage: compare_cross_engine.py REFERENCE_EXPORT OTHER_EXPORT...", file=sys.stderr)
        return 2
    report_versions()
    return compare_exports(Path(argv[0]), [Path(item) for item in argv[1:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
