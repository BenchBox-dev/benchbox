import json
from pathlib import Path

RESULT_RECEIPT = "_BENCHBOX_COMPLETE"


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
    files = files_factory(spark, uri)
    parts = {}
    if result.columns:
        result.write.mode("overwrite").json(uri, compression="none")
        parts = files.part_sizes()
    files.write_receipt(RESULT_RECEIPT, json.dumps(parts).encode("ascii"))
