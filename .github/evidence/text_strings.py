import logging
import sys
import warnings
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from benchbox.core.equivalence import cross_surface as gates
from benchbox.platforms.dataframe.benchmark_mixin import DataFrameRunOptions
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
from benchbox.platforms.dataframe.datafusion_df import DataFusionDataFrameAdapter
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter
from benchbox.platforms.dataframe.polars_df import PolarsDataFrameAdapter

SCALE = 0.01
ZIP_QUERIES = ["15", "45", "50", "71", "81"]
ENGINES = {
    "expression": PolarsDataFrameAdapter,
    "datafusion": DataFusionDataFrameAdapter,
    "pandas": PandasDataFrameAdapter,
    "dask": DaskDataFrameAdapter,
}


def check(gate, data, folder, engine, prefer_parquet):
    context = ENGINES[engine]().load_benchmark_into_context(
        data.benchmark, folder, scale_factor=SCALE, options=DataFrameRunOptions(prefer_parquet=prefer_parquet)
    )
    backend = "pandas" if engine == "dask" else engine
    query_ids = ZIP_QUERIES if engine == "dask" else list(data.query_ids)
    differences = gates.find_cross_surface_divergences(
        data.connection,
        query_ids=query_ids,
        reference_sql=data.reference_sql,
        dataframe_query=data.dataframe_query,
        contexts={backend: context},
        validator=gate.build_validator(),
        backends=(backend,),
    )
    path = "converted" if prefer_parquet else "direct text"
    wrong = sorted({difference.query_id for difference in differences}, key=int)
    print(path, engine, "queries", len(query_ids), "different", len(wrong), wrong, flush=True)
    for difference in differences:
        if difference.query_id in ZIP_QUERIES:
            print(path, "DETAIL", str(difference)[:330], flush=True)


def main():
    warnings.filterwarnings("ignore")
    logging.disable(logging.WARNING)
    tpcds = gates.get_gate("tpcds")
    with TemporaryDirectory() as name:
        directory = Path(name)
        built = tpcds.build(SCALE, directory)
        with closing(built.connection):
            for converted in (True, False):
                for candidate in ("dask",):
                    try:
                        check(tpcds, built, directory, candidate, converted)
                    except Exception as error:
                        print("ERROR", candidate, converted, type(error).__name__, str(error)[:300], flush=True)
    print("done", sys.version.split()[0])


if __name__ == "__main__":
    main()
