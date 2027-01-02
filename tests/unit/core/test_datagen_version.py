from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_version import (
    DATA_GENERATION_VERSION,
    compute_base_constants_hash,
    compute_datagen_identity_hash,
    current_datagen_stamp,
    describe_datagen_staleness,
    generator_binary_digest,
    manifest_datagen_is_current,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_current_stamp_is_current() -> None:
    manifest = {"benchmark": "tpch", **current_datagen_stamp("tpch")}
    assert manifest_datagen_is_current(manifest, benchmark="tpch") is True
    assert describe_datagen_staleness(manifest, benchmark="tpch") is None


def test_missing_stamp_is_stale() -> None:
    manifest = {"benchmark": "tpch", "scale_factor": 1.0}
    assert manifest_datagen_is_current(manifest, benchmark="tpch") is False
    reason = describe_datagen_staleness(manifest, benchmark="tpch")
    assert reason is not None and "predates version stamping" in reason


def test_changed_base_constants_hash_is_stale() -> None:
    manifest = {"benchmark": "tpch", **current_datagen_stamp("tpch")}
    manifest["base_constants_hash"] = "0" * 64
    assert manifest_datagen_is_current(manifest, benchmark="tpch") is False
    reason = describe_datagen_staleness(manifest, benchmark="tpch")
    assert reason is not None and "base constants changed" in reason


def test_base_constants_hash_is_stable() -> None:
    assert compute_base_constants_hash("tpch") == compute_base_constants_hash("tpch")


def test_base_constants_hash_fingerprints_spec_files() -> None:
    assert compute_base_constants_hash("tpch") != compute_base_constants_hash("tsbs_devops")


def test_base_constants_hash_tracks_spec_contents_but_not_checkout_line_endings(tmp_path, monkeypatch) -> None:
    import benchbox.utils.datagen_version as datagen_version

    specs = tmp_path / "generator_specs.yaml"
    specs.write_bytes(b"base_row_counts:\n  lineitem: 1\n")
    monkeypatch.setitem(datagen_version._BENCHMARK_SPECS_FILES, "probe", (str(specs),))
    before = compute_base_constants_hash("probe")
    specs.write_bytes(b"base_row_counts:\r\n  lineitem: 1\r\n")
    assert compute_base_constants_hash("probe") == before
    specs.write_bytes(b"base_row_counts:\r\n  lineitem: 2\r\n")
    assert compute_base_constants_hash("probe") != before


def test_manifest_writer_stamps_version(tmp_path: Path) -> None:
    from benchbox.utils.datagen_manifest import DataGenerationManifest as DatagenManifest

    manifest = DatagenManifest(output_dir=tmp_path, benchmark="tpch", scale_factor=1.0)
    stamped = manifest.to_dict()
    assert stamped["data_generation_version"] == DATA_GENERATION_VERSION
    assert stamped["base_constants_hash"] == compute_base_constants_hash("tpch")
    assert manifest_datagen_is_current(stamped, benchmark="tpch") is True


def test_stale_manifest_fails_reuse_validation(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _validate_manifest_if_present

    data_file = tmp_path / "customer.tbl"
    data_file.write_text("1|a\n")
    manifest = {
        "benchmark": "tpch",
        "scale_factor": 1.0,
        "tables": {"customer": {"formats": {"tbl": [{"path": "customer.tbl"}]}}},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))

    class _Benchmark:
        output_dir = tmp_path
        tables = None

    class _Config:
        scale_factor = 1.0
        options = {}

    valid, _data, presence = _validate_manifest_if_present(_Benchmark(), _Config())
    assert presence == "present"
    assert valid is False


def test_result_carries_verified_data_generation_version(tmp_path) -> None:
    import json

    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.core.results.schema import build_result_payload
    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "Test Benchmark", **current_datagen_stamp("Test Benchmark")})
    )

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(make_benchmark_results(), _Benchmark())
    assert result.data_generation_version == DATA_GENERATION_VERSION
    payload = build_result_payload(result)
    assert payload["benchmark"]["data_generation_version"] == DATA_GENERATION_VERSION
    assert reconstruct_benchmark_results(payload).data_generation_version == DATA_GENERATION_VERSION


def test_result_leaves_version_unset_without_verified_manifest(tmp_path) -> None:
    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    class _Benchmark:
        output_dir = tmp_path

    assert _attach_datagen_version(make_benchmark_results(), _Benchmark()).data_generation_version is None
    assert _attach_datagen_version(make_benchmark_results()).data_generation_version is None


def test_result_rejects_manifest_for_another_benchmark(tmp_path) -> None:
    import json

    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "tpch", "scale_factor": 1.0, **current_datagen_stamp("tpch")})
    )

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(make_benchmark_results(), _Benchmark())
    assert result.data_generation_version is None


