from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.runner.runner import _ensure_data_generated
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.tpcdi import phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.compliance import (
    SCALE_REFUSAL_MESSAGE,
    TPCDI_DEFAULT_SCALE,
    TPCDI_MIN_SCALE,
    TPCDI_STANDARD_SCALES,
    TPCDIScaleError,
    validate_tpcdi_scale,
)
from benchbox.core.tpcdi.etl.incremental import INCREMENTAL_INGEST_STEPS
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN, resolve_paths
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.sources import input_layout, staging
from benchbox.utils.datagen_backend import (
    LAST_RELEASE_WITH_PYTHON_TPCDI,
    DatagenBackendError,
    get_default_datagen_backend,
)
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_FRESHNESS
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, load_manifest
from benchbox.utils.generation_marker import GENERATION_IN_PROGRESS_MARKER
from benchbox.utils.native_datagen import bind_datagen_backend
from benchbox.utils.run_deadline import RunTimeoutError, own_run_deadline
from tests.unit.core.tpcdi.test_phases_and_audit import measured_records, outcome_with, record, validity_with

benchbox_datagen = pytest.importorskip("benchbox_datagen")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.skipif(
        get_default_datagen_backend("tpcdi", scale_factor=3) != "native",
        reason="the native backend is not the default on this platform",
    ),
]

NATIVE_REPORT = """TPC-DI Data Generation Report
=============================

Start Time: 2026-12-04T20:12:07+0000
End Time: 2026-12-04T20:12:19+0000
DIGen Version: 1.1.0
Scale Factor: {sf}
AuditTotalRecordsSummaryWriter - TotalRecords for Batch1: 1000
AuditTotalRecordsSummaryWriter - TotalRecords for Batch2: 20
AuditTotalRecordsSummaryWriter - TotalRecords for Batch3: 30
AuditTotalRecordsSummaryWriter - TotalRecords all Batches: 1050 {rate} records/second

Command options used: -sf {sf} -o {out} -threads 10
Generator: benchbox-datagen {version} (reproduces DIGen 1.1.0 with PDGF v2.5_#1343_b4177)
"""


OWNER_SCALE_MESSAGE = "TPC-DI data generation needs a whole-number scale factor of 3 or more. Got: {sf}."
PLAIN_ROWS = (("Batch1", 3), ("Batch2", 20), ("Batch3", 30))


def write_customer_management(path: Path, actions: int) -> None:
    body = "".join(
        f'<TPCDI:Action ActionType="NEW" ActionTS="2007-07-07T16:07:49"><Customer C_ID="{n}"/></TPCDI:Action>\n'
        for n in range(actions)
    )
    path.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<TPCDI:Actions xmlns:TPCDI="http://www.tpc.org/tpc-di">\n{body}</TPCDI:Actions>\n',
        encoding="utf-8",
    )


def fake_staging_output(out: Path, scale: int, version: str, rate: str = "371851.01") -> Path:
    for batch, rows in PLAIN_ROWS:
        (out / batch).mkdir(parents=True, exist_ok=True)
        (out / batch / "BatchDate.txt").write_text("2017-07-07\n")
        (out / batch / "DailyMarket.txt").write_text("row\n" * rows)
        (out / f"{batch}_audit.csv").write_text("a,b\n1,2\n")
    (out / "Batch1" / "FINWIRE1967Q1").write_text("finwire\n")
    (out / "Batch1" / "FINWIRE1967Q1_audit.csv").write_text("a,b\n")
    write_customer_management(out / "Batch1" / "CustomerMgmt.xml", 996)
    (out / "Generator_audit.csv").write_text("g\n")
    (out / staging.REPORT_NAME).write_text(NATIVE_REPORT.format(sf=scale, out=out, rate=rate, version=version))
    return out


class NativeWriter:
    def __init__(self, rate: str = "371851.01") -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.rate = rate
        self.damage: Callable[[Path], None] | None = None
        self.report_scale: int | None = None
        self.__version__ = benchbox_datagen.__version__

    def write_source_files(
        self, benchmark: str, scale_factor: int, output_dir: str, threads: int | None = None
    ) -> list[Any]:
        self.calls.append((benchmark, scale_factor, output_dir, threads))
        reported = scale_factor if self.report_scale is None else self.report_scale
        out = fake_staging_output(Path(output_dir), reported, self.__version__, self.rate)
        if self.damage is not None:
            self.damage(out)
        return []


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> NativeWriter:
    fake = NativeWriter()
    monkeypatch.setattr(staging, "load_benchbox_datagen", lambda: fake)
    return fake


