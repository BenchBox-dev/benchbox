from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any

from benchbox.core.benchmark_registry import get_benchmark_id_for_class_name
from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.tuning.hnsw_settings import HNSW_SETTINGS_MECHANISM


class VectorSearchExecutionMixin:
    _vector_probe: Any = None

    def _resolve_vector_probe(self, query_id: str, query: str) -> Any:
        probe = self._vector_probe if query_id == "Q5" else None
        if callable(probe):
            try:
                probe = self._vector_probe = probe()
            except QuerySkippedError as exc:
                probe = self._vector_probe = exc
        if isinstance(probe, QuerySkippedError):
            return {
                "query_id": query_id,
                "status": "SKIPPED",
                "execution_time_seconds": 0.0,
                "rows_returned": 0,
                "error": str(probe),
            }
        if probe is not None and probe.sql != query:
            raise ValueError("Q5 SQL differs from the verified HNSW plan")
        return probe

    def _hnsw_tuning(self) -> Any:
        from benchbox.core.vector_search.ann import HnswTuning

        config = self.get_effective_tuning_configuration() if self.tuning_enabled else None
        settings = config.platform_optimizations.hnsw_settings if config else {}
        return HnswTuning(
            settings,
            lambda statement, phase: self._applied_tuning_ledger.record(
                statement, phase, mechanism=HNSW_SETTINGS_MECHANISM, table="benchbox_vector_ann"
            ),
        )

    def _record_unused_hnsw_settings(self, settings: Mapping[str, int], probe: Any) -> None:
        reason = str(probe) if isinstance(probe, QuerySkippedError) else "Vector Search Q5 did not run"
        for name in settings:
            self.logger.warning(f"HNSW setting {name} was not used: {reason}")
            self._applied_tuning_ledger.record_dropped(f"hnsw_settings:{name}", reason)

    def _execute_queries_by_type(self, benchmark: Any, connection: Any, run_config: dict) -> list[dict[str, Any]]:
        if self.is_dry_run or get_benchmark_id_for_class_name(type(benchmark).__name__) != "vector_search":
            return super()._execute_queries_by_type(benchmark, connection, run_config)
        from benchbox.core.vector_search import ann

        impl = getattr(benchmark, "_impl", benchmark)
        impl.ann_metrics = None
        tuning = self._hnsw_tuning()
        with ExitStack() as stack:

            def prepare() -> ann.AnnProbe:
                if self.get_target_dialect() == "postgres":
                    from benchbox.core.vector_search.pgvector import prepare_pgvector

                    candidate = benchmark.get_query("Q5", dialect="postgres")
                    exact = benchmark.get_query("Q1", dialect="postgres")
                    probe = stack.enter_context(prepare_pgvector(connection, candidate, exact, tuning))
                    connection.commit()
                    return probe
                return stack.enter_context(
                    ann.prepare_ann(connection, benchmark.get_query("Q5"), benchmark.get_query("Q1"), tuning)
                )

            self._vector_probe = prepare
            try:
                results = super()._execute_queries_by_type(benchmark, connection, run_config)
                probe = self._vector_probe
            finally:
                self._vector_probe = None
            if not isinstance(probe, ann.AnnProbe):
                self._record_unused_hnsw_settings(tuning.settings, probe)
            measured = [
                row
                for row in results
                if row["query_id"] == "Q5" and row.get("run_type") != "warmup" and row["status"] == "SUCCESS"
            ]
            if measured and isinstance(probe, ann.AnnProbe):
                try:
                    impl.ann_metrics = ann.ann_metrics([row["execution_time_seconds"] for row in measured], probe)
                except Exception as exc:
                    for row in measured:
                        row.update(status="FAILED", error=f"Q5 recall scoring failed: {exc}")
        return results
