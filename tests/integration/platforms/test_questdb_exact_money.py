from decimal import Decimal
from uuid import uuid4

import duckdb
import psycopg
import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.core.tpch.schema import get_table
from benchbox.core.transaction_primitives.schema import get_create_table_sql
from benchbox.core.transactional.questdb_sql import rewrite_questdb_operation_sql
from benchbox.platforms.base.data_loading import CsvDialect
from benchbox.platforms.questdb import QUESTDB_PARAMETERLESS_TYPES, QUESTDB_TYPE_MAP, QuestDBAdapter
from benchbox.platforms.questdb_rewrites import rewrite_query
from benchbox.utils.dialect_utils import translate_ddl

from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_questdb,
]


def test_tpch_exact_money(tmp_path):
    skip_unless_docker_service("127.0.0.1", 19000, platform="QuestDB")
    adapter = QuestDBAdapter(host="127.0.0.1", http_port=19000)
    name = f"bb_lineitem_{uuid4().hex}"
    table = get_table("lineitem")
    ddl = table.get_create_table_sql(enable_primary_keys=False, enable_foreign_keys=False).replace("lineitem", name)
    data = tmp_path / "lineitem.csv"
    data.write_text(
        "".join(
            f"1,1,1,{i},1.00,{price},0.10,0.02,N,O,1994-01-01,1994-01-02,1994-01-03,NONE,AIR,test\n"
            for i, price in enumerate(("0.10", "0.10", "0.10", "9999999999999.99"), 1)
        )
    )
    query = (
        "SELECT sum(l_extendedprice), sum(l_extendedprice * l_discount), "
        f"sum(l_extendedprice * (1 - l_discount) * (1 + l_tax)) FROM {name} WHERE l_discount >= 0.05"
    )
    with duckdb.connect() as reference, psycopg.connect(**adapter._get_connection_params(), autocommit=True) as conn:
        reference.execute(ddl)
        reference.execute(f"COPY {name} FROM '{data.as_posix()}' (HEADER false, DELIMITER ',')")
        reference.execute(f"ALTER TABLE {name} ALTER l_extendedprice TYPE DECIMAL(20,2)")
        expected = reference.execute(query).fetchone()
        assert expected and expected[0] == Decimal("10000000000000.29")
        (statement,) = translate_ddl(
            ddl, "questdb", type_map=QUESTDB_TYPE_MAP, drop_type_parameters=QUESTDB_PARAMETERLESS_TYPES
        )
        conn.execute(statement)
        try:
            columns = {row[0]: row[1] for row in conn.execute(f"SHOW COLUMNS FROM {name}")}
            assert columns["l_extendedprice"].replace(" ", "") == "DECIMAL(15,2)"
            assert adapter._load_table_via_rest_api(name, data, CsvDialect(",", False, None, False, None)) == 4
            actual = conn.execute(rewrite_query(query)).fetchone()
            assert actual == expected and all(isinstance(value, Decimal) for value in actual)
            staging = f"txn_{name}"
            conn.execute(get_create_table_sql("txn_lineitem", dialect="questdb").replace("txn_lineitem", staging))
            try:
                conn.execute(f"INSERT INTO {staging} SELECT * FROM {name}")
                insert = (
                    "INSERT INTO {table} VALUES (1, 1, 1, 5, 1.00, 0.10, 0.10, 0.02, 'N', 'O', "
                    "'1994-01-01', '1994-01-02', '1994-01-03', 'NONE', 'AIR', 'test')"
                )
                statement = rewrite_questdb_operation_sql(insert.format(table="txn_lineitem"))
                conn.execute(statement.replace("txn_lineitem", staging))
                reference.execute(insert.format(table=name))
                types = {row[0]: row[1] for row in conn.execute(f"SHOW COLUMNS FROM {staging}")}
                assert types["l_extendedprice"].replace(" ", "") == "DECIMAL(15,2)"
                stored = conn.execute(f"SELECT l_extendedprice FROM {staging} WHERE l_linenumber = 5").fetchone()
                assert stored == (Decimal("0.10"),)
                wrapped = f"SELECT SUM(ABS(COALESCE(l_extendedprice, 0.10)) * 0.125) FROM {name}"
                expected = reference.execute(wrapped).fetchone()
                assert expected == (Decimal("1250000000000.04875"),)
                actual = conn.execute(rewrite_query(wrapped.replace(name, staging))).fetchone()
                assert actual == expected and all(isinstance(value, Decimal) for value in actual)
                revenue = (
                    "WITH revenue AS (SELECT SUM(l_extendedprice * (1 - l_discount)) AS net "
                    f"FROM {name}) SELECT net * 0.125 FROM revenue"
                )
                expected = reference.execute(revenue).fetchone()
                assert expected == (Decimal("1125000000000.043875"),)
                actual = conn.execute(rewrite_query(revenue.replace(name, staging))).fetchone()
                assert actual == expected and all(isinstance(value, Decimal) for value in actual)
            finally:
                conn.execute(f"DROP TABLE {staging}")
        finally:
            conn.execute(f"DROP TABLE {name}")


