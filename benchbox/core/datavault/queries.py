# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional, Union

from benchbox.core.tpch.parameter_extractor import get_tpch_query_extracted_parameters
from benchbox.utils.datagen_backend import resolve_bound_backend, resolve_effective_backend
from benchbox.utils.native_datagen import DatagenBackendBinding

logger = logging.getLogger(__name__)


@dataclass
class QueryParameters:
    query_id: int
    params: dict[str, Any]
    seed: Optional[int] = None
    scale_factor: float = 1.0

    def as_dict(self) -> dict[str, Any]:
        return self.params.copy()


def _iso(value: date) -> str:
    return value.isoformat()


_PARAMETER_MAPPERS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    1: lambda p: {"delta": p["delta"]},
    2: lambda p: {"size": p["size"], "type_suffix": p["type_suffix"], "region": p["region_name"]},
    3: lambda p: {"segment": p["segment"], "date": _iso(p["order_date"])},
    4: lambda p: {"date": _iso(p["start_date"])},
    5: lambda p: {"region": p["region_name"], "date": _iso(p["start_date"])},
    6: lambda p: {"date": _iso(p["start_date"]), "discount": p["discount"], "quantity": p["quantity_limit"]},
    7: lambda p: {"nation1": p["nation1"], "nation2": p["nation2"]},
    8: lambda p: {"nation": p["target_nation"], "region": p["target_region"], "type": p["target_type"]},
    9: lambda p: {"color": p["color"]},
    10: lambda p: {"date": _iso(p["start_date"])},
    11: lambda p: {"nation": p["nation_name"], "fraction": p["fraction"]},
    12: lambda p: {"shipmode1": p["shipmode1"], "shipmode2": p["shipmode2"], "date": _iso(p["start_date"])},
    13: lambda p: {"word1": p["word1"], "word2": p["word2"]},
    14: lambda p: {"date": _iso(p["start_date"])},
    15: lambda p: {"date": _iso(p["start_date"])},
    16: lambda p: {"brand": p["brand"], "type_prefix": p["type_prefix"], "sizes": list(p["sizes"])},
    17: lambda p: {"brand": p["brand"], "container": p["container"]},
    18: lambda p: {"quantity": p["quantity_threshold"]},
    19: lambda p: {key: p[key] for key in ("brand1", "brand2", "brand3", "quantity1", "quantity2", "quantity3")},
    20: lambda p: {"color": p["color_prefix"], "date": _iso(p["start_date"]), "nation": p["nation_name"]},
    21: lambda p: {"nation": p["nation_name"]},
    22: lambda p: {"country_codes": list(p["country_codes"])},
}


class DataVaultParameterGenerator(DatagenBackendBinding):
    def __init__(self, seed: Optional[int] = None, scale_factor: float = 1.0) -> None:
        self.scale_factor = scale_factor
        self._seed = seed

    @property
    def seed(self) -> Optional[int]:
        return self._seed

    def _stream_seed(self, stream_id: int) -> Optional[int]:
        if self._seed is None and stream_id == 0:
            return None
        return (self._seed or 0) + stream_id

    def generate_parameters(self, query_id: int, stream_id: int = 0) -> QueryParameters:
        mapper = _PARAMETER_MAPPERS.get(query_id)
        if mapper is None:
            raise ValueError(f"Invalid query ID: {query_id}. Valid IDs: 1-22")
        backend = resolve_effective_backend(
            resolve_bound_backend(self).name, "datavault", scale_factor=self.scale_factor
        )
        extracted = get_tpch_query_extracted_parameters(
            query_id, self._stream_seed(stream_id), self.scale_factor, backend
        )
        return QueryParameters(
            query_id=query_id, params=mapper(extracted), seed=self._seed, scale_factor=self.scale_factor
        )