def test_result_accepts_shared_data_alias_manifest(tmp_path) -> None:
    import json

    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(json.dumps({"benchmark": "tpch", **current_datagen_stamp("tpch")}))

    class _Benchmark:
        output_dir = tmp_path

        def get_data_source_benchmark(self) -> str:
            return "tpch"

    result = _attach_datagen_version(make_benchmark_results(benchmark_name="Read Primitives"), _Benchmark())
    assert result.data_generation_version == DATA_GENERATION_VERSION
    assert result.data_generation_hash == compute_base_constants_hash("tpch")


def test_result_carries_generation_hash_round_trip(tmp_path) -> None:
    import json

    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.core.results.schema import build_result_payload
    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "Test Benchmark", **current_datagen_stamp("Test Benchmark")})
    )

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(make_benchmark_results(), _Benchmark())
    assert result.data_generation_hash == compute_base_constants_hash("Test Benchmark")
    payload = build_result_payload(result)
    assert payload["benchmark"]["data_generation_hash"] == compute_base_constants_hash("Test Benchmark")
    assert reconstruct_benchmark_results(payload).data_generation_hash == compute_base_constants_hash("Test Benchmark")


def test_tpcds_direct_manifest_writer_stamps_version(tmp_path: Path) -> None:
    import json

    from benchbox.core.tpcds.generator.filesystem import FileArtifactMixin

    class _Writer(FileArtifactMixin):
        def __init__(self) -> None:
            self.scale_factor = 0.01
            self.parallel = 1
            self._manifest_entries: dict = {}

        def should_use_compression(self) -> bool:
            return False

    data_file = tmp_path / "store_sales.dat"
    data_file.write_bytes(b"1|2|3\n")
    _Writer()._write_manifest(tmp_path, {"store_sales": [data_file]})
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text())
    assert manifest_datagen_is_current(manifest, benchmark="tpcds") is True


def test_ssb_direct_manifest_writer_stamps_version(tmp_path: Path) -> None:
    import json

    from benchbox.core.ssb.generator import SSBDataGenerator

    data_file = tmp_path / "customer.tbl"
    data_file.write_bytes(b"1|Alice\n")
    SSBDataGenerator(scale_factor=0.01, output_dir=tmp_path)._write_manifest(tmp_path, {"customer": data_file})
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text())
    assert manifest_datagen_is_current(manifest, benchmark="ssb") is True


def test_scan_rebuilt_manifest_carries_no_stamp(tmp_path: Path) -> None:
    import json

    from benchbox.utils.data_validation import BenchmarkDataValidator

    (tmp_path / "customer.tbl").write_bytes(b"1|a\n")
    BenchmarkDataValidator(benchmark_name="tpch", scale_factor=1.0)._write_manifest_from_scan(tmp_path)
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text())
    assert "data_generation_version" not in manifest
    assert "base_constants_hash" not in manifest
    assert manifest_datagen_is_current(manifest, benchmark="tpch") is False


def test_stale_stamp_fails_directory_validation(tmp_path: Path) -> None:
    import json

    from benchbox.utils.data_validation import BenchmarkDataValidator

    (tmp_path / "customer.tbl").write_bytes(b"1|a\n")
    manifest = {
        "benchmark": "ssb",
        "scale_factor": 1.0,
        "data_generation_version": DATA_GENERATION_VERSION - 1,
        "base_constants_hash": "0" * 64,
        "tables": {},
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))
    result = BenchmarkDataValidator(benchmark_name="ssb", scale_factor=1.0).validate_data_directory(tmp_path)
    assert result.valid is False
    assert any("stale" in issue for issue in result.issues)


def test_skew_fingerprint_covers_both_specs() -> None:
    assert compute_base_constants_hash("tpch_skew") != compute_base_constants_hash("tpch")
    stamp = current_datagen_stamp("tpch_skew")
    assert manifest_datagen_is_current(dict(stamp), benchmark="tpch_skew") is True


def test_skew_configuration_changes_data_generation_comparison_identity() -> None:
    from benchbox.core.results.exporter import ResultExporter
    from benchbox.core.tpch_skew.skew_config import AttributeSkewConfig, SkewConfiguration

    original = SkewConfiguration(seed=7, attribute_skew=AttributeSkewConfig(part_brand_skew=0.5))
    changed = SkewConfiguration(seed=7, attribute_skew=AttributeSkewConfig(part_brand_skew=0.9))
    original_hash = compute_datagen_identity_hash("tpch_skew", original.datagen_identity())
    changed_hash = compute_datagen_identity_hash("tpch_skew", changed.datagen_identity())
    assert original_hash != changed_hash

    def _result(identity_hash: str) -> dict:
        return {
            "benchmark": {
                "data_generation_version": DATA_GENERATION_VERSION,
                "data_generation_hash": identity_hash,
            }
        }

    comparison = ResultExporter._check_generation_compatibility(_result(original_hash), _result(changed_hash))
    assert comparison["status"] == "incompatible"
    assert comparison["compatible"] is False


