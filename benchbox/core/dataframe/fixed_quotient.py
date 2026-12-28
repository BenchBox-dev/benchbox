from __future__ import annotations

from decimal import Decimal
from math import gcd
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pyarrow as pa

_SCALE = 23


def _check_terminating_scale(numerator: Decimal, denominator: Decimal) -> None:
    units = abs(int(denominator.scaleb(2)))
    reduced = units // gcd(int(numerator.scaleb(2)), units)
    twos = (reduced & -reduced).bit_length() - 1
    reduced >>= twos
    fives = 0
    while reduced % 5 == 0:
        reduced //= 5
        fives += 1
    if reduced == 1 and max(twos, fives) > _SCALE:
        raise OverflowError(f"Terminating quotient exceeds {_SCALE} fractional places")


def fixed_quotient_type() -> pa.Decimal128Type:
    import pyarrow as pa

    return pa.decimal128(38, _SCALE)


def divide_fixed(numerator: Any, denominator: Any) -> Any:
    import pyarrow as pa
    import pyarrow.compute as pc

    if any(
        not (pa.types.is_decimal(column.type) or pa.types.is_integer(column.type))
        for column in (numerator, denominator)
    ):
        raise TypeError("Fixed quotient requires exact decimal or integer operands")
    operand = pa.decimal256(15, 2)
    left = pc.cast(numerator, operand)
    right = pc.cast(denominator, operand)
    suspect = pc.greater_equal(pc.abs(right), Decimal(2 ** (_SCALE + 1)).scaleb(-2))
    for a, b in zip(pc.filter(left, suspect), pc.filter(right, suspect), strict=True):
        if a.is_valid:
            _check_terminating_scale(a.as_py(), b.as_py())
    nonzero = pc.if_else(pc.equal(right, Decimal(0)), None, right)
    wide_divisor = pc.cast(nonzero, pa.decimal256(_SCALE, 2))
    return pc.cast(
        pc.divide(left, wide_divisor), options=pc.CastOptions(fixed_quotient_type(), allow_decimal_truncate=True)
    )


def spark_divide_fixed(numerator: Any, denominator: Any) -> Any:
    from pyspark.sql import functions

    F = functions

    left, right = (column.cast("decimal(15,2)") for column in (numerator, denominator))
    invalid = (numerator.isNotNull() & (left.isNull() | (left != numerator))) | (
        denominator.isNotNull() & (right.isNull() | (right != denominator))
    )
    signed_a, signed_b = ((column * 100).cast("long") for column in (left, right))
    a, raw_b = F.abs(signed_a), F.abs(signed_b)
    b = F.when(raw_b != 0, raw_b)
    low_bit = b.bitwiseAND(-b)
    odd = (b.cast("decimal(15,0)") / low_bit.cast("decimal(15,0)")).cast("long")
    excess_twos = (low_bit.cast("decimal(15,0)") / F.lit(2**_SCALE).cast("decimal(15,0)")).cast("long")
    odd_remainder = (a % odd).cast("decimal(15,0)") * (F.lit(5**21) % odd).cast("decimal(15,0)")
    excess = (odd_remainder % odd == 0) & (a % F.when(excess_twos > 1, excess_twos) != 0)

    def digits(value: Any, remainder: Any) -> Any:
        return ((value.cast("decimal(24,0)") - remainder) / b.cast("decimal(15,0)")).cast("long")

    initial = a % b
    whole = digits(a, initial)

    def append_digits(state: Any, width: Any) -> Any:
        factor = F.when(width == 8, F.lit(10**8)).otherwise(F.lit(10**7))
        scaled = state["remainder"].cast("decimal(15,0)") * factor.cast("decimal(9,0)")
        remainder = scaled % b
        part = F.when(width == 8, F.lpad(digits(scaled, remainder).cast("string"), 8, "0")).otherwise(
            F.lpad(digits(scaled, remainder).cast("string"), 7, "0")
        )
        return F.struct(remainder.cast("long").alias("remainder"), F.concat(state["fraction"], part).alias("fraction"))

    state = F.struct(initial.alias("remainder"), F.lit("").alias("fraction"))
    fraction = F.aggregate(F.array(F.lit(8), F.lit(8), F.lit(7)), state, append_digits)["fraction"]
    sign = F.when((signed_a < 0) != (signed_b < 0), "-").otherwise("")
    value = F.concat(sign, whole.cast("string"), F.lit("."), fraction).cast(f"decimal(38,{_SCALE})")
    return F.when(
        invalid | excess, F.raise_error(f"Fixed quotient exceeds DECIMAL(15,2) operands or {_SCALE} fractional places")
    ).otherwise(value)
