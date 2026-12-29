from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest


def write_open_table(folder: Path, file_format: str, rows: Sequence[Sequence[int]] = ((1,),)) -> tuple[Path, Path]:
    pa = pytest.importorskip("pyarrow")
    batches = [pa.table({"id": pa.array(values, type=pa.int64())}) for values in rows]
    if file_format == "delta":
        deltalake = pytest.importorskip("deltalake")
        for index, batch in enumerate(batches):
            deltalake.write_deltalake(str(folder), batch, mode="overwrite" if index else "error")
        [uri, *_] = deltalake.DeltaTable(str(folder)).file_uris()
        return folder, folder / Path(uri).relative_to(folder.resolve())

    pytest.importorskip("pyiceberg")
    from pyiceberg.catalog.sql import SqlCatalog

    from benchbox.utils.iceberg_layout import local_iceberg_location

    folder.parent.mkdir(parents=True, exist_ok=True)
    catalog = SqlCatalog(
        "t", uri=f"sqlite:///{folder.parent}/{folder.name}.db", warehouse=local_iceberg_location(folder.parent)
    )
    catalog.create_namespace("n")
    table = catalog.create_table("n.t", schema=batches[0].schema, location=local_iceberg_location(folder))
    table.append(batches[0])
    for batch in batches[1:]:
        table.overwrite(batch)
    [task, *_] = table.scan().plan_files()
    catalog.engine.dispose()
    return folder, folder / task.file.file_path.removeprefix(f"{local_iceberg_location(folder)}/")
