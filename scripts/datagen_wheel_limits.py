from __future__ import annotations

MAC = "macos-arm64"
LINUX = "linux-x86_64"
CELLS = ((1.0, "tbl"), (1.0, "parquet"), (10.0, "tbl"), (10.0, "parquet"))

Cells = dict[tuple[float, str], tuple[float, int]]


def _cells(wall_s: tuple[float, ...], rss_mib: tuple[int, ...]) -> Cells:
    return dict(zip(CELLS, zip(wall_s, rss_mib, strict=True), strict=True))


def _both_hosts(cells: Cells) -> dict[str, Cells]:
    return {MAC: cells, LINUX: cells}


_TPC_MAC_WALL_S = (3.0, 4.0, 30.0, 40.0)
_TPC_LINUX_WALL_S = (5.0, 5.0, 60.0, 40.0)
_TPCH_RSS_MIB = (1536, 1536, 2048, 2048)
_TPCDS_RSS_MIB = (1024, 1024, 2048, 2048)
_FK_GRAPH_WALL_S = (8.0, 10.0, 80.0, 100.0)
_GENERIC = _cells((5.0, 6.0, 50.0, 60.0), (512, 512, 1024, 1024))
_VECTOR_RSS_MIB = (512, 768, 1024, 1024)
_FK_GRAPH = _cells(_FK_GRAPH_WALL_S, (512, 512, 1024, 1024))

PLAIN_LIMITS: dict[str, dict[str, Cells]] = {
    "tpch": {MAC: _cells(_TPC_MAC_WALL_S, _TPCH_RSS_MIB), LINUX: _cells(_TPC_LINUX_WALL_S, _TPCH_RSS_MIB)},
    "tpcds": {MAC: _cells(_TPC_MAC_WALL_S, _TPCDS_RSS_MIB), LINUX: _cells(_TPC_LINUX_WALL_S, _TPCDS_RSS_MIB)},
    "ssb": _both_hosts(_GENERIC),
    "h2odb": _both_hosts(_GENERIC),
    "tsbs_devops": _both_hosts(_GENERIC),
    "clickbench": _both_hosts(_GENERIC),
    "coffeeshop": _both_hosts(_GENERIC),
    "nyctaxi": _both_hosts(_GENERIC),
    "vector_search": {
        MAC: _cells((5.0, 6.0, 50.0, 60.0), _VECTOR_RSS_MIB),
        LINUX: _cells((10.0, 8.0, 95.0, 80.0), _VECTOR_RSS_MIB),
    },
    "tpch_skew": _both_hosts(_cells(_FK_GRAPH_WALL_S, _TPCH_RSS_MIB)),
    "amplab": _both_hosts(_FK_GRAPH),
    "joinorder_synthetic": _both_hosts(_FK_GRAPH),
    "flightdata": _both_hosts(_cells((45.0, 60.0, 450.0, 600.0), (768, 768, 1024, 1024))),
}

_NOT_ORGANIZED = ("nyctaxi", "flightdata")
_ORGANIZED_RSS_MIB = {("vector_search", 1.0): 512}

ORGANIZED_BASE_LIMITS: dict[str, dict[str, dict[float, tuple[float, int]]]] = {
    benchmark: {
        host: {
            scale: (wall, _ORGANIZED_RSS_MIB.get((benchmark, scale), rss))
            for (scale, fmt), (wall, rss) in cells.items()
            if fmt == "parquet"
        }
        for host, cells in hosts.items()
    }
    for benchmark, hosts in PLAIN_LIMITS.items()
    if benchmark not in _NOT_ORGANIZED
}


def plain_limit(benchmark: str, host: str, scale: float, fmt: str) -> tuple[float, int] | None:
    return PLAIN_LIMITS.get(benchmark, {}).get(host, {}).get((scale, fmt))