class DataVaultQueryManager(DatagenBackendBinding):
    QUERY_TEMPLATES: dict[int, str] = {
        1: """
SELECT
    sl.l_returnflag,
    sl.l_linestatus,
    SUM(sl.l_quantity) AS sum_qty,
    SUM(sl.l_extendedprice) AS sum_base_price,
    SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS sum_disc_price,
    SUM(sl.l_extendedprice * (1 - sl.l_discount) * (1 + sl.l_tax)) AS sum_charge,
    AVG(sl.l_quantity) AS avg_qty,
    AVG(sl.l_extendedprice) AS avg_price,
    AVG(sl.l_discount) AS avg_disc,
    COUNT(*) AS count_order
FROM link_lineitem ll
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link
    AND sl.load_end_dts IS NULL
WHERE sl.l_shipdate <= DATE '1998-12-01' - INTERVAL ':delta' DAY
GROUP BY sl.l_returnflag, sl.l_linestatus
ORDER BY sl.l_returnflag, sl.l_linestatus
        """,
        2: """
SELECT
    ss.s_acctbal,
    ss.s_name,
    sn.n_name,
    hp.p_partkey,
    sp.p_mfgr,
    ss.s_address,
    ss.s_phone,
    ss.s_comment
FROM hub_part hp
JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
JOIN link_part_supplier lps ON hp.hk_part = lps.hk_part
JOIN hub_supplier hs ON lps.hk_supplier = hs.hk_supplier
JOIN sat_supplier ss ON hs.hk_supplier = ss.hk_supplier AND ss.load_end_dts IS NULL
JOIN sat_partsupp sps ON lps.hk_part_supplier = sps.hk_part_supplier AND sps.load_end_dts IS NULL
JOIN link_supplier_nation lsn ON hs.hk_supplier = lsn.hk_supplier
JOIN hub_nation hn ON lsn.hk_nation = hn.hk_nation
JOIN sat_nation sn ON hn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
JOIN link_nation_region lnr ON hn.hk_nation = lnr.hk_nation
JOIN hub_region hr ON lnr.hk_region = hr.hk_region
JOIN sat_region sr ON hr.hk_region = sr.hk_region AND sr.load_end_dts IS NULL
WHERE sp.p_size = :size
  AND sp.p_type LIKE '%:type_suffix'
  AND sr.r_name = ':region'
  AND sps.ps_supplycost = (
      SELECT MIN(sps2.ps_supplycost)
      FROM link_part_supplier lps2
      JOIN sat_partsupp sps2 ON lps2.hk_part_supplier = sps2.hk_part_supplier AND sps2.load_end_dts IS NULL
      JOIN hub_supplier hs2 ON lps2.hk_supplier = hs2.hk_supplier
      JOIN link_supplier_nation lsn2 ON hs2.hk_supplier = lsn2.hk_supplier
      JOIN hub_nation hn2 ON lsn2.hk_nation = hn2.hk_nation
      JOIN link_nation_region lnr2 ON hn2.hk_nation = lnr2.hk_nation
      JOIN hub_region hr2 ON lnr2.hk_region = hr2.hk_region
      JOIN sat_region sr2 ON hr2.hk_region = sr2.hk_region AND sr2.load_end_dts IS NULL
      WHERE lps2.hk_part = hp.hk_part
        AND sr2.r_name = ':region'
  )
ORDER BY ss.s_acctbal DESC, sn.n_name, ss.s_name, hp.p_partkey
LIMIT 100
        """,
        3: """
SELECT
    hl.l_orderkey,
    SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS revenue,
    so.o_orderdate,
    so.o_shippriority
FROM hub_customer hc
JOIN sat_customer sc ON hc.hk_customer = sc.hk_customer AND sc.load_end_dts IS NULL
JOIN link_order_customer loc ON hc.hk_customer = loc.hk_customer
JOIN hub_order ho ON loc.hk_order = ho.hk_order
JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
JOIN link_lineitem ll ON ho.hk_order = ll.hk_order
JOIN hub_lineitem hl ON ll.hk_lineitem = hl.hk_lineitem
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
WHERE sc.c_mktsegment = ':segment'
  AND so.o_orderdate < DATE ':date'
  AND sl.l_shipdate > DATE ':date'
GROUP BY hl.l_orderkey, so.o_orderdate, so.o_shippriority
ORDER BY revenue DESC, so.o_orderdate
LIMIT 10
        """,
        4: """
SELECT
    so.o_orderpriority,
    COUNT(*) AS order_count
FROM hub_order ho
JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
WHERE so.o_orderdate >= DATE ':date'
  AND so.o_orderdate < DATE ':date' + INTERVAL '3' MONTH
  AND EXISTS (
      SELECT 1
      FROM link_lineitem ll
      JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
      WHERE ll.hk_order = ho.hk_order
        AND sl.l_commitdate < sl.l_receiptdate
  )
GROUP BY so.o_orderpriority
ORDER BY so.o_orderpriority
        """,
        5: """
SELECT
    sn.n_name,
    SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS revenue
FROM hub_region hr
JOIN sat_region sr ON hr.hk_region = sr.hk_region AND sr.load_end_dts IS NULL
JOIN link_nation_region lnr ON hr.hk_region = lnr.hk_region
JOIN hub_nation hn ON lnr.hk_nation = hn.hk_nation
JOIN sat_nation sn ON hn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
JOIN link_customer_nation lcn ON hn.hk_nation = lcn.hk_nation
JOIN hub_customer hc ON lcn.hk_customer = hc.hk_customer
JOIN link_order_customer loc ON hc.hk_customer = loc.hk_customer
JOIN hub_order ho ON loc.hk_order = ho.hk_order
JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
JOIN link_lineitem ll ON ho.hk_order = ll.hk_order
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
JOIN link_supplier_nation lsn ON hn.hk_nation = lsn.hk_nation
JOIN hub_supplier hs ON lsn.hk_supplier = hs.hk_supplier AND ll.hk_supplier = hs.hk_supplier
WHERE sr.r_name = ':region'
  AND so.o_orderdate >= DATE ':date'
  AND so.o_orderdate < DATE ':date' + INTERVAL '1' YEAR
GROUP BY sn.n_name
ORDER BY revenue DESC
        """,
        6: """
SELECT
    SUM(sl.l_extendedprice * sl.l_discount) AS revenue
FROM link_lineitem ll
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
WHERE sl.l_shipdate >= DATE ':date'
  AND sl.l_shipdate < DATE ':date' + INTERVAL '1' YEAR
  AND sl.l_discount BETWEEN :discount - 0.01 AND :discount + 0.01
  AND sl.l_quantity < :quantity
        """,
        7: """
SELECT
    supp_nation,
    cust_nation,
    l_year,
    SUM(volume) AS revenue
FROM (
    SELECT
        n1.n_name AS supp_nation,
        n2.n_name AS cust_nation,
        EXTRACT(YEAR FROM sl.l_shipdate) AS l_year,
        sl.l_extendedprice * (1 - sl.l_discount) AS volume
    FROM link_lineitem ll
    JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
    JOIN hub_supplier hs ON ll.hk_supplier = hs.hk_supplier
    JOIN link_supplier_nation lsn ON hs.hk_supplier = lsn.hk_supplier
    JOIN hub_nation hn1 ON lsn.hk_nation = hn1.hk_nation
    JOIN sat_nation n1 ON hn1.hk_nation = n1.hk_nation AND n1.load_end_dts IS NULL
    JOIN hub_order ho ON ll.hk_order = ho.hk_order
    JOIN link_order_customer loc ON ho.hk_order = loc.hk_order
    JOIN hub_customer hc ON loc.hk_customer = hc.hk_customer
    JOIN link_customer_nation lcn ON hc.hk_customer = lcn.hk_customer
    JOIN hub_nation hn2 ON lcn.hk_nation = hn2.hk_nation
    JOIN sat_nation n2 ON hn2.hk_nation = n2.hk_nation AND n2.load_end_dts IS NULL
    WHERE ((n1.n_name = ':nation1' AND n2.n_name = ':nation2')
        OR (n1.n_name = ':nation2' AND n2.n_name = ':nation1'))
      AND sl.l_shipdate BETWEEN DATE '1995-01-01' AND DATE '1996-12-31'
) AS shipping
GROUP BY supp_nation, cust_nation, l_year
ORDER BY supp_nation, cust_nation, l_year
        """,
        8: """
SELECT
    o_year,
    SUM(CASE WHEN nation = ':nation' THEN volume ELSE 0 END) / SUM(volume) AS mkt_share
FROM (
    SELECT
        EXTRACT(YEAR FROM so.o_orderdate) AS o_year,
        sl.l_extendedprice * (1 - sl.l_discount) AS volume,
        sn2.n_name AS nation
    FROM link_lineitem ll
    JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
    JOIN hub_part hp ON ll.hk_part = hp.hk_part
    JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
    JOIN hub_supplier hs ON ll.hk_supplier = hs.hk_supplier
    JOIN link_supplier_nation lsn ON hs.hk_supplier = lsn.hk_supplier
    JOIN hub_nation hn2 ON lsn.hk_nation = hn2.hk_nation
    JOIN sat_nation sn2 ON hn2.hk_nation = sn2.hk_nation AND sn2.load_end_dts IS NULL
    JOIN hub_order ho ON ll.hk_order = ho.hk_order
    JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
    JOIN link_order_customer loc ON ho.hk_order = loc.hk_order
    JOIN hub_customer hc ON loc.hk_customer = hc.hk_customer
    JOIN link_customer_nation lcn ON hc.hk_customer = lcn.hk_customer
    JOIN hub_nation hn ON lcn.hk_nation = hn.hk_nation
    JOIN link_nation_region lnr ON hn.hk_nation = lnr.hk_nation
    JOIN hub_region hr ON lnr.hk_region = hr.hk_region
    JOIN sat_region sr ON hr.hk_region = sr.hk_region AND sr.load_end_dts IS NULL
    WHERE sr.r_name = ':region'
      AND so.o_orderdate BETWEEN DATE '1995-01-01' AND DATE '1996-12-31'
      AND sp.p_type = ':type'
) AS all_nations
GROUP BY o_year
ORDER BY o_year
        """,
        9: """
SELECT
    nation,
    o_year,
    SUM(amount) AS sum_profit
FROM (
    SELECT
        sn.n_name AS nation,
        EXTRACT(YEAR FROM so.o_orderdate) AS o_year,
        sl.l_extendedprice * (1 - sl.l_discount) - sps.ps_supplycost * sl.l_quantity AS amount
    FROM link_lineitem ll
    JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
    JOIN hub_part hp ON ll.hk_part = hp.hk_part
    JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
    JOIN hub_supplier hs ON ll.hk_supplier = hs.hk_supplier
    JOIN link_part_supplier lps ON hp.hk_part = lps.hk_part AND hs.hk_supplier = lps.hk_supplier
    JOIN sat_partsupp sps ON lps.hk_part_supplier = sps.hk_part_supplier AND sps.load_end_dts IS NULL
    JOIN link_supplier_nation lsn ON hs.hk_supplier = lsn.hk_supplier
    JOIN hub_nation hn ON lsn.hk_nation = hn.hk_nation
    JOIN sat_nation sn ON hn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
    JOIN hub_order ho ON ll.hk_order = ho.hk_order
    JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
    WHERE sp.p_name LIKE '%:color%'
) AS profit
GROUP BY nation, o_year
ORDER BY nation, o_year DESC
        """,
        10: """
WITH lineitem_revenue_by_order AS (
    SELECT
        ll.hk_order,
        SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS line_revenue
    FROM link_lineitem ll
    JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
    WHERE sl.l_returnflag = 'R'
    GROUP BY ll.hk_order
),
customer_revenue AS (
    SELECT
        loc.hk_customer,
        SUM(lr.line_revenue) AS customer_revenue
    FROM link_order_customer loc
    JOIN hub_order ho ON loc.hk_order = ho.hk_order
    JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
    JOIN lineitem_revenue_by_order lr ON ho.hk_order = lr.hk_order
    WHERE so.o_orderdate >= DATE ':date'
      AND so.o_orderdate < DATE ':date' + INTERVAL '3' MONTH
    GROUP BY loc.hk_customer
)
SELECT
    hc.c_custkey,
    sc.c_name,
    SUM(cr.customer_revenue) AS revenue,
    sc.c_acctbal,
    sn.n_name,
    sc.c_address,
    sc.c_phone,
    sc.c_comment
FROM customer_revenue cr
JOIN hub_customer hc ON cr.hk_customer = hc.hk_customer
JOIN sat_customer sc ON hc.hk_customer = sc.hk_customer AND sc.load_end_dts IS NULL
JOIN link_customer_nation lcn ON hc.hk_customer = lcn.hk_customer
JOIN hub_nation hn ON lcn.hk_nation = hn.hk_nation
JOIN sat_nation sn ON hn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
GROUP BY hc.c_custkey, sc.c_name, sc.c_acctbal, sc.c_phone, sn.n_name, sc.c_address, sc.c_comment
ORDER BY revenue DESC
LIMIT 20
        """,
        11: """
SELECT
    hp.p_partkey,
    SUM(sps.ps_supplycost * sps.ps_availqty) AS value
FROM link_part_supplier lps
JOIN hub_part hp ON lps.hk_part = hp.hk_part
JOIN sat_partsupp sps ON lps.hk_part_supplier = sps.hk_part_supplier AND sps.load_end_dts IS NULL
JOIN hub_supplier hs ON lps.hk_supplier = hs.hk_supplier
JOIN link_supplier_nation lsn ON hs.hk_supplier = lsn.hk_supplier
JOIN hub_nation hn ON lsn.hk_nation = hn.hk_nation
JOIN sat_nation sn ON hn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
WHERE sn.n_name = ':nation'
GROUP BY hp.p_partkey
HAVING SUM(sps.ps_supplycost * sps.ps_availqty) > (
    SELECT SUM(sps2.ps_supplycost * sps2.ps_availqty) * :fraction
    FROM link_part_supplier lps2
    JOIN sat_partsupp sps2 ON lps2.hk_part_supplier = sps2.hk_part_supplier AND sps2.load_end_dts IS NULL
    JOIN hub_supplier hs2 ON lps2.hk_supplier = hs2.hk_supplier
    JOIN link_supplier_nation lsn2 ON hs2.hk_supplier = lsn2.hk_supplier
    JOIN hub_nation hn2 ON lsn2.hk_nation = hn2.hk_nation
    JOIN sat_nation sn2 ON hn2.hk_nation = sn2.hk_nation AND sn2.load_end_dts IS NULL
    WHERE sn2.n_name = ':nation'
)
ORDER BY value DESC
        """,
        12: """
SELECT
    sl.l_shipmode,
    SUM(CASE
        WHEN so.o_orderpriority = '1-URGENT' OR so.o_orderpriority = '2-HIGH'
        THEN 1 ELSE 0 END) AS high_line_count,
    SUM(CASE
        WHEN so.o_orderpriority <> '1-URGENT' AND so.o_orderpriority <> '2-HIGH'
        THEN 1 ELSE 0 END) AS low_line_count
FROM link_lineitem ll
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
JOIN sat_order so ON ll.hk_order = so.hk_order AND so.load_end_dts IS NULL
WHERE sl.l_shipmode IN (':shipmode1', ':shipmode2')
  AND sl.l_commitdate < sl.l_receiptdate
  AND sl.l_shipdate < sl.l_commitdate
  AND sl.l_receiptdate >= DATE ':date'
  AND sl.l_receiptdate < DATE ':date' + INTERVAL '1' YEAR
GROUP BY sl.l_shipmode
ORDER BY sl.l_shipmode
        """,
        13: """
SELECT
    c_count,
    COUNT(*) AS custdist
FROM (
    SELECT
        hc.c_custkey,
        COUNT(so.hk_order) AS c_count
    FROM hub_customer hc
    LEFT JOIN link_order_customer loc ON hc.hk_customer = loc.hk_customer
    LEFT JOIN hub_order ho ON loc.hk_order = ho.hk_order
    LEFT JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
        AND so.o_comment NOT LIKE '%:word1%:word2%'
    GROUP BY hc.c_custkey
) AS c_orders
GROUP BY c_count
ORDER BY custdist DESC, c_count DESC
        """,
        14: """
SELECT
    100.00 * SUM(CASE WHEN sp.p_type LIKE 'PROMO%'
        THEN sl.l_extendedprice * (1 - sl.l_discount) ELSE 0 END)
    / SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS promo_revenue
FROM link_lineitem ll
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
JOIN hub_part hp ON ll.hk_part = hp.hk_part
JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
WHERE sl.l_shipdate >= DATE ':date'
  AND sl.l_shipdate < DATE ':date' + INTERVAL '1' MONTH
        """,
        15: """
WITH revenue AS (
    SELECT
        ll.hk_supplier AS supplier_no,
        SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS total_revenue
    FROM link_lineitem ll
    JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
    WHERE sl.l_shipdate >= DATE ':date'
      AND sl.l_shipdate < DATE ':date' + INTERVAL '3' MONTH
    GROUP BY ll.hk_supplier
)
SELECT
    hs.s_suppkey,
    ss.s_name,
    ss.s_address,
    ss.s_phone,
    r.total_revenue
FROM hub_supplier hs
JOIN sat_supplier ss ON hs.hk_supplier = ss.hk_supplier AND ss.load_end_dts IS NULL
JOIN revenue r ON hs.hk_supplier = r.supplier_no
WHERE r.total_revenue = (SELECT MAX(total_revenue) FROM revenue)
ORDER BY hs.s_suppkey
        """,
        16: """
SELECT
    sp.p_brand,
    sp.p_type,
    sp.p_size,
    COUNT(DISTINCT lps.hk_supplier) AS supplier_cnt
FROM hub_part hp
JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
JOIN link_part_supplier lps ON hp.hk_part = lps.hk_part
JOIN hub_supplier hs ON lps.hk_supplier = hs.hk_supplier
JOIN sat_supplier ss ON hs.hk_supplier = ss.hk_supplier AND ss.load_end_dts IS NULL
WHERE sp.p_brand <> ':brand'
  AND sp.p_type NOT LIKE ':type_prefix%'
  AND sp.p_size IN (:sizes)
  AND ss.s_comment NOT LIKE '%Customer%Complaints%'
GROUP BY sp.p_brand, sp.p_type, sp.p_size
ORDER BY supplier_cnt DESC, sp.p_brand, sp.p_type, sp.p_size
        """,
        17: """
SELECT
    SUM(sl.l_extendedprice) / 7.0 AS avg_yearly
FROM link_lineitem ll
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
JOIN hub_part hp ON ll.hk_part = hp.hk_part
JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
WHERE sp.p_brand = ':brand'
  AND sp.p_container = ':container'
  AND sl.l_quantity < (
      SELECT 0.2 * AVG(sl2.l_quantity)
      FROM link_lineitem ll2
      JOIN sat_lineitem sl2 ON ll2.hk_lineitem_link = sl2.hk_lineitem_link AND sl2.load_end_dts IS NULL
      WHERE ll2.hk_part = hp.hk_part
  )
        """,
        18: """
SELECT
    sc.c_name,
    hc.c_custkey,
    ho.o_orderkey,
    so.o_orderdate,
    so.o_totalprice,
    large_orders.total_qty
FROM hub_customer hc
JOIN sat_customer sc ON hc.hk_customer = sc.hk_customer AND sc.load_end_dts IS NULL
JOIN link_order_customer loc ON hc.hk_customer = loc.hk_customer
JOIN hub_order ho ON loc.hk_order = ho.hk_order
JOIN sat_order so ON ho.hk_order = so.hk_order AND so.load_end_dts IS NULL
JOIN (
    SELECT
        ll2.hk_order,
        SUM(sl2.l_quantity) AS total_qty
    FROM link_lineitem ll2
    JOIN sat_lineitem sl2 ON ll2.hk_lineitem_link = sl2.hk_lineitem_link AND sl2.load_end_dts IS NULL
    GROUP BY ll2.hk_order
    HAVING SUM(sl2.l_quantity) > :quantity
) large_orders ON ho.hk_order = large_orders.hk_order
ORDER BY so.o_totalprice DESC, so.o_orderdate
LIMIT 100
        """,
        19: """
SELECT
    SUM(sl.l_extendedprice * (1 - sl.l_discount)) AS revenue
FROM link_lineitem ll
JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
JOIN hub_part hp ON ll.hk_part = hp.hk_part
JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
WHERE (
    sp.p_brand = ':brand1'
    AND sp.p_container IN ('SM CASE', 'SM BOX', 'SM PACK', 'SM PKG')
    AND sl.l_quantity >= :quantity1 AND sl.l_quantity <= :quantity1 + 10
    AND sp.p_size BETWEEN 1 AND 5
    AND sl.l_shipmode IN ('AIR', 'AIR REG')
    AND sl.l_shipinstruct = 'DELIVER IN PERSON'
) OR (
    sp.p_brand = ':brand2'
    AND sp.p_container IN ('MED BAG', 'MED BOX', 'MED PKG', 'MED PACK')
    AND sl.l_quantity >= :quantity2 AND sl.l_quantity <= :quantity2 + 10
    AND sp.p_size BETWEEN 1 AND 10
    AND sl.l_shipmode IN ('AIR', 'AIR REG')
    AND sl.l_shipinstruct = 'DELIVER IN PERSON'
) OR (
    sp.p_brand = ':brand3'
    AND sp.p_container IN ('LG CASE', 'LG BOX', 'LG PACK', 'LG PKG')
    AND sl.l_quantity >= :quantity3 AND sl.l_quantity <= :quantity3 + 10
    AND sp.p_size BETWEEN 1 AND 15
    AND sl.l_shipmode IN ('AIR', 'AIR REG')
    AND sl.l_shipinstruct = 'DELIVER IN PERSON'
)
        """,
        20: """
SELECT
    ss.s_name,
    ss.s_address
FROM hub_supplier hs
JOIN sat_supplier ss ON hs.hk_supplier = ss.hk_supplier AND ss.load_end_dts IS NULL
JOIN link_supplier_nation lsn ON hs.hk_supplier = lsn.hk_supplier
JOIN hub_nation hn ON lsn.hk_nation = hn.hk_nation
JOIN sat_nation sn ON hn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
WHERE sn.n_name = ':nation'
  AND hs.hk_supplier IN (
      SELECT lps.hk_supplier
      FROM link_part_supplier lps
      JOIN sat_partsupp sps ON lps.hk_part_supplier = sps.hk_part_supplier AND sps.load_end_dts IS NULL
      JOIN hub_part hp ON lps.hk_part = hp.hk_part
      JOIN sat_part sp ON hp.hk_part = sp.hk_part AND sp.load_end_dts IS NULL
      WHERE sp.p_name LIKE ':color%'
        AND sps.ps_availqty > (
            SELECT 0.5 * SUM(sl.l_quantity)
            FROM link_lineitem ll
            JOIN sat_lineitem sl ON ll.hk_lineitem_link = sl.hk_lineitem_link AND sl.load_end_dts IS NULL
            WHERE ll.hk_part = hp.hk_part
              AND ll.hk_supplier = lps.hk_supplier
              AND sl.l_shipdate >= DATE ':date'
              AND sl.l_shipdate < DATE ':date' + INTERVAL '1' YEAR
        )
  )
ORDER BY ss.s_name
        """,
        21: """
SELECT
    ss.s_name,
    COUNT(*) AS numwait
FROM sat_supplier ss
JOIN link_supplier_nation lsn ON ss.hk_supplier = lsn.hk_supplier
JOIN sat_nation sn ON lsn.hk_nation = sn.hk_nation AND sn.load_end_dts IS NULL
JOIN link_lineitem ll1 ON ss.hk_supplier = ll1.hk_supplier
JOIN sat_lineitem sl1 ON ll1.hk_lineitem_link = sl1.hk_lineitem_link AND sl1.load_end_dts IS NULL
JOIN sat_order so ON ll1.hk_order = so.hk_order AND so.load_end_dts IS NULL
WHERE ss.load_end_dts IS NULL
  AND so.o_orderstatus = 'F'
  AND sl1.l_receiptdate > sl1.l_commitdate
  AND sn.n_name = ':nation'
  AND EXISTS (
      SELECT 1
      FROM link_lineitem ll2
      WHERE ll2.hk_order = ll1.hk_order
        AND ll2.hk_supplier <> ll1.hk_supplier
  )
  AND NOT EXISTS (
      SELECT 1
      FROM link_lineitem ll3
      JOIN sat_lineitem sl3 ON ll3.hk_lineitem_link = sl3.hk_lineitem_link AND sl3.load_end_dts IS NULL
      WHERE ll3.hk_order = ll1.hk_order
        AND ll3.hk_supplier <> ll1.hk_supplier
        AND sl3.l_receiptdate > sl3.l_commitdate
  )
GROUP BY ss.s_name
ORDER BY numwait DESC, ss.s_name
LIMIT 100
        """,
        22: """
SELECT
    cntrycode,
    COUNT(*) AS numcust,
    SUM(c_acctbal) AS totacctbal
FROM (
    SELECT
        SUBSTRING(sc.c_phone FROM 1 FOR 2) AS cntrycode,
        sc.c_acctbal
    FROM hub_customer hc
    JOIN sat_customer sc ON hc.hk_customer = sc.hk_customer AND sc.load_end_dts IS NULL
    WHERE SUBSTRING(sc.c_phone FROM 1 FOR 2) IN (:country_codes)
      AND sc.c_acctbal > (
          SELECT AVG(sc2.c_acctbal)
          FROM hub_customer hc2
          JOIN sat_customer sc2 ON hc2.hk_customer = sc2.hk_customer AND sc2.load_end_dts IS NULL
          WHERE sc2.c_acctbal > 0.00
            AND SUBSTRING(sc2.c_phone FROM 1 FOR 2) IN (:country_codes)
      )
      AND NOT EXISTS (
          SELECT 1
          FROM link_order_customer loc
          WHERE loc.hk_customer = hc.hk_customer
      )
) AS custsale
GROUP BY cntrycode
ORDER BY cntrycode
        """,
    }

    DEFAULT_PARAMS: dict[int, dict[str, Any]] = {
        1: {"delta": 90},
        2: {"size": 15, "type_suffix": "BRASS", "region": "EUROPE"},
        3: {"segment": "BUILDING", "date": "1995-03-15"},
        4: {"date": "1993-07-01"},
        5: {"region": "ASIA", "date": "1994-01-01"},
        6: {"date": "1994-01-01", "discount": 0.06, "quantity": 24},
        7: {"nation1": "FRANCE", "nation2": "GERMANY"},
        8: {"nation": "BRAZIL", "region": "AMERICA", "type": "ECONOMY ANODIZED STEEL"},
        9: {"color": "green"},
        10: {"date": "1993-10-01"},
        11: {"nation": "GERMANY", "fraction": 0.0001},
        12: {"shipmode1": "MAIL", "shipmode2": "SHIP", "date": "1994-01-01"},
        13: {"word1": "special", "word2": "requests"},
        14: {"date": "1995-09-01"},
        15: {"date": "1996-01-01"},
        16: {"brand": "Brand#45", "type_prefix": "MEDIUM POLISHED", "sizes": [49, 14, 23, 45, 19, 3, 36, 9]},
        17: {"brand": "Brand#23", "container": "MED BOX"},
        18: {"quantity": 300},
        19: {
            "brand1": "Brand#12",
            "brand2": "Brand#23",
            "brand3": "Brand#34",
            "quantity1": 1,
            "quantity2": 10,
            "quantity3": 20,
        },
        20: {"color": "forest", "date": "1994-01-01", "nation": "CANADA"},
        21: {"nation": "SAUDI ARABIA"},
        22: {"country_codes": ["13", "31", "23", "29", "30", "18", "17"]},
    }

    def __init__(self, seed: Optional[int] = None, scale_factor: float = 1.0) -> None:
        self._param_generator = DataVaultParameterGenerator(seed=seed, scale_factor=scale_factor)
        self._query_cache: dict[tuple[int, int], str] = {}

    def _substitute_parameters(self, template: str, params: dict[str, Any]) -> str:
        result = template

        for name, value in params.items():
            if isinstance(value, list):
                if all(isinstance(v, str) for v in value):
                    list_str = ", ".join(f"'{v}'" for v in value)
                else:
                    list_str = ", ".join(str(v) for v in value)
                result = result.replace(f":{name}", list_str)
            elif isinstance(value, (int, float)):
                result = result.replace(f"':{name}'", str(value))
                result = result.replace(f":{name}", str(value))
            else:
                result = result.replace(f":{name}", str(value))

        return result

    def get_query(self, query_id: Union[int, str], params: Optional[dict[str, Any]] = None) -> str:
        qid = int(query_id) if isinstance(query_id, str) else query_id

        if qid not in self.QUERY_TEMPLATES:
            raise ValueError(f"Invalid query ID: {query_id}. Valid IDs: 1-22")

        if params is None:
            params = self.DEFAULT_PARAMS[qid]

        return self._substitute_parameters(self.QUERY_TEMPLATES[qid], params).strip()

    def get_parameterized_query(self, query_id: Union[int, str], stream_id: int = 0) -> tuple[str, QueryParameters]:
        qid = int(query_id) if isinstance(query_id, str) else query_id

        if qid not in self.QUERY_TEMPLATES:
            raise ValueError(f"Invalid query ID: {query_id}. Valid IDs: 1-22")

        query_params = self._param_generator.generate_parameters(qid, stream_id)

        sql = self._substitute_parameters(self.QUERY_TEMPLATES[qid], query_params.params).strip()

        return sql, query_params

    def get_all_queries(self, params: Optional[dict[int, dict[str, Any]]] = None) -> dict[Union[int, str], str]:
        result: dict[Union[int, str], str] = {}
        for qid in self.QUERY_TEMPLATES:
            query_params = params.get(qid) if params else None
            result[qid] = self.get_query(qid, query_params)
        return result

    def get_all_parameterized_queries(self, stream_id: int = 0) -> dict[int, tuple[str, QueryParameters]]:
        result: dict[int, tuple[str, QueryParameters]] = {}
        for qid in self.QUERY_TEMPLATES:
            result[qid] = self.get_parameterized_query(qid, stream_id)
        return result

    def get_query_count(self) -> int:
        return len(self.QUERY_TEMPLATES)

    def get_template(self, query_id: Union[int, str]) -> str:
        qid = int(query_id) if isinstance(query_id, str) else query_id

        if qid not in self.QUERY_TEMPLATES:
            raise ValueError(f"Invalid query ID: {query_id}. Valid IDs: 1-22")

        return self.QUERY_TEMPLATES[qid].strip()

    def get_default_params(self, query_id: Union[int, str]) -> dict[str, Any]:
        qid = int(query_id) if isinstance(query_id, str) else query_id

        if qid not in self.DEFAULT_PARAMS:
            raise ValueError(f"Invalid query ID: {query_id}. Valid IDs: 1-22")

        return self.DEFAULT_PARAMS[qid].copy()
