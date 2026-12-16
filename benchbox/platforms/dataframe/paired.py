from __future__ import annotations

import sys
from collections.abc import Callable, Collection
from typing import Any

from benchbox.core.query_catalog_base import QuerySkippedError
from benchbox.core.read_primitives import pairs as pairs_module
from benchbox.core.read_primitives.simplification import Probe
from benchbox.core.read_primitives.simplification_frames import _make_impls

SUPPORTED_ENGINES = frozenset({"pandas", "polars"})


class PairedDiagnosticsError(RuntimeError):
    pass


class FramePairSource:
    def __init__(self, adapter: Any, ctx: Any, engine: str, benchmark: Any = None) -> None:
        self.frame_impl = getattr(benchmark, "pair_frame_impl", None)
        self.adapter = adapter
        self.ctx = ctx
        self.engine = engine
        module = sys.modules[engine]
        self.settings: dict[str, Any] = {
            "engine": engine,
            "version": str(module.__version__),
            "backend": f"{engine} dataframe adapter",
            "storage": "tables loaded by the run",
            "cache": "warm; no cache flush",
            "plan_metrics": "unknown: native plan metrics are not collected for dataframe engines",
        }
        if engine == "polars":
            self.settings["threads"] = module.thread_pool_size()

    def _scalar(self, impl: Callable[[Any], Any]) -> pairs_module.Scalar:
        result = impl(self.ctx)
        result = getattr(result, "native", result)
        if hasattr(result, "collect"):
            result = self.adapter.collect(result)
        row = self.adapter._get_first_row(result)
        if row is None:
            raise PairedDiagnosticsError("paired probe returned no rows")
        value = row[0]
        return value.item() if hasattr(value, "item") else value

    def prepare(self, probe: Probe) -> tuple[Callable[[], pairs_module.Scalar], str]:
        try:
            if self.frame_impl and probe.statement:
                impl = self.frame_impl(probe, self.adapter.family)
            else:
                expression_impl, pandas_impl = _make_impls(probe)
                impl = expression_impl if self.adapter.family == "expression" else pandas_impl
        except NotImplementedError as exc:
            raise QuerySkippedError(str(exc)) from exc
        return lambda: self._scalar(impl), probe.predicate

    def plans(self, probe: Probe) -> tuple[object, object]:
        return None, None


def run_paired_diagnostics(
    adapter: Any,
    ctx: Any,
    benchmark_instance: Any | None,
    rounds: int,
    subset: Collection[str] | None,
) -> dict[str, Any]:
    engine = str(adapter.platform_name).lower()
    if engine not in SUPPORTED_ENGINES:
        raise PairedDiagnosticsError(
            f"Paired diagnostics support {', '.join(sorted(SUPPORTED_ENGINES))} dataframe platforms, not '{engine}'"
        )
    if getattr(benchmark_instance, "paired", False) is not True:
        raise PairedDiagnosticsError("paired=true was requested but the benchmark instance does not enable paired mode")
    probes = tuple(pairs_module.select_pairs(benchmark_instance, None if subset is None else sorted(subset)))
    return pairs_module.run_pairs(
        FramePairSource(adapter, ctx, engine, benchmark_instance),
        engine,
        None,
        rounds,
        probes,
        control=benchmark_instance.pair_control,
    )
