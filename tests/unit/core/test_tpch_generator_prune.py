from pathlib import Path
from unittest.mock import patch

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.tpch.generator import TPCHDataGenerator
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, get_table_files, load_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


@patch("benchbox.core.tpch.generator.TPCHDataGenerator._find_or_build_dbgen")
def test_regeneration_publishes_new_files_without_touching_previous_data(mock_find_dbgen, tmp_path):
    mock_find_dbgen.return_value = Path("/tmp/dbgen")
    generator = TPCHDataGenerator(output_dir=tmp_path, force_regenerate=True, compress_data=False)
    legacy_path = tmp_path / "region.tbl"
    legacy_path.write_bytes(b"legacy flat data\n")
    payloads = iter([b"1|AFRICA|first\n", b"2|AMERICA|second\n"])

    def generate_region(output_dir):
        (output_dir / "region.tbl").write_bytes(next(payloads))

    with patch.object(generator, "_run_dbgen_native", side_effect=generate_region):
        first = generator.generate()["region"]
        second = generator.generate()["region"]

    manifest_path = tmp_path / MANIFEST_FILENAME
    (entry,) = get_table_files(load_manifest(manifest_path), "region")
    assert tmp_path / entry["path"] == second
    assert entry["row_count"] == 1
    assert first != second
    assert first.read_bytes() == b"1|AFRICA|first\n"
    assert second.read_bytes() == b"2|AMERICA|second\n"
    assert legacy_path.read_bytes() == b"legacy flat data\n"

    manifest_before_failure = manifest_path.read_bytes()

    def fail_after_writing(output_dir):
        (output_dir / "region.tbl").write_bytes(b"incomplete")
        raise RuntimeError("dbgen interrupted")

    with (
        patch.object(generator, "_run_dbgen_native", side_effect=fail_after_writing),
        pytest.raises(RuntimeError, match="dbgen interrupted"),
    ):
        generator.generate()

    assert manifest_path.read_bytes() == manifest_before_failure
    assert second.read_bytes() == b"2|AMERICA|second\n"


@pytest.mark.parametrize("compress_data", [False, True])
@patch("benchbox.core.tpch.generator.TPCHDataGenerator._find_or_build_dbgen", return_value=Path("/tmp/dbgen"))
def test_organized_generation_publishes_and_reuses_both_formats(mock_find_dbgen, tmp_path, compress_data):
    from pyarrow.parquet import read_table

    generator = TPCHDataGenerator(
        output_dir=tmp_path,
        compress_data=compress_data,
        compression_type="gzip" if compress_data else "none",
        data_organization=DataOrganizationConfig(table_configs={"region": [SortColumn(name="r_regionkey")]}),
    )

    def generate_region(output_dir):
        (output_dir / "region.tbl").write_bytes(b"2|AMERICA|comment|\n1|AFRICA|comment|\n")

    with (
        patch.object(generator, "_run_dbgen_native", side_effect=generate_region),
        patch.object(generator.validator, "should_regenerate_data", return_value=(False, None)),
    ):
        first = generator.generate()["region"]
        manifest = load_manifest(tmp_path / MANIFEST_FILENAME)
        (organized_entry,) = get_table_files(manifest, "region")
        (raw_entry,) = get_table_files(manifest, "region", "tbl")
        raw_path = tmp_path / raw_entry["path"]

        assert first == tmp_path / organized_entry["path"]
        assert read_table(first)["r_regionkey"].to_pylist() == [1, 2]
        assert generator.manifest_matches_datagen_identity(manifest)
        assert manifest["parquet_writer"] == "pyarrow-organized-v2"
        assert manifest["parquet_row_group_size"] == generator._data_organization_config.row_group_size
        assert raw_entry["row_count"] == organized_entry["row_count"] == 2
        assert raw_path.name == ("region.tbl.gz" if compress_data else "region.tbl")
        if compress_data:
            import gzip

            assert gzip.decompress(raw_path.read_bytes()) == b"2|AMERICA|comment\n1|AFRICA|comment\n"
        else:
            assert raw_path.read_bytes() == b"2|AMERICA|comment\n1|AFRICA|comment\n"
        assert generator.generate()["region"] == first

        raw_path.unlink()
        replacement = generator.generate()["region"]
        assert replacement != first
        assert first.is_file()
        assert read_table(replacement)["r_regionkey"].to_pylist() == [1, 2]


@patch("benchbox.core.tpch.generator.TPCHDataGenerator._find_or_build_dbgen")
def test_build_schema_registry_includes_tpch_columns(mock_find_dbgen, tmp_path: Path):
    mock_find_dbgen.return_value = Path("/tmp/dbgen")
    generator = TPCHDataGenerator(output_dir=tmp_path)

    schema_registry = generator._build_schema_registry()

    assert "lineitem" in schema_registry
    column_names = [column["name"] for column in schema_registry["lineitem"]["columns"]]
    assert "l_shipdate" in column_names
