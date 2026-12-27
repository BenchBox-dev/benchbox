from __future__ import annotations

from dataclasses import dataclass

from benchbox.core.data_organization.config import DataOrganizationConfig, SortColumn
from benchbox.utils.native_datagen import PARQUET_ROW_GROUP_ROWS, VECTOR_TABLES
from scripts.datagen_wheel_limits import LINUX, MAC, ORGANIZED_BASE_LIMITS

CODEC = "zstd"
ORGANIZED_FACTOR = 2
SCALES = (1.0, 10.0)
HOSTS = (MAC, LINUX)


@dataclass(frozen=True)
class SchemaDifference:
    column: str
    plain: str
    organized: str
    cast: str

    def describe(self, table: str) -> str:
        return (
            f"{table}.{self.column} is {self.plain} in the plain arm and {self.organized} in the organized arm; "
            f"values are compared after a strict CAST of the plain value to {self.cast}."
        )


@dataclass(frozen=True)
class Case:
    benchmark: str
    table: str
    sort: tuple[str, ...] = ()
    cluster: tuple[str, ...] = ()
    method: str | None = None
    partition: tuple[str, ...] = ()
    differences: tuple[SchemaDifference, ...] = ()

    @property
    def mode(self) -> str:
        if self.cluster:
            return self.method or "z_order"
        return "hive" if self.partition else "sort"

    def config(self) -> DataOrganizationConfig:
        return DataOrganizationConfig(
            compression=CODEC,
            row_group_size=PARQUET_ROW_GROUP_ROWS,
            physical_partitioning=bool(self.partition),
            table_configs={self.table: [SortColumn(name) for name in self.sort]} if self.sort else {},
            table_partition_configs={self.table: list(self.partition)} if self.partition else {},
            table_cluster_configs={self.table: list(self.cluster)} if self.cluster else {},
            table_clustering_methods={self.table: self.method} if self.method else {},
        )

    def layout_spec(self) -> dict:
        spec: dict = {"version": 1}
        if self.table not in VECTOR_TABLES:
            spec["parquet"] = {"row_group_rows": PARQUET_ROW_GROUP_ROWS}
        if self.partition:
            spec["partition_by"] = [{"column": name, "transform": "identity"} for name in self.partition]
            spec["hive_partitioning"] = True
            spec["drop_partition_columns"] = True
        if self.sort:
            spec["sort"] = [{"column": name, "direction": "asc", "nulls": "last"} for name in self.sort]
        if self.cluster:
            spec["clustering"] = {
                "method": "zorder" if self.mode == "z_order" else "hilbert",
                "columns": list(self.cluster),
                "bits_per_column": 64,
            }
        return spec


CASES: dict[str, Case] = {
    "tpch": Case(
        "benchbox.core.tpch.benchmark:TPCHBenchmark",
        "lineitem",
        sort=("l_shipdate",),
        partition=("l_returnflag", "l_linestatus"),
    ),
    "tpcds": Case(
        "benchbox.core.tpcds.benchmark:TPCDSBenchmark",
        "store_sales",
        cluster=("ss_sold_date_sk", "ss_item_sk"),
        method="z_order",
    ),
    "ssb": Case(
        "benchbox.core.ssb.benchmark:SSBBenchmark", "lineorder", sort=("lo_orderdate", "lo_orderkey", "lo_linenumber")
    ),
    "tpch_skew": Case(
        "benchbox.core.tpch_skew.benchmark:TPCHSkewBenchmark",
        "lineitem",
        cluster=("l_shipdate", "l_partkey"),
        method="hilbert",
    ),
    "h2odb": Case("benchbox.core.h2odb.benchmark:H2OBenchmark", "trips", sort=("pickup_datetime",)),
    "vector_search": Case(
        "benchbox.core.vector_search.benchmark:VectorSearchBenchmark", "vectors", sort=("category", "id")
    ),
    "coffeeshop": Case(
        "benchbox.core.coffeeshop.benchmark:CoffeeShopBenchmark",
        "order_lines",
        sort=("order_date", "order_id"),
        partition=("region",),
        differences=(SchemaDifference("order_time", plain="string", organized="time32[ms]", cast="TIME"),),
    ),
    "clickbench": Case(
        "benchbox.core.clickbench.benchmark:ClickBenchBenchmark",
        "hits",
        sort=("CounterID", "EventDate", "UserID", "EventTime", "WatchID"),
    ),
    "joinorder_synthetic": Case(
        "benchbox.core.joinorder_synthetic.benchmark:JoinOrderSyntheticBenchmark",
        "cast_info",
        cluster=("movie_id", "person_id"),
        method="z_order",
    ),
    "amplab": Case("benchbox.core.amplab.benchmark:AMPLabBenchmark", "uservisits", sort=("visitDate", "sourceIP")),
    "tsbs_devops": Case(
        "benchbox.core.tsbs_devops.benchmark:TSBSDevOpsBenchmark",
        "cpu",
        cluster=("time", "hostname"),
        method="hilbert",
    ),
}

PLAIN_BUDGETS = ORGANIZED_BASE_LIMITS


def organized_budget(case: str, scale: float, host: str | None) -> tuple[float, int] | None:
    row = PLAIN_BUDGETS.get(case, {}).get(host or "", {}).get(scale)
    if row is None:
        return None
    wall, rss = row
    return wall * ORGANIZED_FACTOR, rss * ORGANIZED_FACTOR
