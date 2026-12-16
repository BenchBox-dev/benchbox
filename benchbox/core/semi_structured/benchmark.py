from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from benchbox.base import BaseBenchmark
from benchbox.core.benchmark_registry import validate_scale_factor
from benchbox.core.constants import (
    GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
    GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
)
from benchbox.core.hooks.benchmark_hooks import BenchmarkHookRegistry, BenchmarkOptionSpec, parse_bool, parse_int
from benchbox.core.semi_structured.events import EventSpec
from benchbox.utils.datagen_manifest import DataGenerationManifest, get_table_files

if TYPE_CHECKING:
    from benchbox.core.results.models import BenchmarkResults
    from benchbox.core.semi_structured.documents import DocumentSuiteResult

LAYOUTS = ("unshredded", "envelope", "deep", "mixed", "json", "struct")
CODECS = ("zstd", "snappy", "uncompressed")


class SemiStructuredBenchmark(BaseBenchmark):
    _source_dialect = "duckdb"
    _native_source_passthrough = True

    _name = "Semi-Structured"

    def __init__(
        self,
        scale_factor: float = 0.01,
        output_dir: str | Path | None = None,
        *,
        seed: int = 42,
        profile: str = "events",
        layout: str = "envelope",
        codec: str = "zstd",
        row_group_size: int = 65536,
        clustered: bool = False,
        sparsity: float = 0.1,
        drift: float = 0.01,
        depth: int = 4,
        vocabulary: int = 100,
        kinds: int = 10,
        evolution: bool = False,
        selectivity: float = 0.01,
        force_regenerate: bool = False,
        **kwargs: Any,
    ) -> None:
        validate_scale_factor("semi_structured", scale_factor)
        super().__init__(scale_factor, output_dir, **kwargs)
        if layout not in LAYOUTS or codec not in CODECS or row_group_size < 2048:
            raise ValueError("Invalid Parquet layout, codec or row group size (minimum 2048)")
        self.spec = EventSpec(
            rows=round(1_000_000 * scale_factor),
            seed=seed,
            profile=profile,
            sparsity=sparsity,
            drift=drift,
            depth=depth,
            vocabulary=vocabulary,
            kinds=kinds,
            evolution=evolution,
            selectivity=selectivity,
        )
        self.layout = layout
        self.codec = codec
        self.row_group_size = row_group_size
        self.clustered = clustered
        self.force_regenerate = force_regenerate
        self._explicit_force = force_regenerate
        self._receipt: dict[str, Any] = {}
        self._validated: set[str] = set()
        self.run_evidence: dict[str, Any] = {}
        identity = json.dumps([asdict(self.spec), layout, codec, row_group_size, clustered], sort_keys=True)
        self._dataset_id = hashlib.sha256(identity.encode()).hexdigest()

    @property
    def _directory(self) -> Path:
        if not isinstance(self.output_dir, Path):
            raise ValueError("Semi-Structured writes verified local files; use a local output directory")
        return self.output_dir / self._dataset_id

    def generate_data(self) -> list[Path]:
        from benchbox.core.semi_structured.layouts import generate, verify

        receipt: dict[str, Any] | None = None
        if not self._explicit_force:
            with suppress(ValueError):
                receipt = verify(
                    self._directory, self.spec, self.layout, self.codec, self.row_group_size, self.clustered
                )
        self._receipt = receipt or generate(
            self._directory,
            self.spec,
            self.layout,
            self.codec,
            self.row_group_size,
            self.clustered,
            force=self.force_regenerate,
        )
        files = [self._directory / name for name in self._receipt["files"]]
        self.tables = {"events": files}
        manifest = DataGenerationManifest(
            output_dir=self.output_dir,
            benchmark="semi_structured",
            scale_factor=self.scale_factor,
            seed=self.spec.seed,
            formats=["parquet"],
            parquet_writer=str(self._receipt["writer"]),
            parquet_row_group_size=self.row_group_size,
            extra_metadata={"semi_structured_identity": self._dataset_id},
        )
        for path, rows, digest in zip(files, self._receipt["file_rows"], self._receipt["sha256"], strict=True):
            manifest.add_entry("events", path, row_count=rows, checksum=digest, format="parquet")
        manifest.write()
        return files

    def verified_files(self) -> list[Path]:
        from benchbox.core.semi_structured.layouts import verify

        self._receipt = verify(self._directory, self.spec, self.layout, self.codec, self.row_group_size, self.clustered)
        self._validated.clear()
        self.run_evidence = {}
        return [self._directory / name for name in self._receipt["files"]]

    def manifest_matches_datagen_identity(self, manifest: dict[str, Any]) -> bool:
        if manifest.get("semi_structured_identity") != self._dataset_id or set(manifest["tables"]) != {"events"}:
            return False
        entries = get_table_files(manifest, "events", "parquet")
        return [self.output_dir / entry["path"] for entry in entries] == self.verified_files()

    def get_schema(self, dialect: str = "duckdb") -> dict[str, dict[str, Any]]:
        from benchbox.core.semi_structured.layouts import schema_type

        if dialect.lower() != "duckdb":
            raise ValueError("Use a qualified external reader or document adapter for this dialect")
        columns = [
            {"name": "event_id", "type": "BIGINT"},
            {"name": "data", "type": schema_type(self.layout, self.spec.depth)},
        ]
        return {"events": {"name": "events", "columns": columns}}

    def get_create_tables_sql(self, dialect: str = "duckdb", tuning_config: Any = None) -> str:
        columns = self.get_schema(dialect)["events"]["columns"]
        return "CREATE TABLE events (" + ", ".join(f"{c['name']} {c['type']}" for c in columns) + ");"

    def get_queries(self, dialect: str | None = None, platform_version: str | None = None) -> dict[str, str]:
        from benchbox.core.semi_structured.queries import queries

        if dialect and dialect.lower() != "duckdb":
            return {}
        return queries(self.layout, self.spec.profile, platform_version=platform_version or self._receipt.get("writer"))

    def get_query(
        self, query_id: int | str, *, params: dict[str, Any] | None = None, dialect: str | None = None
    ) -> str:
        if params is not None:
            raise ValueError("Semi-Structured queries have no run-time parameters")
        key = f"SS{int(query_id):02d}" if str(query_id).isdigit() else str(query_id).upper()
        return self.get_queries(dialect)[key]

    def validate_query_result(self, query_id: str, rows: Sequence[Any]) -> None:
        from benchbox.core.semi_structured.answers import validate

        expected = self._receipt["answers"][query_id]
        if not validate(query_id, rows, expected):
            raise ValueError(f"{query_id}: result differs from the independent event oracle")
        self._validated.add(query_id)

    def storage_evidence(self, mode: str, threads: int) -> dict[str, Any]:
        evidence = {
            **asdict(self.spec),
            **{
                key: self._receipt[key]
                for key in ("sha256", "logical_sha256", "writer", "row_groups", "promoted_paths")
            },
            "layout": self.layout,
            "table_mode": mode,
            "row_count": self.spec.rows,
            "threads": threads,
            "codec": self.codec,
            "row_group_size": self.row_group_size,
            "clustered": self.clustered,
            "source_bytes": self._receipt["bytes"],
            "unsupported_queries": ["SS15", "SS16", "SS17"] if self.layout == "struct" else [],
        }
        if mode == "external":
            evidence["storage_bytes"] = self._receipt["bytes"]
        return evidence

    def _attach_performance_snapshot(self, result: BenchmarkResults, performance: Any, **kwargs: Any) -> None:
        super()._attach_performance_snapshot(result, performance, **kwargs)
        if self.run_evidence:
            result.execution_metadata["semi_structured"] = {
                **self.run_evidence,
                "validated_queries": sorted(self._validated),
            }

    def run_writes(self) -> dict[str, dict[str, Any]]:
        from benchbox.core.semi_structured.writes import run_writes

        return run_writes(self._directory, self.spec, self.codec, self.row_group_size)

    def read_external(
        self,
        engine: str,
        query_ids: Sequence[str] | None = None,
        *,
        threads: int = 1,
        iterations: int = GENERIC_POWER_DEFAULT_MEASUREMENT_ITERATIONS,
        warmup_iterations: int = GENERIC_POWER_DEFAULT_WARMUP_ITERATIONS,
    ) -> BenchmarkResults:
        from benchbox.core.results.platform_timing import rows_result_bytes
        from benchbox.core.results.result_digest import compute_result_digest, result_digest_enabled
        from benchbox.core.results.timer_scope import TIMING_METHOD_QUERY_ONLY, effective_timing_method
        from benchbox.core.semi_structured.engines import engine_version, query_gaps, read_external
        from benchbox.core.semi_structured.queries import external_queries

        if self.layout in {"json", "struct"}:
            raise ValueError("This reader requires a physical Parquet VARIANT")
        if query_ids is not None and not query_ids:
            raise ValueError("Select at least one external query")
        if iterations < 1 or warmup_iterations < 0:
            raise ValueError("Use at least one measured iteration and no negative warm-up count")
        files = self.verified_files()
        gaps = query_gaps(engine, len(files))
        query_ids = list(query_ids) if query_ids is not None else [key for key in external_queries() if key not in gaps]
        if not query_ids:
            raise ValueError(f"{engine} cannot run any query on this layout: {next(iter(gaps.values()))}")
        timings: dict[str, list[float]] = {}
        evidence: dict[tuple[int, str], dict[str, Any]] = {}
        digests = result_digest_enabled()

        def record(query_id: str, round_index: int, rows: list[tuple]) -> None:
            self.validate_query_result(query_id, rows)
            entry: dict[str, Any] = {"rows_returned": len(rows), "result_bytes": rows_result_bytes(rows)}
            if digests:
                entry["result_digest"] = compute_result_digest(rows)
            evidence[round_index, query_id] = entry

        read_external(
            engine,
            files,
            query_ids,
            threads,
            expected_rows=self.spec.rows,
            rounds=warmup_iterations + iterations,
            timings=timings,
            on_rows=record,
        )
        version = engine_version(engine)
        results = []
        for index in range(warmup_iterations + iterations):
            iteration = max(index - warmup_iterations + 1, 0)
            results.extend(
                {
                    "query_id": query_id,
                    "status": "SUCCESS",
                    "execution_time_seconds": timings[query_id][index],
                    "fetch_mode": "rows",
                    "iteration": iteration,
                    "stream_id": iteration,
                    "test_type": "power",
                    "run_type": "measurement" if iteration else "warmup",
                    "request_count": 1,
                    **evidence[index, query_id],
                }
                for query_id in query_ids
            )
        self.run_evidence = self.storage_evidence("external", threads)
        self.run_evidence.update(
            engine_version=version,
            cache_policy="post-load-count",
            column_type="VARIANT",
            unsupported_queries=sorted(gaps),
        )
        result = self.create_enhanced_benchmark_result(
            platform=engine,
            query_results=results,
            execution_metadata={"benchmark_id": "semi_structured"},
            test_execution_type="power",
            platform_info={"platform_version": version},
            table_statistics={"events": self.spec.rows},
            validation_status="PASSED",
        )
        result.timing_method = effective_timing_method(TIMING_METHOD_QUERY_ONLY, result.query_results)
        return result

    def run_documents(
        self,
        adapter: Any,
        connection: Any,
        *,
        enabled: bool = False,
        table: str = "semi_structured_events",
        table_format: str | None = None,
    ) -> DocumentSuiteResult:
        from benchbox.core.semi_structured.documents import DocumentCapabilityError, run_document_suite
        from benchbox.core.semi_structured.events import events
        from benchbox.core.semi_structured.layouts import event_line

        if not enabled:
            raise DocumentCapabilityError("Native document execution requires enabled=True")
        self.verified_files()
        with TemporaryDirectory(dir=self._directory) as stage:
            source = Path(stage) / "events.ndjson"
            digest = hashlib.sha256()
            with source.open("w", encoding="utf-8") as output:
                for event in events(self.spec):
                    digest.update(event_line(event).encode())
                    output.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
            if digest.hexdigest() != self._receipt["logical_sha256"]:
                raise ValueError("Staged event identity differs from the original logical dataset")
            result = run_document_suite(
                adapter, connection, source, enabled=True, table=table, table_format=table_format
            )
        if result.row_count != self.spec.rows:
            raise ValueError("Staged event count does not match the generated events")
        for key in ("SS01", "SS02", "SS03"):
            self.validate_query_result(key, result.rows[key])
        return result


