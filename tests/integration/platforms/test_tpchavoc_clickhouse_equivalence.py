# Copyright 2026 Joe Harris / BenchBox Project

# TPC Benchmark(TM) H (TPC-H) - Copyright (C) Transaction Processing Performance Council.
# This implementation is derived from TPC-H.

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import pytest

from benchbox.core.tpchavoc.equivalence import (
    EQUIVALENCE_SCALE,
    _close_quietly,
    build_clickhouse_with_tpch,
    clickhouse_expected_divergences,
    find_clickhouse_divergences,
    stale_keys,
    unexplained_keys,
)
from benchbox.sql_compat.rules.execution_filter.clickhouse_tpchavoc import (
    CLICKHOUSE_SERVER_TPCHAVOC_SKIPS,
    CLICKHOUSE_TPCHAVOC_SKIPS,
)
from tests.utilities.optional_engines import chdb_skip_reason

pytestmark = [
    pytest.mark.integration,
    pytest.mark.tpchavoc,
    pytest.mark.slow,
]


@pytest.fixture(scope="module")
def clickhouse_divergences(tmp_path_factory):
    reason = chdb_skip_reason()
    if reason is not None:
        pytest.skip(f"chDB (clickhouse-local) unavailable: {reason}")
    output_dir = tmp_path_factory.mktemp("tpchavoc_ch_equivalence")
    connection, tpchavoc, tpch = build_clickhouse_with_tpch(EQUIVALENCE_SCALE, output_dir)
    try:
        yield find_clickhouse_divergences(connection, tpchavoc, tpch)
    finally:
        _close_quietly(connection)


def test_all_executable_variants_match_classified_baseline(clickhouse_divergences):
    unexpected = unexplained_keys(clickhouse_divergences, clickhouse_expected_divergences())
    assert not unexpected, "Unclassified variant divergence(s) from canonical TPC-H on ClickHouse: " + ", ".join(
        f"{d.key} ({d.detail})" for d in clickhouse_divergences if d.key in unexpected
    )


def test_classified_divergences_and_skips_still_diverge(clickhouse_divergences):
    stale = stale_keys(clickhouse_divergences, clickhouse_expected_divergences())
    assert not stale, (
        f"Variants now match canonical TPC-H - remove them from CLICKHOUSE_KNOWN_DIVERGENCES or "
        f"CLICKHOUSE_TPCHAVOC_SKIPS: {stale}"
    )


def test_clickhouse_skip_list_wiring():
    from benchbox.core.tpchavoc.benchmark import TPCHavocBenchmark

    benchmark = TPCHavocBenchmark(scale_factor=EQUIVALENCE_SCALE)
    local = ("clickhouse-local", "ClickHouse Local", "ClickHouse (Local)")
    server = (
        "clickhouse",
        "clickhouse-server",
        "clickhouse-cloud",
        "ClickHouse Server",
        "ClickHouse Cloud",
        "ClickHouse (Server)",
        "ClickHouse (Cloud)",
    )
    for platforms, skips in ((local, CLICKHOUSE_TPCHAVOC_SKIPS), (server, CLICKHOUSE_SERVER_TPCHAVOC_SKIPS)):
        for platform in platforms:
            assert set(benchmark.get_platform_skip_queries(platform)) == set(skips), platform
    assert benchmark.get_platform_skip_queries("duckdb") == []
