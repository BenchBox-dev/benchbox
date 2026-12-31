from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from benchbox.core.native_table_parts import PartUsageError
from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME, DatagenBackendError, require_native_benchmark_options

if TYPE_CHECKING:
    from benchbox.core.tpch_skew.skew_config import SkewConfiguration

GENERATOR_OPTIONS: dict[str, frozenset[str]] = {
    "tpch_skew": frozenset({"skew_preset"}),
    "vector_search": frozenset({"dimensions"}),
    "tsbs_devops": frozenset({"num_hosts", "duration_days", "interval_seconds", "start_time", "seed"}),
    "flightdata": frozenset({"seed"}),
}


def resolve_generator_settings(
    benchmark: str, scale: float, seed: int | None, requested: Mapping[str, Any]
) -> tuple[int | None, dict[str, Any]]:
    from benchbox.core.seed_limits import validate_seed_for_backend

    supported = GENERATOR_OPTIONS.get(benchmark, frozenset())
    if refused := sorted(requested.keys() - supported):
        raise PartUsageError(
            f"--benchmark-option {', '.join(refused)} is not supported with --datagen-part for {benchmark}; "
            f"supported: {', '.join(sorted(supported)) or 'none'}"
        )
    settings = dict(requested)
    option_seed = settings.pop("seed", None)
    if None not in (seed, option_seed) and seed != option_seed:
        raise PartUsageError(f"Conflicting seeds: --seed {seed} and --benchmark-option seed={option_seed}")
    seed = option_seed if seed is None else seed
    options = _native_options(benchmark, scale, settings)
    check_generator_settings(benchmark, seed, options)
    try:
        validate_seed_for_backend(seed, benchmark, NATIVE_BACKEND_NAME)
    except DatagenBackendError as exc:
        raise PartUsageError(str(exc)) from exc
    return seed, options


def _native_options(benchmark: str, scale: float, settings: dict[str, Any]) -> dict[str, Any]:
    if benchmark == "tpch_skew":
        from benchbox.core.tpch_skew.skew_config import SkewPreset, get_preset_config

        try:
            preset = SkewPreset(settings.get("skew_preset", SkewPreset.MODERATE.value).lower())
        except ValueError as exc:
            raise PartUsageError(str(exc)) from exc
        return get_preset_config(preset).native_options()
    if benchmark == "vector_search":
        from benchbox.core.vector_search.generator import DEFAULT_DIMENSIONS

        return {"dimensions": settings.get("dimensions", DEFAULT_DIMENSIONS)}
    if benchmark == "tsbs_devops":
        from benchbox.core.tsbs_devops.generator import tsbs_native_options

        for name in ("num_hosts", "duration_days", "interval_seconds"):
            if name in settings and settings[name] < 1:
                raise PartUsageError(f"{name} must be at least 1, got {settings[name]}")
        return tsbs_native_options(scale, **settings)
    return {}


def check_generator_settings(benchmark: str, seed: int | None, options: Mapping[str, Any]) -> None:
    if seed is not None and "seed" not in GENERATOR_OPTIONS.get(benchmark, ()):
        raise PartUsageError(f"{benchmark} is not seeded; omit --seed")
    if benchmark == "tpch_skew":
        _skew_configuration(options)
    if benchmark == "vector_search" and options.keys() != {"dimensions"}:
        raise PartUsageError(f"Vector Search parts record only dimensions, not {sorted(options)}")
    try:
        require_native_benchmark_options(benchmark, options)
    except DatagenBackendError as exc:
        raise PartUsageError(str(exc)) from exc


def _skew_configuration(options: Mapping[str, Any]) -> SkewConfiguration:
    from benchbox.core.tpch_skew.skew_config import SkewPreset, get_preset_config

    for preset in SkewPreset:
        config = get_preset_config(preset)
        if config.native_options() == options:
            return config
    raise PartUsageError("The recorded TPC-H Skew options match no preset of this release")


def source_metadata(
    benchmark: str, scale: float, options: Mapping[str, Any], version: str, stamp: dict[str, Any]
) -> dict[str, Any]:
    if benchmark == "flightdata":
        from benchbox.core.flightdata.benchmark import synthetic_provenance

        return {"source_provenance": synthetic_provenance(scale, version)}
    if benchmark == "tpch_skew":
        from benchbox.core.tpch_skew.generator import skew_manifest_metadata

        return skew_manifest_metadata(_skew_configuration(options), version=version, output_stamp=stamp)
    return {}
