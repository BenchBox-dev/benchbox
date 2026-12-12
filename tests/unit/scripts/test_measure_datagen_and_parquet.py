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

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _interrupt_spawn(root: Path, name: str) -> None:
    sig = signal.Signals[name]
    signal.signal(sig, signal.SIG_DFL)
    measure._install_termination_handlers()
    spawn = measure._spawn_worker

    def interrupted(cmd: list[str]) -> subprocess.Popen[str]:
        child = spawn([sys.executable, "-c", "import time; time.sleep(10)"])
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
    finally:
        if controller.is_alive():
            controller.kill()
            controller.join()
        controller.close()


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
    if backend == "legacy":
        with pytest.raises(ValueError, match="Generated tables differ"):
            measure._run_worker("generate", "tpcds", 1.0, tmp_path, tmp_path, 122880, "legacy")
    else:
        measure._run_worker("generate", "tpcds", 1.0, tmp_path, tmp_path, 122880, None)
        result = json.loads(capsys.readouterr().out.split("RESULT:")[-1])
        assert result["file_count"] == 24 and "dbgen_version" not in result["tables"]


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