def test_skew_manifest_identity_reaches_result_provenance(tmp_path: Path) -> None:
    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.core.results.schema import build_result_payload
    from benchbox.core.runner.runner import _attach_datagen_version
    from benchbox.core.tpch_skew.generator import TPCHSkewDataGenerator
    from benchbox.core.tpch_skew.skew_config import AttributeSkewConfig, SkewConfiguration
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    config = SkewConfiguration(seed=7, attribute_skew=AttributeSkewConfig(part_brand_skew=0.9))
    generator = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, skew_config=config)
    table_path = tmp_path / "customer.tbl"
    table_path.write_text("1|x|\n", encoding="utf-8")
    generator._write_manifest({"customer": table_path})
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(
        make_benchmark_results(benchmark_name="TPC-H Skew", scale_factor=0.01),
        _Benchmark(),
    )
    assert result.data_generation_hash == manifest["data_generation_identity_hash"]
    payload = build_result_payload(result)
    assert payload["benchmark"]["data_generation_hash"] == manifest["data_generation_identity_hash"]
    assert reconstruct_benchmark_results(payload).data_generation_hash == manifest["data_generation_identity_hash"]


def test_adapter_reused_database_flag() -> None:
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _adapter_reused_database

    assert _adapter_reused_database(None) is False
    assert _adapter_reused_database(SimpleNamespace()) is False
    assert _adapter_reused_database(SimpleNamespace(database_was_reused=False)) is False
    assert _adapter_reused_database(SimpleNamespace(database_was_reused=True)) is True


def test_attach_leaves_provenance_unset_without_dataset_identity(tmp_path: Path) -> None:
    import json

    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "Test Benchmark", **current_datagen_stamp("Test Benchmark")})
    )

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(make_benchmark_results(), _Benchmark(), dataset_identity_established=False)
    assert result.data_generation_version is None
    assert result.data_generation_hash is None


def test_compare_flags_generation_mismatch() -> None:
    from benchbox.core.results.exporter import ResultExporter

    def _data(version: int | None, hash_value: str | None) -> dict:
        benchmark: dict = {"name": "tpch", "scale_factor": 1.0}
        if version is not None:
            benchmark["data_generation_version"] = version
        if hash_value is not None:
            benchmark["data_generation_hash"] = hash_value
        return {"benchmark": benchmark}

    same = ResultExporter._check_generation_compatibility(
        _data(DATA_GENERATION_VERSION, "a" * 64), _data(DATA_GENERATION_VERSION, "a" * 64)
    )
    assert same["status"] == "compatible"
    assert same["compatible"] is True
    assert same["warning"] is None

    mismatch = ResultExporter._check_generation_compatibility(
        _data(DATA_GENERATION_VERSION, "a" * 64), _data(DATA_GENERATION_VERSION + 1, "b" * 64)
    )
    assert mismatch["status"] == "incompatible"
    assert mismatch["compatible"] is False
    assert mismatch["warning"] is not None and "different data generations" in mismatch["warning"]

    evolved_specs = ResultExporter._check_generation_compatibility(
        _data(DATA_GENERATION_VERSION, "a" * 64), _data(DATA_GENERATION_VERSION, "b" * 64)
    )
    assert evolved_specs["status"] == "incompatible"
    assert evolved_specs["compatible"] is False
    assert evolved_specs["warning"] is not None and "fingerprints differ" in evolved_specs["warning"]

    legacy = ResultExporter._check_generation_compatibility(_data(None, None), _data(DATA_GENERATION_VERSION, "a" * 64))
    assert legacy["status"] == "unknown"
    assert legacy["compatible"] is None
    assert legacy["warning"] is not None and "predate" in legacy["warning"]

    missing_hash = ResultExporter._check_generation_compatibility(
        _data(DATA_GENERATION_VERSION, None), _data(DATA_GENERATION_VERSION, "a" * 64)
    )
    assert missing_hash["status"] == "unknown"
    assert missing_hash["compatible"] is None


def test_generation_warning_travels_with_saved_artifacts() -> None:
    from benchbox.cli.commands.compare import (
        _format_html_comparison,
        _format_markdown_comparison,
        _format_text_comparison,
    )

    comparison = {
        "baseline_file": "b.json",
        "current_file": "c.json",
        "generation_compatibility": {"status": "incompatible", "compatible": False, "warning": "dataset differences"},
    }

    class _Result:
        benchmark_name = "tpch"
        platform = "duckdb"
        scale_factor = 1.0

    assert "dataset differences" in _format_text_comparison(comparison, _Result(), _Result(), False)
    assert "dataset differences" in _format_markdown_comparison(comparison, _Result(), _Result(), False)
    assert "dataset differences" in _format_html_comparison(comparison, _Result(), _Result())

    clean = dict(comparison, generation_compatibility={"status": "compatible", "compatible": True, "warning": None})
    assert "DATA GENERATION" not in _format_text_comparison(clean, _Result(), _Result(), False)


DEFECTIVE_DBGEN_SHA256 = (
    "1ef8282179910b38e517a9393ad8ab0df9f2b6575bbcab6455b38a6617475bc1",
    "1077578cf4d2bf6754f458d26a7ac95759e3ef1bb02e05d33d0ce17bc2fd8e06",
    "7f90ccc6fa0313067830b3f04318259a4c2ec182ded55143bbcec4791fdb7fc2",
    "e08b12a356314a3b305e583c6d4c5621423ec9df5d2ebea4267df3203ed5367a",
)


