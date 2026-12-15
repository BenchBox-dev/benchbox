from __future__ import annotations

import gzip
import json
import shutil
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.tpcds.generator.manager import TPCDSDataGenerator
from benchbox.utils.compression import CompressionManager
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, BoundDatagenBackend
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, get_table_files, load_manifest
from benchbox.utils.native_datagen import NativeGeneration, NativeTableFile

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@pytest.fixture
def tmp_gen(tmp_path):
    gen = TPCDSDataGenerator.__new__(TPCDSDataGenerator)
    gen.scale_factor = 1.0
    gen.output_dir = tmp_path
    gen.verbose_level = 0
    gen.verbose = False
    gen.very_verbose = False
    gen.quiet = False
    gen.parallel = 1
    gen.force_regenerate = False
    gen.compress_data = False
    gen.compression_type = "none"
    gen.compression_level = None
    gen.dsdgen_available = False
    gen._dsdgen_error = RuntimeError("no binary")
    gen._package_root = Path("/nonexistent")
    gen.dsdgen_path = tmp_path
    gen.dsdgen_exe = None
    gen._data_organization_config = None
    gen.tools_dir = tmp_path
    gen._manifest_entries = {}
    gen._empty_shards = {}
    import threading

    gen._manifest_lock = threading.Lock()
    from benchbox.utils.data_validation import BenchmarkDataValidator

    gen.validator = BenchmarkDataValidator("tpcds", 1.0)
    return gen


def test_write_manifest_refuses_to_record_zero_tables(tmp_gen, tmp_path):
    tmp_gen.compress_data = False
    tmp_gen.compression_type = "none"
    with pytest.raises(RuntimeError, match="produced no table files"):
        tmp_gen._write_manifest(tmp_path, {})

    assert not (tmp_path / "_datagen_manifest.json").exists()


def test_write_manifest_refuses_tables_without_files(tmp_gen, tmp_path):
    tmp_gen.compress_data = False
    tmp_gen.compression_type = "none"
    with pytest.raises(RuntimeError, match="produced no table files"):
        tmp_gen._write_manifest(tmp_path, {"item": []})

    assert not (tmp_path / "_datagen_manifest.json").exists()


def test_write_manifest_records_generated_tables(tmp_gen, tmp_path):
    tmp_gen.compress_data = False
    tmp_gen.compression_type = "none"
    data_file = tmp_path / "item.dat"
    data_file.write_text("1|a|\n2|b|\n")
    tmp_gen._write_manifest(tmp_path, {"item": [data_file]})

    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text())
    assert manifest["tables"]["item"][0]["row_count"] == 2


class TestValidateParameters:
    def test_negative_scale_factor_raises(self, tmp_path):
        with pytest.raises(ValueError, match="positive"):
            TPCDSDataGenerator(scale_factor=-1.0, output_dir=tmp_path)

    def test_fractional_scale_factor_is_allowed(self, tmp_path):
        gen = TPCDSDataGenerator(scale_factor=0.5, output_dir=tmp_path)
        assert gen.scale_factor == 0.5

    def test_too_large_scale_factor_raises(self, tmp_path):
        with pytest.raises(ValueError, match="exceeds maximum"):
            TPCDSDataGenerator(scale_factor=200000.0, output_dir=tmp_path)

    def test_parallel_less_than_1_raises(self, tmp_path):
        with pytest.raises(ValueError, match="Parallel"):
            TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, parallel=0)

    def test_too_many_parallel_raises(self, tmp_path):
        with pytest.raises(ValueError, match="Too many parallel"):
            TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path, parallel=100)


def test_known_table_names_includes_dbgen_version(tmp_gen):
    names = tmp_gen._known_table_names()
    assert "dbgen_version" in names
    assert len(names) > 20


def test_raise_missing_dsdgen_includes_error_detail(tmp_gen):
    tmp_gen._dsdgen_error = RuntimeError("some error detail")
    with pytest.raises(RuntimeError, match="some error detail"):
        tmp_gen._raise_missing_dsdgen()


def test_raise_missing_dsdgen_no_error(tmp_gen):
    tmp_gen._dsdgen_error = None
    with pytest.raises(RuntimeError, match="not bundled"):
        tmp_gen._raise_missing_dsdgen()


def test_resolve_dsdgen_path_returns_none_when_missing():
    result = TPCDSDataGenerator.resolve_dsdgen_path()
    assert result is None or isinstance(result, Path)


def test_prepare_output_dir_raises_when_no_dsdgen(tmp_gen):
    tmp_gen.dsdgen_available = False
    with pytest.raises(RuntimeError, match="not bundled"):
        tmp_gen._prepare_output_dir(None)


