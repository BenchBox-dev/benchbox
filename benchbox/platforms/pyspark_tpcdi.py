from __future__ import annotations

import functools
import operator
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, HookSession, unwrap
from benchbox.platforms.base.cloud_spark.external_tables import spark_quoting_options
from benchbox.platforms.spark_sql_tpcdi import SparkSQLTPCDIHooks
from benchbox.utils.file_format import delimited_quote

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec


class PySparkTPCDIHooks(SparkSQLTPCDIHooks):
    platform = "pyspark"

    def visibility_session(self, connection: Any) -> HookSession:
        raw = unwrap(connection)
        session = raw.newSession()
        session.catalog.setCurrentDatabase(raw.catalog.currentDatabase())
        return HookSession(session, hooks=self)

    def copy_files(self, connection: Any, relation: str, spec: IngestSpec, paths: Sequence[str]) -> None:
        from pyspark.sql import DataFrame, functions

        raw = unwrap(connection)
        names = [name.lower() for name, _ in spec.columns]
        read = functools.partial(
            raw.read.csv,
            schema=", ".join(f"{self.quoted(name)} STRING" for name in names),
            sep=spec.delimiter,
            **spark_quoting_options(delimited_quote(paths[0], spec.quote), spec.escape),
            header=spec.header,
            nullValue=spec.null_string or "",
            emptyValue=spec.null_string or "",
            mode="FAILFAST",
        )
        if spec.filename:
            frames = [read(path).withColumn(FILENAME_COLUMN, functions.lit(path)) for path in paths]
            frame = functools.reduce(DataFrame.union, frames)
        else:
            frame = read(list(paths))
        columns = [
            functions.col(self.quoted(name)).cast(self.column_type(sql_type)).alias(name)
            for name, (_, sql_type) in zip(names, spec.columns, strict=True)
        ]
        mismatches = functools.reduce(
            operator.or_,
            (
                functions.col(self.quoted(name)).isNotNull()
                & functions.col(self.quoted(name)).cast(self.column_type(sql_type)).isNull()
                for name, (_, sql_type) in zip(names, spec.columns, strict=True)
            ),
        )
        if frame.filter(mismatches).limit(1).count():
            raise ValueError(f"A {spec.parameter} file holds a value that does not convert to its column type")
        if spec.filename:
            columns.append(functions.col(FILENAME_COLUMN))
        frame.select(*columns).write.mode("append").insertInto(relation)