class _Compiler:
    def __init__(self, paths: dict[str, Path | None]) -> None:
        self.paths = paths

    def get_binary_path(self, binary_name: str) -> Path | None:
        return self.paths.get(binary_name)


@pytest.fixture
def generator_binaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dbgen = tmp_path / "dbgen"
    dsdgen = tmp_path / "dsdgen"
    dbgen.write_bytes(b"dbgen-one")
    dsdgen.write_bytes(b"dsdgen-one")
    paths: dict[str, Path | None] = {"dbgen": dbgen, "dsdgen": dsdgen}
    monkeypatch.setattr("benchbox.utils.tpc_compilation.get_tpc_compiler", lambda **_kwargs: _Compiler(paths))
    return paths


@pytest.mark.parametrize(
    ("name", "binary_name"),
    [
        ("tpch", "dbgen"),
        ("tpchavoc", "dbgen"),
        ("tpch_skew", "dbgen"),
        ("read_primitives", "dbgen"),
        ("write_primitives", "dbgen"),
        ("transaction_primitives", "dbgen"),
        ("datavault", "dbgen"),
        ("tpcds", "dsdgen"),
        ("TPCH", "dbgen"),
    ],
)
def test_stamp_records_the_generator_binary(generator_binaries, name: str, binary_name: str) -> None:
    import hashlib

    expected = hashlib.sha256(generator_binaries[binary_name].read_bytes()).hexdigest()
    assert generator_binary_digest(name) == expected
    assert current_datagen_stamp(name)["generator_binary_sha256"] == expected


@pytest.mark.parametrize("name", ["ssb", "clickbench", "tpcdi", "tsbs_devops", "Test Benchmark", None])
def test_other_benchmarks_record_no_generator_binary(generator_binaries, name: str | None) -> None:
    assert generator_binary_digest(name) is None
    assert "generator_binary_sha256" not in current_datagen_stamp(name)


@pytest.mark.parametrize("name", ["tpch", "tpch_skew", "datavault", "write_primitives", "tpcds", "tpcds_obt"])
def test_freshly_stamped_data_is_current(generator_binaries, name: str) -> None:
    manifest = {"benchmark": name, **current_datagen_stamp(name)}
    assert manifest_datagen_is_current(manifest, benchmark=name) is True
    assert describe_datagen_staleness(manifest, benchmark=name) is None


@pytest.mark.parametrize("name", ["tpch", "tpchavoc", "tpch_skew", "datavault", "read_primitives"])
@pytest.mark.parametrize("digest", DEFECTIVE_DBGEN_SHA256)
def test_data_written_by_a_defective_dbgen_is_stale(generator_binaries, name: str, digest: str) -> None:
    manifest = {"benchmark": name, **current_datagen_stamp(name), "generator_binary_sha256": digest}
    assert manifest_datagen_is_current(manifest, benchmark=name) is False
    assert "known-defective dbgen" in (describe_datagen_staleness(manifest, benchmark=name) or "")


@pytest.mark.parametrize("name", ["tpch", "tpch_skew", "datavault", "tpcds"])
def test_stamp_without_generator_record_is_stale(generator_binaries, name: str) -> None:
    manifest = {"benchmark": name, **current_datagen_stamp(name)}
    del manifest["generator_binary_sha256"]
    assert manifest_datagen_is_current(manifest, benchmark=name) is False
    reason = describe_datagen_staleness(manifest, benchmark=name)
    assert reason is not None and "does not record which" in reason


def test_stamp_without_generator_record_stays_current_for_other_benchmarks(generator_binaries) -> None:
    manifest = {"benchmark": "ssb", **current_datagen_stamp("ssb")}
    assert manifest_datagen_is_current(manifest, benchmark="ssb") is True


def test_data_from_another_good_binary_stays_current(generator_binaries) -> None:
    manifest = {"benchmark": "tpch", **current_datagen_stamp("tpch")}
    generator_binaries["dbgen"].write_bytes(b"a different but correct dbgen build")
    assert manifest_datagen_is_current(manifest, benchmark="tpch") is True


def test_generator_binary_does_not_change_the_comparison_hash(generator_binaries) -> None:
    before = compute_base_constants_hash("tpch")
    generator_binaries["dbgen"].write_bytes(b"a different dbgen build")
    assert compute_base_constants_hash("tpch") == before
    assert compute_datagen_identity_hash("tpch_skew", {"seed": 1}) == compute_datagen_identity_hash(
        "tpch_skew", {"seed": 1}
    )


def test_unresolvable_generator_leaves_mapped_stamp_unproven(generator_binaries) -> None:
    generator_binaries["dbgen"] = None
    stamp = current_datagen_stamp("tpch")
    assert "generator_binary_sha256" not in stamp
    assert manifest_datagen_is_current({"benchmark": "tpch", **stamp}, benchmark="tpch") is False


