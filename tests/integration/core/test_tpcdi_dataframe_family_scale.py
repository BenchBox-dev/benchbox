from __future__ import annotations

from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")
pa = pytest.importorskip("pyarrow")
pytest.importorskip("polars")
pytest.importorskip("datafusion")

from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.dataframe.common import Warehouse, conform, empty_table
from benchbox.core.tpcdi.dataframe.family.runner import FamilyRun
from benchbox.core.tpcdi.phases import run_historical_load, run_incremental_update, run_initialization

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.resource_heavy, pytest.mark.tpcdi]

OUTPUTS = ("DimAccount", "FactMarketHistory")
PREREQUISITES = ("StatusType", "DimBroker", "DimCustomer", "DimSecurity", "DimCompany", "Financial", "DimDate")
BATCHES = (1, 2, 3)


def snapshot(connection, names: tuple[str, ...]) -> dict[str, pa.Table]:
    return {name: conform(connection.cursor().sql(f"SELECT * FROM {name}").to_arrow_table(), name) for name in names}


def ordered(table: pa.Table) -> pa.Table:
    return table.sort_by([(name, "ascending") for name in table.column_names])


@pytest.fixture(scope="module")
def staging_dir(tmp_path_factory) -> Path:
    output = tmp_path_factory.mktemp("tpcdi_sf001")
    return Path(TPCDIBenchmark(scale_factor=0.01, output_dir=output).generate_source_data().output_dir)


@pytest.fixture(scope="module")
def canonical(staging_dir) -> tuple[dict[int, dict[str, pa.Table]], list[tuple]]:
    connection = duckdb.connect()
    run_initialization(connection)
    run_historical_load(connection, staging_dir, allow_third_party_extensions=True)
    phases = {1: snapshot(connection, (*OUTPUTS, *PREREQUISITES))}
    for batch in BATCHES[1:]:
        run_incremental_update(connection, staging_dir, batch)
        phases[batch] = snapshot(connection, (*OUTPUTS, *PREREQUISITES))
    alerts = sorted(
        connection.cursor()
        .execute(
            "SELECT BatchID, MessageSource, MessageText, MessageType, MessageData FROM DImessages "
            "WHERE MessageSource = 'FactMarketHistory' AND MessageType = 'Alert'"
        )
        .fetchall()
    )
    connection.close()
    return phases, alerts


def adapter_context(engine: str):
    if engine == "polars":
        from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

        return PolarsDataFrameAdapter().create_context()
    from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter

    return DataFusionDataFrameAdapter().create_context()


@pytest.mark.parametrize("engine", ["polars", "datafusion"])
def test_the_family_slice_equals_the_canonical_sql_at_scale_factor_001(engine, staging_dir, canonical):
    phases, alerts = canonical
    emitted: list[pa.Table] = []
    warehouse = Warehouse(sink=emitted.append, tables={name: empty_table(name) for name in OUTPUTS})
    run = FamilyRun(adapter_context(engine), warehouse, staging_dir, lambda tables, pending: None)
    for batch in BATCHES:
        warehouse.tables.update({name: phases[batch][name] for name in PREREQUISITES})
        run.historical() if batch == 1 else run.incremental(batch)
        for name in OUTPUTS:
            expected = phases[batch][name]
            assert expected.num_rows > 0, (batch, name)
            assert ordered(warehouse.tables[name]).equals(ordered(expected)), (engine, batch, name)
    produced = sorted(
        (row["BatchID"], row["MessageSource"], row["MessageText"], row["MessageType"], row["MessageData"])
        for table in emitted
        for row in table.to_pylist()
    )
    assert produced == alerts
