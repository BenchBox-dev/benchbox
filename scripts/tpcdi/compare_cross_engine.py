#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from benchbox.core.tpcdi.platform_profile import tpcdi_profiles

COMPARE = Path(__file__).with_name("compare_warehouses.py")


def qualified_requirements() -> list[str]:
    return sorted(
        f"{profile.engine_package}=={profile.qualified_version}"
        for profile in tpcdi_profiles().values()
        if profile.admitted
    )


def report_versions() -> None:
    for platform, profile in tpcdi_profiles().items():
        if not profile.admitted:
            continue
        try:
            installed = metadata.version(profile.engine_package)
        except metadata.PackageNotFoundError:
            continue
        print(f"{platform}: qualified {profile.qualified_version}, installed {installed}")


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
    if len(argv) < 2:
        print("usage: compare_cross_engine.py REFERENCE_EXPORT OTHER_EXPORT...", file=sys.stderr)
        return 2
    report_versions()
    return compare_exports(Path(argv[0]), [Path(item) for item in argv[1:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
