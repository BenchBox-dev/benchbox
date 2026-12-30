from __future__ import annotations

import signal
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import benchbox
from benchbox.core.equivalence import cross_surface
from benchbox.utils.clock import elapsed_seconds, mono_time

EMPTY_AT_SF001 = [
    "3",
    "4",
    "8",
    "10",
    "11",
    "20",
    "24",
    "31",
    "37",
    "39",
    "41",
    "49",
    "54",
    "55",
    "58",
    "64",
    "65",
    "69",
    "73",
    "82",
    "85",
    "91",
    "23b",
    "24b",
    "39b",
    "13",
    "16",
    "18",
    "23",
    "32",
    "38",
    "61",
    "88",
    "90",
    "92",
    "94",
    "95",
    "96",
]
LIMIT_SECONDS = 600


class TooSlow(BaseException):
    pass


def expire(*_: object) -> None:
    raise TooSlow


def adapter_for(engine: str, folder: Path):
    if engine == "pandas":
        from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

        return PandasDataFrameAdapter(), "pandas"
    if engine == "dask":
        from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter

        return DaskDataFrameAdapter(working_dir=folder / "work", execution_engine="threaded"), "pandas"
    from benchbox.platforms.dataframe.pyspark_df import PySparkDataFrameAdapter

    original = cross_surface.materialize_rows
    cross_surface.materialize_rows = lambda result: original(
        SimpleNamespace(native=getattr(result, "native", result).toArrow())
        if hasattr(getattr(result, "native", result), "toArrow")
        else result
    )
    return PySparkDataFrameAdapter(driver_memory="8g"), "expression"


def has_data(rows: list) -> bool:
    return any(value not in (None, 0) for row in rows for value in row)


def main(engine: str, scale: float, wanted: list[str]) -> int:
    print(f"SOURCE benchbox {benchbox.__version__} {benchbox.__file__}", flush=True)
    signal.signal(signal.SIGALRM, expire)
    outcome: dict[str, list[str]] = {"match": [], "differ": [], "slow": [], "error": [], "empty": []}
    gate = cross_surface.get_gate("tpcds")
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        data = gate.build(scale, folder / "data")
        adapter, family = adapter_for(engine, folder)
        context = adapter.load_benchmark_into_context(data.benchmark, data.data_dir, scale_factor=scale)
        if wanted == ["all"]:
            wanted = [str(query) for query in data.query_ids]
        selected = [query for query in data.query_ids if str(query) in wanted]
        assert len(selected) == len(wanted), sorted(set(wanted) - {str(query) for query in data.query_ids})
        with closing(data.connection) as connection:
            for query in selected:
                rows = connection.execute(data.reference_sql(query)).fetchall()
                started = mono_time()
                detail = ""
                signal.alarm(LIMIT_SECONDS)
                try:
                    found = cross_surface.find_cross_surface_divergences(
                        connection,
                        query_ids=[query],
                        reference_sql=data.reference_sql,
                        dataframe_query=data.dataframe_query,
                        contexts={family: context},
                        validator=gate.build_validator(),
                        backends=(family,),
                    )
                    status = "differ" if found else "match"
                    detail = str(found[0].detail)[:300] if found else ""
                except TooSlow:
                    status = "slow"
                except Exception as error:
                    status, detail = "error", f"{type(error).__name__}: {error}"[:300]
                finally:
                    signal.alarm(0)
                if status == "match" and not has_data(rows):
                    status = "empty"
                outcome[status].append(str(query))
                print(f"Q{query} {status} rows={len(rows)} {elapsed_seconds(started):.1f}s {detail}", flush=True)
    for status, queries in outcome.items():
        print(f"RESULT {engine} SF{scale:g} {status} {len(queries)}: {' '.join(queries)}", flush=True)
    return 1 if outcome["differ"] or outcome["error"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], float(sys.argv[2]), sys.argv[3:] or EMPTY_AT_SF001))