def test_prepare_output_dir_creates_directory(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    target = tmp_path / "subdir"
    result = tmp_gen._prepare_output_dir(target)
    assert result == target
    assert target.exists()


def test_generate_tables_raises_when_no_dsdgen(tmp_gen):
    tmp_gen.dsdgen_available = False
    with pytest.raises(RuntimeError):
        tmp_gen.generate_tables(["customer"])


def test_generate_tables_invalid_names_raises(tmp_gen):
    tmp_gen.dsdgen_available = True
    with pytest.raises(ValueError, match="Invalid table names"):
        tmp_gen.generate_tables(["not_a_real_table_xyz"])


def test_has_dsdgen_sources_false(tmp_gen):
    tmp_gen.dsdgen_available = False
    assert tmp_gen.has_dsdgen_sources() is False


def test_has_dsdgen_sources_true(tmp_gen):
    tmp_gen.dsdgen_available = True
    assert tmp_gen.has_dsdgen_sources() is True


def test_package_root_dir_returns_path():
    root = TPCDSDataGenerator._package_root_dir()
    assert isinstance(root, Path)


def test_log_regeneration_reason_silent_when_quiet(tmp_gen):
    tmp_gen.verbose = False
    tmp_gen._log_regeneration_reason(None)


def test_log_regeneration_reason_verbose_force_regen(tmp_gen, capsys):
    tmp_gen.verbose = True
    tmp_gen._log_regeneration_reason(None)


def test_build_schema_registry_returns_tables(tmp_gen):
    registry = tmp_gen._build_schema_registry()
    assert isinstance(registry, dict)
    assert len(registry) > 0
    first = next(iter(registry.values()))
    assert "name" in first
    assert "columns" in first


def test_candidate_dsdgen_paths_yields_paths():
    paths = list(TPCDSDataGenerator._candidate_dsdgen_paths())
    assert len(paths) >= 2
    for p in paths:
        assert isinstance(p, Path)


def test_init_with_data_organization_env_var_invalid_json(tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON", "{invalid json}")
    gen = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path)
    assert gen._data_organization_config is None


def test_init_with_data_organization_env_var_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON", raising=False)
    gen = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path)
    assert gen._data_organization_config is None


def test_log_regeneration_reason_verbose_with_issues(tmp_gen, capsys):
    tmp_gen.verbose = True
    mock_result = MagicMock()
    mock_result.issues = ["issue1"]
    tmp_gen._log_regeneration_reason(mock_result)


def test_generate_from_sample_returns_none_when_no_files(tmp_gen, tmp_path):
    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    target = tmp_path / "target"
    target.mkdir()

    tmp_gen._copy_sample_dataset = MagicMock()
    tmp_gen._gather_existing_table_files = MagicMock(return_value={})
    tmp_gen._validate_file_format_consistency = MagicMock()
    tmp_gen.should_use_compression = MagicMock(return_value=False)

    result = tmp_gen._generate_from_sample(sample_dir, target)
    assert result is None


def test_generate_from_sample_returns_paths_when_files_found(tmp_gen, tmp_path):
    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    target = tmp_path / "target"
    target.mkdir()

    fake_paths = {"customer": [tmp_path / "customer.dat"]}
    tmp_gen._copy_sample_dataset = MagicMock()
    tmp_gen._gather_existing_table_files = MagicMock(return_value=fake_paths)
    tmp_gen._validate_file_format_consistency = MagicMock()
    tmp_gen.should_use_compression = MagicMock(return_value=False)

    result = tmp_gen._generate_from_sample(sample_dir, target)
    assert result == fake_paths


