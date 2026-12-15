from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from _project.scripts import measure_datagen_and_parquet as measure

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _interrupt_spawn(root: Path, name: str) -> None:
    sig = signal.Signals[name]
    signal.signal(sig, signal.SIG_DFL)
    measure._install_termination_handlers()
    spawn = measure._spawn_worker

    def interrupted(cmd: list[str]) -> subprocess.Popen[str]:
        child = spawn(
            [
                sys.executable,
                "-c",
                "import os, signal, time\n"
                "pid = os.fork()\n"
                "if pid:\n"
                "    signal.signal(signal.SIGTERM, lambda *_: os.waitpid(pid, 0))\n"
                "    print(pid, flush=True)\n"
                "time.sleep(10)",
            ]
        )
        assert child.stdout is not None
        (root / "descendant").write_text(child.stdout.readline(), encoding="ascii")
        (root / "pid").write_text(str(child.pid), encoding="ascii")
        os.kill(os.getpid(), sig)
        return child

    measure._spawn_worker = interrupted
    measure.run_step("generate", "tpch", 1.0, root, root, 5)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM"])
def test_cancel_during_spawn_reaps_worker_group(tmp_path: Path, name: str) -> None:
    controller = multiprocessing.get_context("spawn").Process(target=_interrupt_spawn, args=(tmp_path, name))
    controller.start()
    try:
        controller.join(timeout=15)
        assert controller.exitcode == 128 + signal.Signals[name]
        group = int((tmp_path / "pid").read_text(encoding="ascii"))
        with pytest.raises(ProcessLookupError):
            os.killpg(group, 0)
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "descendant").read_text(encoding="ascii")), 0)
    finally:
        if controller.is_alive():
            controller.kill()
            controller.join()
        controller.close()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_timeout_stops_generation_flush(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil

    pidfile = tmp_path / "flush.pid"
    command = f"import os,time,pathlib;pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid()));time.sleep(15)"
    script = f"""
import sys
from pathlib import Path
from _project.scripts import measure_datagen_and_parquet as m
from benchbox.utils.filesystem_flush import flush_filesystem
class Generator:
    def generate_data(self):
        flush_filesystem(command=[sys.executable, "-c", {command!r}])
m._make_benchmark = lambda *args: Generator()
m._run_worker("generate", "tpch", 1.0, Path({str(tmp_path)!r}), Path("."), 122880, None)
"""
    spawn = measure._spawn_worker
    monkeypatch.setattr(measure, "_spawn_worker", lambda cmd: spawn([sys.executable, "-c", script]))
    result = measure.run_step("generate", "tpch", 1, tmp_path, tmp_path, 5)
    assert result["status"] == "capped_timeout"
    pid = int(pidfile.read_text(encoding="ascii"))
    try:
        assert psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return


def test_timeout_discards_partial_encoded_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawn = measure._spawn_worker

    def partial_output(cmd: list[str]) -> subprocess.Popen[str]:
        return spawn([sys.executable, "-c", "import os,time;os.write(1, bytes([226]));time.sleep(10)"])

    monkeypatch.setattr(measure, "_spawn_worker", partial_output)
    assert measure.run_step("generate", "tpch", 1, tmp_path, tmp_path, 1)["status"] == "capped_timeout"


def test_short_table_with_matching_manifest_size_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "customer.tbl"
    path.write_bytes(b"1|name|address|1|phone|0|market|comment|\n")
    manifest = {"tables": {"customer": [{"path": path.name, "size_bytes": path.stat().st_size, "row_count": 1}]}}
    with pytest.raises(ValueError, match="customer.*expected 1500 rows, found 1"):
        measure._check_tpc_rows("tpch", 0.01, tmp_path, manifest)


@pytest.mark.parametrize("backend", ["benchbox-datagen", "legacy"])
def test_worker_checks_backend_specific_tpcds_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], backend: str
) -> None:
    from benchbox.core.tpcds.benchmark import TPCDSBenchmark
    from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES

    def write_tables(self):
        tables = {}
        for name in TPCDS_TABLE_NAMES:
            path = tmp_path / f"{name}.dat"
            path.write_bytes(b"1|\n")
            tables[name] = [{"path": path.name, "size_bytes": path.stat().st_size}]
        manifest = {"generator_backend": backend, "tables": tables}
        (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(TPCDSBenchmark, "generate_data", write_tables)
    measure._run_worker("generate", "tpcds", 0.01, tmp_path, tmp_path, 122880, None)
    capsys.readouterr()
    if backend == "legacy":
        with pytest.raises(ValueError, match="Generated tables differ"):
            measure._run_worker("inspect", "tpcds", 0.01, tmp_path, tmp_path, 122880, "legacy")
    else:
        measure._run_worker("inspect", "tpcds", 0.01, tmp_path, tmp_path, 122880, None)
        result = json.loads(capsys.readouterr().out.split("RESULT:")[-1])
        assert result["file_count"] == 24 and "dbgen_version" not in result["tables"]


@pytest.mark.parametrize(
    ("bench", "scale"), [("tpch", "0.0105"), ("tpch", "0.009"), ("tpch_skew", "1.5"), ("tpcds", "2")]
)
def test_unsupported_measurement_scales_fail_before_generation(bench: str, scale: str) -> None:
    args = argparse.Namespace(scales=scale, benchmarks=bench, repeats=1, datagen_backend="legacy")
    with pytest.raises(SystemExit, match="2"):
        measure._measurement_selection(argparse.ArgumentParser(), args)


def test_deterministic_dimensions_reject_wrong_counts_with_matching_manifest(tmp_path: Path) -> None:
    path = tmp_path / "table.dat"
    path.write_bytes(b"1|\n2|\n")
    entries = [{"path": path.name, "row_count": 2, "size_bytes": 6}]
    with pytest.raises(ValueError, match="call_center.*incomplete record"):
        measure._check_generated_rows("tpcds", 0.01, tmp_path, {"tables": {"call_center": entries}})
    path.write_bytes(b"1|a|b|c|d|e|f|g|\n" * 2)
    with pytest.raises(ValueError, match="customer.*expected 30000 rows, found 2"):
        measure._check_generated_rows("ssb", 1, tmp_path, {"tables": {"customer": entries}})


def test_short_vector_output_cannot_certify_its_own_count(tmp_path: Path) -> None:
    path = tmp_path / "vectors.csv"
    path.write_text("id|embedding|category|doc_id\n1|[" + ",".join(["0.0"] * 128) + "]|a|1\n", encoding="utf-8")
    entry = {"path": path.name, "row_count": 1, "size_bytes": path.stat().st_size}
    with pytest.raises(ValueError, match="vectors.*expected 10000 rows, found 1"):
        measure._check_generated_rows("vector_search", 0.01, tmp_path, {"tables": {"vectors": [entry]}})


@pytest.mark.parametrize(
    ("bench", "table", "payload"),
    [
        ("tpch", "nation", b"1|"),
        ("tpch", "nation", b"1|ALGERIA|0|part"),
        ("vector_search", "vectors", b"id|embedding|category|doc_id\n1|[0.1,"),
        ("vector_search", "vectors", b"id|embedding|category|doc_id\n1|[0.1]|a|12"),
    ],
)
def test_final_record_truncated_mid_row(tmp_path: Path, bench: str, table: str, payload: bytes) -> None:
    path = tmp_path / "table.tbl"
    path.write_bytes(payload)
    entry = {"path": path.name, "size_bytes": len(payload), "row_count": 1}
    with pytest.raises(ValueError, match="incomplete record"):
        measure._check_generated_rows(bench, 0.01, tmp_path, {"tables": {table: [entry]}})


@pytest.mark.parametrize("key", ["not-an-integer", "", "2147483648", "-2147483649"])
def test_correct_nation_count_cannot_hide_invalid_keys(tmp_path: Path, key: str) -> None:
    path = tmp_path / "nation.tbl"
    keys = [str(index) for index in range(24)] + [key]
    path.write_text("".join(f"{value}|ALGERIA|0|comment|\n" for value in keys), encoding="utf-8")
    entry = {"path": path.name, "size_bytes": path.stat().st_size, "row_count": 25}
    with pytest.raises(ValueError, match="nation.n_nationkey"):
        measure._check_tpc_rows("tpch", 1, tmp_path, {"tables": {"nation": [entry]}})


@pytest.mark.parametrize(("index", "width"), [(1, 25), (3, 152)])
def test_character_limits_count_characters_not_bytes(tmp_path: Path, index: int, width: int) -> None:
    path = tmp_path / "nation.tbl"
    row = ["0", "ALGERIA", "0", "comment"]
    manifest = {"tables": {"nation": [{"path": path.name}]}}
    row[index] = "é" * width
    path.write_text("|".join(row) + "|\n", encoding="utf-8")
    assert measure._record_counts("tpch", 1, tmp_path, manifest) == {"nation": 1}
    row[index] = "a" * (width + 1)
    path.write_text("|".join(row) + "|\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exceeds declared width"):
        measure._record_counts("tpch", 1, tmp_path, manifest)


def test_conversion_cannot_time_native_regeneration(tmp_path: Path) -> None:
    manifest = tmp_path / "_datagen_manifest.json"
    manifest.write_text(json.dumps({"generator_backend": "benchbox-datagen", "tables": {"orders": []}}))
    with pytest.raises(ValueError, match="generated directly"):
        measure._run_worker("convert", "tpch", 1.0, tmp_path, tmp_path / "out", 128, None)


def test_conversion_rejects_incomplete_or_misattributed_files(tmp_path: Path) -> None:
    from benchbox.utils.format_converters.base import ConversionResult

    tables = ["nation", "region"]
    nation, region = (tmp_path / f"{name}.parquet" for name in tables)
    results = {p.stem: ConversionResult([p], 1, 1, 1) for p in (nation, region)}
    nation.write_bytes(b"a")
    with pytest.raises(ValueError, match="one merged"):
        measure._conversion_outputs(tmp_path, tables, results)
    region.touch()
    with pytest.raises(ValueError, match="incomplete"):
        measure._conversion_outputs(tmp_path, tables, results)
    region.write_bytes(b"b")
    results["region"].output_files = [nation]
    with pytest.raises(ValueError, match="Invalid conversion"):
        measure._conversion_outputs(tmp_path, tables, results)


def test_parquet_parity_rejects_false_footer_counts(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    reference, measured = tmp_path / "reference", tmp_path / "measured"
    reference.mkdir()
    measured.mkdir()
    batch_rows = 65536
    table = pa.table({"id": range(batch_rows + 1)})
    pq.write_table(table, reference / "nation.parquet")
    output = measured / "nation.parquet"
    pq.write_table(table.slice(0, batch_rows), output)
    data = output.read_bytes()
    footer = len(data) - 8 - int.from_bytes(data[-8:-4], "little")
    count = data.index(b"\x16\x80\x80\x08\x19\x1c", footer) + 1
    output.write_bytes(data[:count] + b"\x82" + data[count + 1 :])
    assert pq.read_metadata(output).num_rows == table.num_rows
    verdict = measure._verify_except_all(reference, measured)
    assert not verdict["passed"]
    assert verdict["mismatches"]["nation"]["measured_rows"] == batch_rows


def test_duplicate_nation_key_across_files_cannot_replace_a_missing_nation(tmp_path: Path) -> None:
    entries = []
    for part, keys in enumerate((range(13), range(12, 24))):
        path = tmp_path / f"nation{part}.tbl"
        path.write_text("".join(f"{key}|REGION|0|comment|\n" for key in keys), encoding="utf-8")
        entries.append({"path": path.name, "size_bytes": path.stat().st_size, "row_count": len(keys)})
    with pytest.raises(ValueError, match="nation: duplicate primary key"):
        measure._check_tpc_rows("tpch", 1, tmp_path, {"tables": {"nation": entries}})


def test_partsupp_uses_both_key_columns(tmp_path: Path) -> None:
    path = tmp_path / "partsupp.tbl"
    path.write_text("1|1|20|1.00|comment|\n1|2|20|1.00|comment|\n", encoding="utf-8")
    manifest = {"tables": {"partsupp": [{"path": path.name}]}}
    assert measure._record_counts("tpch", 1, tmp_path, manifest) == {"partsupp": 2}
    with path.open("a", encoding="utf-8") as stream:
        stream.write("01|2|10|2.00|new|\n")
    with pytest.raises(ValueError, match="partsupp: duplicate primary key"):
        measure._record_counts("tpch", 1, tmp_path, manifest)


def test_clickbench_reference_preserves_empty_referrers(tmp_path: Path) -> None:
    import random

    import pyarrow.parquet as pq

    from benchbox.utils.native_datagen import bind_datagen_backend

    data = tmp_path / "data"
    benchmark = measure._make_benchmark("clickbench", 0.01, data)
    generator = benchmark._synthetic_gen
    bind_datagen_backend(generator, "legacy", None)
    generator.base_records = 4
    generator.referers = [""]
    state = random.getstate()
    try:
        generator.generate_data()
    finally:
        random.setstate(state)
    reference, measured = tmp_path / "reference", tmp_path / "measured"
    measure._run_legacy_reference_worker("clickbench", 0.01, data, reference)
    assert pq.read_table(reference / "hits.parquet")["Referer"].to_pylist() == [""] * 4
    measure._run_worker("convert", "clickbench", 0.01, data, measured, 2, "legacy")
    assert measure._verify_except_all(reference, measured)["passed"]
    nested = measured / "extra"
    nested.mkdir()
    (nested / "hits.parquet").write_bytes((measured / "hits.parquet").read_bytes())
    assert not measure._verify_except_all(reference, measured)["passed"]


@pytest.mark.parametrize(("name", "metadata"), [("raw.tbl", {}), ("raw.csv", {"csv_quote": None})])
def test_reference_keeps_literal_quotes_in_unquoted_inputs(tmp_path, name, metadata):
    import pyarrow as pa
    import pyarrow.parquet as pq

    (tmp_path / name).write_text('"hello"\n', encoding="utf-8")
    output = tmp_path / "table.parquet"
    schema = pa.schema([("value", pa.string())])
    measure._legacy_convert_table([{"path": name}], tmp_path, schema, ("|", False), metadata, output)
    assert pq.read_table(output)["value"].to_pylist() == ['"hello"']


def test_typed_records_distinguish_empty_referrers_from_nulls_and_validate_order_time() -> None:
    import pyarrow as pa

    schema = pa.schema([pa.field("Referer", pa.string(), nullable=False), pa.field("order_time", pa.time32("s"))])
    measure._verify_columns("orders", schema, [["", "20:47:40"]], "__NULL__")
    with pytest.raises(ValueError, match="orders.Referer"):
        measure._verify_columns("orders", schema, [["__NULL__", "20:47:40"]], "__NULL__")
    for invalid in ("25:47:40", "20:47:40+00:00", "20:47:40-05:30", "20:47:40.123456"):
        with pytest.raises(ValueError):
            measure._verify_columns("orders", schema, [["", invalid]], "__NULL__")


def test_version_child_cannot_exceed_parallel_workers() -> None:
    record = ["4.0.0", "2026-12-14", "20:47:40", "-scale 1 -parallel 2 -child 2"]
    measure._verify_dbgen_version(record, 1)
    record[-1] = "-scale 1 -parallel 64 -child 64"
    measure._verify_dbgen_version(record, 1)
    record[-1] = "-scale 1 -parallel 65 -child 1"
    with pytest.raises(ValueError, match="invalid dbgen_version arguments"):
        measure._verify_dbgen_version(record, 1)
    record[-1] = "-scale 1 -child 3 -parallel 2"
    with pytest.raises(ValueError, match="child exceeds"):
        measure._verify_dbgen_version(record, 1)


@pytest.mark.parametrize(
    "index,value",
    [
        (0, "abc"),
        (1, "2026-02-30"),
        (2, "00:70:00"),
        (2, "00:00:00+00:00"),
        (3, "invalid"),
        (3, "-"),
        (3, "-unknown -scale 1"),
        (3, "-scale 10"),
        (3, "-scale 1 -table customer"),
    ],
)
def test_nonblank_version_fields_must_be_well_formed(index: int, value: str) -> None:
    record = ["4.0.0", "2026-12-14", "20:47:40", "-table dbgen_version -scale 1 -filter Y"]
    record[index] = value
    with pytest.raises(ValueError):
        measure._verify_dbgen_version(record, 1)


@pytest.mark.parametrize("element", ["null", '"1"', "true", "false", "NaN", "1e999", "1e39", "-1e39"])
def test_valid_width_does_not_certify_non_numeric_vectors(element: str) -> None:
    with pytest.raises(ValueError, match="finite numbers"):
        measure._verify_vector(f"[1.5,{element}]", 2)


@pytest.mark.parametrize("record", [b"\n", b"4.0.0|", b"|||\n", b"4.0.0|2026-12-13|00:00:00| \n"])
def test_version_file_must_contain_one_record(tmp_path: Path, record: bytes) -> None:
    version = tmp_path / "dbgen_version.dat"
    version.write_bytes(record)
    manifest = {"tables": {"dbgen_version": [{"path": version.name, "size_bytes": len(record)}]}}
    with pytest.raises(ValueError, match="dbgen_version.*incomplete record"):
        measure._check_tpc_rows("tpcds", 1, tmp_path, manifest)


def test_missing_and_contradictory_backend_are_not_evidence(tmp_path: Path) -> None:
    path = tmp_path / "_datagen_manifest.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Missing measured backend"):
        measure._generation_result(None, "tpcds", tmp_path, None)
    path.write_text('{"generator_backend":"benchbox-datagen"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Expected legacy"):
        measure._generation_result(None, "tpcds", tmp_path, "legacy")


def test_unmeasured_subscale_requires_more_than_manifest_sizes(tmp_path: Path) -> None:
    path = tmp_path / "catalog_page.dat"
    path.write_bytes(b"1|\n")
    manifest = {
        "tables": {"catalog_page": [{"path": path.name, "size_bytes": 3}], "call_center": [{"path": path.name}]}
    }
    with pytest.raises(ValueError, match="catalog_page.*incomplete record"):
        measure._check_tpc_rows("tpcds", 0.01, tmp_path, manifest)


@pytest.mark.parametrize("reuse", [True, False])
def test_generation_rejects_short_output_after_measuring_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reuse: bool
) -> None:
    from benchbox.core.tpcds.constants import TPCDS_TABLE_NAMES

    tables = {}
    for name in TPCDS_TABLE_NAMES:
        path = tmp_path / f"{name}.dat"
        path.write_bytes(b"1|\n")
        tables[name] = [{"path": path.name, "size_bytes": 3, "row_count": 1}]
    manifest = {"tables": tables, "generator_backend": "benchbox-datagen", "row_counts_source": "measured"}
    spawn = measure._spawn_worker

    def short_generation(cmd: list[str]) -> subprocess.Popen[str]:
        directory = Path(cmd[cmd.index("--worker-data-dir") + 1])
        if "generate" in cmd:
            directory.mkdir()
            for path in tmp_path.glob("*.dat"):
                (directory / path.name).write_bytes(path.read_bytes())
            (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            return spawn([sys.executable, "-c", """print('RESULT:{"wall_s":0.1}')"""])
        if "convert" in cmd:
            (directory / "_datagen_manifest.json").write_text("{}", encoding="utf-8")
            return spawn([sys.executable, "-c", """print('RESULT:{"wall_s":0.2}')"""])
        return spawn(cmd)

    monkeypatch.setattr(measure, "_spawn_worker", short_generation)
    args = argparse.Namespace(
        reuse_generated=reuse,
        repeats=2,
        sf1_timeout=10,
        verification_timeout=30,
        datagen_backend=None,
        skip_convert=False,
        row_group_size=122880,
        verify_except_all=False,
    )
    report = {"results": {}}
    measure._measure_cells(args, report, [1.0], ["tpcds"], None)
    cell = report["results"]["sf1"]["tpcds"]
    assert cell["convert"]["median_wall_s"] is None
    assert [run["status"] for run in cell["convert"]["runs"]] == ["invalid_input", "invalid_input"]
    assert cell["generate"]["median_wall_s"] is None
    result = cell["generate"]["runs"][0]
    assert result["status"] == "error"
    assert result["wall_s"] == 0.1
    assert "incomplete record" in result["row_verification"]["stderr_tail"]


@pytest.mark.parametrize("reuse", [True, False])
@pytest.mark.parametrize("mutate_source", [True, False])
def test_later_conversion_mismatch_invalidates_the_median(
    monkeypatch: pytest.MonkeyPatch, reuse: bool, mutate_source: bool
) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    def run(mode, bench, sf, data_dir, pq_dir, timeout, **kwargs):
        if mode == "generate":
            data_dir.mkdir()
            (data_dir / "_datagen_manifest.json").write_bytes(b"{}")
            source = data_dir / "nation.tbl"
            source.write_bytes(b"1|\n")
            return {"status": "ok", "wall_s": 1, "source_sha256": {source.name: measure._sha256(source)}}
        elif mode == "verify_rows":
            return {"status": "ok", "verified": timeout == 900}
        else:
            pq_dir.mkdir()
            source = data_dir / "nation.tbl"
            value = int(source.read_bytes()[:1])
            if mode == "convert" and "_r1_" in pq_dir.name:
                value = 2
                if mutate_source:
                    source.write_bytes(b"2|\n")
            pq.write_table(pa.table({"value": [value]}), pq_dir / "nation.parquet")
        return {"status": "ok", "wall_s": 1}

    monkeypatch.setattr(measure, "run_step", run)
    args = argparse.Namespace(
        reuse_generated=reuse,
        repeats=3,
        sf1_timeout=10,
        verification_timeout=900,
        datagen_backend="legacy",
        skip_convert=False,
        row_group_size=122880,
        verify_except_all=True,
    )
    report = {"results": {}}
    measure._measure_cells(args, report, [1.0], ["tpch"], None)
    cell = report["results"]["sf1"]["tpch"]
    if mutate_source:
        assert cell["generate"]["status"] == "error"
        assert cell["convert"]["runs"][1]["changed_source"] == "nation.tbl"
        assert len(cell["convert"]["runs"]) == (2 if reuse else 3)
    else:
        assert cell["generate"]["status"] == "ok"
        assert [run["passed"] for run in cell["except_all"]["runs"]] == [True, False, True]
    assert not cell["except_all"]["passed"]
    assert cell["convert"]["median_wall_s"] is None
    with pytest.raises(SystemExit, match="tpch sf1"):
        measure._require_success(report["results"], args)


def test_measurement_rejects_ambiguous_source_formats(tmp_path: Path) -> None:
    formats = {}
    for suffix in ("csv", "tbl"):
        path = tmp_path / f"customer.{suffix}"
        path.write_bytes(b"1|\n")
        formats[suffix] = [{"path": path.name, "size_bytes": 3}]
    manifest = {"format_preference": ["csv", "tbl"], "tables": {"customer": {"formats": formats}}}
    with pytest.raises(ValueError, match="single delimited source"):
        measure._table_sizes(tmp_path, manifest, {"customer"})
    del formats["csv"]
    assert measure._table_sizes(tmp_path, manifest, {"customer"}) == {tmp_path.resolve() / "customer.tbl": 3}


def test_sidecars_do_not_count_as_generated_tables(tmp_path: Path) -> None:
    (tmp_path / "tpcds.idx").write_bytes(b"distribution")
    source = tmp_path / "customer.dat"
    source.write_bytes(b"1|\n")
    manifest = {"tables": {"customer": [{"path": source.name, "size_bytes": 3}]}}
    assert measure._table_sizes(tmp_path, manifest, {"customer"}) == {source.resolve(): 3}
    with pytest.raises(ValueError, match="differ"):
        measure._table_sizes(tmp_path, manifest, {"customer", "store_sales"})
    source.write_bytes(b"")
    with pytest.raises(ValueError, match="incomplete"):
        measure._table_sizes(tmp_path, manifest, {"customer"})


@pytest.mark.parametrize("verdict", [{}, {"passed": False}, {"reference_error": {"status": "error"}}])
def test_requested_parity_must_pass_even_if_both_workers_succeed(verdict: dict) -> None:
    args = argparse.Namespace(skip_convert=False, verify_except_all=True)
    cell = {"generate": {"status": "ok"}, "convert": {"status": "ok"}, "except_all": verdict}
    with pytest.raises(SystemExit, match="tpch sf1"):
        measure._require_success({"sf1": {"tpch": cell}}, args)
