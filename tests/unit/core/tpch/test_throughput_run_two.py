from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from benchbox.core.tpch.throughput_test import TPCHThroughputTest, TPCHThroughputTestConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpch]

SEED0 = 1202090507
STREAMS = 3


def _pregenerated(config: TPCHThroughputTestConfig) -> dict[int, list[str]]:
    lock = threading.Lock()
    calls: list[tuple[int, int, int]] = []

    def get_query(query_id, *, seed, params, **_kwargs):
        with lock:
            calls.append((query_id, seed, params["stream_id"]))
        return f"{query_id}:{seed}:{params['stream_id']}"

    test = TPCHThroughputTest(
        benchmark=SimpleNamespace(get_query=get_query), connection_factory=object, num_streams=config.num_streams
    )
    return test._pregenerate_stream_queries(config)


@pytest.mark.parametrize("official", [True, False])
def test_run_two_streams_reuse_the_permutation_and_seeds_of_run_one(official: bool) -> None:
    run_one = _pregenerated(TPCHThroughputTestConfig(num_streams=STREAMS, base_seed=SEED0, official=official))
    run_two = _pregenerated(
        TPCHThroughputTestConfig(
            num_streams=STREAMS, base_seed=SEED0, official=official, first_stream_id=STREAMS + 1, run=2
        )
    )

    assert sorted(run_one) == [1, 2, 3]
    assert sorted(run_two) == [4, 5, 6]
    for stream_id in range(1, STREAMS + 1):
        assert run_two[stream_id + STREAMS] == run_one[stream_id]


def test_default_config_keeps_the_first_run_numbering() -> None:
    config = TPCHThroughputTestConfig()

    assert (config.first_stream_id, config.run) == (1, 1)
