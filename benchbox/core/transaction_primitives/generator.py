# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

from benchbox.core.primitives.generator_base import PrimitivesDataGeneratorBase


class TransactionPrimitivesDataGenerator(PrimitivesDataGeneratorBase):
    _benchmark_name = "transaction_primitives"
    _display_name = "Transaction Primitives"
    _auxiliary_dir = "transaction_primitives_auxiliary"
    _logger_name = "benchbox.core.transaction_primitives.generator"


__all__ = ["TransactionPrimitivesDataGenerator"]
