from __future__ import annotations

import re
from pathlib import Path

from scripts.sql_execution_gate import augmentation
from scripts.sql_execution_gate.engines import Dataset

OBT_BENCHMARK = "tpcds_obt"
OBT_AUGMENTED = "tpcds_obt-augmented"
OBT_INDEXES = (
    ("sale_id",),
    ("item_i_item_id",),
    ("item_i_manufact_id",),
    ("sold_date_d_week_seq",),
    ("sold_date_d_date", "sold_date_d_week_seq", "channel"),
)


def _augmentation_replacements(connection, parquet: str, queries: dict[str, dict[str, str]], mode: str = "full") -> str:
    from benchbox.core.tpcds_obt.schema import get_dimension_roles, get_obt_columns

    states, companies = augmentation.parameters(queries)
    if not states or not companies:
        raise ValueError("augmented queries name no customer_address state or web_site company to populate")
    roles = {role.name: role for role in get_dimension_roles(mode)}
    warehouse = [c for c in get_obt_columns(mode) if c.role == "warehouse"]
    warehouse_columns = [c.name for c in warehouse]
    key = "warehouse_w_warehouse_sk"
    first = connection.execute(
        f"SELECT {', '.join(warehouse_columns)} FROM read_parquet({parquet}) WHERE {key} = 1 LIMIT 1"
    ).fetchone()
    if first is None:
        raise ValueError("the OBT has no row joined to warehouse 1 to build the augmented warehouse from")
    new_key = "(item_sk % 2 + 1)"
    sales_side = "channel IN ('web', 'catalog') AND item_sk IS NOT NULL"
    replacements = [f"CASE WHEN {sales_side} THEN {new_key} ELSE warehouse_sk END AS warehouse_sk"]
    for spec, value in zip(warehouse, first, strict=True):
        column = spec.name
        if column == key:
            second = "2"
        elif column == "warehouse_w_warehouse_id":
            second = "'AAAAAAAACAAAAAAA'"
        else:
            second = _literal(value)
        typed = f"CAST({{}} AS {spec.sql_type()})"
        replacements.append(
            f"CASE WHEN {sales_side} THEN CASE {new_key} WHEN 1 THEN {typed.format(_literal(value))} "
            f"ELSE {typed.format(second)} END ELSE {column} END AS {column}"
        )
    state_list = "[" + ", ".join(_literal(state) for state in states) + "]"
    company_list = "[" + ", ".join(_literal(company) for company in companies) + "]"
    for role in roles.values():
        if role.table.name == "customer_address":
            sk, state = f"{role.prefix}ca_address_sk", f"{role.prefix}ca_state"
            replacements.append(
                f"CASE WHEN {sk} IS NULL THEN {state} ELSE list_extract({state_list}, {sk} % {len(states)} + 1) END "
                f"AS {state}"
            )
        elif role.table.name == "web_site":
            sk, name = f"{role.prefix}web_site_sk", f"{role.prefix}web_company_name"
            replacements.append(
                f"CASE WHEN {sk} IS NULL THEN {name} ELSE list_extract({company_list}, {sk} % {len(companies)} + 1) "
                f"END AS {name}"
            )
    return ", ".join(replacements)


def _literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def obt_select(
    connection, parquet: str, augmented_queries: dict[str, dict[str, str]] | None = None, mode: str = "full"
) -> str:
    replace = (
        f" REPLACE ({_augmentation_replacements(connection, parquet, augmented_queries, mode)})"
        if augmented_queries is not None
        else ""
    )
    return f"SELECT *{replace} FROM read_parquet({parquet})"


def build_obt_dataset(
    name: str, scale: float, scratch: Path, augmented_queries: dict[str, dict[str, str]] | None = None
) -> Dataset:
    import duckdb

    from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
    from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME, get_obt_table

    directory = scratch / f"obt-{name}"
    outputs = TPCDSOBTBenchmark(scale_factor=scale, output_dir=directory / "library").generate_data()
    flat = directory / f"{OBT_TABLE_NAME}.dat"
    parquet = "[" + ", ".join(f"'{Path(path).as_posix()}'" for path in outputs["output_files"]) + "]"
    connection = duckdb.connect()
    try:
        connection.execute(
            f"COPY ({obt_select(connection, parquet, augmented_queries)}) TO '{flat.as_posix()}' "
            "(FORMAT csv, DELIMITER '|', HEADER false, QUOTE '', ESCAPE '', NULLSTR '')"
        )
    finally:
        connection.close()
    return Dataset(
        name,
        re.sub(r",\n\s*PRIMARY KEY \([^)]*\)", "", get_obt_table().get_create_table_sql()),
        {OBT_TABLE_NAME: flat},
        index_keys=False,
        indexes=OBT_INDEXES,
    )
