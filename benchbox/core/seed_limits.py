from __future__ import annotations

from benchbox.core.throughput.result import throughput_stream_ids
from benchbox.core.tpcds.power_test import power_parameter_seed
from benchbox.core.tpcds.throughput_test import TPCDSThroughputTestConfig
from benchbox.core.tpch.throughput_test import TPCHThroughputTestConfig, _derive_query_seed
from benchbox.utils.datagen_backend import DatagenBackendError, resolve_effective_backend

NATIVE_MAX_SEED = 2**31 - 2
LEGACY_MAX_SEED = 2**31 - 1
TPCH_MAX_QUERY_POSITION = 21
TPCDS_MAX_QUERY_POSITION = 102


def seed_offset_for_streams(benchmark: str | None, streams: int | None = None) -> int:
    key = str(benchmark).strip().lower() if benchmark else ""
    if key == "tpch":
        count = int(streams) if streams else TPCHThroughputTestConfig().num_streams
        return max(
            _derive_query_seed(stream_id, stream_id, TPCH_MAX_QUERY_POSITION)
            for stream_id in throughput_stream_ids(max(count, 1))
        )
    if key == "tpcds":
        count = int(streams) if streams else TPCDSThroughputTestConfig().num_streams
        stream_ids = throughput_stream_ids(max(count, 1))
        throughput = max(stream_id + stream_id * 1000 + TPCDS_MAX_QUERY_POSITION for stream_id in stream_ids)
        power = max(power_parameter_seed(1, stream_id) - 1 for stream_id in (0, *stream_ids))
        return max(throughput, power)
    return 0


def max_seed_for_backend(backend: str | None, benchmark: str | None, *, streams: int | None = None) -> int:
    key = str(benchmark).strip().lower() if benchmark else ""
    if resolve_effective_backend(backend, key) != "native":
        return LEGACY_MAX_SEED
    return NATIVE_MAX_SEED - seed_offset_for_streams(key, streams)


def validate_seed_for_backend(
    seed: int | None,
    benchmark: str | None,
    backend: str | None = None,
    *,
    streams: int | None = None,
    scale_factor: float | None = None,
) -> None:
    if seed is None:
        return
    key = str(benchmark).strip().lower() if benchmark else ""
    resolved = resolve_effective_backend(backend, key, scale_factor=scale_factor)
    limit = max_seed_for_backend(resolved, key, streams=streams)
    if not 0 <= seed <= limit:
        label = "benchbox-datagen" if resolved == "native" else "legacy"
        raise DatagenBackendError(
            f"Seed {seed} is outside 0..{limit}, the range the {label} generator accepts for {key or 'this benchmark'}"
            f" once the per-stream and per-query seed offsets of the run's streams are added to the base seed"
        )