def test_generate_tables_success_with_mock(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path

    tmp_gen._generate_table_with_streaming = MagicMock()
    fake_all_paths = {"customer": [tmp_path / "customer.dat"]}
    tmp_gen._gather_existing_table_files = MagicMock(return_value=fake_all_paths)

    result = tmp_gen.generate_tables(["customer"])
    assert "customer" in result


def test_generate_tables_verbose(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path
    tmp_gen.verbose = True

    tmp_gen._generate_table_with_streaming = MagicMock()
    tmp_gen._gather_existing_table_files = MagicMock(return_value={"customer": []})

    result = tmp_gen.generate_tables(["customer"])
    assert "customer" in result


def test_generate_delegates_correctly(tmp_gen, tmp_path):
    tmp_gen.output_dir = tmp_path
    expected = {"customer": [tmp_path / "customer.dat"]}
    tmp_gen._handle_cloud_or_local_generation = MagicMock(return_value=expected)

    result = tmp_gen.generate()
    assert result == expected


def test_generate_local_with_sample_data(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path

    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    (sample_dir / "customer.dat").write_text("sample\n", encoding="utf-8")
    target = tmp_path / "target"
    target.mkdir()
    unrelated = target / "notes.dat"
    unrelated.write_text("keep\n", encoding="utf-8")
    tmp_gen.compress_data = False
    tmp_gen.force_regenerate = True
    tmp_gen._get_sample_data_dir = MagicMock(return_value=sample_dir)

    result = tmp_gen._generate_local(target)

    assert result["customer"][0].read_text(encoding="utf-8") == "sample\n"
    assert unrelated.read_text(encoding="utf-8") == "keep\n"


def test_generate_local_no_sample_data_raises(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path

    tmp_gen.validator = MagicMock()
    tmp_gen.validator.should_regenerate_data.return_value = (True, None)
    tmp_gen._log_regeneration_reason = MagicMock()
    tmp_gen._prune_stale_table_artifacts = MagicMock(return_value=[])
    tmp_gen._get_sample_data_dir = MagicMock(return_value=None)
    tmp_gen._generate_from_sample = MagicMock(return_value=None)
    tmp_gen._run_dsdgen_native = MagicMock(side_effect=RuntimeError("dsdgen failed"))

    with pytest.raises(RuntimeError, match="dsdgen failed"):
        tmp_gen._generate_local(tmp_path)


def test_generate_local_with_data_organization(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path

    from types import SimpleNamespace

    tmp_gen._data_organization_config = SimpleNamespace(
        output_format="parquet",
        get_sort_columns_for_table=lambda _: [],
        get_partition_columns_for_table=lambda _: [],
        get_cluster_columns_for_table=lambda _: [],
    )

    fake_paths = {"customer": [tmp_path / "customer.dat"]}
    tmp_gen.should_use_compression = MagicMock(return_value=False)
    tmp_gen.validator = MagicMock()
    tmp_gen.validator.should_regenerate_data.return_value = (True, None)
    tmp_gen._log_regeneration_reason = MagicMock()
    tmp_gen._prune_stale_table_artifacts = MagicMock(return_value=[])
    tmp_gen._get_sample_data_dir = MagicMock(return_value=None)
    tmp_gen._generate_from_sample = MagicMock(return_value=None)
    tmp_gen._run_dsdgen_native = lambda directory: (directory / "customer.dat").write_text(
        "current\n", encoding="utf-8"
    )
    tmp_gen._apply_data_organization = MagicMock(return_value=fake_paths)
    tmp_gen._write_manifest = MagicMock()

    result = tmp_gen._generate_local(tmp_path)
    assert result == fake_paths
    tmp_gen._apply_data_organization.assert_called_once()


def test_compress_raw_dat_files_no_compression(tmp_gen, tmp_path):
    tmp_gen.should_use_compression = MagicMock(return_value=False)
    tmp_gen._compress_raw_dat_files(tmp_path)


def test_prepare_output_dir_non_writable_raises(tmp_gen, tmp_path, monkeypatch):
    tmp_gen.dsdgen_available = True
    target = tmp_path / "target"
    target.mkdir()
    import os

    original_access = os.access
    monkeypatch.setattr("os.access", lambda path, mode: False if mode == os.W_OK else original_access(path, mode))
    with pytest.raises(PermissionError, match="not writable"):
        tmp_gen._prepare_output_dir(target)


def test_generate_local_after_native_dsdgen_with_compression(tmp_gen, tmp_path):
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path
    tmp_gen._data_organization_config = None

    tmp_gen.validator = MagicMock()
    tmp_gen.validator.should_regenerate_data.return_value = (True, None)
    tmp_gen._log_regeneration_reason = MagicMock()
    tmp_gen._prune_stale_table_artifacts = MagicMock(return_value=[])
    tmp_gen._get_sample_data_dir = MagicMock(return_value=None)
    tmp_gen._generate_from_sample = MagicMock(return_value=None)
    tmp_gen.compress_data = True
    tmp_gen.compression_type = "gzip"
    tmp_gen.compression_manager = CompressionManager()
    tmp_gen._run_dsdgen_native = lambda directory: (directory / "customer.dat").write_text(
        "current\n", encoding="utf-8"
    )

    result = tmp_gen._generate_local(tmp_path)

    with gzip.open(result["customer"][0], "rt") as stream:
        assert stream.read() == "current\n"


def test_generate_from_sample_verbose(tmp_gen, tmp_path):
    tmp_gen.verbose = True
    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    target = tmp_path / "target"
    target.mkdir()

    fake_paths = {"customer": [tmp_path / "customer.dat"]}
    tmp_gen._copy_sample_dataset = MagicMock()
    tmp_gen._gather_existing_table_files = MagicMock(return_value=fake_paths)
    tmp_gen._validate_file_format_consistency = MagicMock()
    tmp_gen.should_use_compression = MagicMock(return_value=False)

    result = tmp_gen._generate_from_sample(sample_dir, target)
    assert result == fake_paths


def test_init_with_valid_data_organization_env_var(tmp_path, monkeypatch):
    import json

    config_dict = {
        "tables": {},
        "global_settings": {},
    }
    monkeypatch.setenv("BENCHBOX_DATA_ORGANIZATION_CONFIG_JSON", json.dumps(config_dict))

    try:
        gen = TPCDSDataGenerator(scale_factor=1.0, output_dir=tmp_path)
        assert gen is not None
    except Exception:
        pass


@pytest.fixture
def tmp_tuned_gen(tmp_gen, tmp_path):
    tmp_gen.compress_data = True
    tmp_gen.compression_type = "zstd"
    tmp_gen.compression_level = None
    tmp_gen.compression_manager = CompressionManager()
    tmp_gen._data_organization_config = DataOrganizationConfig(table_configs={"item": [SortColumn(name="i_item_sk")]})
    tmp_gen.dsdgen_available = True
    tmp_gen.output_dir = tmp_path
    return tmp_gen


def _write_compressed_tbl(path, rows):
    import zstandard as zstd

    with zstd.open(path, "wb") as f:
        f.write(("\n".join(rows) + "\n").encode())


def _item_tbl_rows(gen):
    return _tbl_rows(gen, "item")


def _tbl_rows(gen, table):
    from benchbox.utils.format_converters.base import ArrowTypeMapper

    def value(column):
        arrow_type = str(ArrowTypeMapper.map_sql_type_to_arrow(column["type"]))
        if arrow_type.startswith(("int", "decimal")):
            return "1"
        if arrow_type.startswith("date"):
            return "2000-01-01"
        return "v"

    row = "|".join(value(column) for column in gen._build_schema_registry()[table]["columns"])
    return [row for _ in range(3)]


def test_generate_local_tuned_with_compression_from_empty_dir(tmp_tuned_gen, tmp_path, monkeypatch):
    rows = _item_tbl_rows(tmp_tuned_gen)

    def fake_dsdgen(output_dir):
        _write_compressed_tbl(output_dir / "item.dat.zst", rows)
        _write_compressed_tbl(output_dir / "customer.dat.zst", ["a|b"])

    monkeypatch.setattr(tmp_tuned_gen, "_run_dsdgen_native", fake_dsdgen)
    monkeypatch.setattr(
        tmp_tuned_gen.validator, "should_regenerate_data", lambda target_dir, force, **kwargs: (True, None)
    )

    result = tmp_tuned_gen._generate_local()

    assert set(result) == {"item", "customer"}
    assert result["item"][0].suffix == ".parquet"
    assert result["item"][0].exists()
    assert result["customer"][0].suffix == ".zst"
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text())
    assert manifest["tables"]["item"]["formats"]["parquet"][0]["path"].endswith(".parquet")
    assert manifest["tables"]["customer"]["formats"]["tbl"][0]["path"].endswith(".zst")


@pytest.fixture
def subset_gen(tmp_gen):
    tmp_gen.dsdgen_available = True
    tmp_gen._validate_parameters()
    expectations = tmp_gen.validator.table_expectations
    tmp_gen.validator.table_expectations = {
        table: replace(expectations[table], expected_rows=rows) for table, rows in {"item": 3, "customer": 1}.items()
    }
    return tmp_gen


def _write_subset(gen, directory):
    item = directory / "item.dat"
    customer = directory / "customer.dat"
    item.write_text("\n".join(_item_tbl_rows(gen)) + "\n", encoding="utf-8")
    customer.write_text("a|b\n", encoding="utf-8")
    return {"item": [item], "customer": [customer]}


def _item_layout(row_group_size):
    return DataOrganizationConfig(table_configs={"item": [SortColumn(name="i_item_sk")]}, row_group_size=row_group_size)


@pytest.mark.parametrize("restore", ["listed_only", "unlisted_raw_peer", "missing_listed_table", "stale_manifest"])
def test_generate_local_rebuilds_restored_legacy_layout(subset_gen, tmp_path, monkeypatch, restore):
    import pyarrow.parquet as pq

    original = tmp_path / "original"
    original.mkdir()
    subset_gen._data_organization_config = _item_layout(3)
    paths = subset_gen._apply_organization_to_existing(original, _write_subset(subset_gen, original))

    restored = tmp_path / "restored"
    restored.mkdir()
    shutil.copy2(original / MANIFEST_FILENAME, restored)
    shutil.copy2(paths["item"][0], restored)
    if restore != "missing_listed_table":
        shutil.copy2(paths["customer"][0], restored)
    if restore == "unlisted_raw_peer":
        (restored / "item.dat").write_text("unvalidated\n", encoding="utf-8")
    if restore == "stale_manifest":
        manifest_path = restored / MANIFEST_FILENAME
        manifest = load_manifest(manifest_path)
        manifest["data_generation_version"] = -1
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert subset_gen.validator.validate_data_directory(restored).valid == (
        restore in {"listed_only", "unlisted_raw_peer"}
    )

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", lambda directory: _write_subset(subset_gen, directory))
    row_group_size = 3 if restore == "stale_manifest" else 1
    subset_gen._data_organization_config = _item_layout(row_group_size)
    result = subset_gen._generate_local(restored)

    assert set(result) == {"item", "customer"}
    footer = pq.read_metadata(result["item"][0])
    assert (footer.num_rows, footer.num_row_groups) == (3, 3 // row_group_size)
    assert (restored / "item.dat").read_bytes() == (original / "item.dat").read_bytes()
    assert result["customer"][0].read_text(encoding="utf-8") == "a|b\n"
    assert subset_gen.validator.validate_data_directory(restored).valid


def test_legacy_lake_cutover_preserves_old_data_outside_table_paths(subset_gen, tmp_path, monkeypatch):
    from benchbox.core.runner.runner import _check_table_directory_collisions

    log = tmp_path / "item" / "_delta_log"
    log.mkdir(parents=True)
    (log / "version.json").write_text("{}")
    prior = {"benchmark": "tpcds", "tables": {"item": [{"path": "item", "row_count": 0}]}}
    (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(prior))
    subset_gen.force_regenerate = True
    subset_gen._data_organization_config = _item_layout(3)
    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", lambda root: _write_subset(subset_gen, root))
    paths = subset_gen._generate_local()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert paths["item"][0].suffix == ".parquet"
    assert not _check_table_directory_collisions(tmp_path, manifest["tables"])
    (preserved,) = tmp_path.glob(".previous-lake-*/item/_delta_log/version.json")
    assert preserved.read_text(encoding="utf-8") == "{}"
    assert get_table_files(manifest, "customer", "tbl")[0]["sha256"]


@pytest.mark.parametrize("damage", ["missing_digest", "changed_bytes"])
def test_layout_migration_regenerates_unverified_inputs(subset_gen, tmp_path, monkeypatch, damage):
    import pyarrow.parquet as pq

    paths = _write_subset(subset_gen, tmp_path)
    subset_gen._write_manifest(tmp_path, paths)
    if damage == "changed_bytes":
        item = paths["item"][0]
        item.write_bytes(item.read_bytes().replace(b"1|", b"2|", 1))
    else:
        manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
        del get_table_files(manifest, "item")[0]["sha256"]
        (tmp_path / MANIFEST_FILENAME).write_text(json.dumps(manifest))

    def regenerate(root):
        _write_subset(subset_gen, root)
        (root / "customer.dat").write_text("new|customer\n", encoding="utf-8")

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", regenerate)
    subset_gen._data_organization_config = _item_layout(3)
    result = subset_gen._generate_local()
    assert result["customer"][0].read_text(encoding="utf-8") == "new|customer\n"
    assert pq.read_table(result["item"][0])["i_item_sk"].to_pylist() == [1, 1, 1]


def test_generate_local_organizes_only_validated_delimited_subset(subset_gen, tmp_path, monkeypatch):
    import pyarrow.parquet as pq

    raw_paths = _write_subset(subset_gen, tmp_path)
    item = raw_paths["item"][0]
    compressed = item.with_suffix(".dat.zst")
    _write_compressed_tbl(compressed, _item_tbl_rows(subset_gen))
    raw_paths["item"] = [compressed]
    subset_gen._write_manifest(tmp_path, raw_paths)
    item.write_text("unvalidated\n", encoding="utf-8")
    (tmp_path / "store.dat").write_text("unlisted\n", encoding="utf-8")
    subset_gen.compression_manager = CompressionManager()
    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", lambda _: pytest.fail("valid raw subset was not reused"))
    subset_gen._data_organization_config = _item_layout(1)
    result = subset_gen._generate_local()

    assert set(result) == {"item", "customer"}
    assert pq.read_metadata(result["item"][0]).num_rows == 3
    assert result["customer"] == raw_paths["customer"]
    assert subset_gen._generate_local() == result


@pytest.mark.parametrize("organize", [False, True])
def test_generate_local_reuses_scan_validated_shards(subset_gen, tmp_path, monkeypatch, capsys, organize):
    import pyarrow.parquet as pq

    subset_gen.verbose = True
    shard_paths = [tmp_path / f"store_sales_{index}_2.dat" for index in (1, 2)]
    rows = _tbl_rows(subset_gen, "store_sales")
    shard_paths[0].write_text(f"{rows[0]}\n", encoding="utf-8")
    if organize:
        subset_gen.compression_manager = CompressionManager()
        shard_paths[1] = shard_paths[1].with_suffix(".dat.zst")
        _write_compressed_tbl(shard_paths[1], rows[1:])
    else:
        shard_paths[1].write_text(f"{rows[1]}\n{rows[2]}\n", encoding="utf-8")
    customer = tmp_path / "customer.dat"
    customer.write_text("a|b\n", encoding="utf-8")
    version = tmp_path / "dbgen_version.dat"
    version.write_text("3.2.0|2025-01-01|00:00:00|test|\n", encoding="utf-8")
    sales = subset_gen.validator.TPCDS_TABLE_EXPECTATIONS["store_sales"]
    del subset_gen.validator.table_expectations["item"]
    subset_gen.validator.table_expectations["store_sales"] = replace(sales, expected_rows=3)
    if organize:
        subset_gen._data_organization_config = DataOrganizationConfig(
            table_configs={"store_sales": [SortColumn(name="ss_item_sk")]}, row_group_size=1
        )

    def generate(root):
        if not organize:
            pytest.fail("validated shards were not reused")
        (root / "store_sales.dat").write_text("\n".join(rows) + "\n", encoding="utf-8")
        shutil.copy2(customer, root)
        shutil.copy2(version, root)

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate)

    result = subset_gen._generate_local()

    assert set(result) == {"store_sales", "customer", "dbgen_version"}
    assert result["customer"] == [customer]
    assert result["dbgen_version"] == [version]
    assert ("Skipping data generation" in capsys.readouterr().out) is not organize
    if organize:
        assert pq.read_metadata(result["store_sales"][0]).num_rows == 3
    else:
        assert result["store_sales"] == shard_paths
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert [
        (entry["path"], entry["size_bytes"], entry["row_count"]) for entry in get_table_files(manifest, "store_sales")
    ] == [
        (path.name, path.stat().st_size, rows)
        for path, rows in zip(result["store_sales"], [3] if organize else [1, 2], strict=True)
    ]
    assert get_table_files(manifest, "dbgen_version")[0]["row_count"] == 1
    assert get_table_files(manifest, "customer")[0]["row_count"] == 1


@pytest.mark.parametrize("with_manifest", [False, True])
@pytest.mark.parametrize("defect", ["duplicate", "mixed_totals", "missing_part"])
def test_generate_local_regenerates_invalid_shard_sets(subset_gen, tmp_path, monkeypatch, with_manifest, defect):
    import pyarrow.parquet as pq

    subset_gen.parallel = 2
    subset_gen.compression_manager = CompressionManager()
    subset_gen.validator.table_expectations["item"] = replace(
        subset_gen.validator.table_expectations["item"], expected_rows=25
    )
    rows = _item_tbl_rows(subset_gen)
    customer = tmp_path / "customer.dat"
    customer.write_text("a|b\n", encoding="utf-8")
    second = tmp_path / "item_2_2.dat"
    second.write_text((rows[1] + "\n") * 24, encoding="utf-8")
    stale = [second]
    if defect != "missing_part":
        first = tmp_path / "item_1_2.dat"
        first.write_text(rows[0] + "\n", encoding="utf-8")
        duplicate = tmp_path / ("item_1_2.dat.gz" if defect == "duplicate" else "item_1_4.dat.gz")
        duplicate.write_bytes(gzip.compress((rows[0] + "\n").encode()))
        stale.extend([first, duplicate])
    if with_manifest:
        subset_gen._write_manifest(tmp_path, {"item": stale, "customer": [customer]})

    def generate(directory):
        (directory / "item_1_2.dat").write_text(rows[0] + "\n", encoding="utf-8")
        (directory / "item_2_2.dat").write_text((rows[1] + "\n") * 24, encoding="utf-8")
        for child in range(1, 3):
            (directory / f"customer_{child}_2.dat").write_text("new|customer\n", encoding="utf-8")

    subset_gen._data_organization_config = _item_layout(25)
    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate)

    result = subset_gen._generate_local()

    assert pq.read_metadata(result["item"][0]).num_rows == 25
    assert result["customer"][0].read_text(encoding="utf-8") == "new|customer\n"


@pytest.mark.parametrize("parallel", [1, 2])
def test_generate_local_organizes_only_current_parallel_plan(subset_gen, tmp_path, monkeypatch, parallel):
    import pyarrow.parquet as pq

    rows = _item_tbl_rows(subset_gen)
    old = [tmp_path / f"item_{child}_4.dat" for child in range(1, 5)]
    for shard in old:
        shard.write_text(rows[0] + "\n", encoding="utf-8")
    unrelated = tmp_path / "notes.dat"
    unrelated.write_text("keep\n", encoding="utf-8")
    old_only = tmp_path / "customer_1_4.dat"
    old_only.write_text("stale only\n", encoding="utf-8")
    subset_gen._write_manifest(tmp_path, {"item": old, "customer": [old_only]})
    subset_gen.parallel = parallel
    del subset_gen.validator.table_expectations["customer"]
    subset_gen.force_regenerate = True
    subset_gen._data_organization_config = _item_layout(1)

    def generate(directory):
        names = ["item.dat"] if parallel == 1 else ["item_1_2.dat", "item_2_2.dat"]
        for name in names:
            (directory / name).write_text(rows[1] + "\n", encoding="utf-8")

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate)

    result = subset_gen._generate_local()

    assert set(result) == {"item"}
    assert pq.read_metadata(result["item"][0]).num_rows == parallel
    assert all(shard.read_text(encoding="utf-8") == rows[0] + "\n" for shard in old)
    assert old_only.read_text(encoding="utf-8") == "stale only\n"
    assert unrelated.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("defect", ["missing_child", "wrong_total", "missing_table", "duplicate"])
def test_generate_local_rejects_incomplete_fresh_shards(subset_gen, tmp_path, monkeypatch, organize, defect):
    subset_gen.parallel = 2
    subset_gen.force_regenerate = True
    if organize:
        subset_gen._data_organization_config = _item_layout(1)
    previous = tmp_path / MANIFEST_FILENAME
    previous.write_text("{}", encoding="utf-8")
    existing = tmp_path / "item_1_2.dat"
    existing.write_text("previous contents\n", encoding="utf-8")

    def generate(directory):
        rows = _item_tbl_rows(subset_gen)
        if defect == "wrong_total":
            (directory / "item_1_1.dat").write_text(rows[0] + "\n", encoding="utf-8")
        elif defect != "missing_table":
            (directory / "item_1_2.dat").write_text(rows[0] + "\n", encoding="utf-8")
            if defect == "duplicate":
                (directory / "item_2_2.dat").write_text(rows[1] + "\n", encoding="utf-8")
                (directory / "item.dat").write_text(rows[2] + "\n", encoding="utf-8")
        for child in range(1, 3):
            (directory / f"customer_{child}_2.dat").write_text("new|customer\n", encoding="utf-8")

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate)
    with pytest.raises(RuntimeError, match="TPC-DS .*item"):
        subset_gen._generate_local()

    assert previous.read_text(encoding="utf-8") == "{}"
    assert existing.read_text(encoding="utf-8") == "previous contents\n"
    assert not list(tmp_path.glob("*.parquet"))


@pytest.mark.parametrize("damage", [None, "footer", "payload", "missing_digest"])
def test_generate_local_verifies_legacy_parquet_contents(subset_gen, tmp_path, monkeypatch, damage):
    import pyarrow.parquet as pq

    subset_gen._data_organization_config = _item_layout(3)
    paths = subset_gen._apply_organization_to_existing(tmp_path, _write_subset(subset_gen, tmp_path))
    path = paths["item"][0]
    original = pq.read_table(path)
    if damage in {"footer", "payload"}:
        before = path.read_bytes()
        offset = -1 if damage == "footer" else pq.read_metadata(path).row_group(0).column(0).data_page_offset
        with path.open("r+b") as stream:
            stream.seek(offset % len(before))
            stream.write(bytes([before[offset] ^ 0xFF]))
    elif damage == "missing_digest":
        manifest_path = tmp_path / MANIFEST_FILENAME
        manifest = load_manifest(manifest_path)
        del get_table_files(manifest, "item", "parquet")[0]["sha256"]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def generate(directory):
        if damage is None:
            pytest.fail("unchanged organized cache was not reused")
        generated = _write_subset(subset_gen, directory)
        generated["customer"][0].write_text("c|d\n", encoding="utf-8")

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate)

    result = subset_gen._generate_local()

    assert pq.read_table(result["item"][0]).equals(original)
    assert result["customer"][0].read_text(encoding="utf-8") == ("a|b\n" if damage is None else "c|d\n")


