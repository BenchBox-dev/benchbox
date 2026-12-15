from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from benchbox.core.expected_results.row_count_references import load_row_count_reference
from benchbox.core.runner.runner import _ensure_data_generated, _pre_run_data_stamp
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.validation.stream_checks import QueryGeneration, decide_row_count
from benchbox.utils.cloud_storage import CloudStagingPath
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_version import current_datagen_stamp

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.mark.parametrize("version", ["0.1.0", "0.2.0"])
def test_native_parquet_reference_check_requires_matching_source_version(tmp_path, version):
    from types import SimpleNamespace

    manifest = {
        **current_datagen_stamp("tpcds", backend="benchbox-datagen", backend_version="0.1.0"),
        "benchmark": "tpcds",
        "scale_factor": 1.0,
        "formats": ["tbl", "parquet"],
        "parquet_writer": "benchbox-datagen-0",
        "parquet_row_group_size": 122_880,
        "parquet_data_generation_identity_hash": "b" * 64,
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))
    benchmark = SimpleNamespace(output_dir=tmp_path, datagen_binding=BoundDatagenBackend("native", version))
    reference = load_row_count_reference("tpcds", 1.0).streams[0]
    decision = decide_row_count(
        "tpcds",
        "1",
        reference.row_counts["1"] - 1,
        1.0,
        generation=QueryGeneration(seed=reference.seed, streams_index=0),
        run_data_stamp=_pre_run_data_stamp(benchmark, True, "parquet"),
    )
    if version == "0.1.0":
        assert not decision.is_valid
        assert decision.expected_row_count == reference.row_counts["1"]
    else:
        assert decision.is_valid
        assert decision.expected_row_count is None


@pytest.fixture()
def benchmark_config() -> BenchmarkConfig:
    return BenchmarkConfig(
        name="tpcds",
        display_name="TPC-DS",
        scale_factor=0.01,
        compress_data=True,
        compression_type="zstd",
        compression_level=None,
        options={},
    )


def _write_manifest(
    tmp_path: Path, *, table_names: list[str], scale_factor: float = 0.01, compressed: bool = True
) -> dict:
    tables: dict[str, dict] = {}
    file_count = 0
    for table in table_names:
        file_path = tmp_path / f"{table}.dat"
        file_path.write_text("1|sample\n")
        size = file_path.stat().st_size
        tables[table] = {
            "formats": {
                "dat": [
                    {
                        "path": file_path.name,
                        "size_bytes": size,
                        "row_count": 1,
                    }
                ]
            }
        }
        file_count += 1

    manifest = {
        "benchmark": "tpcds",
        "scale_factor": scale_factor,
        **current_datagen_stamp("tpcds"),
        "compression": {"enabled": compressed, "type": "zstd" if compressed else None, "level": None},
        "parallel": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "generator_version": "test",
        "tables": tables,
    }

    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    return manifest


