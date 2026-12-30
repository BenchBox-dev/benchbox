from __future__ import annotations

import logging
import signal
import sys
import tempfile
import warnings
from contextlib import closing
from pathlib import Path

import benchbox
from benchbox.core.equivalence import cross_surface as g
from benchbox.platforms.dataframe.dask_df import DaskDataFrameAdapter
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter


class TooSlow(BaseException):
    pass


def expire(*_: object) -> None:
    raise TooSlow


logging.disable(logging.INFO)
warnings.filterwarnings("ignore")


def main(name: str, share: int, engine: str) -> None:
    print("SRC", benchbox.__file__)
    signal.signal(signal.SIGALRM, expire)
    gate = g.get_gate(name)
    with tempfile.TemporaryDirectory(prefix="nullfuzz-") as tmp:
        folder = Path(tmp)
        data = gate.build(0.01, folder / "text")
        out = folder / "parquet"
        out.mkdir()
        sources = {}
        with closing(data.connection) as connection:
            tables = [row[0] for row in connection.execute("SHOW TABLES").fetchall()]
            for table in tables:
                columns = connection.execute(f"DESCRIBE {table}").fetchall()
                parts = []
                for position, (column, *_rest) in enumerate(columns):
                    key = position == 0 or column.endswith(("_ticket_number", "_order_number"))
                    parts.append(
                        f'"{column}"'
                        if key
                        else f'CASE WHEN hash(rowid, {position}) % 100 < {share} THEN NULL ELSE "{column}" END AS "{column}"'
                    )
                connection.execute(f"CREATE TABLE fuzz_{table} AS SELECT {', '.join(parts)} FROM {table}")
                kind = connection.execute(
                    "SELECT table_type FROM information_schema.tables WHERE table_name = ?", [table]
                ).fetchone()[0]
                connection.execute(f"DROP {'VIEW' if kind == 'VIEW' else 'TABLE'} {table}")
                connection.execute(f"ALTER TABLE fuzz_{table} RENAME TO {table}")
                sources[table] = out / f"{table}.parquet"
                connection.execute(f"COPY {table} TO '{sources[table]}' (FORMAT parquet)")
            data.benchmark.tables.clear()
            data.benchmark.tables.update(sources)
            if engine:
                adapter = (
                    PandasDataFrameAdapter()
                    if engine == "pandas"
                    else DaskDataFrameAdapter(working_dir=folder / "work", execution_engine="threaded")
                )
                context = adapter.create_context()
                for table, path in sources.items():
                    adapter.load_table(context, table, [path])
                bad = []
                for query_id in data.query_ids:
                    signal.alarm(90)
                    try:
                        bad += g.find_cross_surface_divergences(
                            connection,
                            query_ids=[query_id],
                            reference_sql=data.reference_sql,
                            dataframe_query=data.dataframe_query,
                            contexts={"pandas": context},
                            validator=gate.build_validator(),
                            backends=("pandas",),
                        )
                    except TooSlow:
                        print("SLOW", engine, query_id, flush=True)
                    finally:
                        signal.alarm(0)
                errors = [item for item in bad if str(item.detail).startswith("error")]
                print(
                    "FUZZ",
                    name,
                    engine,
                    f"{share}%",
                    len(data.query_ids),
                    "errors",
                    len(errors),
                    "differ",
                    len(bad) - len(errors),
                    flush=True,
                )
                for item in bad:
                    print("BAD", engine, item.query_id, str(item.detail)[:260], flush=True)


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), sys.argv[3])
