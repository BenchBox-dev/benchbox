from __future__ import annotations

import sys
import tempfile
import traceback
from contextlib import closing
from pathlib import Path

import dask

import benchbox
from benchbox.core.equivalence.cross_surface import get_gate
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
from benchbox.utils.clock import elapsed_seconds, mono_time

dask.config.set({"admin.traceback.shorten": []})


def main(scale: float, wanted: list[str]) -> None:
    print("SOURCE", benchbox.__version__, benchbox.__file__, flush=True)
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        data = get_gate("tpcds").build(scale, folder / "data")
        with closing(data.connection) as connection:
            adapter = DaskDataFrameAdapter(working_dir=folder / "work", execution_engine="threaded")
            context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=scale)
            for query_id in data.query_ids:
                if str(query_id) not in wanted:
                    continue
                expected = connection.execute(data.reference_sql(query_id)).fetchall()
                query = data.dataframe_query(query_id)
                started = mono_time()
                result = adapter.execute_query(context, query)
                print(f"TIME Q{query_id} {elapsed_seconds(started):.1f}s", flush=True)
                print(
                    f"TRACE Q{query_id} {result['status']} rows={result.get('rows_returned')}",
                    f"expected={len(expected)} first={str(result.get('first_row'))[:120]}",
                    f"duckdb={str(expected[:1])[:120]} {result.get('error')}",
                    flush=True,
                )
                if result["status"] != "SUCCESS":
                    try:
                        built = query.get_impl_for_family("pandas")(context)
                        print("BUILT", type(built).__name__, flush=True)
                        built.compute()
                    except Exception as error:
                        cause = error.__cause__ or error
                        frames = traceback.extract_tb(cause.__traceback__)
                        print(f"CAUSE {type(cause).__name__}: {cause}"[:300], flush=True)
                        for item in frames[-14:]:
                            print(
                                f"AT {item.filename.split('site-packages/')[-1]}:{item.lineno} {item.name} | {item.line}",
                                flush=True,
                            )
            adapter.close()


if __name__ == "__main__":
    main(float(sys.argv[1]), sys.argv[2:])