def test_bound_native_backend_generates_and_reuses_without_config_override(tmp_path, benchmark_config):
    from types import SimpleNamespace

    benchmark_config.scale_factor = 100.0
    benchmark_config.options = {}
    generator = SimpleNamespace(force_regenerate=False)

    class Benchmark:
        output_dir = tmp_path
        tables = None
        datagen_binding = BoundDatagenBackend("native", "0.1.0")
        data_generator = generator

        def generate_data(self):
            manifest = _write_manifest(tmp_path, table_names=["customer", "orders"], compressed=False)
            manifest["scale_factor"] = 100.0
            manifest.update(current_datagen_stamp("tpcds", backend="benchbox-datagen", backend_version="0.1.0"))
            (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    benchmark = Benchmark()
    assert _ensure_data_generated(benchmark, benchmark_config) == (True, False)
    assert _ensure_data_generated(benchmark, benchmark_config) == (False, True)


def test_rejected_native_cache_forces_inner_generator_and_validates_new_manifest(tmp_path, benchmark_config):
    from types import SimpleNamespace

    _write_manifest(tmp_path, table_names=["customer", "orders"], scale_factor=100.0)
    benchmark_config.scale_factor = 100.0
    benchmark_config.options = {"datagen_backend": "native", "datagen_backend_version": "0.1.0"}
    generator = SimpleNamespace(force_regenerate=False)

    class Benchmark:
        output_dir = tmp_path
        tables = None
        datagen_binding = BoundDatagenBackend("native", "0.1.0")
        data_generator = generator

        def generate_data(self):
            if self.data_generator.force_regenerate:
                manifest = _write_manifest(
                    tmp_path, table_names=["customer", "orders"], scale_factor=100.0, compressed=False
                )
                manifest.update(current_datagen_stamp("tpcds", backend="benchbox-datagen", backend_version="0.1.0"))
                (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    benchmark = Benchmark()
    assert _ensure_data_generated(benchmark, benchmark_config) == (True, False)
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert generator.force_regenerate is False


def test_native_generation_rejects_a_still_stale_manifest(tmp_path, benchmark_config):
    from types import SimpleNamespace

    _write_manifest(tmp_path, table_names=["customer"], scale_factor=100.0)
    benchmark_config.scale_factor = 100.0
    benchmark_config.options = {"datagen_backend": "native", "datagen_backend_version": "0.1.0"}
    benchmark = SimpleNamespace(
        output_dir=tmp_path,
        tables=None,
        datagen_backend="native",
        datagen_backend_version="0.1.0",
        data_generator=SimpleNamespace(force_regenerate=False),
        generate_data=lambda: None,
    )
    with pytest.raises(RuntimeError, match="missing or stale manifest"):
        _ensure_data_generated(benchmark, benchmark_config)


def test_manifest_reuse_populates_tables_and_logs(
    tmp_path: Path, benchmark_config: BenchmarkConfig, capsys: pytest.CaptureFixture[str]
):
    manifest = _write_manifest(tmp_path, table_names=["customer", "orders"])

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Expected reuse (not fresh) with manifest validated"
    dummy.generate_data.assert_not_called()
    assert isinstance(dummy.tables, dict)
    assert set(dummy.tables.keys()) == {"customer", "orders"}
    for path in dummy.tables.values():
        assert isinstance(path, Path)
        assert path.exists()

    out = capsys.readouterr().out
    assert "Reusing benchmark data" in out
    assert "2 tables" in out
    assert "2 files" in out
    assert manifest["created_at"] in out


def test_manifest_reuse_preserves_directory_format_preference(tmp_path: Path, benchmark_config: BenchmarkConfig):
    delta_dir = tmp_path / "lineitem"
    (delta_dir / "_delta_log").mkdir(parents=True)
    (delta_dir / "_delta_log" / "00000000000000000000.json").write_text("{}")
    (delta_dir / "part-000.parquet").write_bytes(b"delta")

    tbl_path = tmp_path / "lineitem.tbl"
    tbl_path.write_text("1|sample\n")

    delta_size = sum(path.stat().st_size for path in delta_dir.rglob("*") if path.is_file())
    manifest = {
        "version": 2,
        "benchmark": "tpcds",
        **current_datagen_stamp("tpcds"),
        "scale_factor": 0.01,
        "compression": {"enabled": True, "type": "zstd", "level": None},
        "parallel": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "generator_version": "test",
        "format_preference": ["delta", "tbl"],
        "tables": {
            "lineitem": {
                "formats": {
                    "delta": [
                        {
                            "path": "lineitem",
                            "size_bytes": delta_size,
                            "row_count": 1,
                            "is_directory": True,
                        }
                    ],
                    "tbl": [
                        {
                            "path": "lineitem.tbl",
                            "size_bytes": tbl_path.stat().st_size,
                            "row_count": 1,
                        }
                    ],
                }
            }
        },
    }
    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Expected reuse (not fresh) with manifest validated"
    dummy.generate_data.assert_not_called()
    assert dummy.tables == {"lineitem": delta_dir}


def test_manifest_reuse_prints_when_no_logger(
    tmp_path: Path, benchmark_config: BenchmarkConfig, capsys: pytest.CaptureFixture[str]
):
    _write_manifest(tmp_path, table_names=["lineitem"])

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Expected reuse (not fresh) with manifest validated"
    dummy.generate_data.assert_not_called()
    out = capsys.readouterr().out
    assert "Reusing benchmark data" in out
    assert "1 table" in out


def test_missing_manifest_triggers_generation(tmp_path: Path, benchmark_config: BenchmarkConfig):
    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "Expected fresh generation without manifest reuse"
    dummy.generate_data.assert_called_once()


def test_no_regenerate_with_missing_manifest_raises(tmp_path: Path, benchmark_config: BenchmarkConfig):
    benchmark_config.options = {"no_regenerate": True}

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    with pytest.raises(RuntimeError):
        _ensure_data_generated(dummy, benchmark_config)

    dummy.generate_data.assert_not_called()


def test_force_regenerate_ignores_manifest(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_manifest(tmp_path, table_names=["customer"])
    benchmark_config.options = {"force_regenerate": True}

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "Expected fresh generation without manifest reuse"
    dummy.generate_data.assert_called_once()


def test_force_regenerate_overrides_populated_tables(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_manifest(tmp_path, table_names=["customer"])
    benchmark_config.options = {"force_regenerate": True}

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = {"customer": ["customer.dat"]}
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "Expected fresh generation without manifest reuse"
    dummy.generate_data.assert_called_once()


def test_populated_missing_tables_trigger_regeneration(tmp_path: Path, benchmark_config: BenchmarkConfig):

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = {"orders": tmp_path / "missing.dat"}
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False)
    dummy.generate_data.assert_called_once()


def test_populated_tables_must_match_manifest_before_reuse(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_manifest(tmp_path, table_names=["customer"])
    stale_path = tmp_path / "orders.dat"
    stale_path.write_text("stale\n")

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = {"orders": stale_path}
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False)
    dummy.generate_data.assert_called_once()


def test_external_populated_tables_cannot_override_a_rejected_manifest(
    tmp_path: Path, benchmark_config: BenchmarkConfig
):
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _populated_tables_are_valid

    _write_manifest(tmp_path, table_names=["orders"])
    benchmark_config.options["table_mode"] = "external"
    orders = tmp_path / "orders.dat"
    orders.write_bytes(b"changed size\n")
    benchmark = SimpleNamespace(output_dir=tmp_path, tables={"orders": orders})
    assert _populated_tables_are_valid(benchmark, benchmark_config) == (False, False)


def test_external_populated_tables_without_manifest_are_reused(tmp_path: Path, benchmark_config: BenchmarkConfig):
    benchmark_config.options["table_mode"] = "external"

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = {"orders": "s3://bucket/benchbox/orders"}
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, False)
    dummy.generate_data.assert_not_called()


def test_invalid_manifest_regenerates(tmp_path: Path, benchmark_config: BenchmarkConfig):
    manifest = _write_manifest(tmp_path, table_names=["orders"])

    manifest["tables"]["orders"]["formats"]["dat"][0]["size_bytes"] += 100
    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

        def log_verbose(self, message: str) -> None:
            self.last_message = message

    dummy = DummyBenchmark()

    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "Expected fresh generation without manifest reuse"
    dummy.generate_data.assert_called_once()


def test_no_regenerate_with_invalid_manifest_raises(tmp_path: Path, benchmark_config: BenchmarkConfig):
    manifest = _write_manifest(tmp_path, table_names=["orders"])
    manifest["tables"]["orders"]["formats"]["dat"][0]["size_bytes"] += 50
    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    benchmark_config.options = {"no_regenerate": True}

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()

    with pytest.raises(RuntimeError):
        _ensure_data_generated(dummy, benchmark_config)

    dummy.generate_data.assert_not_called()


def _write_directory_manifest(tmp_path: Path, *, table_name: str = "lineitem") -> dict:
    table_dir = tmp_path / table_name
    table_dir.mkdir()
    (table_dir / "part-0.parquet").write_bytes(b"x" * 100)
    (table_dir / "part-1.parquet").write_bytes(b"y" * 200)
    log_dir = table_dir / "_delta_log"
    log_dir.mkdir()
    (log_dir / "00000.json").write_bytes(b"z" * 50)

    total_size = sum(f.stat().st_size for f in table_dir.rglob("*") if f.is_file())

    manifest = {
        "benchmark": "tpcds",
        **current_datagen_stamp("tpcds"),
        "scale_factor": 0.01,
        "compression": {"enabled": True, "type": "zstd", "level": None},
        "parallel": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "generator_version": "test",
        "format_preference": ["delta"],
        "tables": {
            table_name: {
                "formats": {
                    "delta": [
                        {
                            "path": table_name,
                            "size_bytes": total_size,
                            "row_count": 1000,
                            "is_directory": True,
                        }
                    ]
                }
            }
        },
    }

    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    return manifest


@pytest.mark.parametrize("name", ["write_primitives", "transaction_primitives"])
@pytest.mark.parametrize("mixed_case", [False, True])
def test_primitive_manifest_can_reference_only_its_matching_tpch_source(tmp_path: Path, name: str, mixed_case: bool):
    from benchbox.core.runner.runner import _validate_manifest_entry

    root = tmp_path / f"{name.title() if mixed_case else name}_sf001__native"
    root.mkdir()
    for source in ("tpch_sf001__native", "tpch_sf1__native"):
        (tmp_path / source).mkdir()
        (tmp_path / source / "orders.tbl").write_bytes(b"1|\n")
    entry = {"path": "../tpch_sf001__native/orders.tbl", "size_bytes": 3}
    assert _validate_manifest_entry(entry, root, "orders", name)
    with pytest.raises(ValueError, match="Invalid manifest artifact"):
        _validate_manifest_entry({**entry, "path": "../tpch_sf1__native/orders.tbl"}, root, "orders", name)
    link = tmp_path / "tpch_sf001__native" / "redirect.tbl"
    link.symlink_to(tmp_path / "tpch_sf1__native" / "orders.tbl")
    with pytest.raises(ValueError, match="Invalid manifest artifact"):
        _validate_manifest_entry({**entry, "path": "../tpch_sf001__native/redirect.tbl"}, root, "orders", name)


def test_mixed_primitive_load_uses_actual_paths_not_platform_preferences(tmp_path):
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _attach_datagen_version
    from benchbox.platforms.base.data_loading import DataSource

    manifest = {
        **current_datagen_stamp("tpch", backend="legacy"),
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 1.0,
        "format_preference": ["tbl", "parquet"],
        "parquet_writer": "benchbox-pyarrow-streaming-v2",
        "parquet_row_group_size": 122880,
        "data_organization": {"format": "parquet", "tables": {"lineitem": {}}},
        "data_generation_identity_hash": "a" * 64,
        "parquet_data_generation_identity_hash": "b" * 64,
        "tables": {
            "lineitem": {
                "formats": {
                    fmt: [{"path": f"lineitem.{fmt}", "size_bytes": 1, "row_count": 1}] for fmt in ("tbl", "parquet")
                }
            }
        },
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))
    benchmark = SimpleNamespace(output_dir=tmp_path, tables={"lineitem": tmp_path / "lineitem.tbl"})
    source = DataSource(
        "benchmark_tables", {"lineitem": tmp_path / "lineitem.parquet", "orders": tmp_path / "orders.tbl"}
    )
    result = SimpleNamespace(platform="duckdb", benchmark_id="tpch", scale_factor=1.0)
    config = SimpleNamespace(options={"datagen_backend": "legacy"}, name="tpch", scale_factor=1.0)
    assert (
        _attach_datagen_version(result, benchmark, config=config, load_source=source).data_generation_hash == "b" * 64
    )


@pytest.mark.parametrize("organized", [True, False])
def test_selected_redshift_alternate_requires_its_own_digest(tmp_path: Path, organized: bool):
    from benchbox.core.runner.runner import _validate_organized_load_sources
    from benchbox.utils.data_validation import organized_artifact_sha256

    manifest = _write_directory_manifest(tmp_path)
    manifest.update(
        version=2,
        benchmark="tpch",
        format_preference=["delta", "tbl"],
        data_organization={"format": "delta", "tables": {"lineitem": {}}},
    )
    if not organized:
        manifest["tables"].update(_write_directory_manifest(tmp_path, table_name="orders")["tables"])
        manifest["data_organization"]["tables"] = {"orders": {}}
    source = tmp_path / "lineitem.tbl"
    source.write_bytes(b"1|\n")
    entry = {"path": source.name, "size_bytes": 3, "row_count": 1, "sha256": organized_artifact_sha256(source)}
    manifest["tables"]["lineitem"]["formats"]["tbl"] = [entry]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))

    assert _validate_organized_load_sources(tmp_path, manifest, {}, "redshift", None)
    source.write_bytes(b"2|\n")
    assert not _validate_organized_load_sources(tmp_path, manifest, {}, "redshift", None)
    assert _validate_organized_load_sources(tmp_path, manifest, {}, "duckdb", None)
    source.unlink()
    assert not _validate_organized_load_sources(tmp_path, manifest, {}, "redshift", None)