def test_shipped_generator_binaries_are_not_marked_defective() -> None:
    from benchbox.utils.datagen_version import _DEFECTIVE_GENERATOR_BINARIES

    manifest = json.loads((Path(__file__).resolve().parents[3] / "benchbox/_binaries/SHA256MANIFEST.json").read_text())
    shipped = set(manifest["files"].values())
    assert shipped.isdisjoint(_DEFECTIVE_GENERATOR_BINARIES["dbgen"])


def test_binary_defect_forces_regeneration_on_reuse_check(generator_binaries, tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig

    (tmp_path / "customer.tbl").write_bytes(b"1|a\n")

    def _write(**extra: object) -> None:
        manifest = {
            "benchmark": "tpch",
            "scale_factor": 1.0,
            "tables": {"customer": {"formats": {"tbl": [{"path": "customer.tbl", "size_bytes": 4}]}}},
            **current_datagen_stamp("tpch"),
            **extra,
        }
        (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))

    class _Benchmark:
        output_dir = tmp_path
        tables = None

    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={})

    _write()
    assert _validate_manifest_if_present(_Benchmark(), config)[::2] == (True, "present")

    _write(generator_binary_sha256=DEFECTIVE_DBGEN_SHA256[1])
    assert _validate_manifest_if_present(_Benchmark(), config)[::2] == (False, "present")


def test_tpcdi_result_records_generation_seed_from_manifest(tmp_path) -> None:
    import json

    from benchbox.core.results.loader import reconstruct_benchmark_results
    from benchbox.core.results.schema import build_result_payload
    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "tpcdi", "seed": 42, **current_datagen_stamp("tpcdi")})
    )

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(make_benchmark_results(benchmark_id="tpcdi", benchmark_name="tpcdi"), _Benchmark())
    assert result.data_generation_seed == 42
    payload = build_result_payload(result)
    assert payload["benchmark"]["data_generation_seed"] == 42
    assert reconstruct_benchmark_results(payload).data_generation_seed == 42


def test_result_without_generation_seed_omits_the_field(tmp_path) -> None:
    import json

    from benchbox.core.results.schema import build_result_payload
    from benchbox.core.runner.runner import _attach_datagen_version
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    (tmp_path / "_datagen_manifest.json").write_text(
        json.dumps({"benchmark": "Test Benchmark", "seed": 7, **current_datagen_stamp("Test Benchmark")})
    )

    class _Benchmark:
        output_dir = tmp_path

    result = _attach_datagen_version(make_benchmark_results(), _Benchmark())
    assert result.data_generation_seed is None
    assert "data_generation_seed" not in build_result_payload(result)["benchmark"]


def test_per_benchmark_version_bump_isolates_staleness(monkeypatch: pytest.MonkeyPatch) -> None:
    import benchbox.utils.datagen_version as datagen_version

    assert DATA_GENERATION_VERSION == 1
    tpch_before = compute_base_constants_hash("tpch")
    ssb_before = compute_base_constants_hash("ssb")
    old_ssb_manifest = {"benchmark": "ssb", **current_datagen_stamp("ssb")}
    old_tpch_manifest = {"benchmark": "tpch", **current_datagen_stamp("tpch")}

    monkeypatch.setitem(datagen_version.BENCHMARK_DATAGEN_VERSIONS, "ssb", 2)

    assert compute_base_constants_hash("tpch") == tpch_before
    assert compute_base_constants_hash("ssb") != ssb_before
    assert manifest_datagen_is_current(old_tpch_manifest, benchmark="tpch") is True
    assert manifest_datagen_is_current(old_ssb_manifest, benchmark="ssb") is False
    reason = describe_datagen_staleness(old_ssb_manifest, benchmark="ssb")
    assert reason is not None and "datagen version" in reason

    new_ssb_manifest = {"benchmark": "ssb", **current_datagen_stamp("ssb")}
    assert new_ssb_manifest["benchmark_datagen_version"] == 2
    assert manifest_datagen_is_current(new_ssb_manifest, benchmark="ssb") is True