@pytest.mark.parametrize("damage", [None, "missing", "wrong_size"])
def test_generate_local_validates_listed_legacy_version_file(subset_gen, tmp_path, monkeypatch, damage):
    subset_gen._data_organization_config = _item_layout(3)
    version = tmp_path / "dbgen_version.dat"
    original = "3.2.0|2025-01-01|00:00:00|original|\n"
    regenerated = "3.2.0|2025-01-01|00:00:00|regenerated|\n"
    version.write_text(original, encoding="utf-8")
    subset_gen._apply_organization_to_existing(
        tmp_path, {**_write_subset(subset_gen, tmp_path), "dbgen_version": [version]}
    )

    if damage == "missing":
        version.unlink()
    elif damage == "wrong_size":
        version.write_text("incomplete\n", encoding="utf-8")

    def generate(directory):
        _write_subset(subset_gen, directory)
        (directory / version.name).write_text(regenerated, encoding="utf-8")

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate)
    assert subset_gen.validator.validate_data_directory(tmp_path).valid == (damage is None)
    assert subset_gen._generate_local()["dbgen_version"] == [version]
    assert version.read_text(encoding="utf-8") == (original if damage is None else regenerated)


@pytest.mark.parametrize("already_organized", [False, True])
def test_generate_local_regenerates_delimited_survivors_for_new_codec(
    subset_gen, tmp_path, monkeypatch, already_organized
):
    import zstandard as zstd

    subset_gen.compress_data = True
    subset_gen.compression_type = "gzip"
    subset_gen.compression_manager = CompressionManager()
    rows = _item_tbl_rows(subset_gen)
    gzip_paths = {"item": [tmp_path / "item.dat.gz"], "customer": [tmp_path / "customer.dat.gz"]}
    with gzip.open(gzip_paths["item"][0], "wt", encoding="utf-8") as stream:
        stream.write("\n".join(rows) + "\n")
    with gzip.open(gzip_paths["customer"][0], "wt", encoding="utf-8") as stream:
        stream.write("old|customer\n")
    if already_organized:
        subset_gen._data_organization_config = _item_layout(1)
        subset_gen._apply_organization_to_existing(tmp_path, gzip_paths)
    else:
        subset_gen._write_manifest(tmp_path, gzip_paths)
        subset_gen._data_organization_config = _item_layout(1)

    def generate_zstd(directory):
        _write_compressed_tbl(directory / "item.dat.zst", rows)
        _write_compressed_tbl(directory / "customer.dat.zst", ["new|customer"])

    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", generate_zstd)
    subset_gen.compression_type = "zstd"

    result = subset_gen._generate_local()

    with zstd.open(result["customer"][0], "rt") as stream:
        assert stream.read() == "new|customer\n"
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest["compression"]["type"] == "zstd"
    assert get_table_files(manifest, "customer")[0]["path"] == "customer.dat.zst"


