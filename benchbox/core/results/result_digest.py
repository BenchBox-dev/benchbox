# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import math
import os
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, Iterable, Sequence

EMIT_RESULT_DIGEST_ENV = "BENCHBOX_EMIT_RESULT_DIGEST"
EXACT_RESULT_DIGEST_VERSION = "v2"
LEGACY_RESULT_DIGEST_VERSION = "legacy"

RESULT_DIGEST_FIELD = "digest"

_DIGEST_FLOAT_SIGFIGS = 6
_NEAR_ZERO_ABS = 1e-12


def _emission_setting() -> str:
    return os.environ.get(EMIT_RESULT_DIGEST_ENV, "").strip().lower()


def result_digest_enabled() -> bool:
    return _emission_setting() in {"1", "true", "yes", "on", LEGACY_RESULT_DIGEST_VERSION}


def _normalize_cell(value: Any, sigfigs: int, *, legacy: bool) -> Any:
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return value
        return _format_real(value, sigfigs)
    if isinstance(value, Decimal) and value.is_finite():
        if legacy:
            return _format_real(float(value), sigfigs)
        if value.is_zero():
            return Decimal(0)
        sign, digits, exponent = value.as_tuple()
        assert isinstance(exponent, int)
        end = len(digits)
        while digits[end - 1] == 0:
            end -= 1
        if end != len(digits):
            return Decimal((sign, digits[:end], exponent + len(digits) - end))
    return value


def _format_real(value: float, sigfigs: int) -> str:
    if abs(value) < _NEAR_ZERO_ABS:
        return "0e0"
    decimal_value = Decimal(value)
    most_significant_exp = decimal_value.adjusted()
    quantum = Decimal(1).scaleb(most_significant_exp - (sigfigs - 1))
    rounded = decimal_value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    sign, digits, exponent = rounded.as_tuple()
    return f"{'-' if sign else ''}{''.join(map(str, digits))}e{exponent}"


def normalize_rows_for_digest(
    rows: Iterable[Sequence[Any]],
    sigfigs: int = _DIGEST_FLOAT_SIGFIGS,
    *,
    version: str = EXACT_RESULT_DIGEST_VERSION,
) -> list[tuple[Any, ...]]:
    if version not in (EXACT_RESULT_DIGEST_VERSION, LEGACY_RESULT_DIGEST_VERSION):
        raise ValueError(f"Unsupported result digest version: {version!r}")
    legacy = version == LEGACY_RESULT_DIGEST_VERSION
    return [tuple(_normalize_cell(cell, sigfigs, legacy=legacy) for cell in row) for row in rows]


def compute_result_digest(
    rows: Iterable[Sequence[Any]], sigfigs: int = _DIGEST_FLOAT_SIGFIGS, *, version: str = EXACT_RESULT_DIGEST_VERSION
) -> str:
    from benchbox.core.tpchavoc.validation import calculate_checksum

    normalized = normalize_rows_for_digest(rows, sigfigs, version=version)
    if version == LEGACY_RESULT_DIGEST_VERSION:
        return calculate_checksum(normalized)
    with localcontext(capitals=1):
        digest = calculate_checksum(normalized)
    return f"{version}:md5:{digest}"


def compute_emitted_result_digest(rows: Iterable[Sequence[Any]]) -> str:
    if _emission_setting() == LEGACY_RESULT_DIGEST_VERSION:
        return compute_result_digest(rows, version=LEGACY_RESULT_DIGEST_VERSION)
    return compute_result_digest(rows)


def digests_match(expected_digest: str | None, actual_digest: str | None) -> bool:
    if expected_digest is None or actual_digest is None:
        return False
    return expected_digest == actual_digest
