from __future__ import annotations

import runpy
from contextlib import nullcontext
from pathlib import Path

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN, resolve_paths
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.sources import input_layout, staging
from benchbox.utils.run_deadline import own_run_deadline
from tests.unit.core.tpcdi import test_native_source as native

pytestmark = [pytest.mark.unit, pytest.mark.medium, native.requires_native]

writer = native.writer


@pytest.mark.parametrize("timed", [False, True], ids=["direct", "child"])
def test_source_parts_are_requested_and_reused_without_a_second_split(tmp_path, monkeypatch, writer, timed):
    template = native.fake_staging_output(tmp_path / "template", 3, writer.__version__)
    batch = template / "Batch1"
    (batch / "DailyMarket.txt").unlink()
    (batch / "DailyMarket_00.txt").write_bytes(b"first\nsecond\n")
    (batch / "DailyMarket_01.txt").write_bytes(b"third\n")
    worker = tmp_path / "worker.py"
    worker.write_text(
        f"from pathlib import Path\nfrom shutil import copytree\n__version__ = {writer.__version__!r}\n"
        "def write_source_files(benchmark, scale_factor, output_dir, threads=None, *, parts):\n"
        "    assert parts == 2 and not list(Path(output_dir).iterdir())\n"
        f"    copytree({str(template)!r}, output_dir, dirs_exist_ok=True)\n",
        encoding="utf-8",
    )
    worker_module = runpy.run_path(str(worker))
    monkeypatch.setattr(writer, "write_source_files", worker_module["write_source_files"])
    monkeypatch.setattr(writer, "__file__", str(worker), raising=False)
    run = TPCDIBenchmark(
        scale_factor=3,
        output_dir=tmp_path / "split",
        data_organization=DataOrganizationConfig(output_format="text", parts=2),
    )
    with own_run_deadline(30) if timed else nullcontext():
        first = run.generate_source_data()
    root = first.output_dir
    assert run.generate_source_data().reused
    manifest = native.read_manifest(first)
    assert manifest["source"]["requested_parts"] == 2
    assert len(manifest["tables"]["DailyMarket"]["formats"]["txt"]) == 4

    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    benchmark.source_staging_dir = root
    with pytest.raises(staging.StagingOutputError, match="parts=2"):
        benchmark.begin_dataframe_run(profile_for("duckdb", "sql"))

    for batch_id in (1, 2, 3):
        for step in INGEST_STEPS if batch_id == 1 else INCREMENTAL_INGEST_STEPS:
            if step.source != FINWIRE_PATTERN and step.source != "DailyMarket.txt":
                path = root / f"Batch{batch_id}" / step.source
                if not path.exists():
                    path.write_bytes(b"row\n")
    (root / "Batch1" / "DailyMarket_other.txt").write_bytes(b"foreign\n")

    layout = input_layout.prepare(root, tmp_path, input_layout.LayoutRequest({}, {}, 2))
    try:
        batch = layout.directory / "Batch1"
        assert [Path(path).read_bytes() for path in resolve_paths(str(batch / "DailyMarket.txt"))] == [
            b"first\nsecond\n",
            b"third\n",
        ]
        assert (batch / "DailyMarket_00.txt").samefile(root / "Batch1" / "DailyMarket_00.txt")
    finally:
        layout.remove()


def test_interrupted_native_split_is_not_deleted_or_reused(tmp_path, monkeypatch, writer):
    def interrupt(benchmark, scale_factor, output_dir, threads=None, *, parts):
        (Path(output_dir) / "partial.txt").write_bytes(b"partial\n")
        raise RuntimeError("interrupted")

    monkeypatch.setattr(writer, "write_source_files", interrupt)
    root = tmp_path / "staging"
    with pytest.raises(RuntimeError, match="interrupted"):
        staging.generate(3, root, parts=2)
    with pytest.raises(staging.StagingOutputError, match="refusing to write"):
        staging.generate(3, root, parts=2)
    assert [path.read_bytes() for path in root.glob("*/partial.txt")] == [b"partial\n"]


def test_old_writer_keeps_unpartitioned_source_for_python_layout(tmp_path, writer):
    root = tmp_path / "staging"
    first = staging.generate(3, root, parts=2)
    assert native.read_manifest(first)["source"]["requested_parts"] == 2
    assert (root / "Batch1" / "DailyMarket.txt").is_file()
    assert staging.generate(3, root, parts=2).reused
    assert not staging.generate(3, root, parts=3).reused
    assert len(writer.calls) == 2
