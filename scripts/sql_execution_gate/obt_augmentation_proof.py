from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REFERENCE_BLOB = "54ea28c0a6dc9e689d9c45d68fb3be927f0f3467"
QUERIES = {
    "16.default": {
        "duckdb": "SELECT 1 WHERE ca_state = 'GA' AND web_company_name = 'pri' "
        "AND ca_state = 'IL' AND web_company_name = 'ese'"
    }
}


def load_reference(benchbox: Path):
    import importlib.util
    import inspect

    sys.path.insert(0, str(benchbox))
    path = benchbox / "benchbox" / "core" / "tpcds_obt" / "etl" / "transformer.py"
    blob = hashlib.sha1(b"blob %d\0" % path.stat().st_size + path.read_bytes()).hexdigest()
    if blob != REFERENCE_BLOB:
        raise SystemExit(f"reference build is blob {blob}, expected {REFERENCE_BLOB}")
    spec = importlib.util.spec_from_file_location("obt_reference_build", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    (build,) = [
        member
        for _, member in inspect.getmembers(module, inspect.isclass)
        if member.__module__ == spec.name and hasattr(member, "transform")
    ]
    return build


def old_way(benchbox: Path, scale: float, mode: str, scratch: Path) -> Path:
    import benchbox_datagen

    from scripts.sql_execution_gate import augmentation
    from scripts.sql_execution_gate.engines import Dataset

    build_class = load_reference(benchbox)

    source = scratch / "tpcds"
    benchbox_datagen.write_tables("tpcds", scale, source, format="tbl")
    tables = {}
    for path in source.iterdir():
        if path.suffix == ".tbl":
            target = path.with_suffix(".dat")
            path.replace(target)
            tables[target.stem] = target
    augmented = augmentation.augment(Dataset("tpcds", "", tables), QUERIES, scratch)
    sources = scratch / "augmented-sources"
    sources.mkdir()
    for table, path in augmented.tables.items():
        (sources / f"{table}.dat").symlink_to(path.resolve())
    outputs = build_class().transform(sources, scratch / "old", mode=mode, scale_factor=scale)
    return Path(outputs["table"])


def new_way(scale: float, mode: str, scratch: Path) -> Path:
    import duckdb

    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from scripts.sql_execution_gate.obt import obt_select

    outputs = TPCDSOBTBenchmark(scale_factor=scale, output_dir=scratch / "library", dimension_mode=mode).generate_data()
    parquet = "[" + ", ".join(f"'{Path(path).as_posix()}'" for path in outputs["output_files"]) + "]"
    target = scratch / "new.parquet"
    connection = duckdb.connect()
    try:
        connection.execute(f"COPY ({obt_select(connection, parquet, QUERIES, mode)}) TO '{target.as_posix()}'")
    finally:
        connection.close()
    return target


def compare(old: Path, new: Path) -> dict[str, object]:
    import duckdb

    connection = duckdb.connect()
    try:
        describe = "DESCRIBE SELECT * FROM read_parquet('%s')"
        old_types = [(r[0], r[1]) for r in connection.execute(describe % old).fetchall()]
        new_types = [(r[0], r[1]) for r in connection.execute(describe % new).fetchall()]
        side = "SELECT * FROM read_parquet('%s')"
        count = lambda sql: connection.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0]
        return {
            "columns": len(old_types),
            "types_equal": old_types == new_types,
            "old_rows": count(side % old),
            "new_rows": count(side % new),
            "old_except_new": count(f"({side % old}) EXCEPT ALL ({side % new})"),
            "new_except_old": count(f"({side % new}) EXCEPT ALL ({side % old})"),
        }
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--benchbox", type=Path, required=True)
    parser.add_argument("--scale", type=float, default=0.01)
    parser.add_argument("--modes", default="full,minimal")
    parser.add_argument("--old-child", help=argparse.SUPPRESS)
    parser.add_argument("--scratch", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.old_child:
        print(old_way(args.benchbox, args.scale, args.old_child, Path(args.scratch)))
        return 0
    failed = False
    for mode in args.modes.split(","):
        scratch = Path(tempfile.mkdtemp(prefix="obt_augmentation_proof_"))
        try:
            child = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.sql_execution_gate.obt_augmentation_proof",
                    "--benchbox",
                    str(args.benchbox),
                    "--scale",
                    str(args.scale),
                    "--old-child",
                    mode,
                    "--scratch",
                    str(scratch),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            old = Path(child.stdout.strip().splitlines()[-1])
            result = compare(old, new_way(args.scale, mode, scratch))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        passed = (
            result["types_equal"]
            and result["old_rows"] == result["new_rows"]
            and result["old_except_new"] == 0
            and result["new_except_old"] == 0
        )
        failed |= not passed
        print(json.dumps({"mode": mode, "scale": args.scale, **result, "pass": bool(passed)}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
