from __future__ import annotations

from typing import Any

FLOAT_ARRAY_ARROW_TYPE = "float32_array"


def parse_float_array_column(column: Any) -> tuple[Any, int | None]:
    import pyarrow as pa
    import pyarrow.compute as pc

    if isinstance(column, pa.ChunkedArray):
        column = column.combine_chunks()
    if column.null_count:
        raise ValueError("Float array values cannot be NULL")
    parts = pc.split_pattern(pc.utf8_trim(column, "[] "), ",")
    values = pc.cast(parts.flatten(), pa.float32())
    if len(values) and not pc.all(pc.is_finite(values)).as_py():
        raise ValueError("Float array values must be finite")
    if not len(column):
        return pa.ListArray.from_arrays(parts.offsets, values), None
    lengths = pc.min_max(pc.list_value_length(parts)).as_py()
    if lengths["min"] != lengths["max"]:
        raise ValueError(f"Float arrays have unequal widths ({lengths['min']} to {lengths['max']})")
    return pa.ListArray.from_arrays(parts.offsets, values), lengths["min"]


def convert_float_array_columns(table: Any, columns: list[str], widths: dict[str, int]) -> Any:
    for name in columns:
        parsed, width = parse_float_array_column(table.column(name))
        if width is not None and widths.setdefault(name, width) != width:
            raise ValueError(f"Column '{name}' mixes float array widths {widths[name]} and {width}")
        table = table.set_column(table.schema.get_field_index(name), name, parsed)
    return table
