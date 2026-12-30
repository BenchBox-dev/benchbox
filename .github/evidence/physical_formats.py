import logging
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import benchbox_datagen as native
import duckdb
import pyarrow.compute as pc
import pyarrow.parquet as pq

from benchbox.core.equivalence import cross_surface as gates
from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

SCALE = 0.01
CASES = {
    "tpch": (22, "lineitem", "l_shipdate"),
    "ssb": (13, "lineorder", "lo_orderdate"),
    "tpcds": (103, "store_sales", "ss_sold_date_sk"),
}
ENGINES = {
    "pandas": PandasDataFrameAdapter,
    "expression": PolarsDataFrameAdapter,
    "datafusion": DataFusionDataFrameAdapter,
}


def write_layout(name, layout, directory, table, key):
    directory.mkdir()
    options = {table: {"sort": [key]}} if layout == "sorted" else None
    files = native.write_tables(name, SCALE, directory, format="parquet", threads=1, layout=options)
    sources = {file.table: directory / file.path for file in files}
    assert set(sources) == set(native.table_names(name))
    if options:
        values = pq.read_table(sources[table], columns=[key])[key].drop_null()
        assert pc.all(pc.less_equal(values.slice(0, len(values) - 1), values.slice(1))).as_py()
    connection = duckdb.connect()
    for source, path in sources.items():
        connection.execute(f"CREATE TABLE {source} AS SELECT * FROM read_parquet('{path}')")
    return sources, connection


def compare(name, layout, data, connection, directory):
    expected = CASES[name][0]
    contexts = {
        engine: adapter().load_benchmark_into_context(
            data.benchmark, directory, scale_factor=SCALE, options=DataFrameRunOptions(prefer_parquet=False)
        )
        for engine, adapter in ENGINES.items()
    }
    counts, statuses = {}, {}
    differences = gates.find_cross_surface_divergences(
        connection,
        query_ids=list(data.query_ids),
        reference_sql=data.reference_sql,
        dataframe_query=data.dataframe_query,
        contexts=contexts,
        validator=gates.get_gate(name).build_validator(),
        backends=tuple(contexts),
        reference_row_counts=counts,
        order_statuses=statuses,
    )
    compared = {engine: sum(cell == engine for _, cell in statuses) for engine in contexts}
    print(name, layout, "compared", compared, "mismatches", len(differences), flush=True)
    for difference in differences:
        print(name, layout, "MISMATCH", str(difference)[:400], flush=True)
    complete = len(counts) == expected and all(count == expected for count in compared.values())
    return complete and not differences


logging.disable(logging.WARNING)
print("generator", native.__version__, flush=True)
results = []
for case, (_, sorted_table, sort_key) in CASES.items():
    with TemporaryDirectory() as folder:
        text = Path(folder) / "text"
        text.mkdir()
        gate_data = gates.get_gate(case).build(SCALE, text)
        with closing(gate_data.connection) as reference:
            results.append(compare(case, "text", gate_data, reference, text))
        for kind in ("plain", "sorted"):
            target = Path(folder) / kind
            tables, reference = write_layout(case, kind, target, sorted_table, sort_key)
            gate_data.benchmark.tables.clear()
            gate_data.benchmark.tables.update(tables)
            with closing(reference):
                results.append(compare(case, kind, gate_data, reference, target))
print("RESULT", sum(results), "of", len(results), "layouts match")
sys.exit(not all(results))
