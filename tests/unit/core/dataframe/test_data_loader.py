# Copyright 2026 Joe Harris / BenchBox Project

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.dataframe.capabilities import DataFormat
from benchbox.core.dataframe.data_loader import (
    DATAFRAME_CACHE_VERSION,
    CacheManifest,
    ConversionStatus,
    DataCache,
    DataFrameDataLoader,
    DataLoadResult,
    FormatConverter,
    LoadedTable,
    SchemaMapper,
    get_tpch_column_names,
)
from benchbox.core.dataframe.tuning.write_config import (
    DataFrameWriteConfiguration,
    SortColumn,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestSchemaMapper:
    def test_get_column_names(self):

        try:
            from benchbox.core.tpch.schema import CUSTOMER

            names = SchemaMapper.get_column_names(CUSTOMER)

            assert len(names) == 8
            assert names[0] == "c_custkey"
            assert "c_name" in names
            assert "c_mktsegment" in names
        except ImportError:
            pytest.skip("TPC-H schema not available")

    def test_get_polars_schema(self):

        try:
            from benchbox.core.tpch.schema import LINEITEM

            schema = SchemaMapper.get_polars_schema(LINEITEM)

            assert schema["l_orderkey"] == "Int64"
            assert schema["l_quantity"] == "Float64"
            assert schema["l_returnflag"] == "Utf8"
            assert schema["l_shipdate"] == "Date"
        except ImportError:
            pytest.skip("TPC-H schema not available")

    def test_get_pandas_schema(self):

        try:
            from benchbox.core.tpch.schema import ORDERS

            schema = SchemaMapper.get_pandas_schema(ORDERS)

            assert schema["o_orderkey"] == "int64"
            assert schema["o_totalprice"] == "float64"
            assert schema["o_orderstatus"] == "object"
            assert schema["o_orderdate"] == "datetime64[ns]"
        except ImportError:
            pytest.skip("TPC-H schema not available")

    def test_get_pyarrow_schema(self):

        try:
            from benchbox.core.tpch.schema import SUPPLIER

            schema = SchemaMapper.get_pyarrow_schema(SUPPLIER)

            assert schema["s_suppkey"] == "int64"
            assert schema["s_acctbal"] == "float64"
            assert schema["s_name"] == "string"
        except ImportError:
            pytest.skip("TPC-H schema not available")


class TestFormatConverter:
    def test_convert_csv_to_parquet_basic(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("a,b,c\n1,2,3\n4,5,6\n")

            parquet_path = tmpdir / "test.parquet"

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2
            assert parquet_path.exists()

    def test_convert_declared_string_columns_survive_production_load_path(self):
        import pyarrow.parquet as pq

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            tbl_path = tmpdir / "codes.tbl"
            tbl_path.write_text("007|\n010|\n100|\n")
            parquet_path = tmpdir / "codes.parquet"

            class _DeclaredStringBenchmark:
                name = "declared_string_fixture"

                def get_schema(self):
                    return {
                        "codes": {
                            "columns": [
                                {"name": "code", "type": "VARCHAR"},
                                {"name": "note", "type": "TEXT"},
                            ]
                        }
                    }

            benchmark = _DeclaredStringBenchmark()
            loader = DataFrameDataLoader(platform="polars")

            pyarrow_types = loader._get_pyarrow_types(benchmark)
            derived_types = pyarrow_types["codes"]
            assert derived_types["code"] == "string", (
                f"production loader must derive a string Arrow type for the declared "
                f"VARCHAR column; got {derived_types.get('code')!r}"
            )
            assert derived_types["note"] == "string", (
                f"production loader must derive a string Arrow type for the declared "
                f"TEXT column; got {derived_types.get('note')!r}"
            )

            null_markers = loader._get_null_markers(benchmark, {"codes": tbl_path})
            assert null_markers["codes"] == "", (
                f"a .tbl source should resolve to the empty->NULL marker; got {null_markers['codes']!r}"
            )

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=tbl_path,
                target_path=parquet_path,
                column_names=["code", "note"],
                delimiter="|",
                column_types=derived_types,
                null_marker=null_markers["codes"],
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 3
            table = pq.read_table(parquet_path)
            assert table.column("code").to_pylist() == ["007", "010", "100"]
            assert str(table.schema.field("note").type) in {"string", "large_string"}

    def test_convert_tbl_file(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            tbl_path = tmpdir / "test.tbl"
            tbl_path.write_text("1|Alice|100.00|\n2|Bob|200.00|\n")

            parquet_path = tmpdir / "test.parquet"
            column_names = ["id", "name", "amount"]

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=tbl_path,
                target_path=parquet_path,
                column_names=column_names,
                delimiter="|",
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2

    def test_convert_tbl_file_without_trailing_delimiter(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            tbl_path = tmpdir / "test.tbl"
            tbl_path.write_text("1|Alice|100.00\n2|Bob|200.00\n")

            parquet_path = tmpdir / "test.parquet"
            column_names = ["id", "name", "amount"]

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=tbl_path,
                target_path=parquet_path,
                column_names=column_names,
                delimiter="|",
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2

    def test_convert_compressed_tbl_file(self):

        zstd = pytest.importorskip("zstandard")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            tbl_path = tmpdir / "test.tbl"
            tbl_path.write_text("1|Alice|100.00|\n2|Bob|200.00|\n")

            compressed_path = tmpdir / "test.tbl.zst"
            compressor = zstd.ZstdCompressor(level=3)
            with open(tbl_path, "rb") as f_in, open(compressed_path, "wb") as f_out:
                compressor.copy_stream(f_in, f_out)

            parquet_path = tmpdir / "test.parquet"
            column_names = ["id", "name", "amount"]

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=compressed_path,
                target_path=parquet_path,
                column_names=column_names,
                delimiter="|",
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2

    def test_convert_creates_parent_dirs(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("x,y\n1,2\n")

            parquet_path = tmpdir / "nested" / "deep" / "test.parquet"

            status, _ = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
            )

            assert status == ConversionStatus.SUCCESS
            assert parquet_path.exists()

    def test_convert_nonexistent_file(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=tmpdir / "nonexistent.csv",
                target_path=tmpdir / "out.parquet",
            )

            assert status == ConversionStatus.FAILED
            assert row_count == 0

    def test_convert_csv_to_parquet_date_column_types(self):
        import pyarrow.parquet as pq

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            tbl_path = tmpdir / "lineitem.tbl"
            tbl_path.write_text(
                "1|100|50|1|17.0|100.00|0.04|0.02|N|O|1996-03-13|1996-02-12|1996-03-22|DELIVER IN PERSON|TRUCK|comment|\n"
                "1|200|50|2|36.0|200.00|0.09|0.06|N|O|1996-04-12|1996-02-28|1996-04-20|TAKE BACK RETURN|MAIL|comment|\n"
            )

            parquet_path = tmpdir / "lineitem.parquet"
            column_names = [
                "l_orderkey",
                "l_partkey",
                "l_suppkey",
                "l_linenumber",
                "l_quantity",
                "l_extendedprice",
                "l_discount",
                "l_tax",
                "l_returnflag",
                "l_linestatus",
                "l_shipdate",
                "l_commitdate",
                "l_receiptdate",
                "l_shipinstruct",
                "l_shipmode",
                "l_comment",
            ]
            column_types = {
                "l_orderkey": "int64",
                "l_partkey": "int64",
                "l_suppkey": "int64",
                "l_linenumber": "int64",
                "l_quantity": "float64",
                "l_extendedprice": "float64",
                "l_discount": "float64",
                "l_tax": "float64",
                "l_returnflag": "string",
                "l_linestatus": "string",
                "l_shipdate": "date32",
                "l_commitdate": "date32",
                "l_receiptdate": "date32",
                "l_shipinstruct": "string",
                "l_shipmode": "string",
                "l_comment": "string",
            }

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=tbl_path,
                target_path=parquet_path,
                column_names=column_names,
                delimiter="|",
                column_types=column_types,
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2

            table = pq.read_table(parquet_path)
            schema = table.schema

            import pyarrow as pa

            assert schema.field("l_shipdate").type == pa.date32()
            assert schema.field("l_commitdate").type == pa.date32()
            assert schema.field("l_receiptdate").type == pa.date32()

            shipdate_col = table.column("l_shipdate")
            assert shipdate_col[0].as_py() == __import__("datetime").date(1996, 3, 13)

    def test_convert_csv_inferred_time_column_written_as_string(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            csv_path = tmpdir / "order_lines.csv"
            csv_path.write_text("order_id,order_time,quantity\n1,08:30:00,2\n2,14:45:15,1\n3,23:59:59,5\n")
            parquet_path = tmpdir / "order_lines.parquet"

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                column_names=["order_id", "order_time", "quantity"],
                delimiter=",",
                has_header=True,
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 3

            table = pq.read_table(parquet_path)
            assert table.schema.field("order_time").type == pa.string()
            assert table.column("order_time").to_pylist() == ["08:30:00", "14:45:15", "23:59:59"]
            for field in table.schema:
                assert not pa.types.is_time32(field.type), field.name
                assert not pa.types.is_time64(field.type), field.name

    def test_coerce_time_columns_to_string_preserves_other_types(self):
        import pyarrow as pa

        table = pa.table(
            {
                "id": pa.array([1, 2], type=pa.int64()),
                "day": pa.array([18628, 18629], type=pa.date32()),
                "at": pa.array([8 * 3600, 86399], type=pa.time32("s")),
            }
        )
        coerced = FormatConverter._coerce_time_columns_to_string(table)
        assert coerced.schema.field("at").type == pa.string()
        assert coerced.column("at").to_pylist() == ["08:00:00", "23:59:59"]
        assert coerced.schema.field("id").type == pa.int64()
        assert coerced.schema.field("day").type == pa.date32()

        plain = pa.table({"id": pa.array([1], type=pa.int64())})
        assert FormatConverter._coerce_time_columns_to_string(plain).schema == plain.schema

    def test_coerce_time64_micros_and_nulls_to_string(self):
        import datetime

        import pyarrow as pa

        table = pa.table(
            {
                "at": pa.array(
                    [datetime.time(12, 34, 56, 789123), None],
                    type=pa.time64("us"),
                ),
            }
        )
        coerced = FormatConverter._coerce_time_columns_to_string(table)
        assert coerced.schema.field("at").type == pa.string()
        assert coerced.column("at").to_pylist() == ["12:34:56.789123", None]

    def test_sql_type_to_pyarrow_covers_type_families(self):
        assert SchemaMapper.sql_type_to_pyarrow("TEXT") == "string"
        assert SchemaMapper.sql_type_to_pyarrow("text not null") == "string"
        assert SchemaMapper.sql_type_to_pyarrow("STRING") == "string"
        assert SchemaMapper.sql_type_to_pyarrow("VARCHAR(12)") == "string"
        assert SchemaMapper.sql_type_to_pyarrow("CHARACTER VARYING") == "string"
        assert SchemaMapper.sql_type_to_pyarrow("BIGINT") == "int64"
        assert SchemaMapper.sql_type_to_pyarrow("INTEGER") == "int64"
        assert SchemaMapper.sql_type_to_pyarrow("NUMERIC(10,2)") == "float64"
        assert SchemaMapper.sql_type_to_pyarrow("DOUBLE PRECISION") == "float64"
        assert SchemaMapper.sql_type_to_pyarrow("DATE") == "date32"
        assert SchemaMapper.sql_type_to_pyarrow("TIMESTAMP") == "timestamp[us]"
        assert SchemaMapper.sql_type_to_pyarrow("TIME") == "string"
        assert SchemaMapper.sql_type_to_pyarrow("SOMEWEIRDTYPE") is None

    def test_convert_csv_null_marker_controls_empty_string_vs_null(self):
        import pyarrow.parquet as pq

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            csv_path = tmpdir / "t.csv"
            csv_path.write_text("1|\n2|hello\n")
            column_names = ["id", "note"]
            column_types = {"id": "int64", "note": "string"}

            keep = tmpdir / "keep.parquet"
            status, _ = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=keep,
                column_names=column_names,
                delimiter="|",
                column_types=column_types,
                null_marker=None,
            )
            assert status == ConversionStatus.SUCCESS
            note_keep = pq.read_table(keep).column("note").to_pylist()
            assert note_keep == ["", "hello"]

            nulled = tmpdir / "nulled.parquet"
            status, _ = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=nulled,
                column_names=column_names,
                delimiter="|",
                column_types=column_types,
                null_marker="",
            )
            assert status == ConversionStatus.SUCCESS
            note_nulled = pq.read_table(nulled).column("note").to_pylist()
            assert note_nulled == [None, "hello"]

    def test_convert_tbl_with_column_types_casts_dates(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            tbl_path = tmpdir / "orders.tbl"
            tbl_path.write_text(
                "1|370|O|172799.49|1996-01-02|5-LOW|Clerk#000000951|0|comment|\n"
                "2|781|O|38426.09|1996-12-01|1-URGENT|Clerk#000000880|0|comment|\n"
            )

            parquet_path = tmpdir / "orders.parquet"
            column_names = [
                "o_orderkey",
                "o_custkey",
                "o_orderstatus",
                "o_totalprice",
                "o_orderdate",
                "o_orderpriority",
                "o_clerk",
                "o_shippriority",
                "o_comment",
            ]
            column_types = {
                "o_orderkey": "int64",
                "o_custkey": "int64",
                "o_orderstatus": "string",
                "o_totalprice": "float64",
                "o_orderdate": "date32",
                "o_orderpriority": "string",
                "o_clerk": "string",
                "o_shippriority": "int64",
                "o_comment": "string",
            }

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=tbl_path,
                target_path=parquet_path,
                column_names=column_names,
                delimiter="|",
                column_types=column_types,
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2

            table = pq.read_table(parquet_path)
            assert table.schema.field("o_orderdate").type == pa.date32()
            assert table.column("o_orderdate")[0].as_py() == __import__("datetime").date(1996, 1, 2)


class TestSourceFileDiscovery:
    def test_get_source_files_with_list_paths(self, tmp_path):
        loader = DataFrameDataLoader(platform="polars")
        shard1 = tmp_path / "customer.tbl.1"
        shard2 = tmp_path / "customer.tbl.2"
        shard1.write_text("1|Alice|100.00\n")
        shard2.write_text("2|Bob|200.00\n")

        class DummyBenchmark:
            tables = {"customer": [shard1, shard2]}

        result = loader._get_source_files(DummyBenchmark(), data_dir=None)
        assert result["customer"] == [shard1, shard2]


class TestSourceFormatDetection:
    def test_detect_source_format_with_list(self, tmp_path):
        loader = DataFrameDataLoader(platform="polars")
        shard1 = tmp_path / "orders.tbl.1"
        shard2 = tmp_path / "orders.tbl.2"
        shard1.write_text("1|A|100.00\n")
        shard2.write_text("2|B|200.00\n")

        source_files = {"orders": [shard1, shard2]}
        assert loader._detect_source_format(source_files) == DataFormat.CSV


class TestCacheManifest:
    def test_to_dict(self):

        manifest = CacheManifest(
            benchmark="tpch",
            scale_factor=1.0,
            format="parquet",
            created_at="2025-01-01T00:00:00",
            source_hash="abc123",
            tables={"customer": {"file": "customer.parquet", "row_count": 150000}},
        )

        data = manifest.to_dict()

        assert data["benchmark"] == "tpch"
        assert data["scale_factor"] == 1.0
        assert data["format"] == "parquet"
        assert data["tables"]["customer"]["row_count"] == 150000

    def test_from_dict(self):

        data = {
            "benchmark": "tpcds",
            "scale_factor": 10.0,
            "format": "parquet",
            "created_at": "2025-01-01T00:00:00",
            "source_hash": "xyz789",
            "tables": {"store": {"file": "store.parquet"}},
        }

        manifest = CacheManifest.from_dict(data)

        assert manifest.benchmark == "tpcds"
        assert manifest.scale_factor == 10.0
        assert "store" in manifest.tables

    def test_roundtrip(self):

        original = CacheManifest(
            benchmark="tpch",
            scale_factor=0.01,
            format="parquet",
            created_at="2025-06-15T12:00:00",
            source_hash="hash123",
            tables={
                "lineitem": {"file": "lineitem.parquet", "row_count": 60012},
                "orders": {"file": "orders.parquet", "row_count": 15000},
            },
        )

        data = original.to_dict()
        restored = CacheManifest.from_dict(data)

        assert restored.benchmark == original.benchmark
        assert restored.scale_factor == original.scale_factor
        assert len(restored.tables) == len(original.tables)


class TestDataCache:
    def test_explicit_string_cache_dir_is_normalized_to_path(self):
        cache = DataCache("tmp/cache")
        assert isinstance(cache.cache_dir, Path)

        path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
        assert path == Path("tmp/cache") / "tpch_sf1" / "parquet" / DATAFRAME_CACHE_VERSION

    def test_default_cache_uses_runtime_cwd(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        with patch.dict("os.environ", {}, clear=True):
            monkeypatch.chdir(tmp_path)
            cache = DataCache()
            assert cache.cache_dir == tmp_path / "benchmark_runs" / "datagen"

    def test_get_cache_path(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)

            assert "tpch_sf1" in str(path)
            assert "parquet" in str(path)
            assert DATAFRAME_CACHE_VERSION in str(path)

    def test_get_manifest_path(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            path = cache.get_manifest_path("tpch", 0.01, DataFormat.PARQUET)

            assert path.name == "_manifest.json"

    def test_old_cache_layout_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            cache = DataCache(tmpdir)

            old_cache_path = tmpdir / "tpch" / "sf_1.0" / "parquet"
            old_cache_path.mkdir(parents=True)
            (old_cache_path / "customer.parquet").touch()
            with open(old_cache_path / "_manifest.json", "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "benchmark": "tpch",
                        "scale_factor": 1.0,
                        "format": "parquet",
                        "created_at": "2025-01-01T00:00:00",
                        "source_hash": "abc123",
                        "tables": {"customer": {"file": "customer.parquet"}},
                    },
                    f,
                )

            assert cache.get_cached_files("tpch", 1.0, DataFormat.PARQUET) is None

    def test_has_cached_data_empty(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            assert cache.get_cached_files("tpch", 1.0, DataFormat.PARQUET) is None

    def test_has_cached_data_valid(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            cache_path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
            cache_path.mkdir(parents=True)

            (cache_path / "customer.parquet").touch()
            (cache_path / "orders.parquet").touch()

            manifest = {
                "benchmark": "tpch",
                "scale_factor": 1.0,
                "format": "parquet",
                "created_at": "2025-01-01T00:00:00",
                "source_hash": "abc123",
                "tables": {
                    "customer": {"file": "customer.parquet"},
                    "orders": {"file": "orders.parquet"},
                },
            }

            with open(cache_path / "_manifest.json", "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            assert cache.get_cached_files("tpch", 1.0, DataFormat.PARQUET) is not None

    def test_has_cached_data_missing_file(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            cache_path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
            cache_path.mkdir(parents=True)

            (cache_path / "customer.parquet").touch()

            manifest = {
                "benchmark": "tpch",
                "scale_factor": 1.0,
                "format": "parquet",
                "created_at": "2025-01-01T00:00:00",
                "source_hash": "abc123",
                "tables": {
                    "customer": {"file": "customer.parquet"},
                    "missing": {"file": "missing.parquet"},
                },
            }

            with open(cache_path / "_manifest.json", "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            assert cache.get_cached_files("tpch", 1.0, DataFormat.PARQUET) is None

    def test_has_cached_data_hash_mismatch(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            cache_path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
            cache_path.mkdir(parents=True)

            (cache_path / "test.parquet").touch()

            manifest = {
                "benchmark": "tpch",
                "scale_factor": 1.0,
                "format": "parquet",
                "created_at": "2025-01-01T00:00:00",
                "source_hash": "old_hash",
                "tables": {"test": {"file": "test.parquet"}},
            }

            with open(cache_path / "_manifest.json", "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            assert cache.get_cached_files("tpch", 1.0, DataFormat.PARQUET, source_hash="new_hash") is None

    def test_get_cached_files(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            cache_path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
            cache_path.mkdir(parents=True)

            manifest = {
                "benchmark": "tpch",
                "scale_factor": 1.0,
                "format": "parquet",
                "created_at": "2025-01-01T00:00:00",
                "source_hash": "abc123",
                "tables": {
                    "customer": {"file": "customer.parquet"},
                    "orders": {"file": "orders.parquet"},
                },
            }

            (cache_path / "customer.parquet").touch()
            (cache_path / "orders.parquet").touch()

            with open(cache_path / "_manifest.json", "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            files = cache.get_cached_files("tpch", 1.0, DataFormat.PARQUET)

            assert files is not None
            assert "customer" in files
            assert "orders" in files
            assert files["customer"].name == "customer.parquet"

    def test_save_manifest(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            cache.save_manifest(
                benchmark="tpch",
                scale_factor=1.0,
                format=DataFormat.PARQUET,
                source_hash="test_hash",
                tables={"lineitem": {"file": "lineitem.parquet", "row_count": 60000}},
            )

            manifest_path = cache.get_manifest_path("tpch", 1.0, DataFormat.PARQUET)
            assert manifest_path.exists()

            with open(manifest_path, encoding="utf-8") as f:
                data = json.load(f)

            assert data["benchmark"] == "tpch"
            assert data["source_hash"] == "test_hash"
            assert data["tables"]["lineitem"]["row_count"] == 60000

    def test_clear_cache_specific(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DataCache(Path(tmpdir))

            cache_path = cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
            cache_path.mkdir(parents=True)
            (cache_path / "test.parquet").touch()
            (cache_path / "_manifest.json").touch()

            removed = cache.clear_cache("tpch", 1.0, DataFormat.PARQUET)

            assert removed >= 2
            assert not cache_path.exists()


class TestDataFrameDataLoader:
    def test_init_default(self):

        loader = DataFrameDataLoader()

        assert loader.platform == "polars"
        assert loader.prefer_parquet is True
        assert loader.force_regenerate is False

    def test_init_with_platform(self):

        loader = DataFrameDataLoader(platform="pandas-df")

        assert loader.platform == "pandas"

    def test_get_optimal_format_parquet(self):

        loader = DataFrameDataLoader(platform="polars")

        format = loader.get_optimal_format(scale_factor=1.0)

        assert format == DataFormat.PARQUET

    def test_get_optimal_format_csv(self):

        loader = DataFrameDataLoader(platform="polars", prefer_parquet=False)

        format = loader.get_optimal_format(scale_factor=1.0)

        assert format == DataFormat.CSV

    def test_discover_files(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            (tmpdir / "customer.tbl").touch()
            (tmpdir / "orders.tbl").touch()
            (tmpdir / "lineitem.parquet").touch()

            loader = DataFrameDataLoader()
            files = loader._discover_files(tmpdir)

            assert "customer" in files
            assert "orders" in files
            assert "lineitem" in files

    def test_detect_source_format_tbl(self):

        loader = DataFrameDataLoader()

        files = {"customer": Path("customer.tbl")}
        format = loader._detect_source_format(files)

        assert format == DataFormat.CSV

    def test_detect_source_format_parquet(self):

        loader = DataFrameDataLoader()

        files = {"customer": Path("customer.parquet")}
        format = loader._detect_source_format(files)

        assert format == DataFormat.PARQUET

    def test_get_schema_info_accepts_table_objects(self):
        loader = DataFrameDataLoader()

        column = MagicMock()
        column.name = "load_end_dts"
        table = MagicMock()
        table.columns = [column]
        benchmark = MagicMock()
        benchmark.get_schema.return_value = {"sat_lineitem": table}

        schema_info = loader._get_schema_info(benchmark)

        assert schema_info["sat_lineitem"] == ["load_end_dts"]

    def test_get_schema_info_accepts_column_mapping(self):
        loader = DataFrameDataLoader()
        benchmark = MagicMock()
        benchmark.get_schema.return_value = {
            "trips": {
                "columns": {
                    "pickup_datetime": {"type": "TIMESTAMP"},
                    "total_amount": {"type": "DOUBLE"},
                }
            }
        }

        schema_info = loader._get_schema_info(benchmark)
        pyarrow_types = loader._get_pyarrow_types(benchmark)

        assert schema_info["trips"] == ["pickup_datetime", "total_amount"]
        assert pyarrow_types["trips"]["pickup_datetime"] == "timestamp[us]"

    def test_get_source_files_from_benchmark(self):

        loader = DataFrameDataLoader()

        benchmark = MagicMock()
        benchmark.tables = {
            "customer": "/data/customer.tbl",
            "orders": "/data/orders.tbl",
        }

        files = loader._get_source_files(benchmark, None)

        assert "customer" in files
        assert "orders" in files
        assert files["customer"] == [Path("/data/customer.tbl")]

    def test_get_source_files_rejects_directory_path(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            (tmpdir / "customer").mkdir()

            loader = DataFrameDataLoader()
            benchmark = MagicMock()
            benchmark.tables = {"customer": str(tmpdir / "customer")}

            with pytest.raises(ValueError, match="customer.*expected file.*found directory"):
                loader._get_source_files(benchmark, None)

    def test_get_source_files_rejects_directory_in_list(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            good_file = tmpdir / "orders.tbl.1"
            good_file.write_text("1|data\n")
            bad_dir = tmpdir / "orders"
            bad_dir.mkdir()

            loader = DataFrameDataLoader()
            benchmark = MagicMock()
            benchmark.tables = {"orders": [str(good_file), str(bad_dir)]}

            with pytest.raises(ValueError, match="orders.*expected file.*found directory"):
                loader._get_source_files(benchmark, None)

    def test_get_source_files_from_data_dir(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            (tmpdir / "region.tbl").touch()
            (tmpdir / "nation.tbl").touch()

            loader = DataFrameDataLoader()
            benchmark = MagicMock()
            benchmark.tables = None

            files = loader._get_source_files(benchmark, tmpdir)

            assert "region" in files
            assert "nation" in files
            assert files["region"] == [tmpdir / "region.tbl"]
            assert files["nation"] == [tmpdir / "nation.tbl"]

    def test_prepare_benchmark_data_cached(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            cache_dir = tmpdir / "cache"

            loader = DataFrameDataLoader(cache_dir=cache_dir)

            cache_path = loader.cache.get_cache_path("tpch", 1.0, DataFormat.PARQUET)
            cache_path.mkdir(parents=True)

            (cache_path / "customer.parquet").touch()

            manifest = {
                "benchmark": "tpch",
                "scale_factor": 1.0,
                "format": "parquet",
                "created_at": "2025-01-01T00:00:00",
                "source_hash": "any_hash",
                "tables": {"customer": {"file": "customer.parquet"}},
            }
            with open(cache_path / "_manifest.json", "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            benchmark = MagicMock()
            benchmark.name = "tpch"
            benchmark.tables = {"customer": Path(tmpdir / "customer.tbl")}

            (tmpdir / "customer.tbl").touch()
            _write_source_manifest(tmpdir, {"customer": [tmpdir / "customer.tbl"]})

            with (
                patch.object(
                    loader.cache,
                    "get_cached_files",
                    return_value={"customer": cache_path / "customer.parquet"},
                ),
            ):
                paths = loader.prepare_benchmark_data(benchmark, scale_factor=1.0)

            assert "customer" in paths

    def test_prepare_benchmark_data_preserves_shards(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            shard1 = tmpdir / "customer.tbl.1"
            shard2 = tmpdir / "customer.tbl.2"
            shard1.write_text("1|Alice|100.00\n")
            shard2.write_text("2|Bob|200.00\n")

            loader = DataFrameDataLoader(prefer_parquet=False)
            benchmark = MagicMock()
            benchmark.name = "tpch"
            benchmark.tables = {"customer": [shard1, shard2]}

            paths = loader.prepare_benchmark_data(benchmark, scale_factor=1.0)

            assert paths["customer"] == [shard1, shard2]


class TestLoadedTable:
    def test_creation(self):

        table = LoadedTable(
            table_name="customer",
            file_path=Path("/data/customer.parquet"),
            format=DataFormat.PARQUET,
            row_count=150000,
            size_bytes=1024000,
        )

        assert table.table_name == "customer"
        assert table.row_count == 150000
        assert table.format == DataFormat.PARQUET


class TestDataLoadResult:
    def test_success_with_tables(self):

        result = DataLoadResult(
            tables={"customer": LoadedTable("customer", Path("c.parquet"), DataFormat.PARQUET)},
        )

        assert result.success is True

    def test_failure_with_errors(self):

        result = DataLoadResult(
            tables={"customer": LoadedTable("customer", Path("c.parquet"), DataFormat.PARQUET)},
            errors=["Something went wrong"],
        )

        assert result.success is False

    def test_failure_no_tables(self):

        result = DataLoadResult()

        assert result.success is False


def _write_source_manifest(root: Path, tables: dict[str, list[Path]], digests: bool = True) -> None:
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME, file_sha256

    manifest = {"tables": {}}
    for name, paths in tables.items():
        manifest["tables"][name] = [
            {
                "path": path.relative_to(root).as_posix(),
                "size_bytes": path.stat().st_size,
                **({"sha256": file_sha256(path)} if digests else {}),
            }
            for path in paths
        ]
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")


class TestPreparedCacheReuse:
    @staticmethod
    def _benchmark(tables):
        from types import SimpleNamespace

        return SimpleNamespace(name="tpch", tables=tables)

    @staticmethod
    def _sources(root):
        source = root / "region.tbl"
        source.write_text("1|AFRICA|c|\n", encoding="utf-8")
        return source, {"region": [source]}

    def _prepare(self, loader, tables, data_dir):
        return loader.prepare_benchmark_data(self._benchmark(tables), 1.0, data_dir=data_dir)

    def _regenerated(self, loader, tables, data_dir):
        with patch.object(loader, "_convert_data", wraps=loader._convert_data) as convert:
            self._prepare(loader, tables, data_dir)
        return convert.called

    @pytest.mark.parametrize("digests", [True, False])
    def test_unchanged_hit_reads_no_data_and_each_manifest_once(self, tmp_path, digests):
        source, tables = self._sources(tmp_path)
        _write_source_manifest(tmp_path, tables, digests=digests)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        first = self._prepare(loader, tables, tmp_path)

        opened: list[Path] = []
        real_open = io.open

        def tracking_open(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)):
                opened.append(Path(file))
            return real_open(file, *args, **kwargs)

        with (
            patch("builtins.open", tracking_open),
            patch("io.open", tracking_open),
            patch("hashlib.file_digest", side_effect=AssertionError("hashed")),
            patch.object(loader, "_convert_data") as convert,
            patch.object(loader, "_resolve_table_dialects", wraps=loader._resolve_table_dialects) as dialects,
        ):
            second = self._prepare(loader, tables, tmp_path)

        convert.assert_not_called()
        assert second == first
        assert source not in opened
        assert not set(first.values()) & set(opened)
        assert opened.count(tmp_path / "_datagen_manifest.json") == 1
        assert [path.name for path in opened].count("_manifest.json") == 1
        dialects.assert_called_once()

    def test_miss_resolves_dialects_once(self, tmp_path):
        _, tables = self._sources(tmp_path)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        with patch.object(loader, "_resolve_table_dialects", wraps=loader._resolve_table_dialects) as dialects:
            self._prepare(loader, tables, tmp_path)
        dialects.assert_called_once()

    @pytest.mark.parametrize("change", ["size", "mtime"])
    def test_undigested_source_change_regenerates(self, tmp_path, change):
        source, tables = self._sources(tmp_path)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        self._prepare(loader, tables, tmp_path)
        assert not self._regenerated(loader, tables, tmp_path)

        stat = source.stat()
        if change == "size":
            source.write_text("1|ASIA|c|\n", encoding="utf-8")
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        else:
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        assert self._regenerated(loader, tables, tmp_path)

    def test_recorded_digest_changes_regenerate(self, tmp_path):
        _, tables = self._sources(tmp_path)
        _write_source_manifest(tmp_path, tables, digests=False)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        self._prepare(loader, tables, tmp_path)

        _write_source_manifest(tmp_path, tables)
        assert self._regenerated(loader, tables, tmp_path)
        _write_source_manifest(tmp_path, tables, digests=False)
        assert self._regenerated(loader, tables, tmp_path)

    def test_added_shard_regenerates(self, tmp_path):
        source, tables = self._sources(tmp_path)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        self._prepare(loader, tables, tmp_path)

        shard = tmp_path / "region.tbl.2"
        shard.write_text("2|ASIA|c|\n", encoding="utf-8")
        assert self._regenerated(loader, {"region": [source, shard]}, tmp_path)

    def test_size_differing_from_recorded_size_is_refused(self, tmp_path):
        source, tables = self._sources(tmp_path)
        _write_source_manifest(tmp_path, tables)
        source.write_text("1|AFRICA|changed|\n", encoding="utf-8")
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        with pytest.raises(ValueError, match="changed since generation"):
            self._prepare(loader, tables, tmp_path)


class TestPreparedCacheSourceDigests:
    @staticmethod
    def _benchmark(tables):
        from types import SimpleNamespace

        return SimpleNamespace(name="tpch", tables=tables)

    def test_replaced_source_with_same_size_and_mtime_regenerates(self, tmp_path):
        import pyarrow.parquet as pq

        source = tmp_path / "region.tbl"
        source.write_text("1|AFRICA|c|\n", encoding="utf-8")
        tables = {"region": [source]}
        _write_source_manifest(tmp_path, tables)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        first = loader.prepare_benchmark_data(self._benchmark(tables), 1.0, data_dir=tmp_path)
        assert pq.read_table(first["region"])["r_name"].to_pylist() == ["AFRICA"]

        stat = source.stat()
        source.write_text("1|ASIA00|c|\n", encoding="utf-8")
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        _write_source_manifest(tmp_path, tables)
        second = loader.prepare_benchmark_data(self._benchmark(tables), 1.0, data_dir=tmp_path)
        assert pq.read_table(second["region"])["r_name"].to_pylist() == ["ASIA00"]

    def test_unchanged_digests_reuse_cache(self, tmp_path):
        source = tmp_path / "region.tbl"
        source.write_text("1|AFRICA|c|\n", encoding="utf-8")
        tables = {"region": [source]}
        _write_source_manifest(tmp_path, tables)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        first = loader.prepare_benchmark_data(self._benchmark(tables), 1.0, data_dir=tmp_path)
        with patch.object(loader, "_convert_data") as convert:
            second = loader.prepare_benchmark_data(self._benchmark(tables), 1.0, data_dir=tmp_path)
        convert.assert_not_called()
        assert second == first

    @staticmethod
    def _mixed_sources(root, region="AFRICA", nation="ALGERIA"):
        import pyarrow as pa
        import pyarrow.parquet as pq

        root.mkdir(exist_ok=True)
        text = root / "region.tbl"
        text.write_text(f"1|{region}|c|\n", encoding="utf-8")
        columnar = root / "nation.parquet"
        pq.write_table(pa.table({"n_name": [nation]}), columnar)
        tables = {"region": [text], "nation": [columnar]}
        _write_source_manifest(root, tables)
        return tables

    @pytest.mark.parametrize("order", [("region", "nation"), ("nation", "region")])
    def test_mixed_text_and_parquet_sources_reuse_cache(self, tmp_path, order):
        sources = self._mixed_sources(tmp_path)
        tables = {name: sources[name] for name in order}
        loader = DataFrameDataLoader(platform="datafusion-df", cache_dir=tmp_path / "cache")
        first = loader.prepare_benchmark_data(self._benchmark(tables), 0.01, data_dir=tmp_path)
        with patch.object(loader, "_convert_data") as convert:
            second = loader.prepare_benchmark_data(self._benchmark(tables), 0.01, data_dir=tmp_path)
        convert.assert_not_called()
        assert second == first
        assert second["nation"] == tables["nation"][0]

    @pytest.mark.parametrize("changed", [{"region": "ASIA"}, {"nation": "BRAZIL"}])
    def test_mixed_sources_reconvert_when_a_source_changes(self, tmp_path, changed):
        import pyarrow.parquet as pq

        tables = self._mixed_sources(tmp_path)
        loader = DataFrameDataLoader(platform="datafusion-df", cache_dir=tmp_path / "cache")
        loader.prepare_benchmark_data(self._benchmark(tables), 0.01, data_dir=tmp_path)

        tables = self._mixed_sources(tmp_path, **changed)
        with patch.object(loader, "_convert_data", wraps=loader._convert_data) as convert:
            second = loader.prepare_benchmark_data(self._benchmark(tables), 0.01, data_dir=tmp_path)
        convert.assert_called_once()
        expected = {"region": "AFRICA", "nation": "ALGERIA", **changed}
        assert pq.read_table(second["region"])["r_name"].to_pylist() == [expected["region"]]
        assert pq.read_table(second["nation"])["n_name"].to_pylist() == [expected["nation"]]

    def test_mixed_sources_cache_does_not_serve_parquet_from_another_directory(self, tmp_path):
        cache_dir = tmp_path / "cache"
        loader = DataFrameDataLoader(platform="datafusion-df", cache_dir=cache_dir)
        original = self._mixed_sources(tmp_path / "original")
        loader.prepare_benchmark_data(self._benchmark(original), 0.01, data_dir=tmp_path / "original")

        copy = self._mixed_sources(tmp_path / "copy")
        prepared = loader.prepare_benchmark_data(self._benchmark(copy), 0.01, data_dir=tmp_path / "copy")

        assert prepared["nation"] == copy["nation"][0]

    @staticmethod
    def _load_orders_and_region(platform, root, order, parquet_region):
        import pyarrow as pa
        import pyarrow.parquet as pq

        from benchbox.core.schemas import BenchmarkConfig
        from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
        from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter
        from benchbox.tpch import TPCH

        root.mkdir()
        sources = {"orders": root / "orders.tbl", "region": root / "region.tbl"}
        sources["orders"].write_text(
            "1|2|O|173665.47|1996-01-02|5-LOW|Clerk#1|0|x |\n2|3|F|0.10|1996-12-01|1-URGENT|Clerk#2|0||\n",
            encoding="utf-8",
        )
        if parquet_region:
            sources["region"] = root / "region.parquet"
            columns = {"r_regionkey": pa.array([0], pa.int64()), "r_name": ["AFRICA"], "r_comment": ["c"]}
            pq.write_table(pa.table(columns), sources["region"])
        else:
            sources["region"].write_text("0|AFRICA|c|\n", encoding="utf-8")
        tables = {name: [sources[name]] for name in order}
        _write_source_manifest(root, tables)

        benchmark = TPCH(scale_factor=0.01, output_dir=root)
        benchmark._impl.tables = tables
        adapter_class = {
            "polars": PolarsDataFrameAdapter,
            "pandas": PandasDataFrameAdapter,
            "datafusion": DataFusionDataFrameAdapter,
        }[platform]
        adapter = adapter_class()
        context = adapter.create_context()
        adapter._load_data_phase(
            context,
            BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=0.01),
            benchmark,
            root,
            DataFrameRunOptions(cache_dir=root / "cache"),
        )

        orders = context.get_table("orders")
        native = getattr(orders, "native", orders)
        if platform == "pandas":
            return dict(native.dtypes.astype(str)), native.astype(object).values.tolist()
        arrow = native.collect().to_arrow() if platform == "polars" else native.to_arrow_table()
        return arrow.schema, arrow.to_pylist()

    @pytest.mark.parametrize("platform", ["polars", "pandas", "datafusion"])
    @pytest.mark.parametrize("order", [("region", "orders"), ("orders", "region")])
    def test_text_table_loads_the_same_beside_a_parquet_table_in_any_order(self, tmp_path, platform, order):
        expected = self._load_orders_and_region(platform, tmp_path / "text", order, parquet_region=False)
        mixed = self._load_orders_and_region(platform, tmp_path / "mixed", order, parquet_region=True)

        assert mixed == expected

    def test_same_named_shards_from_different_tables_do_not_collide(self, tmp_path):
        import pyarrow.parquet as pq

        region = tmp_path / "region" / "part.tbl"
        nation = tmp_path / "nation" / "part.tbl"
        region.parent.mkdir()
        nation.parent.mkdir()
        region.write_text("1|AFRICA|c|\n", encoding="utf-8")
        nation.write_text("0|ALGERIA|0|c|\n", encoding="utf-8")
        tables = {"region": [region], "nation": [nation]}
        _write_source_manifest(tmp_path, tables)
        loader = DataFrameDataLoader(cache_dir=tmp_path / "cache")
        prepared = loader.prepare_benchmark_data(self._benchmark(tables), 1.0, data_dir=tmp_path)
        region_out, nation_out = prepared["region"], prepared["nation"]
        assert region_out != nation_out
        assert pq.read_table(region_out)["r_name"].to_pylist() == ["AFRICA"]
        assert pq.read_table(nation_out)["n_name"].to_pylist() == ["ALGERIA"]


class TestGetTPCHColumnNames:
    def test_returns_all_tables(self):

        columns = get_tpch_column_names()

        assert "lineitem" in columns
        assert "orders" in columns
        assert "customer" in columns
        assert "supplier" in columns
        assert "part" in columns
        assert "partsupp" in columns
        assert "nation" in columns
        assert "region" in columns

    def test_lineitem_columns(self):

        columns = get_tpch_column_names()

        assert "l_orderkey" in columns["lineitem"]
        assert "l_quantity" in columns["lineitem"]
        assert "l_shipdate" in columns["lineitem"]

    def test_orders_columns(self):

        columns = get_tpch_column_names()

        assert "o_orderkey" in columns["orders"]
        assert "o_orderdate" in columns["orders"]
        assert "o_totalprice" in columns["orders"]


class TestEnvironmentOverride:
    def test_cache_dir_env_override(self):

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict("os.environ", {"BENCHBOX_CACHE_DIR": tmpdir}):
            cache = DataCache()

            assert str(cache.cache_dir) == tmpdir


class TestFormatConverterWithWriteConfig:
    def test_convert_with_sort_by(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,name,value\n3,charlie,300\n1,alice,100\n2,bob,200\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(sort_by=[SortColumn(name="id", order="asc")])

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 3
            assert parquet_path.exists()

            import pyarrow.parquet as pq

            table = pq.read_table(parquet_path)
            ids = table.column("id").to_pylist()
            assert ids == [1, 2, 3], f"Expected [1, 2, 3], got {ids}"

    def test_convert_with_sort_by_descending(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,name\n1,a\n3,c\n2,b\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(sort_by=[SortColumn(name="id", order="desc")])

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS

            import pyarrow.parquet as pq

            table = pq.read_table(parquet_path)
            ids = table.column("id").to_pylist()
            assert ids == [3, 2, 1], f"Expected [3, 2, 1], got {ids}"

    def test_convert_with_row_group_size(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,value\n1,a\n2,b\n3,c\n4,d\n5,e\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(row_group_size=2)

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 5

            import pyarrow.parquet as pq

            meta = pq.read_metadata(parquet_path)
            assert meta.num_row_groups >= 2

    def test_convert_with_compression(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,value\n1,hello\n2,world\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(compression="gzip")

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS
            assert parquet_path.exists()

    def test_convert_with_compression_level(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,value\n1,a\n2,b\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(
                compression="zstd",
                compression_level=9,
            )

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS
            assert parquet_path.exists()

    def test_convert_with_data_page_version(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,value\n1,a\n2,b\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(
                data_page_version="2.0",
            )

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS
            assert parquet_path.exists()
            assert row_count == 2

    def test_build_write_kwargs_data_page_version(self):

        import pyarrow as pa

        table = pa.table({"id": [1, 2], "value": ["a", "b"]})

        config_none = DataFrameWriteConfiguration()
        kwargs = FormatConverter._build_write_kwargs("zstd", config_none, table)
        assert "data_page_version" not in kwargs

        config_v1 = DataFrameWriteConfiguration(data_page_version="1.0")
        kwargs = FormatConverter._build_write_kwargs("zstd", config_v1, table)
        assert kwargs["data_page_version"] == "1.0"

        config_v2 = DataFrameWriteConfiguration(data_page_version="2.0")
        kwargs = FormatConverter._build_write_kwargs("zstd", config_v2, table)
        assert kwargs["data_page_version"] == "2.0"

    def test_convert_skips_invalid_sort_column(self):

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("id,name\n1,a\n2,b\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration(
                sort_by=[
                    SortColumn(name="nonexistent", order="asc"),
                    SortColumn(name="id", order="asc"),
                ]
            )

            status, row_count = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS
            assert row_count == 2

    def test_convert_with_default_write_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)

            csv_path = tmpdir / "test.csv"
            csv_path.write_text("x,y\n1,2\n")

            parquet_path = tmpdir / "test.parquet"

            write_config = DataFrameWriteConfiguration()

            status, _ = FormatConverter.convert_csv_to_parquet(
                source_path=csv_path,
                target_path=parquet_path,
                delimiter=",",
                write_config=write_config,
            )

            assert status == ConversionStatus.SUCCESS


class TestDataFrameDataLoaderWithWriteConfig:
    def test_init_with_write_config(self):

        write_config = DataFrameWriteConfiguration(sort_by=[SortColumn(name="id", order="asc")])
        loader = DataFrameDataLoader(write_config=write_config)

        assert loader.write_config is not None
        assert len(loader.write_config.sort_by) == 1

    def test_get_table_write_config_filters_columns(self):

        loader = DataFrameDataLoader()

        base_config = DataFrameWriteConfiguration(
            sort_by=[
                SortColumn(name="l_shipdate", order="asc"),
                SortColumn(name="l_orderkey", order="asc"),
                SortColumn(name="c_custkey", order="asc"),
            ],
            row_group_size=1000000,
        )

        lineitem_cols = ["l_orderkey", "l_partkey", "l_shipdate", "l_quantity"]

        filtered = loader._get_table_write_config(base_config, "lineitem", lineitem_cols)

        assert filtered is not None
        assert len(filtered.sort_by) == 2
        sort_names = [s.name for s in filtered.sort_by]
        assert "l_shipdate" in sort_names
        assert "l_orderkey" in sort_names
        assert "c_custkey" not in sort_names

        assert filtered.row_group_size == 1000000

    def test_get_table_write_config_returns_none_for_none(self):

        loader = DataFrameDataLoader()

        result = loader._get_table_write_config(None, "table", ["col1"])
        assert result is None

    def test_get_table_write_config_returns_default_unchanged(self):

        loader = DataFrameDataLoader()

        default_config = DataFrameWriteConfiguration()
        result = loader._get_table_write_config(default_config, "table", ["col1"])

        assert result is default_config

    def test_get_table_write_config_no_columns_returns_original(self):
        loader = DataFrameDataLoader()

        config = DataFrameWriteConfiguration(sort_by=[SortColumn(name="id", order="asc")])

        result = loader._get_table_write_config(config, "table", None)
        assert result is config

    def test_applied_write_layout_set_on_cache_hit_with_nondefault_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            loader = DataFrameDataLoader(cache_dir=tmpdir / "cache")
            benchmark = MagicMock()
            benchmark.name = "tpch"
            benchmark.tables = {"customer": Path(tmpdir / "customer.tbl")}
            (tmpdir / "customer.tbl").touch()
            _write_source_manifest(tmpdir, {"customer": [tmpdir / "customer.tbl"]})

            write_config = DataFrameWriteConfiguration(compression="snappy", row_group_size=250_000)
            with (
                patch.object(
                    loader.cache,
                    "get_cached_files",
                    return_value={"customer": tmpdir / "customer.parquet"},
                ),
            ):
                loader.prepare_benchmark_data(benchmark, scale_factor=1.0, write_config=write_config)

            assert loader.applied_write_layout is write_config

    def test_applied_write_layout_none_for_default_config_on_cache_hit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir = Path(tmpdir)
            loader = DataFrameDataLoader(cache_dir=tmpdir / "cache")
            benchmark = MagicMock()
            benchmark.name = "tpch"
            benchmark.tables = {"customer": Path(tmpdir / "customer.tbl")}
            (tmpdir / "customer.tbl").touch()
            _write_source_manifest(tmpdir, {"customer": [tmpdir / "customer.tbl"]})

            with (
                patch.object(
                    loader.cache,
                    "get_cached_files",
                    return_value={"customer": tmpdir / "customer.parquet"},
                ),
            ):
                loader.prepare_benchmark_data(benchmark, scale_factor=1.0, write_config=DataFrameWriteConfiguration())

            assert loader.applied_write_layout is None


class TestNullMarkerStringsLoadAsNull:
    def test_marker_in_nullable_string_column_becomes_null_while_empty_string_is_kept(self, tmp_path):
        import pyarrow.parquet as pq

        source = tmp_path / "t.csv"
        source.write_text("a|__NULL__|1\nb||2\nc|x|__NULL__\n", encoding="utf-8")
        target = tmp_path / "t.parquet"

        status, rows = FormatConverter.convert_csv_to_parquet(
            source,
            target,
            column_names=["k", "s", "n"],
            delimiter="|",
            null_marker="__NULL__",
            column_types={"k": "string", "s": "string", "n": "int64"},
        )

        assert status == ConversionStatus.SUCCESS
        assert rows == 3
        assert pq.read_table(target).to_pylist() == [
            {"k": "a", "s": None, "n": 1},
            {"k": "b", "s": "", "n": 2},
            {"k": "c", "s": "x", "n": None},
        ]


class TestStreamingConversionMatchesEager:
    ROWS = 10
    ROW_GROUP_SIZE = 4

    def _convert(self, tmp_path, name, write_config):
        import pyarrow.parquet as pq

        source = tmp_path / "t.tbl"
        if not source.exists():
            lines = []
            for i in range(self.ROWS):
                key = "" if i == 3 else str(i)
                marker = "__NULL__" if i % 4 == 0 else f"s{i}"
                tag = "__NULL__" if i == 1 else f"tag{i}"
                lines.append(f"{key}|{marker}|{i % 24:02d}:30:00|{tag}|{i * 1.5}|")
            source.write_text("\n".join(lines) + "\n", encoding="utf-8")
        target = tmp_path / f"{name}.parquet"
        status, rows = FormatConverter.convert_csv_to_parquet(
            source,
            target,
            column_names=["k", "s", "t", "tag", "x"],
            delimiter="|",
            null_marker="__NULL__",
            column_types={"k": "int64", "s": "string"},
            write_config=write_config,
        )
        assert status == ConversionStatus.SUCCESS
        return pq.ParquetFile(target), rows

    def test_streamed_output_equals_eager_output(self, tmp_path):
        eager, eager_rows = self._convert(
            tmp_path,
            "eager",
            DataFrameWriteConfiguration(
                row_group_size=self.ROW_GROUP_SIZE, sort_by=[SortColumn(name="missing", order="asc")]
            ),
        )
        streamed, streamed_rows = self._convert(
            tmp_path, "streamed", DataFrameWriteConfiguration(row_group_size=self.ROW_GROUP_SIZE)
        )

        assert streamed_rows == eager_rows == self.ROWS
        assert eager.metadata.num_row_groups == 3
        assert streamed.metadata.num_row_groups == eager.metadata.num_row_groups
        assert streamed.schema_arrow == eager.schema_arrow
        assert streamed.read().to_pylist() == eager.read().to_pylist()
        assert streamed.read().column("t").type.equals(eager.read().column("t").type)

    def test_streamed_values_keep_nulls_and_times(self, tmp_path):
        streamed, _ = self._convert(
            tmp_path, "streamed", DataFrameWriteConfiguration(row_group_size=self.ROW_GROUP_SIZE)
        )
        rows = streamed.read().to_pylist()

        assert rows[3]["k"] is None
        assert rows[0]["s"] is None and rows[1]["s"] == "s1"
        assert rows[1]["t"] == "01:30:00"
        assert set(rows[0]) == {"k", "s", "t", "tag", "x"}
        assert rows[1]["tag"] is None and rows[2]["tag"] == "tag2" and rows[9]["tag"] == "tag9"

    def test_dictionary_column_with_marker_stays_dictionary_encoded(self, tmp_path):
        import pyarrow as pa

        streamed, _ = self._convert(
            tmp_path, "streamed", DataFrameWriteConfiguration(row_group_size=self.ROW_GROUP_SIZE)
        )
        assert pa.types.is_dictionary(streamed.schema_arrow.field("tag").type)

    def test_default_row_group_size_applies_without_write_config(self, tmp_path):
        streamed, _ = self._convert(tmp_path, "streamed", None)
        assert streamed.metadata.num_row_groups == 1
