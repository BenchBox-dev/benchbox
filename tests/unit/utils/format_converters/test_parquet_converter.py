import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.utils.format_converters.base import (
    ConversionError,
    ConversionOptions,
    SchemaError,
)
from benchbox.utils.format_converters.parquet_converter import ParquetConverter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestParquetConverterBasics:
    def test_get_file_extension(self):

        converter = ParquetConverter()
        assert converter.get_file_extension() == ".parquet"

    def test_get_format_name(self):

        converter = ParquetConverter()
        assert converter.get_format_name() == "Parquet"


class TestParquetSchemaValidation:
    def test_valid_schema(self):

        converter = ParquetConverter()
        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "name", "type": "VARCHAR(100)"},
            ]
        }
        assert converter.validate_schema(schema) is True

    def test_empty_schema(self):

        converter = ParquetConverter()
        with pytest.raises(SchemaError, match="Schema is empty or None"):
            converter.validate_schema({})

    def test_none_schema(self):

        converter = ParquetConverter()
        with pytest.raises(SchemaError, match="Schema is empty or None"):
            converter.validate_schema(None)

    def test_schema_missing_columns(self):

        converter = ParquetConverter()
        schema = {"tables": []}
        with pytest.raises(SchemaError, match="Schema missing 'columns' field"):
            converter.validate_schema(schema)

    def test_schema_empty_columns(self):

        converter = ParquetConverter()
        schema = {"columns": []}
        with pytest.raises(SchemaError, match="'columns' must be a non-empty list"):
            converter.validate_schema(schema)

    def test_schema_columns_not_list(self):

        converter = ParquetConverter()
        schema = {"columns": "not a list"}
        with pytest.raises(SchemaError, match="'columns' must be a non-empty list"):
            converter.validate_schema(schema)

    def test_column_not_dict(self):

        converter = ParquetConverter()
        schema = {"columns": ["not a dict"]}
        with pytest.raises(SchemaError, match="Column 0 is not a dictionary"):
            converter.validate_schema(schema)

    def test_column_missing_name(self):

        converter = ParquetConverter()
        schema = {"columns": [{"type": "INTEGER"}]}
        with pytest.raises(SchemaError, match="Column 0 missing 'name' field"):
            converter.validate_schema(schema)

    def test_column_missing_type(self):

        converter = ParquetConverter()
        schema = {"columns": [{"name": "id"}]}
        with pytest.raises(SchemaError, match="Column 0 \\(id\\) missing 'type' field"):
            converter.validate_schema(schema)


class TestSqlTypeMapping:
    def test_integer_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("INTEGER")
        assert arrow_type == pa.int64()

    def test_int_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("INT")
        assert arrow_type == pa.int64()

    def test_bigint_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("BIGINT")
        assert arrow_type == pa.int64()

    def test_decimal_with_params_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("DECIMAL(15,2)")
        assert arrow_type == pa.decimal128(15, 2)

    def test_decimal_with_one_param_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("DECIMAL(10)")
        assert arrow_type == pa.decimal128(10, 0)

    def test_decimal_without_params_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("DECIMAL")
        assert arrow_type == pa.decimal128(15, 2)

    def test_date_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("DATE")
        assert arrow_type == pa.date32()

    def test_varchar_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("VARCHAR(100)")
        assert arrow_type == pa.string()

    def test_varchar_no_size_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("VARCHAR")
        assert arrow_type == pa.string()

    def test_char_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("CHAR(10)")
        assert arrow_type == pa.string()

    def test_float_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("FLOAT")
        assert arrow_type == pa.float32()

    def test_real_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("REAL")
        assert arrow_type == pa.float32()

    def test_double_mapping(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("DOUBLE")
        assert arrow_type == pa.float64()

    def test_unknown_type_defaults_to_string(self):

        converter = ParquetConverter()
        arrow_type = converter._map_sql_type_to_arrow("UNKNOWN_TYPE")
        assert arrow_type == pa.string()

    def test_case_insensitive_mapping(self):

        converter = ParquetConverter()
        assert converter._map_sql_type_to_arrow("integer") == pa.int64()
        assert converter._map_sql_type_to_arrow("Integer") == pa.int64()
        assert converter._map_sql_type_to_arrow("INTEGER") == pa.int64()


class TestArrowSchemaBuilding:
    def test_build_basic_schema(self):

        converter = ParquetConverter()
        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "name", "type": "VARCHAR(100)"},
            ]
        }
        arrow_schema = converter._build_arrow_schema(schema)
        assert len(arrow_schema) == 2
        assert arrow_schema.field("id").type == pa.int64()
        assert arrow_schema.field("name").type == pa.string()

    def test_build_schema_with_nullable(self):

        converter = ParquetConverter()
        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER", "nullable": False},
                {"name": "name", "type": "VARCHAR(100)", "nullable": True},
            ]
        }
        arrow_schema = converter._build_arrow_schema(schema)
        assert arrow_schema.field("id").nullable is False
        assert arrow_schema.field("name").nullable is True

    def test_build_schema_default_nullable(self):

        converter = ParquetConverter()
        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
            ]
        }
        arrow_schema = converter._build_arrow_schema(schema)
        assert arrow_schema.field("id").nullable is True

    def test_build_complex_schema(self):

        converter = ParquetConverter()
        schema = {
            "columns": [
                {"name": "c_custkey", "type": "INTEGER"},
                {"name": "c_name", "type": "VARCHAR(25)"},
                {"name": "c_acctbal", "type": "DECIMAL(15,2)"},
                {"name": "c_mktsegment", "type": "CHAR(10)"},
            ]
        }
        arrow_schema = converter._build_arrow_schema(schema)
        assert len(arrow_schema) == 4
        assert arrow_schema.field("c_custkey").type == pa.int64()
        assert arrow_schema.field("c_name").type == pa.string()
        assert arrow_schema.field("c_acctbal").type == pa.decimal128(15, 2)
        assert arrow_schema.field("c_mktsegment").type == pa.string()


