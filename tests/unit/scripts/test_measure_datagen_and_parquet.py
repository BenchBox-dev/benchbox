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


def test_missing_and_contradictory_backend_are_not_evidence(tmp_path: Path) -> None:
    path = tmp_path / "_datagen_manifest.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Missing measured backend"):
        measure._generation_result(None, "tpcds", tmp_path, None)
    path.write_text('{"generator_backend":"benchbox-datagen"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Expected legacy"):
        measure._generation_result(None, "tpcds", tmp_path, "legacy")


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


def test_legacy_measurement_refuses_native_only_vector_search() -> None:
    parser = argparse.ArgumentParser()
    args = argparse.Namespace(scales="1.0", benchmarks="tpch,vector_search", repeats=1, datagen_backend="legacy")
    with pytest.raises(SystemExit):
        measure._measurement_selection(parser, args)
    args.datagen_backend = None
    assert measure._measurement_selection(parser, args) == ([1.0], ["tpch", "vector_search"])
