from decimal import Decimal
from uuid import uuid4

import duckdb
import psycopg
import pytest

from benchbox.core.tpch.schema import get_table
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
            assert actual and tuple(Decimal(str(value)) for value in actual) == expected
        finally:
            conn.execute(f"DROP TABLE {name}")