def test_cloud_staged_redshift_checks_the_selected_delimited_source(tmp_path: Path):
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _validate_manifest_if_present
    from benchbox.utils.data_validation import organized_artifact_sha256

    manifest = _write_directory_manifest(tmp_path)
    manifest.update(
        version=2,
        benchmark="tpch",
        format_preference=["delta", "tbl"],
        data_organization={"format": "delta", "tables": {"lineitem": {}}},
        compression={"enabled": False, "type": None, "level": None},
        **current_datagen_stamp("tpch", backend="legacy"),
    )
    formats = manifest["tables"]["lineitem"]["formats"]
    formats["delta"][0]["sha256"] = organized_artifact_sha256(tmp_path / "lineitem")
    source = tmp_path / "lineitem.tbl"
    source.write_bytes(b"1|\n")
    formats["tbl"] = [
        {"path": source.name, "size_bytes": 3, "row_count": 1, "sha256": organized_artifact_sha256(source)}
    ]
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))
    config = BenchmarkConfig(
        name="tpch", display_name="TPC-H", scale_factor=0.01, options={"datagen_backend": "legacy"}
    )
    config.compress_data = False
    benchmark = SimpleNamespace(output_dir=CloudStagingPath(tmp_path, "s3://bucket/tpch"))
    assert _validate_manifest_if_present(benchmark, config, platform_name="redshift")[0]
    source.write_bytes(b"2|\n")
    assert not _validate_manifest_if_present(benchmark, config, platform_name="redshift")[0]