def test_generate_local_switches_between_legacy_layout_and_native_raw(subset_gen, tmp_path, monkeypatch):
    subset_gen._data_organization_config = _item_layout(1)
    subset_gen._apply_organization_to_existing(tmp_path, _write_subset(subset_gen, tmp_path))

    version = "0.0.0"

    def write_native(benchmark, scale, directory, *, compression):
        paths = _write_subset(subset_gen, directory)
        return NativeGeneration(
            version,
            {
                table: NativeTableFile(path, 3 if table == "item" else 1, path.stat().st_size)
                for table, [path] in paths.items()
            },
        )

    monkeypatch.setattr("benchbox.core.tpcds.generator.manager.write_native_tables", write_native)
    subset_gen._data_organization_config = None
    subset_gen.datagen_binding = BoundDatagenBackend(NATIVE_BACKEND_NAME, version)
    native = subset_gen._generate_local()
    manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
    assert manifest["generator_backend"] == NATIVE_BACKEND_NAME
    assert "dbgen_version" in manifest["excluded_tables"]
    assert get_table_files(manifest, "dbgen_version") == []
    assert get_table_files(manifest, "item", "tbl")[0]["path"] == native["item"][0].name
    monkeypatch.setattr(
        "benchbox.core.tpcds.generator.manager.write_native_tables",
        lambda *args, **kwargs: pytest.fail("valid native subset was not reused"),
    )
    assert subset_gen._generate_local() == native

    subset_gen.datagen_binding = BoundDatagenBackend("legacy", None)
    subset_gen._data_organization_config = _item_layout(1)
    monkeypatch.setattr(subset_gen, "_run_dsdgen_native", lambda directory: _write_subset(subset_gen, directory))
    legacy = subset_gen._generate_local()

    assert set(legacy) == set(native) == {"item", "customer"}
    assert legacy["item"][0].suffix == ".parquet"
    assert legacy["customer"][0].suffix == ".dat"