def test_tpch_q11_decimal_times_integer(tmp_path):
    skip_unless_docker_service("127.0.0.1", 19000, platform="QuestDB")
    adapter = QuestDBAdapter(host="127.0.0.1", http_port=19000)
    name = f"bb_partsupp_{uuid4().hex}"
    ddl = get_table("partsupp").get_create_table_sql(enable_primary_keys=False, enable_foreign_keys=False)
    ddl = ddl.replace("partsupp", name)
    data = tmp_path / "partsupp.csv"
    data.write_text("1,1,3,0.10,first\n2,2,7,0.17,second\n")
    sql = f"SELECT SUM(ps_supplycost * ps_availqty) * 0.0001, AVG(ps_supplycost), SUM(ps_supplycost) / 8 FROM {name}"
    with duckdb.connect() as reference, psycopg.connect(**adapter._get_connection_params(), autocommit=True) as conn:
        reference.execute(ddl)
        reference.execute(f"COPY {name} FROM '{data.as_posix()}' (HEADER false, DELIMITER ',')")
        aggregate = reference.execute(
            f"SELECT SUM(ps_supplycost * ps_availqty) * 0.0001, SUM(ps_supplycost), COUNT(ps_supplycost) FROM {name}"
        ).fetchone()
        assert aggregate is not None
        q11, total, count = aggregate
        expected = q11, total / count, total / 8
        assert expected == (Decimal("0.000149"), Decimal("0.135"), Decimal("0.03375"))
        (statement,) = translate_ddl(
            ddl, "questdb", type_map=QUESTDB_TYPE_MAP, drop_type_parameters=QUESTDB_PARAMETERLESS_TYPES
        )
        conn.execute(statement)
        try:
            assert adapter._load_table_via_rest_api(name, data, CsvDialect(",", False, None, False, None)) == 2
            actual = conn.execute(rewrite_query(sql)).fetchone()
            assert actual == expected and all(isinstance(value, Decimal) for value in actual)
        finally:
            conn.execute(f"DROP TABLE {name}")


def test_list_transform_still_needs_its_floating_point_exception():
    skip_unless_docker_service("127.0.0.1", 19000, platform="QuestDB")
    adapter = QuestDBAdapter(host="127.0.0.1", http_port=19000)
    name = f"bb_part_{uuid4().hex}"
    query = ReadPrimitivesBenchmark(scale_factor=0.01).get_queries(dialect="questdb")["list_transform"]
    with psycopg.connect(**adapter._get_connection_params(), autocommit=True) as conn:
        conn.execute(f"CREATE TABLE {name} (p_brand VARCHAR, p_retailprice DECIMAL(15, 2))")
        try:
            conn.execute(f"INSERT INTO {name} VALUES ('Brand#11', '0.10'::DECIMAL(15, 2))")
            ((_, prices),) = conn.execute(rewrite_query(query).replace("FROM part\n", f"FROM {name}\n")).fetchall()
        finally:
            conn.execute(f"DROP TABLE {name}")

    assert [type(price) for price in prices] == [float]
    assert prices == pytest.approx([0.11])