class TestParquetConversion:
    @pytest.fixture
    def temp_dir(self, tmp_path):

        return tmp_path

    @pytest.fixture
    def sample_schema(self):

        return {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "name", "type": "VARCHAR(25)"},
                {"name": "amount", "type": "DECIMAL(15,2)"},
            ]
        }

    def test_convert_single_file(self, temp_dir, sample_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|100.50|\n2|Bob|200.75|\n3|Charlie|300.00|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir),
        )

        assert result.success is True
        assert result.row_count == 3
        assert len(result.output_files) == 1
        assert result.output_files[0].exists()
        assert result.output_files[0].suffix == ".parquet"

        table = pq.read_table(result.output_files[0])
        assert table.num_rows == 3
        assert table.num_columns == 3

        data = table.to_pydict()
        assert data["id"] == [1, 2, 3]
        assert data["name"] == ["Alice", "Bob", "Charlie"]

    def test_convert_sharded_files(self, temp_dir, sample_schema):

        tbl_file1 = temp_dir / "test.tbl.1"
        tbl_file1.write_text("1|Alice|100.50|\n2|Bob|200.75|\n")

        tbl_file2 = temp_dir / "test.tbl.2"
        tbl_file2.write_text("3|Charlie|300.00|\n4|David|400.25|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file1, tbl_file2],
            table_name="test",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir, merge_shards=True),
        )

        assert result.success is True
        assert result.row_count == 4
        assert len(result.output_files) == 1

        table = pq.read_table(result.output_files[0])
        assert table.num_rows == 4
        data = table.to_pydict()
        assert data["id"] == [1, 2, 3, 4]

    def test_convert_with_compression_options(self, temp_dir, sample_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|100.50|\n2|Bob|200.75|\n")

        converter = ParquetConverter()

        result = converter.convert(
            source_files=[tbl_file],
            table_name="test_snappy",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir, compression="snappy"),
        )
        assert result.success is True
        assert result.metadata["compression"] == "snappy"

        result = converter.convert(
            source_files=[tbl_file],
            table_name="test_gzip",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir, compression="gzip"),
        )
        assert result.success is True
        assert result.metadata["compression"] == "gzip"

        result = converter.convert(
            source_files=[tbl_file],
            table_name="test_zstd",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir, compression="zstd"),
        )
        assert result.success is True
        assert result.metadata["compression"] == "zstd"

    def test_convert_with_empty_strings_as_null(self, temp_dir):

        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "name", "type": "VARCHAR(25)", "nullable": True},
            ]
        }

        tbl_file = temp_dir / "test.tbl"

        tbl_file.write_text("1|Alice|\n2||\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=schema,
            options=ConversionOptions(output_dir=temp_dir),
        )

        table = pq.read_table(result.output_files[0])
        data = table.to_pydict()
        assert data["id"] == [1, 2]
        assert data["name"][0] == "Alice"
        assert data["name"][1] is None

    def test_convert_missing_source_file(self, temp_dir, sample_schema):

        missing_file = temp_dir / "missing.tbl"

        converter = ParquetConverter()
        with pytest.raises(ConversionError, match="Source file not found"):
            converter.convert(
                source_files=[missing_file],
                table_name="test",
                schema=sample_schema,
            )

    def test_convert_empty_source_list(self, sample_schema):

        converter = ParquetConverter()
        with pytest.raises(ConversionError, match="No source files provided"):
            converter.convert(
                source_files=[],
                table_name="test",
                schema=sample_schema,
            )

    def test_convert_invalid_schema(self, temp_dir):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|\n")

        converter = ParquetConverter()
        with pytest.raises(SchemaError):
            converter.convert(
                source_files=[tbl_file],
                table_name="test",
                schema={},
            )

    def test_conversion_result_metadata(self, temp_dir, sample_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|100.50|\n2|Bob|200.75|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir),
        )

        assert "row_groups" in result.metadata
        assert "compression" in result.metadata
        assert "num_columns" in result.metadata
        assert result.metadata["num_columns"] == 3

        assert result.source_size_bytes > 0
        assert result.output_size_bytes > 0
        assert result.compression_ratio > 0

    def test_progress_callback(self, temp_dir, sample_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|100.50|\n")

        progress_updates = []

        def progress_callback(message: str, progress: float):
            progress_updates.append((message, progress))

        converter = ParquetConverter()
        converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=sample_schema,
            options=ConversionOptions(output_dir=temp_dir),
            progress_callback=progress_callback,
        )

        assert len(progress_updates) > 0

        assert any("Starting" in msg for msg, _ in progress_updates)
        assert any("Reading" in msg for msg, _ in progress_updates)
        assert any("Writing" in msg for msg, _ in progress_updates)
        assert any("complete" in msg for msg, _ in progress_updates)

    def test_get_output_path(self, temp_dir):

        converter = ParquetConverter()

        output_path = converter.get_output_path("customer", temp_dir)
        assert output_path == temp_dir / "customer.parquet"

        custom_dir = temp_dir / "custom"
        options = ConversionOptions(output_dir=custom_dir)
        output_path = converter.get_output_path("customer", temp_dir, options)
        assert output_path == custom_dir / "customer.parquet"


