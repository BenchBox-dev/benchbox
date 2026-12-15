#!/usr/bin/env python3

import gzip
import json
import tempfile
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.core.tpcds.c_tools import tpcds_option
from benchbox.core.tpcds.generator import TPCDSDataGenerator
from benchbox.core.tpcds.schema import TABLES_BY_NAME
from benchbox.utils.data_validation import TableExpectation

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestTPCDSStreamingCompression:
    @pytest.fixture
    def temp_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            yield Path(tmpdir)

    @pytest.fixture
    def mock_dsdgen_path(self, temp_dir):
        dsdgen_exe = temp_dir / "dsdgen"
        dsdgen_exe.write_text("#!/bin/bash\necho 'mock dsdgen'")
        dsdgen_exe.chmod(0o755)
        return dsdgen_exe

    def test_streaming_compression_enabled(self, temp_dir, mock_dsdgen_path):
        with patch.object(TPCDSDataGenerator, "_find_or_build_dsdgen") as mock_find:
            mock_find.return_value = mock_dsdgen_path

            generator = TPCDSDataGenerator(
                scale_factor=1.0,
                output_dir=temp_dir,
                compression_type="zstd",
                compress_data=True,
                force_regenerate=True,
            )

            with patch.object(generator, "_run_streaming_dsdgen") as mock_streaming:
                with patch.object(generator, "_copy_distribution_files"):
                    generator._run_single_threaded_dsdgen(temp_dir)
                    mock_streaming.assert_called_once_with(temp_dir)

    def test_file_based_fallback_when_no_compression(self, temp_dir, mock_dsdgen_path):
        with patch.object(TPCDSDataGenerator, "_find_or_build_dsdgen") as mock_find:
            mock_find.return_value = mock_dsdgen_path

            generator = TPCDSDataGenerator(
                scale_factor=1.0,
                output_dir=temp_dir,
                compression_type="none",
                compress_data=False,
                force_regenerate=True,
            )

            with patch.object(generator, "_run_file_based_dsdgen") as mock_file_based:
                with patch.object(generator, "_copy_distribution_files"):
                    generator._run_single_threaded_dsdgen(temp_dir)
                    mock_file_based.assert_called_once_with(temp_dir)

    def test_parent_child_table_handling(self, temp_dir, mock_dsdgen_path):
        with patch.object(TPCDSDataGenerator, "_find_or_build_dsdgen") as mock_find:
            mock_find.return_value = mock_dsdgen_path

            generator = TPCDSDataGenerator(
                scale_factor=1.0,
                output_dir=temp_dir,
                compression_type="zstd",
                compress_data=True,
                force_regenerate=True,
            )

            with patch.object(generator, "_generate_parent_table_with_children") as mock_parent:
                with patch.object(generator, "_copy_distribution_files"):
                    generator._generate_table_with_streaming(temp_dir, "catalog_sales")
                    mock_parent.assert_called_once_with(temp_dir, "catalog_sales", ["catalog_returns"])

            with patch.object(generator, "_generate_single_table_streaming") as mock_single:
                with patch.object(generator, "_copy_distribution_files"):
                    generator._generate_table_with_streaming(temp_dir, "customer")
                    mock_single.assert_called_once_with(temp_dir, "customer")

    def test_parallel_streaming_compression(self, temp_dir, mock_dsdgen_path):
        with patch.object(TPCDSDataGenerator, "_find_or_build_dsdgen") as mock_find:
            mock_find.return_value = mock_dsdgen_path

            generator = TPCDSDataGenerator(
                scale_factor=1.0,
                output_dir=temp_dir,
                parallel=2,
                compression_type="zstd",
                compress_data=True,
                force_regenerate=True,
            )

            with patch.object(generator, "_run_parallel_streaming_dsdgen") as mock_parallel:
                with patch.object(generator, "_copy_distribution_files"):
                    generator._run_parallel_dsdgen(temp_dir)
                    mock_parallel.assert_called_once_with(temp_dir)

    def test_compression_filename_generation(self, temp_dir, mock_dsdgen_path):
        with patch.object(TPCDSDataGenerator, "_find_or_build_dsdgen") as mock_find:
            mock_find.return_value = mock_dsdgen_path

            generator = TPCDSDataGenerator(
                scale_factor=1.0,
                output_dir=temp_dir,
                compression_type="zstd",
                compress_data=True,
                force_regenerate=True,
            )

            filename = generator.get_compressed_filename("customer.dat")
            assert filename == "customer.dat.zst"

            assert generator.should_use_compression()

    def test_generated_files_mapping(self, temp_dir, mock_dsdgen_path):
        with patch.object(TPCDSDataGenerator, "_find_or_build_dsdgen") as mock_find:
            mock_find.return_value = mock_dsdgen_path

            generator = TPCDSDataGenerator(
                scale_factor=1.0,
                output_dir=temp_dir,
                compression_type="zstd",
                compress_data=True,
                force_regenerate=True,
            )

            table_names = ["customer", "item", "store_sales", "catalog_sales"]

            def fake_dsdgen(output_dir):
                for table in table_names:
                    (output_dir / f"{table}.dat.zst").write_text(f"compressed {table} data")

            with patch.object(generator, "_run_dsdgen_native", side_effect=fake_dsdgen):
                with patch.object(generator, "should_use_compression", return_value=True):
                    with patch.object(generator, "get_compressor") as mock_compressor:
                        mock_compressor.return_value.get_file_extension.return_value = ".zst"

                        result = generator._generate_local(temp_dir)

                        assert isinstance(result, dict)
                        for table_paths in result.values():
                            assert isinstance(table_paths, list), "Expected list of paths"
                            for file_path in table_paths:
                                assert str(file_path).endswith(".zst"), f"Expected .zst file, got {file_path}"