BenchmarkHookRegistry.register_option_specs(
    "semi_structured",
    BenchmarkOptionSpec("seed", parse_int, 42, "Event generator seed"),
    BenchmarkOptionSpec("layout", default="envelope", choices=LAYOUTS, help="Parquet representation"),
    BenchmarkOptionSpec("profile", default="events", help="Event domain and additional query"),
    BenchmarkOptionSpec("codec", default="zstd", choices=CODECS, help="Parquet compression"),
    BenchmarkOptionSpec("row_group_size", parse_int, 65536, "Requested rows per Parquet group"),
    BenchmarkOptionSpec("clustered", parse_bool, False, "Sort files by predicate bucket"),
    BenchmarkOptionSpec("sparsity", float, 0.1, "Fraction of events containing text"),
    BenchmarkOptionSpec("drift", float, 0.01, "Fraction of nonnumeric amounts"),
    BenchmarkOptionSpec("depth", parse_int, 4, "Nested object depth"),
    BenchmarkOptionSpec("vocabulary", parse_int, 100, "Dynamic attribute key count"),
    BenchmarkOptionSpec("kinds", parse_int, 10, "Event type count"),
    BenchmarkOptionSpec("evolution", parse_bool, False, "Introduce new fields in the second half"),
    BenchmarkOptionSpec("selectivity", float, 0.01, "Fraction matching the paired filters"),
    benchmark_class=SemiStructuredBenchmark,
)
