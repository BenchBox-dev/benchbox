from __future__ import annotations

import threading
from typing import Any

from benchbox.utils.datagen_backend import NATIVE_BACKEND_NAME
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_QUERY_GENERATION, current_entries
from benchbox.utils.native_datagen import DatagenBackendBinding

QUERY_GENERATOR_KEY = "query_generator"


class NativeQueryProvenance:
    def __init__(self, version: str, benchmark: str) -> None:
        self.version = version
        self.entries = current_entries(benchmark, PURPOSE_QUERY_GENERATION)
        self._used = False
        self._wrapped: dict[tuple[str, float, int | None, int | None], None] = {}
        self._lock = threading.Lock()

    @property
    def used(self) -> bool:
        with self._lock:
            return self._used

    def record_draw(self) -> None:
        with self._lock:
            self._used = True

    def record_wrapped(self, query: str, scale_factor: float, seed: int | None, stream: int | None) -> None:
        with self._lock:
            self._used = True
            self._wrapped[(query, float(scale_factor), seed, stream)] = None

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            wrapped = [
                {"query": query, "scale_factor": scale_factor, "seed": seed, "stream": stream}
                for query, scale_factor, seed, stream in sorted(
                    self._wrapped, key=lambda key: (key[0], key[1], key[2] is None, key[2] or 0, key[3] or 0)
                )
            ]
        return {
            "backend": "native",
            "name": NATIVE_BACKEND_NAME,
            "version": self.version,
            ENTRIES_FIELD: {PURPOSE_QUERY_GENERATION: self.entries},
            "wrapped_queries": wrapped,
        }


class QueryGeneratorHost(DatagenBackendBinding):
    def _build_query_generator(self, native: bool) -> Any:
        raise NotImplementedError

    def selected_query_generator(self) -> Any:
        native = self.uses_native_datagen
        cached = self.__dict__.get("_query_generator_cache")
        if cached is not None and cached[0] == native:
            return cached[1]
        lock = self.__dict__.setdefault("_query_generator_lock", threading.Lock())
        with lock:
            cached = self.__dict__.get("_query_generator_cache")
            if cached is None or cached[0] != native:
                cached = (native, self._build_query_generator(native))
                self.__dict__["_query_generator_cache"] = cached
            return cached[1]

    def query_generator_provenance(self) -> dict[str, Any] | None:
        if not self.uses_native_datagen:
            return None
        cached = self.__dict__.get("_query_generator_cache")
        if cached is None or not cached[0]:
            return None
        provenance = getattr(cached[1], "provenance", None)
        if provenance is None or not getattr(provenance, "used", True):
            return None
        return provenance.as_dict()


def resolve_query_manager(benchmark: Any) -> Any | None:
    for holder in (benchmark, benchmark.__dict__.get("_impl")):
        manager = getattr(holder, "query_manager", None) if holder is not None else None
        if isinstance(manager, QueryGeneratorHost):
            return manager
    return None


def resolve_native_query_generator(benchmark: Any) -> Any | None:
    manager = resolve_query_manager(benchmark)
    if manager is None or not manager.uses_native_datagen:
        return None
    return manager.selected_query_generator()


def resolve_query_generator_provenance(benchmark: Any) -> dict[str, Any] | None:
    manager = resolve_query_manager(benchmark)
    return None if manager is None else manager.query_generator_provenance()
