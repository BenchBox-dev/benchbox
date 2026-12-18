from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from benchbox.core.tpcdi import phases
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.platform_profile import profile_for
from benchbox.core.tpcdi.sources import digen
from benchbox.utils.datagen_backend import get_default_datagen_backend
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_FRESHNESS
from benchbox.utils.datagen_manifest import load_manifest
from benchbox.utils.native_datagen import bind_datagen_backend
from benchbox.utils.run_deadline import RunTimeoutError, own_run_deadline
from tests.unit.core.tpcdi.test_digen_source import REPORT, fake_digen_output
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


class NativeWriter:
    def __init__(self, rate: str = "371851.01") -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.rate = rate
        self.__version__ = benchbox_datagen.__version__

    def write_source_files(
        self, benchmark: str, scale_factor: int, output_dir: str, threads: int | None = None
    ) -> list[Any]:
        self.calls.append((benchmark, scale_factor, output_dir, threads))
        out = fake_digen_output(["-sf", str(scale_factor), "-o", output_dir])
        (out / digen.REPORT_NAME).write_text(
            NATIVE_REPORT.format(sf=scale_factor, out=out, rate=self.rate, version=self.__version__)
        )
        return []


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> NativeWriter:
    fake = NativeWriter()
    monkeypatch.setattr(digen, "load_benchbox_datagen", lambda: fake)
    return fake


@pytest.fixture
def no_java(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "no-java-on-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("BENCHBOX_JAVA_HOME", raising=False)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the native backend must not look for or start Java")

    monkeypatch.setattr(digen, "find_supported_java", refuse)
    monkeypatch.setattr(digen, "run_child", refuse)


def read_manifest(result: digen.DigenResult) -> dict[str, Any]:
    return json.loads(result.manifest_path.read_text(encoding="utf-8"))


