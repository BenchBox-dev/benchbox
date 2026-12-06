from __future__ import annotations

import pytest

from benchbox.core.seed_limits import max_seed_for_backend, validate_seed_for_backend
from benchbox.utils import datagen_backend as datagen_backend_module
from benchbox.utils.datagen_backend import DatagenBackendError

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize("family", ["tpch", "tpcds"])
def test_native_rejects_the_seed_the_generator_rejects(family: str) -> None:
    with pytest.raises(DatagenBackendError, match=r"outside 0\.\.\d+"):
        validate_seed_for_backend(2**31 - 1, family, "native")
    validate_seed_for_backend(2**31 - 1, family, "legacy")


def test_native_tpch_seed_leaves_room_for_every_throughput_stream_seed() -> None:
    from benchbox.core.throughput.result import throughput_stream_ids
    from benchbox.core.tpch.throughput_test import _derive_query_seed

    for streams in (None, 1, 4):
        count = 2 if streams is None else streams
        worst = max(_derive_query_seed(sid, sid, 21) for sid in throughput_stream_ids(count))
        limit = 2**31 - 2 - worst
        validate_seed_for_backend(limit, "tpch", "native", streams=streams)
        with pytest.raises(DatagenBackendError):
            validate_seed_for_backend(limit + 1, "tpch", "native", streams=streams)
    assert max_seed_for_backend("native", "tpch", streams=4) == 2**31 - 2 - (4 * 1001 + 21)


def test_native_tpcds_seed_leaves_room_for_throughput_and_power_seeds() -> None:
    assert max_seed_for_backend("native", "tpcds", streams=4) == 2**31 - 2 - (4 * 1001 + 102)
    assert max_seed_for_backend("native", "tpcds") == max_seed_for_backend("native", "tpcds", streams=4)
    assert max_seed_for_backend("native", "tpcds", streams=1) == 2**31 - 2 - (1001 + 102)
    validate_seed_for_backend(max_seed_for_backend("native", "tpcds", streams=2), "tpcds", "native", streams=2)
    with pytest.raises(DatagenBackendError):
        validate_seed_for_backend(max_seed_for_backend("native", "tpcds", streams=2) + 1, "tpcds", "native", streams=2)


def test_legacy_seed_range_is_unchanged_by_stream_offsets() -> None:
    validate_seed_for_backend(2**31 - 1, "tpch", "legacy", streams=8)
    with pytest.raises(DatagenBackendError):
        validate_seed_for_backend(2**31, "tpch", "legacy")
    validate_seed_for_backend(None, "tpch", "native")


def test_default_backend_seed_range_follows_the_resolved_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datagen_backend_module, "get_default_datagen_backend", lambda *a, **k: "native")
    with pytest.raises(DatagenBackendError):
        validate_seed_for_backend(2**31 - 1, "tpcds")
    monkeypatch.setattr(datagen_backend_module, "get_default_datagen_backend", lambda *a, **k: "legacy")
    validate_seed_for_backend(2**31 - 1, "tpcds")