def test_manifest_emits_optional_backend_fields_without_breaking_legacy(tmp_path: Path) -> None:
    from benchbox.utils.datagen_manifest import DataGenerationManifest

    legacy_manifest = DataGenerationManifest(output_dir=tmp_path, benchmark="h2odb", scale_factor=1.0).to_dict()
    assert "generator_backend" not in legacy_manifest
    assert "generator_backend_version" not in legacy_manifest
    assert "data_generation_identity_hash" not in legacy_manifest
    assert manifest_datagen_is_current(legacy_manifest, benchmark="h2odb") is True
    assert manifest_datagen_is_current(legacy_manifest, benchmark="h2odb", expected_backend="legacy") is True

    h2odb_stamp = registry_output_stamp("h2odb", 0.01, "vec-1.0")
    native_manifest = DataGenerationManifest(
        output_dir=tmp_path,
        benchmark="h2odb",
        scale_factor=0.01,
        generator_backend="native",
        generator_backend_version="vec-1.0",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
        formats=["parquet"],
        extra_metadata=h2odb_stamp,
    ).to_dict()
    assert native_manifest["generator_backend"] == "native"
    assert native_manifest["generator_backend_version"] == "vec-1.0"
    assert native_manifest["parquet_writer"] == "benchbox-pyarrow-streaming-v3"
    assert native_manifest["parquet_row_group_size"] == 122880
    assert native_manifest["data_generation_identity_hash"] == compute_datagen_identity_hash(
        "h2odb",
        backend="native",
        backend_version="vec-1.0",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
        scale_factor=0.01,
        output_stamp=h2odb_stamp,
    )
    assert manifest_datagen_is_current(native_manifest, benchmark="h2odb", expected_backend="native") is True
    assert manifest_datagen_is_current(native_manifest, benchmark="h2odb", expected_backend="legacy") is False

    from benchbox.utils.datagen_version import resolve_manifest_datagen_hash

    legacy_tpch = DataGenerationManifest(
        output_dir=tmp_path, benchmark="tpch", scale_factor=0.1, formats=["tbl"]
    ).to_dict()
    native_tpch = DataGenerationManifest(
        output_dir=tmp_path,
        benchmark="tpch",
        scale_factor=0.1,
        formats=["tbl"],
        generator_backend="native",
        generator_backend_version="0.1.0",
    ).to_dict()
    assert "data_generation_identity_hash" not in native_tpch
    assert resolve_manifest_datagen_hash(native_tpch) == resolve_manifest_datagen_hash(legacy_tpch)
    assert resolve_manifest_datagen_hash(native_tpch) == compute_base_constants_hash("tpch")

    legacy_tpch_parquet = DataGenerationManifest(
        output_dir=tmp_path,
        benchmark="tpch",
        scale_factor=0.1,
        formats=["tbl", "parquet"],
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
    ).to_dict()
    native_tpch_parquet = DataGenerationManifest(
        output_dir=tmp_path,
        benchmark="tpch",
        scale_factor=0.1,
        formats=["tbl", "parquet"],
        generator_backend="native",
        generator_backend_version="0.1.0",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
    ).to_dict()
    assert resolve_manifest_datagen_hash(native_tpch_parquet, table_format="parquet") == resolve_manifest_datagen_hash(
        legacy_tpch_parquet, table_format="parquet"
    )
    assert resolve_manifest_datagen_hash(native_tpch_parquet, table_format="parquet") != compute_base_constants_hash(
        "tpch"
    )
    assert resolve_manifest_datagen_hash(native_tpch_parquet) == compute_base_constants_hash("tpch")
    assert resolve_manifest_datagen_hash(legacy_tpch_parquet) == compute_base_constants_hash("tpch")
    assert manifest_datagen_is_current(native_tpch_parquet, benchmark="tpch", expected_backend="legacy") is True
    assert manifest_datagen_is_current(native_tpch_parquet, benchmark="tpch", expected_backend="native") is True


def test_identity_hash_collapses_byte_identical_tpc_and_separates_parquet_or_synthetic() -> None:
    assert compute_datagen_identity_hash("tpch", backend="legacy", scale_factor=1.0) == compute_datagen_identity_hash(
        "tpch",
        backend="native",
        backend_version="0.1.0",
        scale_factor=1.0,
    )
    assert compute_datagen_identity_hash(
        "tpcds",
        backend="legacy",
        scale_factor=1.0,
    ) == compute_datagen_identity_hash(
        "tpcds",
        backend="native",
        backend_version="0.1.0",
        scale_factor=1.0,
    )
    assert compute_datagen_identity_hash("tpch", backend="legacy", scale_factor=0.015) != compute_datagen_identity_hash(
        "tpch",
        backend="native",
        backend_version="0.1.0",
        scale_factor=0.015,
    )

    assert compute_datagen_identity_hash(
        "tpch",
        backend="legacy",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
        scale_factor=1.0,
    ) == compute_datagen_identity_hash(
        "tpch",
        backend="native",
        backend_version="0.1.0",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
        scale_factor=1.0,
    )

    assert compute_datagen_identity_hash(
        "tpch",
        backend="legacy",
        scale_factor=1.0,
    ) != compute_datagen_identity_hash(
        "tpch",
        backend="native",
        backend_version="5.0.0",
        scale_factor=1.0,
    )

    assert compute_datagen_identity_hash(
        "tpch",
        backend="legacy",
        scale_factor=100.0,
    ) != compute_datagen_identity_hash(
        "tpch",
        backend="native",
        backend_version="0.1.0",
        scale_factor=100.0,
    )

    assert compute_datagen_identity_hash(
        "tpchavoc",
        backend="legacy",
        scale_factor=100.0,
    ) != compute_datagen_identity_hash(
        "tpchavoc",
        backend="native",
        backend_version="0.1.0",
        scale_factor=100.0,
    )

    assert compute_datagen_identity_hash(
        "tpcds",
        backend="legacy",
        scale_factor=0.1,
    ) == compute_datagen_identity_hash(
        "tpcds",
        backend="native",
        backend_version="0.1.0",
        scale_factor=0.1,
    )
    assert compute_datagen_identity_hash(
        "tpcds",
        backend="legacy",
        scale_factor=100.0,
    ) != compute_datagen_identity_hash(
        "tpcds",
        backend="native",
        backend_version="0.1.0",
        scale_factor=100.0,
    )

    assert compute_datagen_identity_hash(
        "tpch",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=122880,
    ) != compute_datagen_identity_hash(
        "tpch",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        parquet_row_group_size=128 * 1024 * 1024,
    )

    assert compute_datagen_identity_hash(
        "tpch",
        backend="legacy",
        parquet_writer="benchbox-pyarrow-streaming-v3",
        scale_factor=1.0,
    ) != compute_datagen_identity_hash(
        "tpch",
        backend="native",
        backend_version="0.1.0",
        parquet_writer="benchbox-datagen-0",
        scale_factor=1.0,
    )

    assert compute_datagen_identity_hash("h2odb", backend="legacy") != compute_datagen_identity_hash(
        "h2odb",
        backend="native",
        backend_version="vec-1.0",
    )


