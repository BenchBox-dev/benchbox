from __future__ import annotations

import types
from typing import Any

from benchbox.cli.shared import console
from benchbox.core.tpc_disclaimer import official_mode_disclaimer


def resolve_tpcdi_input_layout(
    s: types.SimpleNamespace, tuning_payload: dict[str, Any] | None, compression_disabled: bool
) -> dict[str, Any] | None:
    from benchbox.core.tpcdi.sources import input_layout

    compressing = s.compression_cli_set and s.comp_config.enabled and not compression_disabled
    codec = s.compression_type if compressing else None
    table_codec = "none" if compression_disabled else s.table_format_compression
    if s.table_format_partition_cols:
        raise ValueError("TPC-DI does not take --table-format partition columns")
    payload = input_layout.cli_payload(
        tuning_payload,
        getattr(s, "file_layout", None),
        s.presort,
        platform=s.platform_key,
        table_format=s.table_format_value,
        codec=table_codec if s.table_format_value else codec,
        level=s.compression_level if compressing else None,
    )
    s.table_format_value = None
    if payload is not None and not {"load", "power"} & set(s.phases_to_run):
        console.print("The load phase writes the input layout; this command writes the generated files only.")
    return payload


def print_tpcdi_notes(result: Any) -> None:
    block = getattr(result, "tpcdi", None)
    if not block:
        return
    console.print(f"Label: {official_mode_disclaimer('tpcdi')}", soft_wrap=True)
    if isinstance(block, dict) and (layout := block["source"].get("input_layout")):
        console.print(
            f"Input layout: {layout['request']}. The ETL read a tuned copy of the source files, so this "
            "is not a standard TPC-DI result and reports no TPC_DI_RPS.",
            soft_wrap=True,
            markup=False,
        )
