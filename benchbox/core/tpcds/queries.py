# Copyright 2026 Joe Harris / BenchBox Project

# TPC Benchmark™ DS (TPC-DS) - Copyright © Transaction Processing Performance Council
# This implementation is based on the TPC-DS specification.

# Licensed under the MIT License. See LICENSE file in the project root for details.

import logging
from typing import Any, Optional, Union

from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.query_generation import QueryGeneratorHost

from .c_tools import DSQGenBinary, TPCDSError

_log = logging.getLogger(__name__)


def tpcds_query_target(adapter: Any) -> str:
    return getattr(type(adapter), "tpcds_query_target", None) or adapter.get_target_dialect()


def exact_arithmetic_rewrites(target: str, resolved: str, query_id: int | None) -> list[tuple[str, dict[str, Any]]]:
    if query_id == 49 and target == "datafusion":
        return [("datafusion_refund_ranks", {})]
    if query_id in {4, 66} and (target == "cedardb" or resolved == "clickhouse"):
        return [("exact_sales_totals", {})]
    return []


class TPCDSQueryManager(QueryGeneratorHost):
    def _build_query_generator(self, native: bool) -> Any:
        if native:
            from benchbox.core.tpcds.native_dsqgen import NativeDSQGen

            return NativeDSQGen()
        return DSQGenBinary()

    @property
    def dsqgen(self) -> Any:
        try:
            return self.selected_query_generator()
        except DatagenBackendError:
            raise
        except Exception as exc:
            message = (
                "TPC-DS query templates and dsqgen binary are not available. "
                "Install the TPC-DS toolkit or point BenchBox at compiled binaries."
                f" Details: {exc}"
            )
            raise RuntimeError(message) from exc

    @dsqgen.setter
    def dsqgen(self, generator: Any) -> None:
        self.__dict__["_query_generator_cache"] = (self.uses_native_datagen, generator)

    @property
    def available(self) -> bool:
        try:
            return self.dsqgen is not None
        except RuntimeError:
            return False

    def get_query(
        self,
        query_id: int,
        *,
        seed: Optional[int] = None,
        scale_factor: float = 1.0,
        stream_id: Optional[int] = None,
        dialect: str = "netezza",
        variant: Optional[str] = None,
    ) -> str:
        if not isinstance(query_id, int):
            raise TypeError(f"query_id must be an integer, got {type(query_id).__name__}")
        if not (1 <= query_id <= 99):
            raise ValueError(f"Query ID must be 1-99, got {query_id}")

        if variant is not None and not isinstance(variant, str):
            raise TypeError(f"variant must be a string or None, got {type(variant).__name__}")
        if variant not in (None, "a", "b", "c", "d"):
            raise ValueError(f"Unknown query variant: {variant!r}")

        if scale_factor is not None:
            if not isinstance(scale_factor, (int, float)):
                raise TypeError(f"scale_factor must be a number, got {type(scale_factor).__name__}")
            if scale_factor <= 0:
                raise ValueError(f"scale_factor must be positive, got {scale_factor}")

        if seed is not None and not isinstance(seed, int):
            raise TypeError(f"seed must be an integer, got {type(seed).__name__}")

        if stream_id is not None and not isinstance(stream_id, int):
            raise TypeError(f"stream_id must be an integer, got {type(stream_id).__name__}")

        query_ref: Union[int, str] = f"{query_id}{variant}" if variant else query_id
        return self.dsqgen.generate(
            query_ref,
            seed=seed,
            scale_factor=scale_factor,
            stream_id=stream_id,
            dialect=dialect,
        )

    def get_all_queries(self, **kwargs: Union[int, float, str]) -> dict[int, str]:
        queries = {}
        failed_ids: list[int] = []

        for query_id in range(1, 100):
            try:
                queries[query_id] = self.get_query(query_id, **kwargs)
            except (TPCDSError, ValueError) as exc:
                failed_ids.append(query_id)
                _log.warning("dsqgen failed for query %d: %s", query_id, exc)
                continue

        if not queries:
            raise RuntimeError(
                f"dsqgen failed for all {len(failed_ids)} TPC-DS queries - "
                "check that the dsqgen binary is available and functional. "
                f"First failed query ID: {failed_ids[0] if failed_ids else 'unknown'}"
            )

        return queries

    def get_query_variations(self, query_id: int) -> list[str]:
        return self.dsqgen.get_query_variations(query_id)

    def validate_query_id(self, query_id: Union[int, str]) -> bool:
        return self.dsqgen.validate_query_id(query_id)

    def generate_with_parameters(
        self,
        query_id: int,
        parameters: dict[str, Union[str, int, float]],
        *,
        scale_factor: float = 1.0,
        dialect: str = "netezza",
    ) -> str:
        return self.dsqgen.generate_with_parameters(query_id, parameters, scale_factor=scale_factor, dialect=dialect)
