from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from benchbox.core.expected_results.row_count_references import load_row_count_reference
from benchbox.core.runner.runner import (
    _attach_datagen_version,
    _ensure_data_generated,
    _pre_run_data_stamp,
    _validate_manifest_if_present,
)
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.validation.stream_checks import QueryGeneration, decide_row_count
from benchbox.utils.cloud_storage import CloudStagingPath
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_version import current_datagen_stamp

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.mark.parametrize("stamped", [True, False])
def test_native_parquet_reference_check_requires_the_current_output_contract(tmp_path, stamped):
    from types import SimpleNamespace

    manifest = {
        **current_datagen_stamp("tpcds", backend="benchbox-datagen", backend_version="0.1.0"),
        **(registry_output_stamp("tpcds", 1.0, "0.1.0") if stamped else {}),
        "benchmark": "tpcds",
        "scale_factor": 1.0,
        "formats": ["tbl", "parquet"],
        "parquet_writer": "benchbox-datagen-0",
        "parquet_row_group_size": 122_880,
        "parquet_data_generation_identity_hash": "b" * 64,
    }
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest))
    benchmark = SimpleNamespace(output_dir=tmp_path, datagen_binding=BoundDatagenBackend("native", "0.1.0"))
    reference = load_row_count_reference("tpcds", 1.0).streams[0]
    decision = decide_row_count(
        "tpcds",
        "1",
        reference.row_counts["1"] - 1,
        1.0,
        generation=QueryGeneration(seed=reference.seed, streams_index=0),
        run_data_stamp=_pre_run_data_stamp(benchmark, True, "parquet"),
    )
    if stamped:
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


@pytest.mark.parametrize("table_format", ["dat", "parquet"])
def test_reuse_reads_only_one_manifest_and_no_data_files(tmp_path, benchmark_config, monkeypatch, table_format):
    import builtins
    import io
    from types import SimpleNamespace

    from benchbox.core.runner.runner import _loaded_table_codec
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

    benchmark = SimpleNamespace(output_dir=tmp_path, tables={})
    manifest = _write_manifest(tmp_path, table_names=["customer", "orders"])
    if table_format == "parquet":
        manifest.update(parquet_writer="pyarrow", parquet_row_group_size=122_880, formats=["parquet"])
        benchmark_config.options = {"table_format": "parquet"}
        for name, table in manifest["tables"].items():
            entries = table["formats"].pop("dat")
            path = tmp_path / entries[0]["path"]
            entries[0].update(path=path.rename(tmp_path / f"{name}.parquet").name, compression="gzip")
            table["formats"]["parquet"] = entries
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest))
    reads = []
    original = builtins.open

    def observe(file, *args, **kwargs):
        if isinstance(file, (str, Path)) and Path(file).parent == tmp_path:
            reads.append(Path(file).name)
        return original(file, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(io, "open", observe)
        patch.setattr(builtins, "open", observe)
        assert _ensure_data_generated(benchmark, benchmark_config, platform_name="duckdb") == (False, True)
    assert reads == [MANIFEST_FILENAME]
    assert set(benchmark.tables) == {"customer", "orders"}
    if table_format == "parquet":
        assert _loaded_table_codec(benchmark, benchmark_config.options, "duckdb", None) == "gzip"


def test_bound_native_backend_generates_and_reuses_without_config_override(tmp_path, benchmark_config):
    from types import SimpleNamespace

    benchmark_config.scale_factor = 1.0
    benchmark_config.options = {}
    generator = SimpleNamespace(force_regenerate=False)

    class Benchmark:
        output_dir = tmp_path
        tables = None
        datagen_binding = BoundDatagenBackend("native", "0.1.0")
        data_generator = generator

        def generate_data(self):
            manifest = _write_manifest(tmp_path, table_names=["customer", "orders"], compressed=False)
            manifest["scale_factor"] = 1.0
            manifest.update(
                current_datagen_stamp(
                    "tpcds",
                    backend="benchbox-datagen",
                    backend_version="0.1.0",
                    output_stamp=registry_output_stamp("tpcds", 1.0, "0.1.0"),
                )
            )
            (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    benchmark = Benchmark()
    assert _ensure_data_generated(benchmark, benchmark_config) == (True, False)
    assert _ensure_data_generated(benchmark, benchmark_config) == (False, True)


def test_rejected_native_cache_forces_inner_generator_and_validates_new_manifest(tmp_path, benchmark_config):
    from types import SimpleNamespace

    _write_manifest(tmp_path, table_names=["customer", "orders"], scale_factor=1.0)
    benchmark_config.scale_factor = 1.0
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
                    tmp_path, table_names=["customer", "orders"], scale_factor=1.0, compressed=False
                )
                manifest.update(
                    current_datagen_stamp(
                        "tpcds",
                        backend="benchbox-datagen",
                        backend_version="0.1.0",
                        output_stamp=registry_output_stamp("tpcds", 1.0, "0.1.0"),
                    )
                )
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


def test_manifest_reuse_without_a_format_loads_the_delimited_files(tmp_path: Path, benchmark_config: BenchmarkConfig):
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
    assert dummy.tables == {"lineitem": tbl_path}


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


def test_directory_entry_size_mismatch_refuses_to_replace_unlisted_files(
    tmp_path: Path, benchmark_config: BenchmarkConfig
):
    _write_directory_manifest(tmp_path)

    (tmp_path / "lineitem" / "extra.parquet").write_bytes(b"w" * 999)

    class DummyBenchmark:
        def __init__(self) -> None:
            self.output_dir = tmp_path
            self.tables = None
            self.generate_data = Mock()

    dummy = DummyBenchmark()
    with pytest.raises(DatagenBackendError, match="does not list it"):
        _ensure_data_generated(dummy, benchmark_config)

    dummy.generate_data.assert_not_called()
    assert (tmp_path / "lineitem" / "extra.parquet").is_file()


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


def _write_tbl_and_alternate_manifest(directory: Path, alternate: str) -> None:
    (directory / "customer.tbl").write_bytes(b"1|\n")
    other = directory / ("customer" if alternate == "delta" else "customer.parquet")
    if alternate == "delta":
        (other / "_delta_log").mkdir(parents=True)
        (other / "part-0.parquet").write_bytes(b"PAR1")
    else:
        other.write_bytes(b"PAR1")
    manifest = {
        "version": 2,
        "benchmark": "tpch",
        "scale_factor": 1.0,
        **current_datagen_stamp("tpch"),
        "parquet_data_generation_identity_hash": "b" * 64,
        "format_preference": [alternate, "tbl"],
        "tables": {
            "customer": {
                "formats": {
                    "tbl": [{"path": "customer.tbl", "size_bytes": 3, "row_count": 1}],
                    alternate: [
                        {"path": other.name, "size_bytes": 4, "row_count": 1, "is_directory": alternate == "delta"}
                    ],
                }
            }
        },
    }
    (directory / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_result_records_the_format_of_the_loaded_files(tmp_path):
    from types import SimpleNamespace

    from tests.fixtures.result_dict_fixtures import make_benchmark_results

    _write_tbl_and_alternate_manifest(tmp_path, "parquet")
    path = tmp_path / "_datagen_manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(parquet_writer="benchbox-pyarrow-streaming-v3", parquet_row_group_size=122_880)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    benchmark = SimpleNamespace(output_dir=tmp_path, tables={"customer": tmp_path / "customer.parquet"})

    result = _attach_datagen_version(
        make_benchmark_results(benchmark_id="tpch", benchmark_name="tpch", platform="DuckDB", scale_factor=1.0),
        benchmark,
        config=BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={}),
    )

    assert result.data_generation_hash == "b" * 64


def test_reuse_rejects_a_changed_file_the_platform_will_load_instead_of_the_preferred_one(tmp_path):
    from types import SimpleNamespace

    _write_tbl_and_alternate_manifest(tmp_path, "delta")
    benchmark = SimpleNamespace(output_dir=tmp_path, tables=None)
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={})

    assert _validate_manifest_if_present(benchmark, config, quiet=True, platform_name="redshift")[0]
    (tmp_path / "customer.tbl").write_text("changed and longer|\n", encoding="utf-8")

    assert not _validate_manifest_if_present(benchmark, config, quiet=True, platform_name="redshift")[0]


