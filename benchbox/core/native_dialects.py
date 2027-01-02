from __future__ import annotations

from typing import Any

_PIPE_PLAIN: dict[str, Any] = {
    "csv_delimiter": "|",
    "csv_null_marker": None,
    "csv_normalize_booleans": False,
    "csv_quote": None,
}
_COMMA_NULL_EMPTY: dict[str, Any] = {
    "csv_delimiter": ",",
    "csv_null_marker": "",
    "csv_normalize_booleans": False,
    "csv_quote": '"',
}

DATAVAULT_VALUE_DIALECT: dict[str, Any] = {"csv_null_marker": "", "csv_quote": '"'}

_FIRST_PART_HEADER: dict[str, tuple[dict[str, Any], bool | None]] = {
    "amplab": ({**_PIPE_PLAIN, "csv_null_marker": ""}, False),
    "clickbench": ({**_PIPE_PLAIN, "csv_null_marker": "__NULL__", "csv_quote": '"'}, False),
    "coffeeshop": ({"csv_delimiter": ",", "csv_quote": '"'}, False),
    "joinorder_synthetic": ({"csv_delimiter": ",", "csv_null_marker": "", "csv_quote": '"'}, None),
    "vector_search": (_PIPE_PLAIN, True),
    "tsbs_devops": (
        {"csv_delimiter": ",", "csv_null_marker": None, "csv_normalize_booleans": False, "csv_quote": '"'},
        True,
    ),
    "nyctaxi": (_COMMA_NULL_EMPTY, True),
    "flightdata": (_COMMA_NULL_EMPTY, True),
}


def declared_value_dialect(benchmark: str) -> dict[str, Any]:
    name = benchmark.strip().lower()
    if name == "datavault":
        return DATAVAULT_VALUE_DIALECT
    dialect = _FIRST_PART_HEADER.get("joinorder_synthetic" if name == "joinorder" else name)
    return dialect[0] if dialect else {}


def native_entry_metadata(benchmark: str, part: int) -> dict[str, Any] | None:
    if part < 1:
        raise ValueError(f"part must be 1-based, got {part}")
    dialect = _FIRST_PART_HEADER.get(benchmark.strip().lower())
    if dialect is None:
        return None
    metadata, header = dialect
    metadata = dict(metadata)
    if header is not None:
        metadata["csv_has_header"] = header and part == 1
    return metadata
