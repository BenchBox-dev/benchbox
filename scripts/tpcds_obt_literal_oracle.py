from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import multiprocessing
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import benchbox_datagen


def load_oracle(path: Path):
    spec = importlib.util.spec_from_file_location("library_oracle", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_oracle_child(oracle_path: str, argv: list[str]) -> None:
    sys.argv = argv
    raise SystemExit(load_oracle(Path(oracle_path)).main())


def full_digest_lines(oracle, con, ref_zst: Path) -> None:
    con.execute(
        "CREATE OR REPLACE TABLE ref_lines AS SELECT split_part(line, '|', 1) AS channel, md5(line) AS h "
        f"FROM read_csv('{ref_zst}', columns={{'line': 'VARCHAR'}}, delim='{chr(1)}', quote='', escape='', "
        "header=false, strict_mode=false, max_line_size=16777216)"
    )


def stream_native_dat(scale: float, out_dir: Path, mode: str, channels: list[str], digest_file: Path) -> dict:
    table = "tpcds_sales_returns_obt"
    out_dir.mkdir(parents=True, exist_ok=True)
    pipe = out_dir / f"{table}.dat"
    os.mkfifo(pipe)
    counts = {"lines": 0}

    def drain() -> None:
        with open(pipe, "rb", buffering=1 << 20) as source, open(digest_file, "w", encoding="utf-8") as sink:
            for line in source:
                counts["lines"] += 1
                sink.write(f"{line[: line.index(b'|')].decode()},{hashlib.md5(line[:-1]).hexdigest()}\n")

    reader = threading.Thread(target=drain)
    reader.start()
    try:
        benchbox_datagen.write_source_files(
            "tpcds_obt", scale, out_dir, None, {"dimension_mode": mode, "channels": channels, "format": "dat"}
        )
    finally:
        reader.join()
    return json.loads((out_dir / f"{table}_manifest.json").read_text(encoding="utf-8")) | {
        "streamed_lines": counts["lines"]
    }


def compare_dat(con, digest_file: Path, channels: list[str]) -> dict:
    con.execute(
        f"CREATE OR REPLACE TEMP TABLE nat_lines AS SELECT * FROM read_csv('{digest_file}', "
        "columns={'channel': 'VARCHAR', 'h': 'VARCHAR'}, header=false)"
    )
    wanted = "channel IN (" + ", ".join(f"'{c}'" for c in channels) + ")"
    ref = f"SELECT * FROM ref_lines WHERE {wanted}"
    count = lambda sql: con.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0]
    result = {
        "reference_rows": count(ref),
        "native_rows": count("SELECT * FROM nat_lines"),
        "forward": count(f"{ref} EXCEPT ALL SELECT * FROM nat_lines"),
        "backward": count(f"SELECT * FROM nat_lines EXCEPT ALL {ref}"),
    }
    con.execute("DROP TABLE nat_lines")
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--oracle", type=Path, required=True)
    parser.add_argument("--benchbox", type=Path, required=True)
    parser.add_argument("--scale", type=float, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--json", type=Path, required=True)
    parser.add_argument("--modes", default="full,minimal")
    parser.add_argument("--subsets", default="all")
    parser.add_argument("--part-rows", type=int, default=60_000)
    args = parser.parse_args()

    oracle = load_oracle(args.oracle)
    oracle.PART_ROWS = args.part_rows
    table = oracle.TABLE
    args.work.mkdir(parents=True, exist_ok=True)
    results = {"scale_factor": args.scale, "benchbox_datagen": benchbox_datagen.__version__, "runs": []}
    failed = False
    for mode in args.modes.split(","):
        source = args.work / "source"
        ref_dir = args.work / "reference"
        for directory in (source, ref_dir):
            shutil.rmtree(directory, ignore_errors=True)
        benchbox_datagen.write_tables("tpcds", args.scale, source, format="tbl")
        for path in source.glob("*.tbl"):
            path.replace(path.with_suffix(".dat"))
        child_argv = [
            str(args.oracle),
            "--benchbox",
            str(args.benchbox),
            "--scale",
            str(args.scale),
            "--work",
            str(args.work),
            "--json",
            str(args.work / "child.json"),
            "--source-dir",
            str(source),
            "--large",
            "--reference-child",
            mode,
        ]
        child = multiprocessing.get_context("spawn").Process(
            target=run_oracle_child, args=(str(args.oracle), child_argv)
        )
        child.start()
        child.join()
        if child.exitcode != 0:
            raise SystemExit(f"reference build for mode {mode} exited with {child.exitcode}")
        shutil.rmtree(source, ignore_errors=True)
        reference_manifest = json.loads((ref_dir / f"{table}_manifest.json").read_text(encoding="utf-8"))
        ref_parquet = ref_dir / f"{table}.parquet"
        con = oracle.connect(args.work)
        full_digest_lines(oracle, con, ref_dir / f"{table}.dat.zst")
        columns = oracle.snapshot_columns(mode)
        for channels in oracle.subsets(args.subsets):
            label = f"{mode}:{'+'.join(channels)}"
            record = {"mode": mode, "channels": channels}
            expected = {c: reference_manifest["rows_by_channel"][c] for c in channels}
            nat_dir = args.work / "native"
            shutil.rmtree(nat_dir, ignore_errors=True)
            start = time.monotonic()
            manifest, _ = oracle.run_native(benchbox_datagen, args.scale, nat_dir, mode, channels, "parquet")
            parquet = oracle.compare_parquet(con, ref_parquet, nat_dir / f"{table}.parquet*", channels, columns)
            parquet["parts"] = oracle.check_parts(con, nat_dir, manifest)
            parquet_ok = bool(
                parquet["types_equal"]
                and not parquet["physical_schema_differences"]
                and all(
                    r["forward"] == 0 and r["backward"] == 0 and r["reference_rows"] == r["native_rows"] == expected[c]
                    for c, r in parquet["except_all"].items()
                )
                and manifest["rows_by_channel"] == expected
                and manifest["column_count"] == reference_manifest["column_count"]
                and parquet["parts"]["pass"]
            )
            parquet["pass"] = parquet_ok
            shutil.rmtree(nat_dir, ignore_errors=True)
            digests = args.work / "native-dat.digests"
            manifest = stream_native_dat(args.scale, args.work / "native-dat", mode, channels, digests)
            dat = compare_dat(con, digests, channels)
            dat_ok = (
                dat["forward"] == 0
                and dat["backward"] == 0
                and dat["reference_rows"] == dat["native_rows"] == manifest["streamed_lines"] == sum(expected.values())
            )
            dat["pass"] = bool(dat_ok)
            shutil.rmtree(args.work / "native-dat", ignore_errors=True)
            digests.unlink(missing_ok=True)
            record.update(parquet=parquet, dat=dat, seconds=time.monotonic() - start)
            results["runs"].append(record)
            args.json.write_text(json.dumps(results, indent=2, default=str))
            failed |= not (parquet_ok and dat_ok)
            print(
                f"{label}: parquet {'PASS' if parquet_ok else 'FAIL'}, dat {'PASS' if dat_ok else 'FAIL'}", flush=True
            )
        con.close()
        shutil.rmtree(ref_dir, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
