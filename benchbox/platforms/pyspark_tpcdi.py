from __future__ import annotations

import functools
import operator
from typing import TYPE_CHECKING, Any

from benchbox.core.tpcdi.database_hooks import FILENAME_COLUMN, HookSession, unwrap
from benchbox.platforms.spark_sql_tpcdi import SparkSQLTPCDIHooks

if TYPE_CHECKING:
    from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec

NO_QUOTE_CHARACTER = ""


class PySparkTPCDIHooks(SparkSQLTPCDIHooks):
    platform = "pyspark"

    def visibility_session(self, connection: Any) -> HookSession:
        raw = unwrap(connection)
        session = raw.newSession()
        session.catalog.setCurrentDatabase(raw.catalog.currentDatabase())
        return HookSession(session, hooks=self)

    def copy_file(self, connection: Any, relation: str, spec: IngestSpec, path: str) -> None:
        from pyspark.sql import functions

        raw = unwrap(connection)
        names = [name.lower() for name, _ in spec.columns]
        frame = raw.read.csv(
            path,
            schema=", ".join(f"{self.quoted(name)} STRING" for name in names),
            sep=spec.delimiter,
            quote=spec.quote or NO_QUOTE_CHARACTER,
            escape=spec.escape or spec.quote or None,
            header=spec.header,
            nullValue=spec.null_string or "",
            emptyValue=spec.null_string or "",
            mode="FAILFAST",
        )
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
            raise ValueError(f"{path} holds a value that does not convert to its column type")
        if spec.filename:
            columns.append(functions.lit(path).alias(FILENAME_COLUMN))
        frame.select(*columns).write.mode("append").insertInto(relation)
