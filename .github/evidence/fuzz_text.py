from __future__ import annotations

import logging
import sys
import tempfile
import warnings
from contextlib import closing
from pathlib import Path

import benchbox
from benchbox.core.equivalence import cross_surface as g
from benchbox.platforms.dataframe.pandas_df import PandasDataFrameAdapter

logging.disable(logging.INFO)
warnings.filterwarnings("ignore")


def main(name: str, share: int, scale: float) -> None:
    print("SRC", benchbox.__file__)
    gate = g.get_gate(name)
    with tempfile.TemporaryDirectory(prefix="fuzztext-") as tmp:
        folder = Path(tmp)
        data = gate.build(scale, folder / "text")
        out = folder / "fuzzed"
        out.mkdir()
        context = None
        adapter = PandasDataFrameAdapter()
        context = adapter.create_context()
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
                connection.execute(f"DROP TABLE {table}")
                connection.execute(f"ALTER TABLE fuzz_{table} RENAME TO {table}")
                path = out / f"{table}.csv"
                connection.execute(f"COPY {table} TO '{path}' (FORMAT csv, DELIMITER '|', HEADER false, NULLSTR '')")
                context.register_table(
                    table,
                    adapter.read_csv(
                        path,
                        delimiter="|",
                        header=None,
                        names=[column[0] for column in columns],
                        null_marker="",
                        column_types=[column[1] for column in columns],
                    ),
                )
            bad = g.find_cross_surface_divergences(
                connection,
                query_ids=data.query_ids,
                reference_sql=data.reference_sql,
                dataframe_query=data.dataframe_query,
                contexts={"pandas": context},
                validator=gate.build_validator(),
                backends=("pandas",),
            )
            errors = [item for item in bad if str(item.detail).startswith("error")]
            print(
                "FUZZ",
                name,
                "pandas-text",
                f"{share}%",
                scale,
                len(data.query_ids),
                "errors",
                len(errors),
                "differ",
                len(bad) - len(errors),
            )
            for item in bad:
                print("BAD", item.query_id, str(item.detail)[:260])


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), float(sys.argv[3]) if len(sys.argv) > 3 else 0.01)