class TestParquetPartitioning:
    @pytest.fixture
    def temp_dir(self, tmp_path):

        return tmp_path

    @pytest.fixture
    def partitioned_schema(self):

        return {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "name", "type": "VARCHAR(25)"},
                {"name": "region", "type": "VARCHAR(10)"},
                {"name": "year", "type": "INTEGER"},
            ]
        }

    def test_convert_with_single_partition_column(self, temp_dir, partitioned_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n2|Bob|West|2023|\n3|Charlie|East|2024|\n4|David|West|2024|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(
                output_dir=temp_dir,
                partition_cols=["region"],
            ),
        )

        assert result.success is True
        assert result.row_count == 4
        assert result.metadata["partitioned"] is True
        assert result.metadata["partition_cols"] == ["region"]

        partitioned_dir = temp_dir / "test"
        assert partitioned_dir.exists()
        assert partitioned_dir.is_dir()

        east_dir = partitioned_dir / "region=East"
        west_dir = partitioned_dir / "region=West"
        assert east_dir.exists()
        assert west_dir.exists()

        east_files = list(east_dir.glob("*.parquet"))
        west_files = list(west_dir.glob("*.parquet"))
        assert len(east_files) >= 1
        assert len(west_files) >= 1

    def test_partitioned_row_groups_fill_to_the_row_group_size(self, temp_dir, partitioned_schema, monkeypatch):
        tbl_file = temp_dir / "test.tbl"
        regions = ("East", "West")
        tbl_file.write_text("".join(f"{i}|name-{i}|{regions[i % 2]}|2023|\n" for i in range(2000)))

        converter = ParquetConverter()
        stream_batches = converter.iter_record_batches
        monkeypatch.setattr(
            converter, "iter_record_batches", lambda *args, **kwargs: stream_batches(*args, block_size=4096, **kwargs)
        )
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(output_dir=temp_dir, partition_cols=["region"], row_group_size=400),
        )

        for region in regions:
            (part_file,) = (temp_dir / "test" / f"region={region}").glob("*.parquet")
            meta = pq.read_metadata(part_file)
            assert [meta.row_group(i).num_rows for i in range(meta.num_row_groups)] == [400, 400, 200]

        from benchbox.utils.datagen_version import compute_datagen_identity_hash

        assert result.metadata["parquet_writer"] == "benchbox-pyarrow-partitioned-v3"
        assert compute_datagen_identity_hash(
            "tpch", parquet_writer=result.metadata["parquet_writer"], parquet_row_group_size=122_880, scale_factor=1.0
        ) != compute_datagen_identity_hash(
            "tpch", parquet_writer="benchbox-pyarrow-streaming-v3", parquet_row_group_size=122_880, scale_factor=1.0
        )

    def test_convert_with_multiple_partition_columns(self, temp_dir, partitioned_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n2|Bob|West|2023|\n3|Charlie|East|2024|\n4|David|West|2024|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(
                output_dir=temp_dir,
                partition_cols=["region", "year"],
            ),
        )

        assert result.success is True
        assert result.metadata["partitioned"] is True
        assert result.metadata["partition_cols"] == ["region", "year"]

        partitioned_dir = temp_dir / "test"
        assert (partitioned_dir / "region=East" / "year=2023").exists()
        assert (partitioned_dir / "region=East" / "year=2024").exists()
        assert (partitioned_dir / "region=West" / "year=2023").exists()
        assert (partitioned_dir / "region=West" / "year=2024").exists()

    def test_partitioned_data_can_be_read_as_dataset(self, temp_dir, partitioned_schema):

        import pyarrow.dataset as ds

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n2|Bob|West|2023|\n3|Charlie|East|2024|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(
                output_dir=temp_dir,
                partition_cols=["region"],
            ),
        )

        partitioned_dir = result.output_files[0]
        dataset = ds.dataset(partitioned_dir, format="parquet", partitioning="hive")
        table = dataset.to_table()

        assert table.num_rows == 3

        data = table.to_pydict()
        assert set(data["region"]) == {"East", "West"}

    def test_partition_column_validation_invalid_column(self, temp_dir, partitioned_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n")

        converter = ParquetConverter()
        with pytest.raises(ConversionError, match="Partition column 'invalid_col' not found"):
            converter.convert(
                source_files=[tbl_file],
                table_name="test",
                schema=partitioned_schema,
                options=ConversionOptions(
                    output_dir=temp_dir,
                    partition_cols=["invalid_col"],
                ),
            )

    def test_partition_counts_in_metadata(self, temp_dir, partitioned_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n2|Bob|West|2023|\n3|Charlie|East|2024|\n4|David|North|2024|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(
                output_dir=temp_dir,
                partition_cols=["region"],
            ),
        )

        assert "partition_counts" in result.metadata
        assert result.metadata["partition_counts"]["region"] == 3

    def test_partitioned_with_compression(self, temp_dir, partitioned_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n2|Bob|West|2023|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(
                output_dir=temp_dir,
                partition_cols=["region"],
                compression="gzip",
            ),
        )

        assert result.success is True
        assert result.metadata["compression"] == "gzip"

    def test_non_partitioned_output_has_partitioned_false(self, temp_dir, partitioned_schema):

        tbl_file = temp_dir / "test.tbl"
        tbl_file.write_text("1|Alice|East|2023|\n")

        converter = ParquetConverter()
        result = converter.convert(
            source_files=[tbl_file],
            table_name="test",
            schema=partitioned_schema,
            options=ConversionOptions(output_dir=temp_dir),
        )

        assert result.metadata.get("partitioned") is False


class TestParquetStreamingAndBenchmarkCompatibility:
    def test_streaming_writes_exact_row_groups(self, tmp_path):
        import duckdb

        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "label", "type": "VARCHAR(25)"},
                {"name": "amount", "type": "DECIMAL(15,2)"},
            ]
        }
        tbl_file = tmp_path / "orders.tbl"
        lines = [f"{i}|row-{i}|{i * 1.25:.2f}|\n" for i in range(1, 351)]
        tbl_file.write_text("".join(lines), encoding="utf-8")

        converter = ParquetConverter()

        result = converter.convert(
            source_files=[tbl_file],
            table_name="orders",
            schema=schema,
            options=ConversionOptions(output_dir=tmp_path, row_group_size=100),
        )

        assert result.success is True
        assert result.row_count == 350
        assert result.metadata["row_groups"] == 4

        meta = pq.read_metadata(result.output_files[0])
        assert [meta.row_group(i).num_rows for i in range(meta.num_row_groups)] == [100, 100, 100, 50]

        con = duckdb.connect()
        try:
            from decimal import Decimal

            ref_path = tmp_path / "ref.parquet"
            ref_table = pa.table(
                {
                    "id": pa.array(list(range(1, 351)), type=pa.int64()),
                    "label": pa.array([f"row-{i}" for i in range(1, 351)], type=pa.string()),
                    "amount": pa.array([Decimal(f"{i * 1.25:.2f}") for i in range(1, 351)], type=pa.decimal128(15, 2)),
                }
            )
            pq.write_table(ref_table, ref_path)
            diff_a = con.execute(
                f"SELECT COUNT(*) FROM (SELECT * FROM read_parquet('{result.output_files[0]}') EXCEPT ALL SELECT * FROM read_parquet('{ref_path}'))"
            ).fetchone()[0]
            diff_b = con.execute(
                f"SELECT COUNT(*) FROM (SELECT * FROM read_parquet('{ref_path}') EXCEPT ALL SELECT * FROM read_parquet('{result.output_files[0]}'))"
            ).fetchone()[0]
            assert diff_a == 0
            assert diff_b == 0
        finally:
            con.close()

    def test_converts_tsbs_devops_dict_schema_headered_csv(self, tmp_path):
        schema = {
            "description": "CPU metrics",
            "columns": {
                "hostname": {"type": "VARCHAR(64)"},
                "usage_user": {"type": "DOUBLE"},
            },
        }
        csv_file = tmp_path / "cpu.csv"
        csv_file.write_text("hostname,usage_user\nhost_0,12.5\nhost_1,44.0\n", encoding="utf-8")

        result = ParquetConverter().convert(
            source_files=[csv_file],
            table_name="cpu",
            schema=schema,
            options=ConversionOptions(output_dir=tmp_path),
        )
        assert result.success is True
        assert result.row_count == 2
        table = pq.read_table(result.output_files[0])
        assert table.to_pydict() == {"hostname": ["host_0", "host_1"], "usage_user": [12.5, 44.0]}

    def test_converts_vector_search_pipe_csv_with_header_and_float_array(self, tmp_path):
        schema = {
            "columns": [
                {"name": "id", "type": "BIGINT", "nullable": False},
                {"name": "embedding", "type": "FLOAT_ARRAY", "nullable": False},
                {"name": "category", "type": "VARCHAR(50)", "nullable": False},
            ]
        }
        csv_file = tmp_path / "vectors.csv"
        csv_file.write_text("id|embedding|category\n1|[0.1,0.2]|cat_a\n2|[0.3,0.4]|cat_b\n", encoding="utf-8")

        result = ParquetConverter().convert(
            source_files=[csv_file],
            table_name="vectors",
            schema=schema,
            options=ConversionOptions(output_dir=tmp_path, strict_schema=True),
        )
        assert result.success is True
        assert result.row_count == 2
        table = pq.read_table(result.output_files[0])
        assert table.to_pydict()["embedding"] == ["[0.1,0.2]", "[0.3,0.4]"]

    def test_converts_coffeeshop_comma_csv_without_header(self, tmp_path):
        schema = {
            "columns": [
                {"name": "record_id", "type": "INTEGER"},
                {"name": "location_id", "type": "VARCHAR(32)"},
            ]
        }
        csv_file = tmp_path / "dim_locations.csv"
        csv_file.write_text("1,loc_east\n2,loc_west\n", encoding="utf-8")

        result = ParquetConverter().convert(
            source_files=[csv_file],
            table_name="dim_locations",
            schema=schema,
            options=ConversionOptions(output_dir=tmp_path),
        )
        assert result.success is True
        assert result.row_count == 2
        assert pq.read_table(result.output_files[0]).to_pydict() == {
            "record_id": [1, 2],
            "location_id": ["loc_east", "loc_west"],
        }

    def test_converts_joinorder_ddl_string_schema_and_preserves_manifest_provenance(self, tmp_path):
        import json

        from benchbox.core.runner.conversion import FormatConversionOrchestrator

        schema = {
            "title": {
                "columns": [
                    "id INTEGER PRIMARY KEY",
                    "title TEXT NOT NULL",
                    "production_year INTEGER",
                ]
            }
        }
        csv_file = tmp_path / "title.csv"
        csv_file.write_text("1,Movie A,2020\n2,Movie B,2021\n", encoding="utf-8")
        manifest_path = tmp_path / "_datagen_manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": "joinorder_synthetic",
                    "scale_factor": 0.01,
                    "formats": ["csv"],
                    "format_preference": ["csv"],
                    "data_generation_version": 1,
                    "base_constants_hash": "a" * 64,
                    "csv_delimiter": ",",
                    "csv_has_header": False,
                    "tables": {
                        "title": {
                            "formats": {
                                "csv": [{"path": "title.csv", "size_bytes": csv_file.stat().st_size, "row_count": 2}]
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        from benchbox.utils.datagen_version import compute_datagen_identity_hash

        results = FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=manifest_path,
            output_dir=tmp_path,
            target_format="parquet",
            schemas=schema,
        )
        assert results["title"].row_count == 2
        updated = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert updated["data_generation_version"] == 1
        assert updated["base_constants_hash"] == "a" * 64
        assert updated["csv_delimiter"] == ","
        assert "parquet" in updated["formats"]
        assert updated["format_preference"][0] == "parquet"
        assert updated["parquet_writer"] == "benchbox-pyarrow-streaming-v3"
        assert updated["parquet_row_group_size"] == 122_880
        assert "data_generation_identity_hash" not in updated
        assert updated["parquet_data_generation_identity_hash"] == compute_datagen_identity_hash(
            "joinorder_synthetic",
            parquet_writer="benchbox-pyarrow-streaming-v3",
            parquet_row_group_size=122_880,
            scale_factor=0.01,
        )

    def test_parquet_conversion_does_not_change_tbl_run_datagen_hash(self, tmp_path):
        import json

        from benchbox.core.runner.conversion import FormatConversionOrchestrator
        from benchbox.core.runner.runner import _attach_datagen_version
        from benchbox.core.schemas import BenchmarkConfig
        from benchbox.utils.datagen_version import (
            compute_base_constants_hash,
            compute_datagen_identity_hash,
            current_datagen_stamp,
        )
        from tests.fixtures.result_dict_fixtures import make_benchmark_results

        schema = {
            "nation": {
                "columns": [
                    {"name": "n_nationkey", "type": "INTEGER"},
                    {"name": "n_name", "type": "VARCHAR(25)"},
                ]
            }
        }
        tbl_file = tmp_path / "nation.tbl"
        tbl_file.write_text("0|ALGERIA|\n1|ARGENTINA|\n", encoding="utf-8")
        manifest_path = tmp_path / "_datagen_manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": "tpch",
                    "scale_factor": 1.0,
                    "formats": ["tbl"],
                    "format_preference": ["tbl"],
                    **current_datagen_stamp("tpch"),
                    "tables": {
                        "nation": {
                            "formats": {
                                "tbl": [{"path": "nation.tbl", "size_bytes": tbl_file.stat().st_size, "row_count": 2}]
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=manifest_path,
            output_dir=tmp_path,
            target_format="parquet",
            schemas=schema,
        )

        class _TpchBench:
            output_dir = tmp_path

        tbl_result = _attach_datagen_version(
            make_benchmark_results(benchmark_id="tpch", benchmark_name="tpch", platform="DuckDB", scale_factor=1.0),
            _TpchBench(),
            config=BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={}),
        )
        pq_result = _attach_datagen_version(
            make_benchmark_results(benchmark_id="tpch", benchmark_name="tpch", platform="DuckDB", scale_factor=1.0),
            _TpchBench(),
            config=BenchmarkConfig(
                name="tpch", display_name="TPC-H", scale_factor=1.0, options={"table_format": "parquet"}
            ),
        )
        spark_implicit_pq_result = _attach_datagen_version(
            make_benchmark_results(benchmark_id="tpch", benchmark_name="tpch", platform="Spark", scale_factor=1.0),
            _TpchBench(),
            config=BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={}),
        )
        external_implicit_pq_result = _attach_datagen_version(
            make_benchmark_results(benchmark_id="tpch", benchmark_name="tpch", platform="DuckDB", scale_factor=1.0),
            _TpchBench(),
            config=BenchmarkConfig(
                name="tpch", display_name="TPC-H", scale_factor=1.0, options={"table_mode": "external"}
            ),
        )
        expected_pq_hash = compute_datagen_identity_hash(
            "tpch",
            parquet_writer="benchbox-pyarrow-streaming-v3",
            parquet_row_group_size=122_880,
            scale_factor=1.0,
        )
        assert tbl_result.data_generation_hash == compute_base_constants_hash("tpch")
        assert pq_result.data_generation_hash == expected_pq_hash
        assert spark_implicit_pq_result.data_generation_hash == expected_pq_hash
        assert external_implicit_pq_result.data_generation_hash == expected_pq_hash
        assert pq_result.data_generation_hash != tbl_result.data_generation_hash

        from benchbox.core.runner.runner import _validate_manifest_if_present

        legacy_pq_dir = tmp_path / "legacy_mixed_pq"
        legacy_pq_dir.mkdir()
        (legacy_pq_dir / "nation.tbl").write_bytes(b"0|ALGERIA|\n")
        (legacy_pq_dir / "nation.parquet").write_bytes(b"PAR1")
        (legacy_pq_dir / "_datagen_manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": "tpch",
                    "scale_factor": 1.0,
                    "formats": ["tbl", "parquet"],
                    "format_preference": ["parquet", "tbl"],
                    **current_datagen_stamp("tpch"),
                    "tables": {
                        "nation": {
                            "formats": {
                                "tbl": [{"path": "nation.tbl", "size_bytes": 11, "row_count": 1}],
                                "parquet": [{"path": "nation.parquet", "size_bytes": 4, "row_count": 1}],
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        class _LegacyMixedBench:
            output_dir = legacy_pq_dir
            tables = None

        cfg_no_fmt = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={})
        cfg_ext = BenchmarkConfig(
            name="tpch", display_name="TPC-H", scale_factor=1.0, options={"table_mode": "external"}
        )
        assert _validate_manifest_if_present(_LegacyMixedBench(), cfg_no_fmt, quiet=True, platform_name="duckdb")[
            ::2
        ] == (False, "present")
        assert _validate_manifest_if_present(_LegacyMixedBench(), cfg_no_fmt, quiet=True, platform_name="lakesail")[
            ::2
        ] == (False, "present")
        assert _validate_manifest_if_present(_LegacyMixedBench(), cfg_ext, quiet=True, platform_name="duckdb")[::2] == (
            False,
            "present",
        )

        manifest_file = legacy_pq_dir / "_datagen_manifest.json"
        tbl_first = json.loads(manifest_file.read_text(encoding="utf-8")) | {"format_preference": ["tbl", "parquet"]}
        manifest_file.write_text(json.dumps(tbl_first), encoding="utf-8")
        assert _validate_manifest_if_present(_LegacyMixedBench(), cfg_no_fmt, quiet=True, platform_name="duckdb")[
            ::2
        ] == (True, "present")

    def test_pre_streaming_parquet_manifest_is_stale_for_parquet_runs(self, tmp_path):
        from benchbox.core.tpch_skew.generator import TPCHSkewDataGenerator
        from benchbox.core.tpch_skew.skew_config import SkewConfiguration
        from benchbox.utils.datagen_version import (
            compute_datagen_identity_hash,
            current_datagen_stamp,
            describe_datagen_staleness,
            manifest_datagen_is_current,
        )

        legacy_pq_manifest = {
            "benchmark": "h2odb",
            "scale_factor": 1.0,
            "formats": ["tbl", "parquet"],
            "format_preference": ["parquet", "tbl"],
            **current_datagen_stamp("h2odb"),
        }
        assert manifest_datagen_is_current(legacy_pq_manifest, benchmark="h2odb") is True
        assert (
            manifest_datagen_is_current(legacy_pq_manifest, benchmark="h2odb", expected_table_format="parquet") is False
        )
        reason = describe_datagen_staleness(legacy_pq_manifest, benchmark="h2odb", expected_table_format="parquet")
        assert reason is not None and "streaming row-group layout" in reason

        streaming_pq_manifest = {
            **legacy_pq_manifest,
            "parquet_writer": "benchbox-pyarrow-streaming-v3",
            "parquet_row_group_size": 122_880,
        }
        assert (
            manifest_datagen_is_current(streaming_pq_manifest, benchmark="h2odb", expected_table_format="parquet")
            is True
        )
        for retired_writer in ("benchbox-duckdb-streaming", "benchbox-streaming"):
            retired_manifest = {**streaming_pq_manifest, "parquet_writer": retired_writer}
            assert (
                manifest_datagen_is_current(retired_manifest, benchmark="h2odb", expected_table_format="parquet")
                is False
            )
            reason = describe_datagen_staleness(retired_manifest, benchmark="h2odb", expected_table_format="parquet")
            assert reason is not None and retired_writer in reason
        assert manifest_datagen_is_current(
            {**streaming_pq_manifest, "parquet_writer": "benchbox-duckdb-streaming"}, benchmark="h2odb"
        )

        skew_cfg = SkewConfiguration(seed=42)
        skew_gen = TPCHSkewDataGenerator(scale_factor=0.01, output_dir=tmp_path, skew_config=skew_cfg)
        identity = skew_cfg.datagen_identity()
        skew_pq_manifest = {
            "benchmark": "tpch_skew",
            "scale_factor": 0.01,
            "skew_configuration": identity,
            "skew_configuration_hash": skew_cfg.datagen_identity_hash(),
            "parquet_writer": "benchbox-pyarrow-streaming-v3",
            "parquet_row_group_size": 122_880,
            "data_generation_identity_hash": compute_datagen_identity_hash("tpch_skew", identity, scale_factor=0.01),
            "parquet_data_generation_identity_hash": compute_datagen_identity_hash(
                "tpch_skew",
                identity,
                parquet_writer="benchbox-pyarrow-streaming-v3",
                parquet_row_group_size=122_880,
                scale_factor=0.01,
            ),
        }
        assert skew_gen.manifest_matches_datagen_identity(skew_pq_manifest) is True

    @pytest.mark.parametrize("suffix", ["", ".gz"])
    def test_multi_chunk_input_has_one_writer_exact_row_groups_and_reader_independent_bytes(self, tmp_path, suffix):
        import gzip

        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "label", "type": "VARCHAR(25)"},
                {"name": "amount", "type": "DECIMAL(15,2)"},
            ]
        }
        source_files = []
        for chunk in range(3):
            payload = "".join(
                f"{i}|item-{i}|{i * 2.5:.2f}|\n" for i in range(chunk * 3_000 + 1, (chunk + 1) * 3_000 + 1)
            ).encode()
            path = tmp_path / f"lineitem.tbl.{chunk + 1}{suffix}"
            path.write_bytes(gzip.compress(payload, mtime=0) if suffix else payload)
            source_files.append(path)

        outputs = {}
        for readers in (1, 2, 3):
            out_dir = tmp_path / f"readers-{readers}"
            out_dir.mkdir()
            converter = ParquetConverter()
            original = converter.iter_record_batches
            converter.iter_record_batches = lambda *a, _r=readers, _o=original, **k: _o(*a, readers=_r, **k)
            result = converter.convert(
                source_files=source_files,
                table_name="lineitem",
                schema=schema,
                options=ConversionOptions(output_dir=out_dir, row_group_size=2_048),
            )
            assert result.row_count == 9_000
            assert result.metadata["parquet_writer"] == "benchbox-pyarrow-streaming-v3"
            meta = pq.read_metadata(result.output_files[0])
            sizes = [meta.row_group(i).num_rows for i in range(meta.num_row_groups)]
            assert sizes[:-1] == [2_048] * (len(sizes) - 1)
            assert sum(sizes) == 9_000
            ids = pq.read_table(result.output_files[0], columns=["id"]).column("id").to_pylist()
            assert ids == list(range(1, 9_001))
            outputs[readers] = result.output_files[0].read_bytes()
        assert outputs[1] == outputs[2] == outputs[3]

    def test_parallel_reader_failure_in_a_later_chunk_raises_without_hanging(self, tmp_path):
        schema = {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "label", "type": "VARCHAR(25)"}]}
        good = tmp_path / "t.tbl.1"
        good.write_text("".join(f"{i}|x\n" for i in range(50_000)), encoding="utf-8")
        bad = tmp_path / "t.tbl.2"
        bad.write_text("1|x\nnot-a-number|y\n", encoding="utf-8")
        tail = tmp_path / "t.tbl.3"
        tail.write_text("".join(f"{i}|x\n" for i in range(50_000)), encoding="utf-8")

        with pytest.raises(ConversionError, match="not-a-number"):
            ParquetConverter().convert(
                source_files=[good, bad, tail],
                table_name="t",
                schema=schema,
                options=ConversionOptions(output_dir=tmp_path / "out"),
            )
        assert not (tmp_path / "out" / "t.parquet").exists()

    @pytest.mark.parametrize("readers", [1, 2])
    def test_source_line_count_catches_rows_merged_by_a_stray_quote(self, tmp_path, readers):
        schema = {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "label", "type": "VARCHAR(25)"}]}
        first = tmp_path / "t_1.csv"
        first.write_text("1|ok\n", encoding="utf-8")
        merged = tmp_path / "t_2.csv"
        merged.write_text('2|"open\nclose"\n3|ok\n', encoding="utf-8")
        converter = ParquetConverter()
        original = converter.iter_record_batches
        converter.iter_record_batches = lambda *a, **k: original(*a, readers=readers, **k)

        with pytest.raises(ConversionError, match="input=4 rows, output=3 rows"):
            converter.convert(
                source_files=[first, merged],
                table_name="t",
                schema=schema,
                options=ConversionOptions(output_dir=tmp_path / "out", delimiter="|"),
            )
        assert not (tmp_path / "out" / "t.parquet").exists()

    def test_manifest_null_marker_keeps_empty_strings_in_not_null_columns(self, tmp_path):
        import json

        from benchbox.core.runner.conversion import FormatConversionOrchestrator

        source = tmp_path / "hits.csv"
        source.write_text('1,"",x\n2,,__NULL__\n3,ref,y\n', encoding="utf-8")
        (tmp_path / "_datagen_manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": "clickbench",
                    "scale_factor": 0.01,
                    "formats": ["csv"],
                    "format_preference": ["csv"],
                    "csv_delimiter": ",",
                    "csv_has_header": False,
                    "csv_null_marker": "__NULL__",
                    "tables": {
                        "hits": {
                            "formats": {
                                "csv": [{"path": "hits.csv", "size_bytes": source.stat().st_size, "row_count": 3}]
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        schema = {
            "hits": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False},
                    {"name": "referer", "type": "VARCHAR", "nullable": False},
                    {"name": "tag", "type": "VARCHAR"},
                ]
            }
        }

        results = FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=tmp_path / "_datagen_manifest.json",
            output_dir=tmp_path,
            target_format="parquet",
            schemas=schema,
        )

        table = pq.read_table(results["hits"].output_files[0])
        assert table.column("referer").to_pylist() == ["", "", "ref"]
        assert table.column("tag").to_pylist() == ["x", None, "y"]
        assert table.schema.field("referer").nullable is False

    def test_independent_row_count_validation_detects_mismatch_on_all_paths(self, tmp_path):
        schema = {
            "columns": [
                {"name": "id", "type": "INTEGER"},
                {"name": "region", "type": "VARCHAR(16)"},
            ]
        }
        tbl_file = tmp_path / "orders.tbl"
        tbl_file.write_text("1|EAST\n2|WEST\n3|NORTH\n", encoding="utf-8")
        converter = ParquetConverter()

        duck_dir = tmp_path / "duck_bad"
        duck_dir.mkdir()
        with pytest.raises(ConversionError, match="Row count mismatch"):
            converter.convert(
                source_files=[tbl_file],
                table_name="orders",
                schema=schema,
                options=ConversionOptions(output_dir=duck_dir, row_group_size=122_880, expected_row_count=99),
            )
        assert not (duck_dir / "orders.parquet").exists()

        pa_dir = tmp_path / "pa_bad"
        pa_dir.mkdir()
        with pytest.raises(ConversionError, match="Row count mismatch"):
            converter.convert(
                source_files=[tbl_file],
                table_name="orders",
                schema=schema,
                options=ConversionOptions(
                    output_dir=pa_dir,
                    row_group_size=122_880,
                    data_page_version="1.0",
                    expected_row_count=99,
                ),
            )
        assert not (pa_dir / "orders.parquet").exists()

        part_dir = tmp_path / "part_bad"
        part_dir.mkdir()
        with pytest.raises(ConversionError, match="Row count mismatch"):
            converter.convert(
                source_files=[tbl_file],
                table_name="orders",
                schema=schema,
                options=ConversionOptions(
                    output_dir=part_dir,
                    partition_cols=["region"],
                    expected_row_count=99,
                ),
            )
        assert not (part_dir / "orders").exists()

    def test_orchestrator_ignores_unmeasured_estimated_manifest_row_counts(self, tmp_path):
        import json

        from benchbox.core.runner.conversion import FormatConversionOrchestrator

        schema = {
            "nation": {
                "columns": [
                    {"name": "n_nationkey", "type": "INTEGER"},
                    {"name": "n_name", "type": "VARCHAR(25)"},
                ]
            }
        }
        tbl_file = tmp_path / "nation.tbl"
        tbl_file.write_text("0|ALGERIA\n1|ARGENTINA\n2|BRAZIL\n", encoding="utf-8")
        manifest_path = tmp_path / "_datagen_manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": "tpch_skew",
                    "scale_factor": 10.0,
                    "formats": ["tbl"],
                    "format_preference": ["tbl"],
                    "tables": {
                        "nation": {
                            "formats": {
                                "tbl": [
                                    {
                                        "path": "nation.tbl",
                                        "size_bytes": tbl_file.stat().st_size,
                                        "row_count": 250,
                                    }
                                ]
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        results = FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=manifest_path,
            output_dir=tmp_path,
            target_format="parquet",
            schemas=schema,
        )
        assert results["nation"].row_count == 3
        updated = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert updated["tables"]["nation"]["formats"]["parquet"][0]["row_count"] == 3

    def test_orchestrator_honors_per_entry_write_delimited_manifest_dialect(self, tmp_path):
        from benchbox.core.manifest_utils import write_delimited_manifest
        from benchbox.core.runner.conversion import FormatConversionOrchestrator

        csv_file = tmp_path / "metrics.csv"
        csv_file.write_text("col_a;col_b\n1;hello\n2;world\n", encoding="utf-8")

        class _StubGenerator:
            output_dir = tmp_path
            scale_factor = 0.01
            compress_data = False
            compression_type = "none"

        write_delimited_manifest(
            _StubGenerator(),
            "custom_bench",
            {"metrics": csv_file},
            {"metrics": 2},
            delimiter=";",
            has_header=True,
        )
        schema = {
            "metrics": {
                "columns": [
                    {"name": "id", "type": "INTEGER"},
                    {"name": "label", "type": "VARCHAR(20)"},
                ]
            }
        }
        results = FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=tmp_path / "_datagen_manifest.json",
            output_dir=tmp_path,
            target_format="parquet",
            schemas=schema,
        )
        assert results["metrics"].row_count == 2
        assert pq.read_table(results["metrics"].output_files[0]).to_pydict() == {
            "id": [1, 2],
            "label": ["hello", "world"],
        }


class TestParquetValueSemantics:
    @staticmethod
    def _convert(tmp_path, schema_columns, files, **options):
        out_dir = tmp_path / "out"
        out_dir.mkdir(exist_ok=True)
        return ParquetConverter().convert(
            source_files=files,
            table_name="t",
            schema={"columns": schema_columns},
            options=ConversionOptions(output_dir=out_dir, **options),
        )

    def test_backslash_is_preserved(self, tmp_path):
        source = tmp_path / "t.tbl"
        source.write_text("1|back\\slash|\n2|trail\\|\n3|a\\\\b|\n", encoding="utf-8")

        result = self._convert(
            tmp_path,
            [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR(20)"}],
            [source],
        )

        assert pq.read_table(result.output_files[0]).to_pydict()["v"] == ["back\\slash", "trail\\", "a\\\\b"]

    def test_decimal_precision_overflow_fails(self, tmp_path):
        source = tmp_path / "t.tbl"
        source.write_text("1|12345678901234.5|\n", encoding="utf-8")

        with pytest.raises(ConversionError, match="Decimal overflow in column 'amount'"):
            self._convert(
                tmp_path,
                [{"name": "id", "type": "INTEGER"}, {"name": "amount", "type": "DECIMAL(15,2)"}],
                [source],
            )

        assert not (tmp_path / "out" / "t.parquet").exists()

    def test_decimal_at_precision_limit_is_accepted(self, tmp_path):
        source = tmp_path / "t.tbl"
        source.write_text("1|9999999999999.99|\n2|-9999999999999.99|\n", encoding="utf-8")

        result = self._convert(
            tmp_path,
            [{"name": "id", "type": "INTEGER"}, {"name": "amount", "type": "DECIMAL(15,2)"}],
            [source],
        )

        assert result.row_count == 2

    def test_quoted_delimiter_is_not_mistaken_for_a_trailing_delimiter(self, tmp_path):
        source = tmp_path / "t.csv"
        source.write_text('1|"q|p"\n2|plain\n', encoding="utf-8")

        result = self._convert(
            tmp_path,
            [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR(20)"}],
            [source],
        )

        assert pq.read_table(result.output_files[0]).to_pydict() == {"id": [1, 2], "v": ["q|p", "plain"]}

    def test_headered_row_with_an_extra_field_still_fails(self, tmp_path):
        source = tmp_path / "t.csv"
        source.write_text("id|v\n1|a|extra\n", encoding="utf-8")

        with pytest.raises(ConversionError):
            self._convert(
                tmp_path,
                [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR(20)"}],
                [source],
            )

    @staticmethod
    def _unique_string_rows(count):
        import hashlib

        return [f"{i}|{hashlib.md5(str(i).encode()).hexdigest() * 2}|\n" for i in range(count)]

    @pytest.mark.slow
    def test_output_bytes_do_not_depend_on_input_chunk_boundaries(self, tmp_path):
        rows = self._unique_string_rows(250_000)
        single = tmp_path / "single.tbl"
        single.write_text("".join(rows), encoding="utf-8")
        bounds = [0, 13_001, 40_000, 77_777, 120_000, 121_001, 250_000]
        shards = []
        for index, (lo, hi) in enumerate(zip(bounds, bounds[1:]), start=1):
            shard = tmp_path / f"shard.tbl.{index}"
            shard.write_text("".join(rows[lo:hi]), encoding="utf-8")
            shards.append(shard)
        columns = [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR(200)"}]

        written = []
        for label, files in (("one", [single]), ("many", shards)):
            out_dir = tmp_path / label
            out_dir.mkdir()
            self._convert_to(out_dir, columns, files)
            written.append((out_dir / "t.parquet").read_bytes())

        assert written[0] == written[1]

    @pytest.mark.slow
    def test_partitioned_output_bytes_do_not_depend_on_input_chunk_boundaries(self, tmp_path):
        rows = [row.replace("|", f"|{index % 3}|", 1) for index, row in enumerate(self._unique_string_rows(250_000))]
        single = tmp_path / "single.tbl"
        single.write_text("".join(rows), encoding="utf-8")
        bounds = [0, 13_001, 40_000, 77_777, 120_000, 121_001, 250_000]
        shards = []
        for index, (lo, hi) in enumerate(zip(bounds, bounds[1:]), start=1):
            shard = tmp_path / f"shard.tbl.{index}"
            shard.write_text("".join(rows[lo:hi]), encoding="utf-8")
            shards.append(shard)
        columns = [
            {"name": "id", "type": "INTEGER"},
            {"name": "g", "type": "INTEGER"},
            {"name": "v", "type": "VARCHAR(200)"},
        ]

        written = []
        for label, files in (("one", [single]), ("many", shards)):
            out_dir = tmp_path / label
            out_dir.mkdir()
            self._convert_to(out_dir, columns, files, partition_cols=["g"])
            written.append({p.relative_to(out_dir): p.read_bytes() for p in sorted((out_dir / "t").rglob("*.parquet"))})

        assert written[0].keys() == written[1].keys()
        assert written[0] == written[1]

    @staticmethod
    def _convert_to(out_dir, columns, files, **options):
        return ParquetConverter().convert(
            source_files=files,
            table_name="t",
            schema={"columns": columns},
            options=ConversionOptions(output_dir=out_dir, compression="none", **options),
        )


class TestNativeLayout:
    COLUMNS = [
        {"name": "id", "type": "INTEGER"},
        {"name": "small", "type": "DECIMAL(9,2)"},
        {"name": "money", "type": "DECIMAL(15,2)"},
        {"name": "wide", "type": "DECIMAL(38,2)"},
    ]

    @pytest.mark.parametrize("partition_cols", [[], ["id"]])
    def test_decimals_that_fit_are_stored_as_integers(self, tmp_path, partition_cols):
        source = tmp_path / "t.tbl"
        source.write_text("1|1.25|2.50|3.75|\n", encoding="utf-8")

        result = ParquetConverter().convert(
            [source],
            "t",
            {"columns": self.COLUMNS},
            ConversionOptions(output_dir=tmp_path / "out", partition_cols=partition_cols),
        )

        output = result.output_files[0]
        path = next(output.rglob("*.parquet")) if output.is_dir() else output
        parquet_schema = pq.read_metadata(path).schema
        physical = {
            parquet_schema.column(i).name: parquet_schema.column(i).physical_type for i in range(len(parquet_schema))
        }
        assert physical["small"] == "INT32"
        assert physical["money"] == "INT64"
        assert physical["wide"] == "FIXED_LEN_BYTE_ARRAY"

    def test_row_groups_span_source_files(self, tmp_path):
        files = []
        for part in range(3):
            path = tmp_path / f"t.tbl.{part + 1}"
            path.write_text("".join(f"{row}|\n" for row in range(100_000)), encoding="utf-8")
            files.append(path)

        result = ParquetConverter().convert(files, "t", {"columns": [{"name": "id", "type": "INTEGER"}]})

        metadata = pq.read_metadata(result.output_files[0])
        assert [metadata.row_group(i).num_rows for i in range(metadata.num_row_groups)] == [122_880, 122_880, 54_240]

    @pytest.mark.parametrize(("suffix", "quoted"), [(".tbl", '"a"'), (".csv", "a")])
    def test_quotes_follow_the_source_format(self, tmp_path, suffix, quoted):
        source = tmp_path / f"t{suffix}"
        source.write_text('1|"a"\n', encoding="utf-8")

        result = ParquetConverter().convert(
            [source],
            "t",
            {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR"}]},
            ConversionOptions(output_dir=tmp_path / "out", delimiter="|"),
        )

        assert pq.read_table(result.output_files[0]).column("v").to_pylist() == [quoted]

    @pytest.mark.parametrize(
        ("suffix", "metadata", "expected"),
        [
            (".csv", {}, ""),
            (".tbl", {"csv_null_marker": None}, ""),
            (".tbl", {}, None),
            (".csv", {"csv_null_marker": ""}, None),
        ],
    )
    def test_empty_strings_follow_the_declared_null_marker(self, tmp_path, suffix, metadata, expected):
        from benchbox.core.runner.conversion import FormatConversionOrchestrator

        source = tmp_path / f"t{suffix}"
        source.write_text("1|\n" if suffix == ".csv" else "1||\n", encoding="utf-8")
        (tmp_path / "_datagen_manifest.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": "custom",
                    "scale_factor": 1.0,
                    "csv_delimiter": "|",
                    **metadata,
                    "tables": {
                        "t": {
                            "formats": {
                                suffix[1:]: [{"path": source.name, "size_bytes": source.stat().st_size, "row_count": 1}]
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        results = FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=tmp_path / "_datagen_manifest.json",
            output_dir=tmp_path,
            target_format="parquet",
            schemas={"t": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR"}]}},
        )

        assert pq.read_table(results["t"].output_files[0]).column("v").to_pylist() == [expected]


class TestOlderManifests:
    SCHEMAS = {"t": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "INTEGER"}]}}

    @staticmethod
    def _convert(tmp_path, benchmark, name, content, schemas, metadata, **options):
        from benchbox.core.runner.conversion import FormatConversionOrchestrator

        source = tmp_path / name
        source.write_text(content, encoding="utf-8")
        entry = {"path": name, "size_bytes": source.stat().st_size, "row_count": 1}
        manifest = tmp_path / "_datagen_manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": 2,
                    "benchmark": benchmark,
                    "scale_factor": 1.0,
                    **metadata,
                    "tables": {"t": {"formats": {source.suffix[1:]: [entry]}}},
                }
            ),
            encoding="utf-8",
        )
        results = FormatConversionOrchestrator().convert_benchmark_tables(
            manifest_path=manifest,
            output_dir=tmp_path,
            target_format="parquet",
            schemas=schemas,
            options=ConversionOptions(**options),
        )
        return pq.read_table(results["t"].output_files[0]).to_pylist()

    def test_data_vault_without_a_recorded_quote_is_still_unquoted(self, tmp_path):
        schemas = {"t": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR"}]}}

        rows = self._convert(tmp_path, "datavault", "t.tbl", '1|"Manufacturer#1"\n', schemas, {"csv_delimiter": "|"})

        assert rows == [{"id": 1, "v": "Manufacturer#1"}]

    @pytest.mark.parametrize("dataset", ["nyctaxi", "flightdata"])
    @pytest.mark.parametrize("metadata", [{}, {"csv_null_marker": None}])
    def test_blank_number_uses_the_benchmark_null_marker(self, tmp_path, dataset, metadata):
        rows = self._convert(tmp_path, dataset, "t.csv", "1,\n", self.SCHEMAS, metadata)

        assert rows == [{"id": 1, "v": None}]

    def test_blank_number_without_any_declaration_names_the_manifest_key(self, tmp_path):
        with pytest.raises(RuntimeError, match='"csv_null_marker": ""'):
            self._convert(tmp_path, "custom", "t.csv", "1,\n", self.SCHEMAS, {})

    def test_explicit_empty_null_marker_from_the_caller_is_kept(self, tmp_path):
        rows = self._convert(tmp_path, "custom", "t.csv", "1,\n", self.SCHEMAS, {}, null_marker="")

        assert rows == [{"id": 1, "v": None}]


class TestRowGroupSlicing:
    def test_row_groups_preserve_exact_boundaries_across_irregular_batches(self):
        from benchbox.utils.format_converters.parquet_converter import iter_row_groups

        schema = pa.schema([("id", pa.int64()), ("label", pa.string())])
        batch_sizes = [0, 3, 10, 1, 7, 4]
        batches = []
        cursor = 0
        for count in batch_sizes:
            batches.append(
                pa.record_batch(
                    [
                        pa.array(range(cursor, cursor + count), type=pa.int64()),
                        pa.array([f"row-{idx}" for idx in range(cursor, cursor + count)], type=pa.string()),
                    ],
                    schema=schema,
                )
            )
            cursor += count

        groups = list(iter_row_groups(iter(batches), schema, size=6))
        assert [group.num_rows for group in groups] == [6, 6, 6, 6, 1]
        combined = pa.concat_tables(groups)
        assert combined.column("id").to_pylist() == list(range(25))
        assert combined.column("label").to_pylist() == [f"row-{idx}" for idx in range(25)]

    def test_row_groups_empty_stream_yields_nothing(self):
        from benchbox.utils.format_converters.parquet_converter import iter_row_groups

        schema = pa.schema([("id", pa.int64())])
        assert list(iter_row_groups(iter([]), schema, size=4)) == []
        empty_batch = pa.record_batch([pa.array([], type=pa.int64())], schema=schema)
        assert list(iter_row_groups(iter([empty_batch]), schema, size=4)) == []


class TestStreamingReaderMemoryControls:
    def test_skips_source_line_count_when_expected_row_count_provided(self, tmp_path, monkeypatch):
        from benchbox.utils.format_converters import base as base_mod

        tbl = tmp_path / "t.tbl"
        tbl.write_text("1|a|\n2|b|\n3|a|\n")
        schema = {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "g", "type": "VARCHAR(10)"}]}

        calls: list[Path] = []
        original_count = base_mod._count_source_lines

        def spy_count(path: Path) -> int:
            calls.append(path)
            return original_count(path)

        monkeypatch.setattr(base_mod, "_count_source_lines", spy_count)

        converter = ParquetConverter()
        single_out = tmp_path / "single"
        single_out.mkdir()
        result = converter.convert(
            source_files=[tbl],
            table_name="t",
            schema=schema,
            options=ConversionOptions(output_dir=single_out, expected_row_count=3, validate_row_count=True),
        )
        assert result.row_count == 3
        assert calls == []

        part_out = tmp_path / "part"
        part_out.mkdir()
        part_result = converter.convert(
            source_files=[tbl],
            table_name="t",
            schema=schema,
            options=ConversionOptions(
                output_dir=part_out,
                partition_cols=["g"],
                expected_row_count=3,
                validate_row_count=True,
            ),
        )
        assert part_result.row_count == 3
        assert calls == []

        no_validate_out = tmp_path / "novalidate"
        no_validate_out.mkdir()
        no_validate_result = converter.convert(
            source_files=[tbl],
            table_name="t",
            schema=schema,
            options=ConversionOptions(output_dir=no_validate_out, validate_row_count=False),
        )
        assert no_validate_result.row_count == 3
        assert calls == []

        counted_out = tmp_path / "counted"
        counted_out.mkdir()
        counted_result = converter.convert(
            source_files=[tbl],
            table_name="t",
            schema=schema,
            options=ConversionOptions(output_dir=counted_out, validate_row_count=True),
        )
        assert counted_result.row_count == 3
        assert calls == [tbl]

    def test_csv_reader_disables_internal_threads(self, tmp_path, monkeypatch):
        from benchbox.utils.format_converters import base as base_mod

        tbl = tmp_path / "t.tbl"
        tbl.write_text("1|a|\n2|b|\n")
        schema = {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "v", "type": "VARCHAR(10)"}]}

        captured: list[bool] = []
        original_read_options = base_mod.csv.ReadOptions

        def spy_read_options(*args, **kwargs):
            captured.append(kwargs.get("use_threads"))
            return original_read_options(*args, **kwargs)

        monkeypatch.setattr(base_mod.csv, "ReadOptions", spy_read_options)

        converter = ParquetConverter()
        batches = list(converter.iter_record_batches([tbl], schema))
        assert sum(b.num_rows for b in batches) == 2
        assert captured == [False]