def test_streaming_compression_integration():
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        generator = TPCDSDataGenerator(
            scale_factor=1.0,
            output_dir=temp_path,
            verbose=False,
            parallel=1,
            force_regenerate=True,
            compression_type="zstd",
            compress_data=True,
        )

        try:
            assert hasattr(generator, "_run_streaming_dsdgen")
            assert hasattr(generator, "_generate_table_with_streaming")
            assert hasattr(generator, "_generate_single_table_streaming")
            assert hasattr(generator, "_generate_parent_table_with_children")
            assert generator.should_use_compression()
            assert generator.get_compressed_filename("test.dat") == "test.dat.zst"
        except Exception as e:
            if "dsdgen" not in str(e):
                raise e


@pytest.mark.parametrize("exit_code", [0, 1])
def test_empty_filter_output_requires_success(tmp_path, monkeypatch, exit_code):
    monkeypatch.setattr(TPCDSDataGenerator, "_find_or_build_dsdgen", lambda self: tmp_path / "dsdgen")
    generator = TPCDSDataGenerator(
        scale_factor=1.0, output_dir=tmp_path, parallel=2, compress_data=True, compression_type="gzip"
    )

    @contextmanager
    def stream_child(cmd, **kwargs):
        child = int(cmd[cmd.index(tpcds_option("child")) + 1])
        yield SimpleNamespace(
            stdout=BytesIO(b"1|123456789|\n" if child == 1 else b""),
            stderr=None,
            returncode=0 if child == 1 else exit_code,
            wait=lambda: None,
        )

    monkeypatch.setattr("benchbox.core.tpcds.generator.streaming.stream_child", stream_child)
    generator._generate_single_table_chunk_streaming(tmp_path, "customer", 1)
    if exit_code:
        with pytest.raises(RuntimeError, match="exit code 1"):
            generator._generate_single_table_chunk_streaming(tmp_path, "customer", 2)
    else:
        generator._generate_single_table_chunk_streaming(tmp_path, "customer", 2)

    paths = generator._gather_existing_table_files(tmp_path)
    generator._write_manifest(tmp_path, paths)
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert paths == {"customer": [tmp_path / "customer_1_2.dat.gz"]}
    assert manifest.get("tpcds_empty_shards", {}) == ({} if exit_code else {"customer": ["customer_2_2.dat"]})


