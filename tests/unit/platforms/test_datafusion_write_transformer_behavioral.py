from __future__ import annotations

import bz2
from decimal import Decimal

import pytest

from benchbox.core.write_primitives.catalog import load_write_primitives_catalog
from benchbox.platforms.datafusion_write_transformer import transform_write_sql

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(("size", "suffix"), [("small", "1k"), ("medium", "100k"), ("large", "1m")])
def test_catalog_bzip2_loads_its_declared_compressed_file(size, suffix, tmp_path):
    operation_id = f"bulk_load_csv_{size}_bzip2"
    operation = load_write_primitives_catalog().operations[operation_id]
    filename = f"csv_{size}_{suffix}.csv.bz2"
    assert operation.file_dependencies == [filename]
    assert operation.platform_overrides["duckdb"] is None
    assert operation.platform_overrides["singlestore"] is None

    datafusion = pytest.importorskip("datafusion")
    (tmp_path / filename).write_bytes(
        bz2.compress(
            b"o_orderkey,o_custkey,o_orderstatus,o_totalprice,o_orderdate,o_orderpriority,o_clerk,o_shippriority,o_comment\n"
            b"10,2,O,0.29,1995-01-01,P,Clerk#1,0,first\n"
            b"20,3,F,9999999999999.99,1995-01-02,P,Clerk#2,0,second\n"
        )
    )
    sql = transform_write_sql(operation.id, operation.category, operation.write_sql, operation.file_dependencies)
    ctx = datafusion.SessionContext()
    ctx.sql(
        "CREATE TABLE bulk_load_ops_target (o_orderkey INTEGER, o_custkey INTEGER, o_orderstatus VARCHAR, "
        "o_totalprice DECIMAL(15,2), o_orderdate DATE, o_orderpriority VARCHAR, o_clerk VARCHAR, "
        "o_shippriority INTEGER, o_comment VARCHAR)"
    ).collect()
    for statement in sql.format(file_path=tmp_path).split(";"):
        ctx.sql(statement).collect()

    external_prices = ctx.sql(f"SELECT o_totalprice FROM bb_df_ext_{operation_id}").schema().field("o_totalprice")
    assert str(external_prices.type) == "decimal128(15, 2)"
    assert ctx.sql("SELECT o_orderkey, o_totalprice FROM bulk_load_ops_target ORDER BY o_orderkey").to_pylist() == [
        {"o_orderkey": 10, "o_totalprice": Decimal("0.29")},
        {"o_orderkey": 20, "o_totalprice": Decimal("9999999999999.99")},
    ]


class TestTransformWriteSql:
    def test_non_bulk_load_sql_is_unchanged(self):
        sql = "INSERT INTO bulk_load_ops_target VALUES (1)"

        result = transform_write_sql("insert_single_row", "insert", sql)

        assert result == sql

    def test_copy_based_csv_bulk_load_rewrites_to_external_table(self):
        sql = """
        TRUNCATE TABLE bulk_load_ops_target;
        COPY bulk_load_ops_target FROM '/tmp/input.csv.gz'
        WITH (DELIMITER '|', QUOTE '"', ESCAPE '"', DATEFORMAT '%Y/%m/%d', NULL 'NULL')
        """

        result = transform_write_sql("bulk_load_csv_small", "bulk_load", sql)

        assert "TRUNCATE TABLE" not in result
        assert "DROP TABLE IF EXISTS bb_df_ext_bulk_load_csv_small" in result
        assert "o_totalprice DECIMAL(15,2)" in result
        assert "LOCATION '/tmp/input.csv.gz'" in result
        assert "'has_header' 'true'" in result
        assert "'compression' 'gzip'" in result
        assert "'delimiter' '|'" in result
        assert "'quote' '\"'" in result
        assert "'escape' '\"'" in result
        assert "'date_format' '%Y/%m/%d'" in result
        assert "'null_value' 'NULL'" in result
        assert "INSERT INTO bulk_load_ops_target SELECT * FROM bb_df_ext_bulk_load_csv_small" in result

    def test_copy_based_parquet_bulk_load_uses_parquet_storage(self):
        sql = "COPY bulk_load_ops_target FROM '/tmp/input.parquet' (FORMAT PARQUET)"

        result = transform_write_sql("bulk_load_parquet", "bulk_load", sql)

        assert "CREATE EXTERNAL TABLE bb_df_ext_bulk_load_parquet STORED AS PARQUET" in result
        assert "OPTIONS (" not in result

    def test_parallel_multi_file_bulk_load_builds_union_all_insert(self):
        result = transform_write_sql(
            "bulk_load_parallel_multi_file",
            "bulk_load",
            "TRUNCATE TABLE bulk_load_ops_target;",
            ["part-000.csv", "part-001.csv"],
        )

        assert "CREATE EXTERNAL TABLE bb_df_ext_bulk_load_parallel_multi_file_0" in result
        assert "CREATE EXTERNAL TABLE bb_df_ext_bulk_load_parallel_multi_file_1" in result
        assert "LOCATION '{file_path}/part-000.csv'" in result
        assert "LOCATION '{file_path}/part-001.csv'" in result
        assert "UNION ALL" in result

    def test_read_csv_auto_rewrite_replaces_scan_and_strips_truncate(self):
        sql = """
        TRUNCATE TABLE bulk_load_ops_target;
        INSERT INTO bulk_load_ops_target
        SELECT * FROM read_csv_auto('/tmp/input.csv')
        """

        result = transform_write_sql("bulk_load_csv_auto", "bulk_load", sql)

        assert "TRUNCATE TABLE" not in result
        assert "o_totalprice DECIMAL(15,2)" in result
        assert "LOCATION '/tmp/input.csv'" in result
        assert "FROM bb_df_ext_bulk_load_csv_auto" in result

    def test_unrecognized_bulk_load_sql_falls_back_to_non_truncate_statements(self):
        sql = """
        TRUNCATE TABLE bulk_load_ops_target;
        INSERT INTO bulk_load_ops_target SELECT 1
        """

        result = transform_write_sql("bulk_load_fallback", "bulk_load", sql)

        assert result.strip() == "INSERT INTO bulk_load_ops_target SELECT 1"
