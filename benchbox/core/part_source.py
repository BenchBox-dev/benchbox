from __future__ import annotations

from typing import Any


def skew_settings(seed: int | None) -> tuple[int | None, dict[str, Any]]:
    from benchbox.core.tpch_skew.skew_config import SkewPreset, get_preset_config

    config = get_preset_config(SkewPreset.MODERATE)
    return config.seed, config.native_options()


def source_metadata(
    benchmark: str, scale: float, seed: int | None, version: str, stamp: dict[str, Any]
) -> dict[str, Any]:
    if benchmark == "flightdata":
        from benchbox.core.flightdata.benchmark import synthetic_provenance

        return {"source_provenance": synthetic_provenance(scale, version)}
    if benchmark == "tpch_skew":
        from benchbox.core.tpch_skew.generator import skew_manifest_metadata
        from benchbox.core.tpch_skew.skew_config import SkewPreset, get_preset_config

        return skew_manifest_metadata(get_preset_config(SkewPreset.MODERATE, seed), version=version, output_stamp=stamp)
    return {}