@pytest.mark.parametrize("compress_data", [False, True])
@pytest.mark.parametrize("missing_output", ["nonempty", "probe_failed", "empty_file", "empty_stream", "empty_group"])
def test_parallel_returns_shard_reuse(tmp_path, monkeypatch, compress_data, missing_output):
    generator_options = {
        "scale_factor": 1.0,
        "output_dir": tmp_path,
        "parallel": 2,
        "compress_data": compress_data,
        "compression_type": "gzip" if compress_data else "none",
    }

    def make_generator(**options):
        generator = TPCDSDataGenerator(**generator_options, **options)
        generator.validator.table_expectations = {
            "store_sales": TableExpectation(
                "store_sales", 1 if missing_output == "empty_group" else 2, ["store_sales.dat"]
            ),
            "store_returns": TableExpectation("store_returns", 1, ["store_returns.dat"]),
            "reason": TableExpectation("reason", 2, ["reason.dat"]),
        }
        return generator

    calls = []
    observed_probes = []
    sales_row = ("|".join(["123456789"] * len(TABLES_BY_NAME["store_sales"].columns)) + "\n").encode()
    returns_row = ("|".join(["123456789"] * len(TABLES_BY_NAME["store_returns"].columns)) + "\n").encode()

    def run_dsdgen(cmd, *, cwd, **kwargs):
        child = int(cmd[cmd.index(tpcds_option("child")) + 1])
        calls.append(child)
        reason = f"{child}|AAAAAAAAAAAAAAAA|reason {child}|\n".encode()
        if compress_data:
            (cwd / f"reason_{child}_2.dat.gz").write_bytes(gzip.compress(reason))
        else:
            (cwd / f"reason_{child}_2.dat").write_bytes(reason)
        if child == 1 or missing_output != "empty_group":
            (cwd / f"store_sales_{child}_2.dat").write_bytes(sales_row)
        if child == 1:
            (cwd / "store_returns_1_2.dat").write_bytes(returns_row)
        elif missing_output == "empty_file":
            (cwd / "store_returns_2_2.dat").touch()

    @contextmanager
    def probe_dsdgen(cmd, **kwargs):
        table = cmd[cmd.index(tpcds_option("table")) + 1]
        child = cmd[cmd.index(tpcds_option("child")) + 1]
        observed_probes.append((table, child))
        output = b"" if missing_output == "empty_group" else sales_row
        if missing_output == "nonempty":
            output += returns_row
        yield SimpleNamespace(
            stdout=BytesIO(output),
            terminate=lambda: None,
            wait=lambda: int(missing_output == "probe_failed"),
        )

    def generate_compressed(directory):
        for child in (1, 2):
            generator._generate_parent_table_chunk_with_children(directory, "store_sales", child, ["store_returns"])

    (tmp_path / "dsdgen").touch()
    monkeypatch.setattr(TPCDSDataGenerator, "_find_or_build_dsdgen", lambda self: tmp_path / "dsdgen")
    monkeypatch.setattr(TPCDSDataGenerator, "_get_sample_data_dir", lambda self: None)
    monkeypatch.setattr(
        TPCDSDataGenerator, "_known_table_names", lambda self: ["store_sales", "store_returns", "reason"]
    )
    monkeypatch.setattr("benchbox.core.tpcds.generator.runner.run_child", run_dsdgen)
    monkeypatch.setattr("benchbox.core.tpcds.generator.streaming.run_child", run_dsdgen)
    monkeypatch.setattr("benchbox.core.tpcds.generator.streaming.stream_child", probe_dsdgen)
    generator = make_generator()
    if compress_data:
        monkeypatch.setattr(generator, "_run_dsdgen_native", generate_compressed)

    manifest_path = tmp_path / "_datagen_manifest.json"
    if missing_output in {"nonempty", "probe_failed"}:
        with pytest.raises(RuntimeError, match="TPC-DS shards: store_returns_2_2.dat"):
            generator.generate()
        assert observed_probes == [("store_sales", "2")]
        assert not manifest_path.exists()
        assert not list(tmp_path.glob("store_returns*"))
        return

    generated = generator.generate()
    assert observed_probes == ([] if missing_output == "empty_file" else [("store_sales", "2")])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_shard = tmp_path / ("store_returns_1_2.dat.gz" if compress_data else "store_returns_1_2.dat")
    assert generated["store_returns"] == [expected_shard]
    assert generator.validator.validate_data_directory(tmp_path).valid
    expected_empty = {"store_returns": ["store_returns_2_2.dat"]}
    if missing_output == "empty_group":
        expected_empty["store_sales"] = ["store_sales_2_2.dat"]
    assert manifest["tpcds_empty_shards"] == expected_empty
    assert make_generator().generate() == generated
    layout = DataOrganizationConfig(table_configs={"reason": [SortColumn(name="r_reason_sk")]})
    organized = make_generator(data_organization=layout).generate()
    assert organized["reason"][0].suffix == ".parquet"
    assert organized["store_returns"] == [expected_shard]
    assert make_generator(data_organization=layout).generate() == organized
    assert sorted(calls) == [1, 2]


@patch("benchbox.core.tpcds.generator.TPCDSDataGenerator._find_or_build_dsdgen")
def test_generate_local_prefers_data_organization_over_compression(mock_find_dsdgen, tmp_path: Path):
    dsdgen_exe = tmp_path / "dsdgen"
    dsdgen_exe.write_text("#!/bin/bash\necho 'mock dsdgen'", encoding="utf-8")
    dsdgen_exe.chmod(0o755)
    mock_find_dsdgen.return_value = dsdgen_exe

    data_org = DataOrganizationConfig(sort_columns=[SortColumn(name="c_customer_sk")], compression="none")
    generator = TPCDSDataGenerator(
        scale_factor=1.0,
        output_dir=tmp_path,
        compress_data=True,
        compression_type="zstd",
        data_organization=data_org,
        force_regenerate=True,
    )

    raw_customer = tmp_path / "customer.dat"
    raw_customer.write_text("stale|\n", encoding="utf-8")

    def generate(directory):
        (directory / raw_customer.name).write_text("1|name|\n", encoding="utf-8")

    organized = tmp_path / "customer.parquet"
    organized.write_text("placeholder", encoding="utf-8")

    with (
        patch.object(generator.validator, "should_regenerate_data", return_value=(True, None)),
        patch.object(generator, "_run_dsdgen_native", side_effect=generate),
        patch.object(generator, "_apply_data_organization", return_value={"customer": [organized]}) as mock_apply,
        patch.object(generator, "_compress_raw_dat_files") as mock_compress,
        patch.object(generator, "_validate_file_format_consistency") as mock_validate,
        patch.object(generator, "_write_manifest") as mock_manifest,
    ):
        result = generator._generate_local(tmp_path)

    assert result == {"customer": [organized]}
    assert raw_customer.read_text(encoding="utf-8") == "1|name|\n"
    assert mock_apply.call_args.args == (tmp_path, {"customer": [raw_customer]})
    mock_compress.assert_not_called()
    mock_validate.assert_not_called()
    assert mock_manifest.call_args.args == (tmp_path, result)