@pytest.fixture
def no_java(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "no-java-on-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("BENCHBOX_JAVA_HOME", raising=False)

    real_run_child = staging.run_child

    def run_child(command: list[str], **kwargs: Any) -> Any:
        if not command or command[0] != sys.executable:
            raise AssertionError(f"TPC-DI generation may start only the Python library worker, not {command!r}")
        return real_run_child(command, **kwargs)

    monkeypatch.setattr(staging, "run_child", run_child)


def read_manifest(result: staging.StagingResult) -> dict[str, Any]:
    return json.loads(result.manifest_path.read_text(encoding="utf-8"))


def write_worker(path: Path, version: str, body: str) -> None:
    path.write_text(
        f"from pathlib import Path\nfrom time import sleep\n__version__ = {version!r}\n"
        f"def write_source_files(benchmark, scale, output, threads):\n{body}",
        encoding="utf-8",
    )


def test_a_default_run_generates_with_the_library_and_needs_no_java(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")

    result = benchmark.generate_source_data()

    assert result.provider == "benchbox-datagen"
    assert result.library_version == benchbox_datagen.__version__
    assert writer.calls == [("tpcdi", 3, str(benchmark.source_staging_dir.resolve()), None)]
    staging.verify_staging(result.output_dir)


@pytest.mark.parametrize("timed", [False, True], ids=["direct", "child"])
def test_source_parts_are_requested_and_reused_without_a_second_split(tmp_path, monkeypatch, writer, timed):
    template = fake_staging_output(tmp_path / "template", 3, writer.__version__)
    batch = template / "Batch1"
    (batch / "DailyMarket.txt").unlink()
    (batch / "DailyMarket_99.txt").write_bytes(b"first\nsecond\n")
    (batch / "DailyMarket_100.txt").write_bytes(b"third\n")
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
    manifest = read_manifest(first)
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
        assert (batch / "DailyMarket_99.txt").samefile(root / "Batch1" / "DailyMarket_99.txt")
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
    assert read_manifest(first)["source"]["requested_parts"] == 2
    assert (root / "Batch1" / "DailyMarket.txt").is_file()
    assert staging.generate(3, root, parts=2).reused
    assert not staging.generate(3, root, parts=3).reused
    assert len(writer.calls) == 2


def test_a_deadline_bound_run_launches_only_the_python_library_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: NativeWriter, no_java: None
) -> None:
    worker = tmp_path / "worker.py"
    write_worker(
        worker,
        writer.__version__,
        "    raise SystemExit('generator failed')\n",
    )
    monkeypatch.setattr(writer, "__file__", str(worker), raising=False)
    launched: list[list[str]] = []
    real = staging.run_child

    def run(command: list[str], **kwargs: Any) -> Any:
        launched.append(command)
        return real(command, **kwargs)

    monkeypatch.setattr(staging, "run_child", run)

    with own_run_deadline(60), pytest.raises(staging.StagingRunError, match="status 1"):
        staging.generate(3, tmp_path / "out")

    assert len(launched) == 1
    assert Path(launched[0][0]).name.lower().startswith("python")


def test_a_native_generation_timeout_leaves_no_reusable_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: NativeWriter
) -> None:
    out = tmp_path / "staging"
    trusted_worker = tmp_path / "trusted_worker.py"
    write_worker(
        trusted_worker,
        writer.__version__,
        "    (Path(output) / 'Batch1').mkdir()\n    (Path(output) / 'Batch1' / 'partial').touch()\n    sleep(60)\n",
    )
    monkeypatch.setattr(writer, "__file__", str(trusted_worker), raising=False)
    (tmp_path / "benchbox_datagen.py").write_text("raise AssertionError('ambient import')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("BENCHBOX_JAVA_HOME", raising=False)

    with own_run_deadline(2), pytest.raises(RunTimeoutError, match="stopped benchbox-datagen"):
        staging.generate(3, out)

    partial = out / "Batch1" / "partial"
    assert partial.is_file()
    assert (out / GENERATION_IN_PROGRESS_MARKER).exists()
    assert not (out / staging.MANIFEST_FILENAME).exists()
    assert not writer.calls

    with pytest.raises(staging.StagingOutputError, match="clear it manually"):
        staging.generate(3, out)
    assert partial.is_file()

    shutil.rmtree(out)
    retry = staging.generate(3, out)

    assert not retry.reused
    assert staging.verify_staging(out)["manifest_hash"] == retry.manifest_hash


def test_native_report_cannot_claim_a_different_generator_version(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    result = staging.generate(3, tmp_path / "out")
    report_path = result.output_dir / staging.REPORT_NAME
    report = report_path.read_text(encoding="utf-8")
    report_path.write_text(
        report.replace(f"Generator: benchbox-datagen {writer.__version__}", "Generator: benchbox-datagen 0.9.0"),
        encoding="utf-8",
    )

    with pytest.raises(staging.StagingTamperedError, match="does not match the native generator version"):
        staging.verify_staging(result.output_dir)


def test_the_native_manifest_names_the_library_and_omits_retired_tool_fields(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    result = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench").generate_source_data()

    manifest = read_manifest(result)
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["generator_backend_version"] == benchbox_datagen.__version__
    assert manifest["manifest_hash"] == result.manifest_hash
    assert manifest["source"] == {
        "provider": "benchbox-datagen",
        "data_generation_version": staging.DATA_GENERATION_VERSION,
        "row_counts": {"historical": 1000, "incremental_1": 20, "incremental_2": 30},
        "report_checksum_basis": "normalised",
        "library_version": benchbox_datagen.__version__,
        "requested_parts": 1,
        **registry_output_stamp("tpcdi", 3, benchbox_datagen.__version__),
    }
    assert set(result.as_record()) & {"java_major", "pdgf_version", "tools_sha256", "digen_version"} == set()
    assert result.as_record()["library_version"] == benchbox_datagen.__version__


def test_the_manifest_lists_every_file_with_a_checksum_and_row_count(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    out = tmp_path / "out"
    result = staging.generate(3, out)

    assert result.reused is False
    assert result.manifest_path == out.resolve() / MANIFEST_FILENAME
    assert result.row_counts == {"historical": 1000, "incremental_1": 20, "incremental_2": 30}
    manifest = read_manifest(result)
    assert manifest["benchmark"] == "tpcdi"
    assert manifest["scale_factor"] == 3.0
    entries = {
        entry["path"]: entry
        for table in manifest["tables"].values()
        for format_entries in table["formats"].values()
        for entry in format_entries
    }
    files = sorted(
        path.relative_to(out.resolve()).as_posix()
        for path in out.resolve().rglob("*")
        if path.is_file() and path.name != MANIFEST_FILENAME
    )
    assert sorted(entries) == files
    assert len(files) == result.file_count
    assert all(len(entry["checksum"]) == 64 for entry in entries.values())
    assert sum(entry["size_bytes"] for entry in entries.values()) == result.size_bytes
    assert {"DailyMarket", "FINWIRE", "FINWIRE_audit", "Batch1_audit", "CustomerMgmt", "digen_report"} <= set(
        manifest["tables"]
    )
    assert entries["Batch2/DailyMarket.txt"]["metadata"] == {"batch": "Batch2"}
    assert entries["Batch2/DailyMarket.txt"]["row_count"] == 20
    assert entries["Batch1/CustomerMgmt.xml"]["row_count"] == 996
    assert entries["Batch1/BatchDate.txt"]["row_count"] == 1
    assert entries["Batch1/FINWIRE1967Q1"]["row_count"] == 1
    assert entries["Batch1_audit.csv"]["row_count"] == 1
    assert entries["Batch1/FINWIRE1967Q1_audit.csv"]["row_count"] == 0
    report_path = out.resolve() / staging.REPORT_NAME
    assert entries[staging.REPORT_NAME]["size_bytes"] == report_path.stat().st_size
    assert entries[staging.REPORT_NAME]["row_count"] == len(report_path.read_text(encoding="utf-8").splitlines())
    assert not (out / GENERATION_IN_PROGRESS_MARKER).exists()
    staging.verify_staging(out)


def test_the_native_manifest_digest_is_stable_across_runs_and_directories(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    first = staging.generate(3, tmp_path / "one")
    writer.rate = "1.5"
    second = staging.generate(3, tmp_path / "a-longer-directory-name")

    assert first.manifest_hash == second.manifest_hash
    manifests = []
    for result in (first, second):
        manifest = read_manifest(result)
        manifest.pop("created_at")
        for entry in manifest["tables"]["digen_report"]["formats"]["txt"]:
            entry.pop("size_bytes")
        manifests.append(manifest)
    assert manifests[0] == manifests[1]


def test_the_native_manifest_digest_changes_with_the_library_version(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    first = staging.generate(3, tmp_path / "one")
    writer.__version__ = "9.9.9"
    second = staging.generate(3, tmp_path / "two")

    assert first.manifest_hash != second.manifest_hash
    assert read_manifest(second)["source"]["library_version"] == "9.9.9"


def test_complete_native_staging_is_reused_across_releases_until_its_contract_cases_change(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    out = tmp_path / "out"
    first = staging.generate(3, out)
    again = staging.generate(3, out)
    assert again.reused is True
    assert again.manifest_hash == first.manifest_hash
    assert again.row_counts == first.row_counts
    assert len(writer.calls) == 1

    writer.__version__ = "9.9.9"
    upgraded = staging.generate(3, out)
    assert upgraded.reused is True
    assert upgraded.library_version == first.library_version
    assert len(writer.calls) == 1

    manifest = read_manifest(first)
    entries = manifest["source"][ENTRIES_FIELD][PURPOSE_FRESHNESS]
    entries[next(iter(entries))] = "0" * 64
    first.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    changed = staging.generate(3, out)
    assert changed.reused is False
    assert len(writer.calls) == 2


@pytest.mark.parametrize("damage", ["change", "delete", "add", "report"])
def test_tampered_native_staging_is_refused(tmp_path: Path, writer: NativeWriter, damage: str) -> None:
    root = staging.generate(3, tmp_path / "out").output_dir
    if damage == "change":
        (root / "Batch1" / "DailyMarket.txt").write_text("tampered\n")
        expected = "changed Batch1/DailyMarket.txt"
    elif damage == "delete":
        (root / "Batch3" / "DailyMarket.txt").unlink()
        expected = "missing Batch3/DailyMarket.txt"
    elif damage == "add":
        (root / "Batch2" / "Extra.txt").write_text("x\n")
        expected = "unlisted Batch2/Extra.txt"
    else:
        report = root / staging.REPORT_NAME
        report.write_text(report.read_text(encoding="utf-8").replace("Batch2: 20", "Batch2: 21"))
        expected = f"changed {staging.REPORT_NAME}"
    with pytest.raises(staging.StagingTamperedError, match=expected):
        staging.verify_staging(root)


def test_edited_row_counts_are_refused(tmp_path: Path, writer: NativeWriter) -> None:
    result = staging.generate(3, tmp_path / "out")
    original = result.manifest_path.read_text(encoding="utf-8")
    manifest = json.loads(original)
    manifest["source"]["row_counts"]["historical"] += 1
    result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(staging.StagingTamperedError, match="manifest_hash"):
        staging.verify_staging(result.output_dir)

    manifest = json.loads(original)
    manifest["tables"]["DailyMarket"]["formats"]["txt"][0]["row_count"] += 1
    result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(staging.StagingTamperedError, match="changed Batch1/DailyMarket.txt"):
        staging.verify_staging(result.output_dir)


def test_tampered_manifest_hash_is_refused(tmp_path: Path, writer: NativeWriter) -> None:
    result = staging.generate(3, tmp_path / "out")
    manifest = read_manifest(result)
    manifest["manifest_hash"] = "0" * 64
    result.manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(staging.StagingTamperedError, match="manifest_hash"):
        staging.verify_staging(result.output_dir)


def test_verification_checks_the_run_deadline_per_file(tmp_path: Path, writer: NativeWriter) -> None:
    result = staging.generate(3, tmp_path / "out")
    with own_run_deadline(1) as deadline:
        deadline._started -= 10
        with pytest.raises(RunTimeoutError):
            staging.verify_staging(result.output_dir)


def test_tampered_staging_is_regenerated_instead_of_reused(tmp_path: Path, writer: NativeWriter) -> None:
    out = tmp_path / "out"
    staging.generate(3, out)
    daily = out / "Batch1" / "DailyMarket.txt"
    daily.write_text("x" * daily.stat().st_size)
    result = staging.generate(3, out)
    assert result.reused is False
    assert len(writer.calls) == 2
    staging.verify_staging(out)


def test_staging_marked_in_progress_is_never_reused(tmp_path: Path, writer: NativeWriter) -> None:
    out = tmp_path / "out"
    staging.generate(3, out)
    (out / GENERATION_IN_PROGRESS_MARKER).touch()
    result = staging.generate(3, out)
    assert result.reused is False
    assert len(writer.calls) == 2
    assert not (out / GENERATION_IN_PROGRESS_MARKER).exists()


def test_staging_of_another_scale_is_regenerated(tmp_path: Path, writer: NativeWriter) -> None:
    out = tmp_path / "out"
    staging.generate(3, out)
    result = staging.generate(5, out)
    assert result.reused is False
    assert result.scale_factor == 5
    assert len(writer.calls) == 2


def test_native_staging_rejects_a_conflicting_generator_version(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    result = staging.generate(3, tmp_path / "out")
    manifest = read_manifest(result)
    manifest["generator_backend_version"] = "9.9.9"
    result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(staging.StagingTamperedError, match="inconsistent native generator provenance"):
        staging.verify_staging(result.output_dir)

    regenerated = staging.generate(3, result.output_dir)
    assert not regenerated.reused
    assert read_manifest(regenerated)["generator_backend_version"] == writer.__version__


@pytest.mark.parametrize("provider", ["digen", "digen-downsampled"])
def test_staging_written_by_the_retired_generator_is_refused_and_never_reused(
    tmp_path: Path, writer: NativeWriter, provider: str
) -> None:
    out = tmp_path / "out"
    result = staging.generate(3, out)
    manifest = read_manifest(result)
    manifest["source"] = {**manifest["source"], "provider": provider, "tools_sha256": "0" * 64}
    result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(staging.StagingOutputError, match="no longer supports"):
        staging.verify_staging(out)
    assert staging._reusable_staging(out.resolve(), 3, parts=1) is None
    with pytest.raises(staging.StagingOutputError, match="no longer supports"):
        phases.check_staging(out, scale_factor=3)

    regenerated = staging.generate(3, out)
    assert not regenerated.reused
    assert regenerated.provider == "benchbox-datagen"
    assert len(writer.calls) == 2


def test_a_report_is_parsed_without_any_tool_version_line() -> None:
    text = NATIVE_REPORT.format(sf=5, out="/x", rate="1.5", version="0.2.0")
    report = staging.parse_report(text)
    assert report.scale_factor == 5
    assert report.row_counts == {"historical": 1000, "incremental_1": 20, "incremental_2": 30}


def test_report_missing_row_counts_is_refused() -> None:
    text = NATIVE_REPORT.format(sf=3, out="/x", rate="1", version="0.2.0").replace("TotalRecords for Batch3: 30", "")
    with pytest.raises(staging.StagingOutputError, match="row counts"):
        staging.parse_report(text)


def test_report_normalisation_drops_only_what_differs_between_runs() -> None:
    first = NATIVE_REPORT.format(sf=3, out="/one", rate="1.0", version="0.3.0")
    second = NATIVE_REPORT.format(sf=3, out="/two", rate="9.9", version="0.3.0").replace("20:12:07", "12:00:00")
    assert first != second
    assert staging.normalise_report(first) == staging.normalise_report(second)
    assert staging.normalise_report(first.replace("Batch2: 20", "Batch2: 21")) != staging.normalise_report(first)


def test_native_report_normalization_removes_only_the_known_generator_line() -> None:
    def report(version: str) -> str:
        return NATIVE_REPORT.format(sf=3, out="/x", rate="1.0", version=version)

    normalised = staging.normalise_report(report("0.3.0"))
    assert staging.normalise_report(report("0.2.0")) == normalised
    assert staging.normalise_report(report("0.3.0").replace("Batch1:", "Batch9:")) != normalised
    assert staging.normalise_report(report("0.3.0").replace("benchbox-datagen", "other-generator")) != normalised


@pytest.mark.parametrize(
    "scale",
    [2, 0, -3, 3.5, 2.999, "abc", None, True, float("nan"), float("inf"), "3.0000000000000001", 3.0000000000000001e-1]
    + ["1e999", 2147483648],
)
def test_invalid_scales_are_refused_before_generation_starts(tmp_path: Path, writer: NativeWriter, scale: Any) -> None:
    with pytest.raises(TPCDIScaleError) as excinfo:
        staging.generate(scale, tmp_path / "out")
    assert str(excinfo.value) == OWNER_SCALE_MESSAGE.format(sf=scale)
    assert SCALE_REFUSAL_MESSAGE == OWNER_SCALE_MESSAGE
    assert writer.calls == []
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("scale", [3, 4, 5, 10, 100, 3.0, "7"])
def test_whole_numbers_from_three_are_accepted(scale: Any) -> None:
    assert validate_tpcdi_scale(scale) == int(float(scale))


def test_a_scale_that_only_rounds_to_a_whole_number_is_refused() -> None:
    assert validate_tpcdi_scale("3.0") == 3
    assert validate_tpcdi_scale(" 3e0 ") == 3
    with pytest.raises(TPCDIScaleError):
        validate_tpcdi_scale("3.0000000000000001")
    with pytest.raises(TPCDIScaleError):
        validate_tpcdi_scale("4.9999999999999999")


def test_the_standard_scales_are_the_owner_choices() -> None:
    assert TPCDI_DEFAULT_SCALE == 5
    assert TPCDI_MIN_SCALE == 3
    assert TPCDI_STANDARD_SCALES == (3, 5, 10, 100)
    assert [validate_tpcdi_scale(scale) for scale in TPCDI_STANDARD_SCALES] == [3, 5, 10, 100]


def test_missing_required_entries_are_refused(tmp_path: Path, writer: NativeWriter) -> None:
    def remove(out: Path) -> None:
        shutil.rmtree(out / "Batch3")
        (out / staging.REPORT_NAME).unlink()

    writer.damage = remove
    with pytest.raises(staging.StagingOutputError, match="Batch3, digen_report.txt"):
        staging.generate(3, tmp_path / "out")


@pytest.mark.parametrize(
    "damage", ["empty-batch", "missing-batch-date", "empty-file", "count-mismatch", "short-batch1", "truncated-xml"]
)
def test_incomplete_or_inconsistent_output_is_refused_before_the_manifest(
    tmp_path: Path, writer: NativeWriter, damage: str
) -> None:
    def spoil(out: Path) -> None:
        if damage == "empty-batch":
            shutil.rmtree(out / "Batch2")
            (out / "Batch2").mkdir()
        elif damage == "missing-batch-date":
            (out / "Batch3" / "BatchDate.txt").unlink()
        elif damage == "empty-file":
            (out / "Batch1" / "DailyMarket.txt").write_text("")
        elif damage == "count-mismatch":
            (out / "Batch3" / "DailyMarket.txt").write_text("row\n" * 29)
        elif damage == "short-batch1":
            write_customer_management(out / "Batch1" / "CustomerMgmt.xml", 995)
        else:
            xml = out / "Batch1" / "CustomerMgmt.xml"
            xml.write_text(xml.read_text(encoding="utf-8")[:-200], encoding="utf-8")

    writer.damage = spoil
    out = tmp_path / "out"
    with pytest.raises(staging.StagingOutputError, match=r"Batch\d|well-formed"):
        staging.generate(3, out)
    assert not (out / MANIFEST_FILENAME).exists()
    assert (out / GENERATION_IN_PROGRESS_MARKER).exists()


def test_report_for_another_scale_is_refused(tmp_path: Path, writer: NativeWriter) -> None:
    writer.report_scale = 5
    with pytest.raises(staging.StagingOutputError, match="states scale factor 5, but 3 was requested"):
        staging.generate(3, tmp_path / "out")


def test_a_directory_that_is_not_the_generators_is_never_cleared(tmp_path: Path, writer: NativeWriter) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "mine.txt").write_text("keep\n")
    with pytest.raises(staging.StagingOutputError, match="refusing to write into it"):
        staging.generate(3, out)
    assert (out / "mine.txt").read_text(encoding="utf-8") == "keep\n"
    assert writer.calls == []


def directory_contents(root: Path) -> dict[str, bytes | str | None]:
    return {
        path.relative_to(root).as_posix(): os.readlink(path)
        if path.is_symlink()
        else path.read_bytes()
        if path.is_file()
        else None
        for path in root.rglob("*")
        if path.name != GENERATION_IN_PROGRESS_MARKER
    }


@pytest.mark.parametrize(
    "change",
    [
        "unlisted-file",
        "unlisted-directory",
        "changed-size",
        "file-symlink",
        "directory-symlink",
        "manifest-symlink",
        "marker-symlink",
        "staging-symlink",
        "duplicate-record",
        "escaping-path",
        "foreign-benchmark",
        "invalid-manifest",
        "missing-manifest",
    ],
)
def test_regeneration_deletes_nothing_unless_every_entry_is_proven(
    tmp_path: Path, writer: NativeWriter, change: str
) -> None:
    out = tmp_path / "out"
    result = staging.generate(3, out)
    manifest = read_manifest(result)
    daily = out / "Batch1" / "DailyMarket.txt"
    outside = tmp_path / "outside"
    if change == "unlisted-file":
        (out / "Batch1" / "keep.txt").write_text("keep\n")
    elif change == "unlisted-directory":
        (out / "Batch1" / "keep").mkdir()
    elif change == "changed-size":
        daily.write_text("mine\n")
    elif change == "file-symlink":
        daily.rename(outside)
        daily.symlink_to(outside)
    elif change == "directory-symlink":
        (out / "Batch2").rename(outside)
        (out / "Batch2").symlink_to(outside, target_is_directory=True)
    elif change == "manifest-symlink":
        result.manifest_path.rename(outside)
        result.manifest_path.symlink_to(outside)
    elif change == "marker-symlink":
        (out / GENERATION_IN_PROGRESS_MARKER).symlink_to(outside)
    elif change == "staging-symlink":
        out.rename(outside)
        out.symlink_to(outside, target_is_directory=True)
    elif change == "duplicate-record":
        entries = next(iter(next(iter(manifest["tables"].values()))["formats"].values()))
        entries.append(entries[0])
        result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    elif change == "escaping-path":
        outside.write_text("keep\n")
        entry = next(iter(manifest["tables"].values()))["formats"]
        next(iter(entry.values()))[0]["path"] = "../outside"
        result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    elif change == "foreign-benchmark":
        result.manifest_path.write_text(json.dumps({**manifest, "benchmark": "tpch"}), encoding="utf-8")
    elif change == "invalid-manifest":
        result.manifest_path.write_text("{", encoding="utf-8")
    else:
        result.manifest_path.unlink()
    before = directory_contents(tmp_path)

    with pytest.raises(staging.StagingOutputError, match="Nothing was deleted"):
        staging.generate(5, out)

    assert directory_contents(tmp_path) == before
    assert len(writer.calls) == 1


def test_an_interrupted_removal_of_proven_output_can_be_resumed(tmp_path: Path, writer: NativeWriter) -> None:
    out = tmp_path / "out"
    staging.generate(3, out)
    shutil.rmtree(out / "Batch2")
    (out / "Batch1" / "DailyMarket.txt").unlink()
    (out / GENERATION_IN_PROGRESS_MARKER).touch()

    staging.prepare_output_dir(out)

    assert [path.name for path in out.iterdir()] == [GENERATION_IN_PROGRESS_MARKER]


def test_the_benchmark_generate_phase_runs_the_library_into_its_source_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.tpcdi import benchmark as benchmark_module

    calls: list[tuple[Any, Path, int]] = []
    monkeypatch.setattr(
        benchmark_module,
        "generate_staging",
        lambda scale, target, *, parts: calls.append((scale, target, parts)) or "result",
    )
    bench = TPCDIBenchmark(scale_factor=5, output_dir=tmp_path / "bench")
    assert bench.generate_source_data() == "result"
    assert calls == [(5, bench.config.source_dir / "digen", 1)]


def test_the_benchmark_generate_phase_honours_the_run_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.tpcdi import benchmark as benchmark_module
    from benchbox.utils.run_deadline import current_run_deadline

    seen: list[Any] = []
    monkeypatch.setattr(
        benchmark_module, "generate_staging", lambda scale, target, *, parts: seen.append(current_run_deadline())
    )
    bench = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    bench.generate_source_data(timeout_seconds=120)
    assert seen[0] is not None
    assert seen[0].timeout_seconds == 120


@pytest.mark.parametrize("layout", ["default", "custom"])
def test_the_shared_scale_three_source_stays_inside_the_datagen_base_or_the_custom_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    from benchbox.core.tpcdi import benchmark as benchmark_module

    runs = tmp_path / "runs"
    monkeypatch.setattr(benchmark_module, "resolve_benchmark_runs_dir", lambda: runs)
    monkeypatch.setattr(benchmark_module, "resolve_installed_package_version", lambda _name: "9.9.9")
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        benchmark_module.downsample, "generate", lambda scale, target, source: calls.append((scale, target, source))
    )
    base = runs / "datagen" if layout == "default" else tmp_path / "volume"
    bench = TPCDIBenchmark(scale_factor=0.01, output_dir=base / "tpcdi_sf001__backend_native")

    bench.generate_source_data()

    name = "tpcdi-benchbox-datagen-9.9.9-sf3"
    expected = base / name if layout == "default" else bench.config.source_dir / name
    assert calls == [(0.01, bench.config.source_dir / "digen", expected)]
    if layout == "custom":
        assert not (tmp_path / name).exists()
        assert Path(calls[0][2]).is_relative_to(base)


@pytest.mark.parametrize("scale", [3, 0.01])
def test_explicit_legacy_generation_is_refused_naming_the_last_release_with_the_retired_generator(
    tmp_path: Path, writer: NativeWriter, no_java: None, scale: float
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=scale, output_dir=tmp_path / "bench")
    bind_datagen_backend(benchmark, "legacy", None)

    with pytest.raises(
        DatagenBackendError, match=rf"generated by benchbox-datagen only.*{LAST_RELEASE_WITH_PYTHON_TPCDI}"
    ):
        benchmark.generate_source_data()

    assert writer.calls == []
    assert not benchmark.source_staging_dir.exists()


def test_the_public_wrapper_refuses_explicit_legacy_generation(tmp_path: Path, writer: NativeWriter) -> None:
    from benchbox.tpcdi import TPCDI

    wrapper = TPCDI(scale_factor=3, output_dir=tmp_path / "bench")
    bind_datagen_backend(wrapper, "legacy", None)

    with pytest.raises(
        DatagenBackendError, match=rf"generated by benchbox-datagen only.*{LAST_RELEASE_WITH_PYTHON_TPCDI}"
    ):
        wrapper.generate_data()

    assert writer.calls == []


def test_the_result_names_the_provider_the_library_version_and_the_manifest_digest(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    generated = benchmark.generate_source_data()
    benchmark._staging_manifest = load_manifest(generated.manifest_path)
    benchmark._profile = profile_for("duckdb", "sql")
    benchmark.record_power_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1),
        measured_records(),
        outcome_with(()),
        validity_with(),
        staging_unchanged=True,
    )

    result = benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status="PASSED")

    assert result.data_generator_backend == "benchbox-datagen"
    assert result.data_generator_backend_version == benchbox_datagen.__version__
    assert result.manifest_hash == generated.manifest_hash
    assert result.data_generation_hash == generated.manifest_hash
    assert result.data_generation_version == staging.DATA_GENERATION_VERSION
    source = result.tpcdi["source"]
    assert source == {
        "provider": "benchbox-datagen",
        "library_version": benchbox_datagen.__version__,
        "report_sha256": source["report_sha256"],
        "staging_unchanged": True,
    }
    assert len(source["report_sha256"]) == 64


def test_the_run_lifecycle_generates_and_verifies_native_staging(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    config = BenchmarkConfig(name="tpcdi", display_name="TPC-DI", scale_factor=3, options={})

    assert _ensure_data_generated(benchmark, config) == (True, False)
    assert (
        phases.check_staging(benchmark.source_staging_dir, scale_factor=3)["source"]["provider"] == "benchbox-datagen"
    )
    assert len(writer.calls) == 1


def test_the_run_lifecycle_refuses_native_staging_at_another_scale(
    tmp_path: Path, writer: NativeWriter, no_java: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    config = BenchmarkConfig(name="tpcdi", display_name="TPC-DI", scale_factor=5, options={})
    monkeypatch.setattr(benchmark, "generate_data", lambda *args, **kwargs: benchmark.generate_source_data())

    with pytest.raises(phases.StagingScaleError, match="scale factor 3.*scale factor 5"):
        _ensure_data_generated(benchmark, config)
