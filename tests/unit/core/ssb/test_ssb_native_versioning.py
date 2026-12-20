from __future__ import annotations

import pytest

from benchbox.core.ssb.row_counts import ssb_specification_row_counts
from benchbox.utils.datagen_backend import NATIVE_BACKEND_SPECS, DatagenBackendError, resolve_datagen_backend
from benchbox.utils.datagen_contract import registry_output_stamp
from benchbox.utils.datagen_version import (
    DATA_GENERATION_VERSION,
    NATIVE_BENCHMARK_DATAGEN_VERSIONS,
    compute_base_constants_hash,
    compute_datagen_identity_hash,
    current_datagen_stamp,
    describe_datagen_staleness,
    get_benchmark_datagen_version,
    manifest_datagen_is_current,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def test_native_ssb_has_its_own_generator_version_and_legacy_keeps_version_one() -> None:
    assert DATA_GENERATION_VERSION == 1
    assert NATIVE_BENCHMARK_DATAGEN_VERSIONS == {
        "ssb": 2,
        "tpch_skew": 2,
        "h2odb": 2,
        "vector_search": 3,
        "coffeeshop": 2,
        "clickbench": 2,
        "joinorder_synthetic": 2,
        "amplab": 2,
        "tsbs_devops": 2,
        "nyctaxi": 2,
        "flightdata": 2,
    }
    assert get_benchmark_datagen_version("ssb") == 1
    assert get_benchmark_datagen_version("ssb", "legacy") == 1
    assert get_benchmark_datagen_version("ssb", "benchbox-datagen") == 2
    assert get_benchmark_datagen_version("ssb", "native") == 2
    assert get_benchmark_datagen_version("tpch", "benchbox-datagen") == 1


def test_native_ssb_stamp_differs_from_legacy_and_other_benchmarks_are_untouched() -> None:
    legacy = current_datagen_stamp("ssb")
    native = current_datagen_stamp("ssb", backend="benchbox-datagen", backend_version="0.1.0")
    assert "benchmark_datagen_version" not in legacy
    assert native["benchmark_datagen_version"] == 2
    assert native["generator_backend"] == "benchbox-datagen"
    assert native["generator_backend_version"] == "0.1.0"
    assert native["base_constants_hash"] != legacy["base_constants_hash"]
    assert compute_base_constants_hash("tpch", "benchbox-datagen") == compute_base_constants_hash("tpch")
    assert compute_datagen_identity_hash(
        "ssb", backend="benchbox-datagen", backend_version="0.1.0"
    ) != compute_datagen_identity_hash("ssb")


def test_native_manifest_is_current_for_native_and_stale_for_legacy_requests() -> None:
    native = {
        "benchmark": "ssb",
        "scale_factor": 0.01,
        **current_datagen_stamp(
            "ssb",
            backend="benchbox-datagen",
            backend_version="0.1.0",
            output_stamp=registry_output_stamp("ssb", 0.01, "0.1.0"),
        ),
    }
    legacy = {"benchmark": "ssb", "scale_factor": 0.01, **current_datagen_stamp("ssb")}
    assert manifest_datagen_is_current(native, "ssb", expected_backend="native")
    assert manifest_datagen_is_current(legacy, "ssb", expected_backend="legacy")
    reason = describe_datagen_staleness(native, "ssb", expected_backend="legacy")
    assert reason is not None and "benchbox-datagen" in reason
    reason = describe_datagen_staleness(legacy, "ssb", expected_backend="native")
    assert reason is not None and "legacy" in reason


def test_ssb_native_backend_is_the_default_and_legacy_stays_selectable() -> None:
    assert NATIVE_BACKEND_SPECS["ssb"].implemented
    selection = resolve_datagen_backend(
        "ssb",
        requested="native",
        scale_factor=0.01,
        extra_checker=lambda module: True,
        version_resolver=lambda p: "0.1.0",
    )
    assert selection.backend == "native"
    assert selection.backend_version == "0.1.0"
    default = resolve_datagen_backend("ssb", requested=None, scale_factor=1.0)
    assert (default.backend, default.source) == ("native", "default")
    legacy = resolve_datagen_backend("ssb", requested="legacy", scale_factor=1.0)
    assert (legacy.backend, legacy.source) == ("legacy", "explicit")
    explicit = resolve_datagen_backend(
        "ssb",
        requested="native",
        scale_factor=1.0,
        extra_checker=lambda module: True,
        version_resolver=lambda p: "0.1.0",
    )
    assert (explicit.backend, explicit.backend_version) == ("native", "0.1.0")


@pytest.mark.parametrize(
    ("scale_factor", "expected"),
    [
        (0.01, {"date": 2556, "customer": 300, "supplier": 20, "part": 2_000, "lineorder": 60_000}),
        (0.1, {"date": 2556, "customer": 3_000, "supplier": 200, "part": 20_000, "lineorder": 600_000}),
        (1.0, {"date": 2556, "customer": 30_000, "supplier": 2_000, "part": 200_000, "lineorder": 6_000_000}),
        (2.0, {"date": 2556, "customer": 60_000, "supplier": 4_000, "part": 400_000, "lineorder": 12_000_000}),
        (3.0, {"date": 2556, "customer": 90_000, "supplier": 6_000, "part": 400_000, "lineorder": 18_000_000}),
        (4.0, {"date": 2556, "customer": 120_000, "supplier": 8_000, "part": 600_000, "lineorder": 24_000_000}),
        (10.0, {"date": 2556, "customer": 300_000, "supplier": 20_000, "part": 800_000, "lineorder": 60_000_000}),
        (
            100.0,
            {"date": 2556, "customer": 3_000_000, "supplier": 200_000, "part": 1_400_000, "lineorder": 600_000_000},
        ),
    ],
)
def test_specification_row_counts(scale_factor: float, expected: dict[str, int]) -> None:
    assert ssb_specification_row_counts(scale_factor) == expected


def test_specification_row_counts_reject_non_positive_scale() -> None:
    with pytest.raises(ValueError, match="positive"):
        ssb_specification_row_counts(0)