def test_reuse_rejects_unstamped_parquet_that_the_run_would_load(tmp_path):
    from types import SimpleNamespace

    _write_tbl_and_alternate_manifest(tmp_path, "parquet")
    benchmark = SimpleNamespace(output_dir=tmp_path, tables=None)
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={"table_format": "parquet"})

    assert not _validate_manifest_if_present(benchmark, config, quiet=True, platform_name="duckdb")[0]


@pytest.mark.parametrize("platform_name", ["motherduck", "snowpark-connect"])
def test_parquet_only_platforms_check_and_measure_the_parquet_they_load(tmp_path, platform_name):
    from types import SimpleNamespace

    from benchbox.platforms.base.data_loading import resolve_adapter_data_source

    _write_tbl_and_alternate_manifest(tmp_path, "delta")
    (tmp_path / "customer.parquet").write_bytes(b"PAR1 data")
    path = tmp_path / "_datagen_manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(parquet_writer="benchbox-pyarrow-streaming-v3", parquet_row_group_size=122_880)
    manifest["tables"]["customer"]["formats"]["parquet"] = [
        {"path": "customer.parquet", "size_bytes": 9, "row_count": 1}
    ]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    benchmark = SimpleNamespace(output_dir=tmp_path, tables={"customer": tmp_path / "customer"})
    adapter = SimpleNamespace(
        platform_name=platform_name, table_mode="native", platform_config=None, requested_table_format=None
    )
    config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={})

    loaded = resolve_adapter_data_source(adapter, benchmark, tmp_path).tables

    assert [Path(p) for p in loaded["customer"]] == [tmp_path / "customer.parquet"]
    assert _validate_manifest_if_present(benchmark, config, quiet=True, platform_name=platform_name)[0]
    (tmp_path / "customer.parquet").write_bytes(b"changed and longer")
    assert not _validate_manifest_if_present(benchmark, config, quiet=True, platform_name=platform_name)[0]
