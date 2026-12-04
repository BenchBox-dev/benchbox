from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from benchbox.core.tpch.throughput_test import TPCHThroughputTest, TPCHThroughputTestConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpch]

SEED0 = 1202090507


def _seeds_by_stream(*, official: bool) -> dict[int, set[int]]:
    seeds: dict[int, set[int]] = {}
    lock = threading.Lock()

    def get_query(query_id, *, seed, params, **_kwargs):
        with lock:
            seeds.setdefault(params["stream_id"], set()).add(seed)
        return f"SELECT {query_id}"

    test = TPCHThroughputTest(benchmark=SimpleNamespace(get_query=get_query), connection_factory=object, num_streams=2)
    test._pregenerate_stream_queries(TPCHThroughputTestConfig(num_streams=2, base_seed=SEED0, official=official))
    return seeds


def test_official_stream_n_generates_every_query_with_seed0_plus_n():
    assert _seeds_by_stream(official=True) == {1: {SEED0 + 1}, 2: {SEED0 + 2}}


def test_non_official_streams_keep_their_per_query_seeds():
    seeds = _seeds_by_stream(official=False)
    assert seeds == {
        stream_id: {SEED0 + stream_id + stream_id * 1000 + position for position in range(22)} for stream_id in (1, 2)
    }