def test_backend_reuse_safety_and_native_tpc_manifest_provenance(tmp_path: Path) -> None:
    from benchbox.core.runner.runner import _attach_datagen_version, _validate_manifest_if_present
    from benchbox.core.schemas import BenchmarkConfig
    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    native_tpc_stamp = current_datagen_stamp("tpch", backend="native", backend_version="0.1.0")
    assert "generator_binary_sha256" not in native_tpc_stamp
    native_tpc_manifest = {"benchmark": "tpch", "scale_factor": 0.1, "formats": ["tbl"], **native_tpc_stamp}
    assert manifest_datagen_is_current(native_tpc_manifest, benchmark="tpch", expected_backend="native") is True
    assert manifest_datagen_is_current(native_tpc_manifest, benchmark="tpch", expected_backend="legacy") is True
    assert manifest_datagen_is_current(native_tpc_manifest, benchmark="tpch") is True

    native_tpc_parquet = {
        "benchmark": "tpch",
        "scale_factor": 0.1,
        "formats": ["parquet"],
        "parquet_writer": "benchbox-datagen-0",
        **native_tpc_stamp,
        **registry_output_stamp("tpch", 0.1, None),
    }
    assert manifest_datagen_is_current(native_tpc_parquet, benchmark="tpch") is False
    assert manifest_datagen_is_current(native_tpc_parquet, benchmark="tpch", expected_backend="legacy") is False
    assert manifest_datagen_is_current(native_tpc_parquet, benchmark="tpch", expected_backend="native") is True

    unverified_version_tpc = {
        "benchmark": "tpch",
        "scale_factor": 0.1,
        "formats": ["tbl"],
        **current_datagen_stamp("tpch", backend="native", backend_version="5.0.0"),
    }
    assert manifest_datagen_is_current(unverified_version_tpc, benchmark="tpch", expected_backend="legacy") is False
    assert manifest_datagen_is_current(unverified_version_tpc, benchmark="tpch") is False

    missing_version = dict(native_tpc_manifest)
    missing_version.pop("generator_backend_version")
    assert manifest_datagen_is_current(missing_version, benchmark="tpch") is False

    h2o_file = tmp_path / "trips.tbl"
    h2o_file.write_bytes(b"1|2\n")
    h2o_manifest = {
        "benchmark": "h2odb",
        "scale_factor": 1.0,
        "formats": ["tbl"],
        "tables": {"trips": {"formats": {"tbl": [{"path": "trips.tbl", "size_bytes": 4}]}}},
        **current_datagen_stamp("h2odb"),
    }
    h2o_manifest["scale_factor"] = 0.01
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(h2o_manifest))

    class _Benchmark:
        output_dir = tmp_path
        tables = None

    cfg_default = BenchmarkConfig(name="h2odb", display_name="H2ODB", scale_factor=0.01, options={})
    cfg_legacy = BenchmarkConfig(
        name="h2odb", display_name="H2ODB", scale_factor=0.01, options={"datagen_backend": "legacy"}
    )
    cfg_native = BenchmarkConfig(
        name="h2odb", display_name="H2ODB", scale_factor=0.01, options={"datagen_backend": "native"}
    )
    assert _validate_manifest_if_present(_Benchmark(), cfg_default)[::2] == (True, "present")
    assert _validate_manifest_if_present(_Benchmark(), cfg_legacy)[::2] == (True, "present")
    assert _validate_manifest_if_present(_Benchmark(), cfg_native)[::2] == (False, "present")

    h2o_stamp = registry_output_stamp("h2odb", 0.01, "vec-1.0")
    native_h2o_manifest = {
        "benchmark": "h2odb",
        "scale_factor": 0.01,
        "formats": ["parquet"],
        "tables": {"trips": {"formats": {"tbl": [{"path": "trips.tbl", "size_bytes": 4}]}}},
        "generator_backend": "native",
        "generator_backend_version": "vec-1.0",
        "data_generation_identity_hash": compute_datagen_identity_hash(
            "h2odb",
            backend="native",
            backend_version="vec-1.0",
            scale_factor=0.01,
            output_stamp=h2o_stamp,
        ),
        **current_datagen_stamp("h2odb", backend="native", backend_version="vec-1.0"),
        **h2o_stamp,
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(native_h2o_manifest))
    assert _validate_manifest_if_present(_Benchmark(), cfg_default)[::2] == (False, "present")
    assert _validate_manifest_if_present(_Benchmark(), cfg_legacy)[::2] == (False, "present")
    assert _validate_manifest_if_present(_Benchmark(), cfg_native)[::2] == (True, "present")

    result_native = _attach_datagen_version(
        make_benchmark_results(benchmark_id="h2odb", benchmark_name="h2odb", scale_factor=0.01),
        _Benchmark(),
        config=cfg_native,
    )
    assert result_native.data_generation_hash == native_h2o_manifest["data_generation_identity_hash"]

    result_legacy = _attach_datagen_version(
        make_benchmark_results(benchmark_id="h2odb", benchmark_name="h2odb", scale_factor=0.01),
        _Benchmark(),
        config=cfg_legacy,
    )
    assert result_legacy.data_generation_hash is None
    assert result_legacy.data_generation_version is None

    tpch_dir = tmp_path / "tpch_legacy_cache"
    tpch_dir.mkdir()
    (tpch_dir / "customer.tbl").write_bytes(b"1|a\n")
    legacy_tpch_manifest = {
        "benchmark": "tpch",
        "scale_factor": 0.1,
        "formats": ["tbl"],
        "tables": {"customer": {"formats": {"tbl": [{"path": "customer.tbl", "size_bytes": 4}]}}},
        **current_datagen_stamp("tpch"),
    }
    (tpch_dir / "_datagen_manifest.json").write_text(json.dumps(legacy_tpch_manifest))

    class _TpchBenchmark:
        output_dir = tpch_dir
        tables = None

    cfg_tpch_native_verified = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.1,
        options={"datagen_backend": "native"},
    )
    assert _validate_manifest_if_present(_TpchBenchmark(), cfg_tpch_native_verified)[::2] == (True, "present")
    tpch_result = _attach_datagen_version(
        make_benchmark_results(benchmark_id="tpch", benchmark_name="tpch", scale_factor=0.1),
        _TpchBenchmark(),
        config=cfg_tpch_native_verified,
    )
    assert tpch_result.data_generation_hash == compute_base_constants_hash("tpch")