def test_a_default_run_generates_with_the_library_and_needs_no_java(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")

    result = benchmark.generate_digen_source_data()

    assert result.provider == "benchbox-datagen"
    assert result.library_version == benchbox_datagen.__version__
    assert writer.calls == [("tpcdi", 3, str(benchmark.digen_staging_dir.resolve()), None)]
    digen.verify_staging(result.output_dir)
    assert not result.licence_notice_shown


def test_a_native_generation_timeout_leaves_no_reusable_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: NativeWriter
) -> None:
    out = tmp_path / "staging"
    trusted_worker = tmp_path / "trusted_worker.py"
    trusted_worker.write_text(
        "from pathlib import Path\n"
        "from time import sleep\n"
        f"__version__ = {writer.__version__!r}\n"
        "def write_source_files(benchmark, scale, output, threads):\n"
        "    (Path(output) / 'Batch1').mkdir()\n"
        "    (Path(output) / 'Batch1' / 'partial').touch()\n"
        "    sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(writer, "__file__", str(trusted_worker), raising=False)
    (tmp_path / "benchbox_datagen.py").write_text("raise AssertionError('ambient import')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("BENCHBOX_JAVA_HOME", raising=False)

    with own_run_deadline(2), pytest.raises(RunTimeoutError, match="stopped benchbox-datagen"):
        digen.generate(3, out, backend="native")

    partial = out / "Batch1" / "partial"
    assert partial.is_file()
    assert not (out / digen.MANIFEST_FILENAME).exists()
    assert not writer.calls

    retry = digen.generate(3, out, backend="native")

    assert not retry.reused
    assert not partial.exists()
    assert digen.verify_staging(out)["manifest_hash"] == retry.manifest_hash


def test_native_report_cannot_claim_a_different_generator_version(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    result = digen.generate(3, tmp_path / "out", backend="native")
    report_path = result.output_dir / digen.REPORT_NAME
    report = report_path.read_text(encoding="utf-8")
    report_path.write_text(
        report.replace(f"Generator: benchbox-datagen {writer.__version__}", "Generator: benchbox-datagen 0.9.0"),
        encoding="utf-8",
    )

    with pytest.raises(digen.StagingTamperedError, match="does not match the native generator version"):
        digen.verify_staging(result.output_dir)


def test_the_native_manifest_names_the_library_and_omits_the_java_and_pdgf_fields(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    result = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench").generate_digen_source_data()

    manifest = read_manifest(result)
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert manifest["generator_backend_version"] == benchbox_datagen.__version__
    assert manifest["manifest_hash"] == result.manifest_hash
    assert manifest["source"] == {
        "provider": "benchbox-datagen",
        "data_generation_version": digen.DATA_GENERATION_VERSION,
        "row_counts": {"historical": 1000, "incremental_1": 20, "incremental_2": 30},
        "report_checksum_basis": "normalised",
        "library_version": benchbox_datagen.__version__,
        **registry_output_stamp("tpcdi", 3, benchbox_datagen.__version__),
    }
    assert set(result.as_record()) & {"java_major", "pdgf_version", "tools_sha256", "digen_version"} == set()
    assert result.as_record()["library_version"] == benchbox_datagen.__version__


def test_the_native_manifest_digest_is_stable_across_runs_and_directories(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    first = digen.generate(3, tmp_path / "one", backend="native")
    writer.rate = "1.5"
    second = digen.generate(3, tmp_path / "a-longer-directory-name", backend="native")

    assert first.manifest_hash == second.manifest_hash


def test_the_native_manifest_digest_changes_with_the_library_version(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    first = digen.generate(3, tmp_path / "one", backend="native")
    writer.__version__ = "9.9.9"
    second = digen.generate(3, tmp_path / "two", backend="native")

    assert first.manifest_hash != second.manifest_hash
    assert read_manifest(second)["source"]["library_version"] == "9.9.9"


def test_complete_native_staging_is_reused_across_releases_until_its_contract_cases_change(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    out = tmp_path / "out"
    first = digen.generate(3, out, backend="native")
    again = digen.generate(3, out, backend="native")
    assert again.reused is True
    assert again.manifest_hash == first.manifest_hash
    assert len(writer.calls) == 1

    writer.__version__ = "9.9.9"
    upgraded = digen.generate(3, out, backend="native")
    assert upgraded.reused is True
    assert upgraded.library_version == first.library_version
    assert len(writer.calls) == 1

    manifest = read_manifest(first)
    entries = manifest["source"][ENTRIES_FIELD][PURPOSE_FRESHNESS]
    entries[next(iter(entries))] = "0" * 64
    first.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    changed = digen.generate(3, out, backend="native")
    assert changed.reused is False
    assert len(writer.calls) == 2


def test_tampered_native_staging_is_refused(tmp_path: Path, writer: NativeWriter, no_java: None) -> None:
    out = tmp_path / "out"
    result = digen.generate(3, out, backend="native")
    (result.output_dir / "Batch2" / "DailyMarket.txt").write_text("row\n" * 21)

    with pytest.raises(digen.StagingTamperedError, match="changed Batch2/DailyMarket.txt"):
        digen.verify_staging(out)


def test_native_staging_rejects_a_conflicting_generator_version(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    result = digen.generate(3, tmp_path / "out", backend="native")
    manifest = read_manifest(result)
    manifest["generator_backend_version"] = "9.9.9"
    result.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(digen.StagingTamperedError, match="inconsistent native generator provenance"):
        digen.verify_staging(result.output_dir)

    regenerated = digen.generate(3, result.output_dir, backend="native")
    assert not regenerated.reused
    assert read_manifest(regenerated)["generator_backend_version"] == writer.__version__


def test_a_native_manifest_is_never_reused_by_the_explicit_legacy_backend(
    tmp_path: Path, writer: NativeWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    digen.generate(3, out, backend="native")
    assert digen._reusable_staging(out, 3) is None
    assert digen._reusable_staging(out, 3, native=True) is not None


def test_a_report_without_a_pdgf_line_is_accepted_only_for_the_library() -> None:
    text = NATIVE_REPORT.format(sf=3, out="/x", rate="1.0", version="0.2.0")
    assert digen.parse_report(text, require_pdgf=False).pdgf_version is None
    with pytest.raises(digen.DigenOutputError):
        digen.parse_report(text)
    assert digen.parse_report(REPORT.format(sf=3, out="/x", rate="1.0", space="")).pdgf_version is not None


def test_native_report_normalization_removes_only_the_known_generator_line() -> None:
    def report(version: str) -> str:
        return NATIVE_REPORT.format(sf=3, out="/x", rate="1.0", version=version)

    normalised = digen.normalise_report(report("0.3.0"))
    assert digen.normalise_report(report("0.2.0")) == normalised
    assert digen.normalise_report(report("0.3.0").replace("Batch1:", "Batch9:")) != normalised
    assert digen.normalise_report(report("0.3.0").replace("benchbox-datagen", "other-generator")) != normalised


def test_the_explicit_legacy_backend_still_needs_java(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "no-java-on-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.delenv("BENCHBOX_JAVA_HOME", raising=False)
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    bind_datagen_backend(benchmark, "legacy", None)

    with pytest.raises(digen.DigenJavaError, match="needs Java 8"):
        benchmark.generate_digen_source_data()


def test_the_result_names_the_provider_the_library_version_and_the_manifest_digest(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    generated = benchmark.generate_digen_source_data()
    benchmark._staging_manifest = load_manifest(generated.manifest_path)
    benchmark._profile = profile_for("duckdb")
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
    assert result.data_generation_version == digen.DATA_GENERATION_VERSION
    source = result.tpcdi["source"]
    assert source == {
        "provider": "benchbox-datagen",
        "library_version": benchbox_datagen.__version__,
        "report_sha256": source["report_sha256"],
        "staging_unchanged": True,
    }
    assert len(source["report_sha256"]) == 64


def test_the_result_of_explicit_legacy_staging_keeps_the_java_and_pdgf_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.core.tpcdi.test_digen_source import Child, patch_child, write_fake_java

    home = tmp_path / "jdk8"
    write_fake_java(home, "1.8.0_514")
    tools = tmp_path / "cache" / "tpcdi-tools" / "unpack" / "Tools"
    (tools / "PDGF").mkdir(parents=True)
    (tools / "DIGen.jar").write_bytes(b"jar")
    monkeypatch.setattr(digen, "resolve_tools_dir", lambda: tools)
    patch_child(monkeypatch, Child())
    monkeypatch.setenv("JAVA_HOME", str(home))
    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    bind_datagen_backend(benchmark, "legacy", None)
    generated = benchmark.generate_digen_source_data()
    benchmark._staging_manifest = load_manifest(generated.manifest_path)
    benchmark._profile = profile_for("duckdb")
    benchmark.record_power_phases(
        record(phases.INITIALIZATION_PHASE, 0, 1),
        measured_records(),
        outcome_with(()),
        validity_with(),
        staging_unchanged=True,
    )

    result = benchmark.create_enhanced_benchmark_result("DuckDB", [], validation_status="PASSED")

    assert generated.provider == "digen"
    assert result.data_generator_backend == "legacy"
    assert result.data_generator_backend_version is None
    source = result.tpcdi["source"]
    assert source["provider"] == "digen"
    assert source["java_major"] == 8
    assert source["pdgf_version"] == "PDGF v2.5_#1343_b4177"
    assert "library_version" not in source


def test_the_run_lifecycle_generates_and_verifies_native_staging(
    tmp_path: Path, writer: NativeWriter, no_java: None
) -> None:
    from benchbox.core.runner.runner import _ensure_data_generated
    from benchbox.core.schemas import BenchmarkConfig

    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    config = BenchmarkConfig(name="tpcdi", display_name="TPC-DI", scale_factor=3, options={})

    assert _ensure_data_generated(benchmark, config) == (True, False)
    assert phases.check_staging(benchmark.digen_staging_dir, scale_factor=3)["source"]["provider"] == "benchbox-datagen"
    assert len(writer.calls) == 1


def test_the_run_lifecycle_refuses_native_staging_at_another_scale(
    tmp_path: Path, writer: NativeWriter, no_java: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox.core.runner.runner import _ensure_data_generated
    from benchbox.core.schemas import BenchmarkConfig

    benchmark = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "bench")
    config = BenchmarkConfig(name="tpcdi", display_name="TPC-DI", scale_factor=5, options={})
    monkeypatch.setattr(benchmark, "generate_data", lambda *args, **kwargs: benchmark.generate_digen_source_data())

    with pytest.raises(phases.StagingScaleError, match="scale factor 3.*scale factor 5"):
        _ensure_data_generated(benchmark, config)
