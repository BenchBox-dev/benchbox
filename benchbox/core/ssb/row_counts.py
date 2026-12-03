from __future__ import annotations

import math

SSB_DATE_ROWS = 2556


def ssb_specification_row_counts(scale_factor: float) -> dict[str, int]:
    scale = float(scale_factor)
    if scale <= 0:
        raise ValueError(f"scale_factor must be positive (got {scale_factor!r})")
    part_rows = int(200_000 * scale) if scale < 1 else 200_000 * math.floor(1 + math.log2(scale))
    return {
        "date": SSB_DATE_ROWS,
        "customer": int(30_000 * scale),
        "supplier": int(2_000 * scale),
        "part": part_rows,
        "lineorder": int(6_000_000 * scale),
    }