def _parquet_manifest(parquet_writer: str) -> dict:
    return {
        "benchmark": "tpch",
        **current_datagen_stamp("tpch"),
        "parquet_writer": parquet_writer,
        "parquet_row_group_size": 122880,
        "tables": {"lineitem": {"formats": {"parquet": [{"path": "lineitem.parquet"}]}}},
    }


@pytest.mark.parametrize(
    "writer",
    [
        "benchbox-pyarrow-streaming",
        "benchbox-pyarrow-partitioned",
        "benchbox-pyarrow-streaming-v2",
        "benchbox-pyarrow-partitioned-v2",
        "benchbox-datagen-0+benchbox-pyarrow-streaming-v2",
    ],
)
def test_previous_pyarrow_writer_identities_are_stale_for_parquet(writer: str) -> None:
    manifest = _parquet_manifest(writer)
    reason = describe_datagen_staleness(manifest, benchmark="tpch", expected_table_format="parquet")
    assert reason is not None and writer in reason
    assert describe_datagen_staleness(manifest, benchmark="tpch", expected_table_format="tbl") is None


@pytest.mark.parametrize("writer", ["benchbox-pyarrow-streaming-v3", "benchbox-pyarrow-partitioned-v3"])
def test_current_pyarrow_writer_identities_are_fresh_for_parquet(writer: str) -> None:
    manifest = _parquet_manifest(writer)
    assert describe_datagen_staleness(manifest, benchmark="tpch", expected_table_format="parquet") is None


@pytest.mark.parametrize(
    ("benchmark_name", "scale_factor"),
    [
        ("tpchavoc", 0.01),
        ("read_primitives", 1.0),
        ("write_primitives", 0.1),
        ("transaction_primitives", 0.1),
        ("ai_primitives", 0.01),
        ("datavault", 0.01),
    ],
)
def test_derived_consumers_share_the_identity_of_byte_identical_source_scales(
    benchmark_name: str, scale_factor: float
) -> None:
    native = compute_datagen_identity_hash(
        benchmark_name, backend="benchbox-datagen", backend_version="0.1.0", scale_factor=scale_factor
    )
    legacy = compute_datagen_identity_hash(benchmark_name, scale_factor=scale_factor)
    assert native == legacy


def test_derived_consumers_do_not_share_identity_outside_the_verified_scales() -> None:
    native = compute_datagen_identity_hash(
        "datavault", backend="benchbox-datagen", backend_version="0.1.0", scale_factor=0.02
    )
    assert native != compute_datagen_identity_hash("datavault", scale_factor=0.02)