def test_directory_entry_validates_successfully(
    tmp_path: Path, benchmark_config: BenchmarkConfig, capsys: pytest.CaptureFixture[str]
):
    _write_directory_manifest(tmp_path)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Directory entry should validate and reuse data"
    dummy.generate_data.assert_not_called()
    out = capsys.readouterr().out
    assert "Reusing benchmark data" in out


def test_directory_entry_size_mismatch_detected(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_directory_manifest(tmp_path)

    (tmp_path / "lineitem" / "extra.parquet").write_bytes(b"w" * 999)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "Size mismatch in directory should trigger regeneration"
    dummy.generate_data.assert_called_once()


def test_table_name_directory_collision_invalidates_manifest(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_manifest(tmp_path, table_names=["customer", "orders"])

    stale_dir = tmp_path / "customer"
    stale_dir.mkdir()
    (stale_dir / "data").mkdir()
    (stale_dir / "metadata").mkdir()
    (stale_dir / "data" / "part-0.parquet").write_bytes(b"stale")

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "Table-name directory collision should trigger regeneration"
    dummy.generate_data.assert_called_once()


def test_cloud_staging_path_checks_local_directory_collisions(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_manifest(tmp_path, table_names=["customer"])
    stale_dir = tmp_path / "customer"
    stale_dir.mkdir()
    (stale_dir / "metadata.json").write_text("stale")

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = CloudStagingPath(tmp_path, "abfss://c@a.dfs.core.windows.net/benchbox")
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False)
    dummy.generate_data.assert_called_once()


def test_tracked_directory_entry_still_validates(
    tmp_path: Path, benchmark_config: BenchmarkConfig, capsys: pytest.CaptureFixture[str]
):
    _write_directory_manifest(tmp_path, table_name="lineitem")

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Tracked directory entry should validate and reuse"
    dummy.generate_data.assert_not_called()
    out = capsys.readouterr().out
    assert "Reusing benchmark data" in out


def test_file_entry_resolving_to_directory_invalidates(tmp_path: Path, benchmark_config: BenchmarkConfig):

    file_path = tmp_path / "orders.dat"
    file_path.write_text("1|sample\n")
    size = file_path.stat().st_size

    manifest = {
        "benchmark": "tpcds",
        **current_datagen_stamp("tpcds"),
        "scale_factor": 0.01,
        "compression": {"enabled": True, "type": "zstd", "level": None},
        "parallel": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "generator_version": "test",
        "tables": {"orders": {"formats": {"dat": [{"path": "orders.dat", "size_bytes": size, "row_count": 1}]}}},
    }

    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    file_path.unlink()
    file_path.mkdir()
    (file_path / "data.parquet").write_bytes(b"x" * size)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (True, False), "File entry resolving to directory should trigger regeneration"
    dummy.generate_data.assert_called_once()


def test_multi_format_tracked_directory_not_flagged_as_collision(
    tmp_path: Path, benchmark_config: BenchmarkConfig, capsys: pytest.CaptureFixture[str]
):

    tbl_file = tmp_path / "lineitem.tbl"
    tbl_file.write_text("1|data\n")
    tbl_size = tbl_file.stat().st_size

    delta_dir = tmp_path / "lineitem"
    delta_dir.mkdir()
    (delta_dir / "part-0.parquet").write_bytes(b"x" * 100)
    delta_log = delta_dir / "_delta_log"
    delta_log.mkdir()
    (delta_log / "00000.json").write_bytes(b"z" * 50)
    delta_size = sum(f.stat().st_size for f in delta_dir.rglob("*") if f.is_file())

    manifest = {
        "benchmark": "tpcds",
        **current_datagen_stamp("tpcds"),
        "scale_factor": 0.01,
        "compression": {"enabled": True, "type": "zstd", "level": None},
        "parallel": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "generator_version": "test",
        "format_preference": ["tbl", "delta"],
        "tables": {
            "lineitem": {
                "formats": {
                    "tbl": [{"path": "lineitem.tbl", "size_bytes": tbl_size, "row_count": 1}],
                    "delta": [
                        {
                            "path": "lineitem",
                            "size_bytes": delta_size,
                            "row_count": 1,
                            "is_directory": True,
                        }
                    ],
                }
            }
        },
    }

    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Multi-format tracked directory should validate and reuse"
    dummy.generate_data.assert_not_called()
    out = capsys.readouterr().out
    assert "Reusing benchmark data" in out


def test_shards_inside_table_named_directory_not_flagged_as_collision(
    tmp_path: Path, benchmark_config: BenchmarkConfig, capsys: pytest.CaptureFixture[str]
):
    shard_dir = tmp_path / "lineitem"
    shard_dir.mkdir()
    shard = shard_dir / "part-0001.csv"
    shard.write_text("1,sample\n")

    manifest = {
        "benchmark": "tpcds",
        **current_datagen_stamp("tpcds"),
        "scale_factor": 0.01,
        "compression": {"enabled": False, "type": None, "level": None},
        "parallel": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "generator_version": "test",
        "format_preference": ["csv"],
        "tables": {
            "lineitem": {
                "formats": {
                    "csv": [
                        {
                            "path": "lineitem/part-0001.csv",
                            "size_bytes": shard.stat().st_size,
                            "row_count": 1,
                        }
                    ]
                }
            }
        },
    }
    with (tmp_path / "_datagen_manifest.json").open("w") as fh:
        json.dump(manifest, fh)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    result = _ensure_data_generated(dummy, benchmark_config)

    assert result == (False, True), "Shards under a table directory should validate and reuse"
    dummy.generate_data.assert_not_called()
    assert dummy.tables == {"lineitem": shard}
    out = capsys.readouterr().out
    assert "Reusing benchmark data" in out


def test_populated_tables_matching_current_manifest_reuse_manifest(tmp_path: Path, benchmark_config: BenchmarkConfig):
    _write_manifest(tmp_path, table_names=["customer", "orders"])

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    populated = DummyBenchmark()
    assert _ensure_data_generated(populated, benchmark_config) == (False, True)

    class CallerBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = dict(populated.tables)
            self.generate_data = Mock()

    caller = CallerBenchmark()
    result = _ensure_data_generated(caller, benchmark_config)

    assert result == (False, True)
    caller.generate_data.assert_not_called()
