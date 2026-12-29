import json
from decimal import Decimal
from pathlib import Path

RESULT_RECEIPT = "_BENCHBOX_COMPLETE"


def quote_spark_database(database: str) -> str:
    if "${" in database:
        raise ValueError("Spark database name cannot contain a variable substitution")
    return "`" + database.replace("`", "``") + "`"


def spark_use_database(database: str) -> str:
    return "USE " + quote_spark_database(database)


def result_writer_source() -> str:
    return Path(__file__).read_text(encoding="utf-8")


class HadoopResultFiles:
    def __init__(self, spark, uri):
        context = spark.sparkContext
        self.path = context._jvm.org.apache.hadoop.fs.Path(uri)
        self.filesystem = self.path.getFileSystem(context._jsc.hadoopConfiguration())

    def part_sizes(self):
        return {
            status.getPath().getName(): status.getLen()
            for status in self.filesystem.listStatus(self.path)
            if status.isFile() and status.getPath().getName().endswith(".json")
        }

    def write_receipt(self, name, receipt):
        stream = self.filesystem.create(self.path.suffix(f"/{name}"), False)
        try:
            stream.write(receipt)
        finally:
            stream.close()


def write_spark_results(spark, result, uri, files_factory=HadoopResultFiles) -> None:
    columns = result.columns
    if len(set(columns)) != len(columns):
        raise ValueError("Duplicate Spark result column names")
    files = files_factory(spark, uri)
    parts = {}
    if columns:
        result.write.mode("overwrite").option("timestampNTZFormat", "yyyy-MM-dd'T'HH:mm:ss.SSSSSS").json(
            uri, compression="none", ignoreNullFields=False, timestampFormat="yyyy-MM-dd'T'HH:mm:ss.SSSSSSXXX"
        )
        parts = files.part_sizes()
        if not parts:
            raise ValueError(f"Missing Spark result parts at {uri}")
    files.write_receipt(RESULT_RECEIPT, json.dumps({"columns": columns, "parts": parts}).encode("ascii"))


def _decode_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Spark result JSON keys")
    return result


def _reject_constant(value):
    raise ValueError(f"Invalid Spark result JSON constant: {value}")


def decode_result_json(payload):
    return json.loads(payload, parse_float=Decimal, object_pairs_hook=_decode_object, parse_constant=_reject_constant)


def read_result_receipt(content, uri):
    receipt = decode_result_json(content)
    if not isinstance(receipt, dict):
        raise ValueError(f"Invalid Spark result receipt at {uri}")
    columns, parts = receipt.get("columns"), receipt.get("parts")
    if (
        not isinstance(columns, list)
        or any(not isinstance(column, str) for column in columns)
        or len(set(columns)) != len(columns)
        or not isinstance(parts, dict)
        or bool(columns) != bool(parts)
        or any(
            not name.endswith(".json") or "/" in name or type(size) is not int or size < 0
            for name, size in parts.items()
        )
    ):
        raise ValueError(f"Invalid Spark result receipt at {uri}")
    return dict.fromkeys(columns).keys(), parts


def read_result_rows(content, columns, uri):
    for line in content.split(b"\n"):
        if line.strip():
            row = decode_result_json(line)
            if not isinstance(row, dict) or row.keys() != columns:
                raise ValueError(f"Spark result row does not match receipt schema at {uri}")
            yield {column: row[column] for column in columns}
