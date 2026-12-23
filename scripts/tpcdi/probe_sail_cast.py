from __future__ import annotations

from pathlib import Path

from pyspark.sql import SparkSession

spark = SparkSession.builder.remote("sc://127.0.0.1:50051").getOrCreate()
spark.conf.set("spark.sql.warehouse.dir", str(Path("spark-warehouse").resolve()))


def run(label: str, sql: str) -> None:
    try:
        rows = spark.sql(sql).collect()
        print(f"CAST-PROBE {label}: ok {rows[:3]}")
    except Exception as error:
        print(f"CAST-PROBE {label}: ERROR {str(error)[:200]}")


spark.sql("CREATE TABLE raw (rectype STRING, value STRING) USING delta").collect()
spark.sql("CREATE TABLE dim (k STRING) USING delta").collect()
spark.sql("CREATE TABLE out (n DECIMAL(15, 2)) USING delta").collect()
spark.sql("INSERT INTO raw VALUES ('FIN', 'a12.50'), ('CMP', 'axyz')").collect()
spark.sql("INSERT INTO dim VALUES ('a')").collect()
cte = (
    "WITH fin AS (SELECT CAST(substring(value, 2, 10) AS DECIMAL(15, 2)) AS n, substring(value, 1, 1) AS k "
    "FROM raw WHERE rectype = 'FIN')"
)
run("select-where", "SELECT CAST(substring(value, 2, 10) AS DECIMAL(15, 2)) FROM raw WHERE rectype = 'FIN'")
run("select-join", f"{cte} SELECT f.n FROM fin AS f JOIN dim AS d ON d.k = f.k")
run(
    "insert-where",
    "INSERT INTO out SELECT CAST(substring(value, 2, 10) AS DECIMAL(15, 2)) FROM raw WHERE rectype = 'FIN'",
)
run("insert-join", f"INSERT INTO out {cte} SELECT f.n FROM fin AS f JOIN dim AS d ON d.k = f.k")
run(
    "try-cast-insert-join",
    f"INSERT INTO out {cte.replace('CAST(', 'TRY_CAST(')} SELECT f.n FROM fin AS f JOIN dim AS d ON d.k = f.k",
)
run("plan", f"EXPLAIN INSERT INTO out {cte} SELECT f.n FROM fin AS f JOIN dim AS d ON d.k = f.k")
