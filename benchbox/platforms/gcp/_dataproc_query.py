# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from benchbox.platforms.base.cloud_spark.result_writer import result_writer_source


def dataproc_query_script() -> str:
    return (
        result_writer_source()
        + """
import sys


def main(spark, argument, files_factory=HadoopResultFiles):
    try:
        database_query, query, results_path = json.loads(argument)
        if database_query:
            spark.sql(database_query)
        write_spark_results(spark, spark.sql(query), results_path, files_factory)
    finally:
        spark.stop()


if __name__ == "__main__":
    from pyspark.sql import SparkSession

    spark = SparkSession.builder.appName("BenchBox Query").enableHiveSupport().getOrCreate()
    main(spark, sys.argv[1])
"""
    )
