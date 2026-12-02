from __future__ import annotations

import gzip
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from benchbox.core.results.builder import BenchmarkInfoInput, ResultBuilder, RunConfigInput
from benchbox.core.results.platform_info import PlatformInfoInput
from benchbox.core.tpcds.queries import TPCDSQueryManager
from benchbox.core.tpch import parameter_extractor
from benchbox.core.tpch.queries import TPCHQueries, clean_qgen_sql
from benchbox.utils.datagen_backend import BoundDatagenBackend, DatagenBackendError
from benchbox.utils.native_datagen import bind_datagen_backend
from benchbox.utils.query_generation import (
    NativeQueryProvenance,
    resolve_native_query_generator,
    resolve_query_generator_provenance,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

REPO_ROOT = Path(__file__).resolve().parents[3]
CORPUS_DIR = REPO_ROOT / "tests" / "fixtures" / "tpc_query_corpus"
RAW_QGEN = "\n\nselect 1\nfrom t\nwhere x = 5;\nwhere rownum <= -1;\n"


class FakeLibrary(ModuleType):
    def __init__(self, tmp_path: Path, *, wrapped: bool = False) -> None:
        super().__init__("benchbox_datagen")
        self.__version__ = "9.9.9"
        self.calls: list[tuple[Any, ...]] = []
        self.wrapped = wrapped
        native = ModuleType("benchbox_datagen._native")
        native.__file__ = str(tmp_path / "_native.so")
        (tmp_path / "_native.so").write_bytes(b"native")
        self._native = native

    def generate_query(
        self,
        benchmark: str,
        query: str,
        template: str,
        distributions: Any,
        scale_factor: float,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        self.calls.append((benchmark, query, template, scale_factor, args, kwargs))
        if benchmark == "tpch":
            return RAW_QGEN, ["42", "BRAZIL"]
        return f"select {query};", {"YEAR.01": "2000"}, self.wrapped


@pytest.fixture
def library(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeLibrary:
    fake = FakeLibrary(tmp_path)
    monkeypatch.setitem(sys.modules, "benchbox_datagen", fake)
    monkeypatch.setitem(sys.modules, "benchbox_datagen._native", fake._native)
    return fake


def bound(manager: Any, backend: str) -> Any:
    benchmark = SimpleNamespace(__dict__={"query_manager": manager}, query_manager=manager)
    bind_datagen_backend(benchmark, backend, "9.9.9")
    return benchmark


def test_data_only_use_never_constructs_or_imports_a_query_generator(tmp_path: Path) -> None:
    probe = Path(__file__).with_name("native_query_generation_probe.py")
    result = subprocess.run(
        [sys.executable, str(probe), str(tmp_path)], capture_output=True, text=True, check=False, cwd=tmp_path
    )
    assert result.returncode == 0, result.stderr


def test_tpch_manager_defaults_to_the_c_tool_and_only_switches_when_native_is_bound(
    monkeypatch: pytest.MonkeyPatch, library: FakeLibrary
) -> None:
    legacy = SimpleNamespace(generate=lambda *args, **kwargs: "legacy text")
    monkeypatch.setattr("benchbox.core.tpch.queries.QGenBinary", lambda: legacy)
    manager = TPCHQueries()
    assert manager.qgen is legacy
    assert manager.query_generator_provenance() is None

    bound(manager, "native")
    assert manager.qgen is not legacy
    assert manager.get_query(5, seed=7) == clean_qgen_sql(RAW_QGEN)
    assert library.calls[-1][1] == "5"
    assert library.calls[-1][4] == (7,)
    assert library.calls[-1][5] == {"default_params": False}

    bound(manager, "legacy")
    assert manager.qgen is legacy


def test_tpch_native_without_a_seed_asks_for_the_default_parameters(library: FakeLibrary) -> None:
    manager = TPCHQueries()
    bound(manager, "native")
    manager.get_query(15)
    assert library.calls[-1][1] == "15a"
    assert library.calls[-1][4] == (None,)
    assert library.calls[-1][5] == {"default_params": True}


def test_native_selection_without_the_library_fails_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed: list[str] = []
    monkeypatch.setattr("benchbox.core.tpch.queries.QGenBinary", lambda: constructed.append("qgen"))
    monkeypatch.setattr("benchbox.core.tpcds.queries.DSQGenBinary", lambda: constructed.append("dsqgen"))
    monkeypatch.setitem(sys.modules, "benchbox_datagen", None)

    tpch, tpcds = TPCHQueries(), TPCDSQueryManager()
    bound(tpch, "native")
    bound(tpcds, "native")

    with pytest.raises(DatagenBackendError, match="benchbox-datagen"):
        tpch.get_query(1, seed=1)
    with pytest.raises(DatagenBackendError, match="benchbox-datagen"):
        tpcds.get_query(1, seed=1)
    assert constructed == []


def test_tpcds_native_draw_gives_text_and_parameters_from_one_library_call(library: FakeLibrary) -> None:
    manager = TPCDSQueryManager()
    bound(manager, "native")
    generator = manager.dsqgen
    draw = generator.draw("14a", seed=5, scale_factor=1.0)

    assert draw.sql == "select 14a;"
    assert draw.parameters.values == {"YEAR.01": "2000"}
    assert draw.parameters.variant is None
    assert len(library.calls) == 1
    assert library.calls[0][1] == "14a"
    assert library.calls[0][5]["parameters"] is None
    assert "define" in library.calls[0][2]


def test_tpcds_native_explicit_parameters_are_passed_as_ordered_pairs(library: FakeLibrary) -> None:
    manager = TPCDSQueryManager()
    bound(manager, "native")
    manager.generate_with_parameters(7, {"YEAR.01": 1999, "STATE.01": "TN"}, scale_factor=1.0)
    assert library.calls[-1][5]["parameters"] == [("YEAR.01", "1999"), ("STATE.01", "TN")]
    assert library.calls[-1][4][0] == 1
    with pytest.raises(ValueError, match="Parameter name"):
        manager.generate_with_parameters(7, {"YEAR": "1999"})


def test_tpcds_sub_scale_query_93_carries_the_reason_override_to_the_library(library: FakeLibrary) -> None:
    manager = TPCDSQueryManager()
    bound(manager, "native")
    manager.get_query(93, seed=1, scale_factor=0.5)
    manager.get_query(93, seed=1, scale_factor=1.0)
    sub_scale, full_scale = library.calls[-2][2], library.calls[-1][2]
    assert 'random(1, rowcount("reason"), uniform)' in sub_scale
    assert 'random(1, rowcount("reason"), uniform)' not in full_scale


def test_wrapped_draws_are_recorded_in_the_provenance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, library: FakeLibrary
) -> None:
    library.wrapped = True
    manager = TPCDSQueryManager()
    benchmark = bound(manager, "native")
    manager.get_query(46, seed=42, scale_factor=1.0)
    manager.get_query(46, seed=42, scale_factor=1.0)
    manager.dsqgen.generate_parameter_log(34, seed=1, scale_factor=10.0, stream_id=2)

    provenance = resolve_query_generator_provenance(benchmark)

    assert provenance == {
        "backend": "native",
        "name": "benchbox-datagen",
        "version": "9.9.9",
        "wrapped_queries": [
            {"query": "34", "scale_factor": 10.0, "seed": 1, "stream": 2},
            {"query": "46", "scale_factor": 1.0, "seed": 42, "stream": None},
        ],
    }


def test_legacy_runs_record_no_query_generator(library: FakeLibrary) -> None:
    manager = TPCDSQueryManager()
    benchmark = bound(manager, "legacy")
    assert resolve_query_generator_provenance(benchmark) is None
    assert resolve_native_query_generator(benchmark) is None
    assert library.calls == []


def test_result_builder_reports_the_query_generator_in_the_run_config() -> None:
    provenance = NativeQueryProvenance("1.2.3")
    provenance.record_wrapped("46", 1.0, 42, None)
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(
            name="tpcds", scale_factor=1.0, test_type="power", benchmark_id="tpcds", display_name="TPC-DS"
        ),
        platform=PlatformInfoInput(
            name="duckdb", platform_version="1", client_library_version="1", execution_mode="sql"
        ),
    )
    builder.set_run_config(RunConfigInput(seed=42))
    builder.set_query_generator_source(provenance.as_dict)

    run_config = builder._build_execution_metadata()["run_config"]

    assert run_config["query_generator"]["name"] == "benchbox-datagen"
    assert run_config["query_generator"]["version"] == "1.2.3"
    assert run_config["query_generator"]["wrapped_queries"][0]["query"] == "46"


def read_corpus_parameters(stem: str, count: int) -> list[dict[str, list[str]]]:
    records: list[dict[str, list[str]]] = []
    for path in sorted(CORPUS_DIR.glob(f"{stem}-*.jsonl.gz")):
        with gzip.open(path, "rb") as handle:
            for line in handle.read().decode("utf-8").splitlines():
                records.append(json.loads(line)["p"])
                if len(records) == count:
                    return records
    return records


def test_tpch_dataframe_parameters_map_every_recorded_library_draw() -> None:
    assert set(parameter_extractor._VALUE_MAPPERS) == set(parameter_extractor._EXTRACTORS)
    for draw in read_corpus_parameters("tpch_random", 200):
        for name, values in draw.items():
            if name == "15":
                continue
            query_id = 15 if name == "15a" else int(name)
            assert parameter_extractor._from_values(query_id, values)


def test_tpch_dataframe_parameters_from_library_values_are_typed() -> None:
    assert parameter_extractor._from_values(6, ["1997-01-01", "0.06", "25"]) == {
        "start_date": parameter_extractor._parse_date("1997-01-01"),
        "end_date": parameter_extractor._parse_date("1998-01-01"),
        "discount_low": 0.05,
        "discount_high": 0.07,
        "discount": 0.06,
        "quantity_limit": 25,
    }
    assert parameter_extractor._from_values(16, ["Brand#12", "STANDARD POLISHED", "41", "28"])["sizes"] == [41, 28]
    with pytest.raises(parameter_extractor.ParameterExtractionError, match="unexpected qgen parameters"):
        parameter_extractor._from_values(6, ["1997-01-01"])


def test_tpch_native_dataframe_parameters_come_from_the_library(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {1: ("90",), 2: ("15", "BRASS", "EUROPE")}
    calls: list[tuple[int, int, float]] = []

    class FakeNative:
        def generate_with_parameters(self, query_id: int, *, seed: int, scale_factor: float) -> Any:
            calls.append((query_id, seed, scale_factor))
            return SimpleNamespace(parameters=values[query_id])

    parameter_extractor.clear_cache()
    monkeypatch.setattr(parameter_extractor, "_native_qgen", FakeNative)
    monkeypatch.setattr(parameter_extractor, "_shared_qgen", lambda: pytest.fail("the C qgen must not run"))
    try:
        assert parameter_extractor.get_tpch_query_extracted_parameters(1, 5, 1.0, "native")["delta"] == 90
        second = parameter_extractor.get_tpch_query_extracted_parameters(2, 5, 1.0, "native")
        assert second["type_suffix"] == "BRASS"
        assert calls == [(1, 5, 1.0), (2, 5, 1.0)]
    finally:
        parameter_extractor.clear_cache()


def test_bind_datagen_backend_refuses_native_on_official_tpc_benchmarks() -> None:
    from benchbox.core.tpcds.compliance import TpcdsComplianceClass
    from benchbox.core.tpch.compliance import TpchComplianceClass

    official_tpch = SimpleNamespace(compliance_class=TpchComplianceClass.OFFICIAL, query_manager=TPCHQueries())
    with pytest.raises(DatagenBackendError, match="--datagen-backend legacy"):
        bind_datagen_backend(official_tpch, "native", "1.0.0")

    official_tpcds = SimpleNamespace(
        _impl=SimpleNamespace(compliance_class=TpcdsComplianceClass.OFFICIAL, query_manager=TPCDSQueryManager())
    )
    with pytest.raises(DatagenBackendError, match="--datagen-backend legacy"):
        bind_datagen_backend(official_tpcds, "native", "1.0.0")

    bind_datagen_backend(official_tpch, "legacy", None)
    assert official_tpch.datagen_binding == BoundDatagenBackend("legacy", None)

    unofficial_tpch = SimpleNamespace(
        compliance_class=TpchComplianceClass.UNOFFICIAL_NONSTANDARD, query_manager=TPCHQueries()
    )
    bind_datagen_backend(unofficial_tpch, "native", "1.0.0")
    assert unofficial_tpch.query_manager.uses_native_datagen is True


def test_native_query_provenance_downgrades_result_compliance_and_refuses_submission() -> None:
    from benchbox.core.publishing.admission import publish_admission
    from benchbox.core.results.models import (
        ExecutionPhases,
        PowerTestPhase,
        SetupPhase,
        ThroughputTestPhase,
    )
    from benchbox.core.results.submit_classification import SubmitTerminalState, classify_loaded_result
    from benchbox.core.results.subscale_policy import (
        NONSTANDARD_COMPLIANCE_CLASS,
        result_compliance_class,
    )
    from benchbox.validation.bundle import ValidationResult, _validate_compliance_section

    provenance = NativeQueryProvenance("1.2.3")
    provenance.record_draw()
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(
            name="tpcds",
            scale_factor=1.0,
            test_type="combined",
            benchmark_id="tpcds",
            display_name="TPC-DS",
            compliance_class="official",
        ),
        platform=PlatformInfoInput(
            name="duckdb", platform_version="1", client_library_version="1", execution_mode="sql"
        ),
    )
    builder.set_run_config(RunConfigInput(seed=42))
    builder.set_query_generator_source(provenance.as_dict)
    builder.set_validation_status("passed")
    builder.set_execution_phases(
        ExecutionPhases(
            setup=SetupPhase(),
            power_test=PowerTestPhase(
                start_time="2026-01-01T00:00:00",
                end_time="2026-01-01T00:00:01",
                duration_ms=1000,
                query_executions=[],
                geometric_mean_time=1.0,
                power_at_size=100.0,
            ),
            throughput_test=ThroughputTestPhase(
                start_time="2026-01-01T00:00:01",
                end_time="2026-01-01T00:00:02",
                duration_ms=1000,
                num_streams=4,
                streams=[],
                total_queries_executed=396,
                throughput_at_size=200.0,
                success=True,
            ),
        )
    )
    result = builder.build()

    assert result.compliance_class == NONSTANDARD_COMPLIANCE_CLASS
    assert result_compliance_class(result) == NONSTANDARD_COMPLIANCE_CLASS
    assert result.qph_at_size is None
    assert result.qphds_unavailable is not None
    assert classify_loaded_result(result) is SubmitTerminalState.unofficial
    assert publish_admission(result, "maintainer-run").allowed is False
    assert publish_admission(result, "unofficial-research").allowed is True

    native_cfg = {"query_generator": provenance.as_dict()}
    vr_official = ValidationResult(Path("bundle.json"))
    _validate_compliance_section(
        {"benchmark": {"id": "tpcds", "scale_factor": 1.0, "compliance_class": "official"}, "config": native_cfg},
        vr_official,
        allow_partial_validation=True,
    )
    assert any("benchbox-datagen" in err for err in vr_official.errors)

    vr_public = ValidationResult(Path("bundle.json"))
    _validate_compliance_section(
        {
            "benchmark": {"id": "tpcds", "scale_factor": 1.0, "compliance_class": "unofficial_nonstandard"},
            "config": native_cfg,
        },
        vr_public,
    )
    assert any("public submissions" in err for err in vr_public.errors)


def test_dataframe_compliance_class_is_nonstandard_for_native_backend() -> None:
    from benchbox.core.results.subscale_policy import NONSTANDARD_COMPLIANCE_CLASS
    from benchbox.platforms.dataframe.benchmark_mixin import dataframe_compliance_class

    config = SimpleNamespace(name="tpch", scale_factor=1.0, official=True, options={"datagen_backend": "native"})
    assert dataframe_compliance_class(None, config) == NONSTANDARD_COMPLIANCE_CLASS


def test_provenance_read_is_non_initializing_when_no_query_was_drawn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "benchbox_datagen", None)
    built: list[str] = []

    tpch = TPCHQueries()
    tpcds = TPCDSQueryManager()
    monkeypatch.setattr(tpch, "_build_query_generator", lambda native: built.append(f"tpch:{native}"))
    monkeypatch.setattr(tpcds, "_build_query_generator", lambda native: built.append(f"tpcds:{native}"))

    tpch_benchmark = bound(tpch, "native")
    tpcds_benchmark = bound(tpcds, "native")

    assert tpch.query_generator_provenance() is None
    assert tpcds.query_generator_provenance() is None
    assert resolve_query_generator_provenance(tpch_benchmark) is None
    assert resolve_query_generator_provenance(tpcds_benchmark) is None
    assert built == []


def test_provenance_is_none_when_generator_is_constructed_but_unused(library: FakeLibrary) -> None:
    tpch = TPCHQueries()
    tpcds = TPCDSQueryManager()
    tpch_benchmark = bound(tpch, "native")
    tpcds_benchmark = bound(tpcds, "native")

    _ = tpch.qgen
    _ = tpcds.dsqgen
    assert resolve_query_generator_provenance(tpch_benchmark) is None
    assert resolve_query_generator_provenance(tpcds_benchmark) is None

    tpch.get_query(1, seed=1)
    tpcds.get_query(1, seed=1)
    assert resolve_query_generator_provenance(tpch_benchmark)["name"] == "benchbox-datagen"
    assert resolve_query_generator_provenance(tpcds_benchmark)["name"] == "benchbox-datagen"


def test_dataframe_load_only_and_failed_load_never_construct_native_query_generator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from benchbox.platforms.dataframe.benchmark_mixin import (
        BenchmarkExecutionMixin,
        DataFramePhases,
        DataFrameRunOptions,
        DataLoadingError,
    )

    monkeypatch.setitem(sys.modules, "benchbox_datagen", None)
    manager = TPCDSQueryManager()
    constructed: list[bool] = []
    monkeypatch.setattr(manager, "_build_query_generator", lambda native: constructed.append(native))
    benchmark = bound(manager, "native")
    benchmark.name = "tpcds"
    benchmark.scale_factor = 1.0
    benchmark.output_dir = tmp_path

    class _DummyAdapter(BenchmarkExecutionMixin):
        platform_name = "polars-df"
        family = "expression"
        timing_method = 1
        requested_execution_engine = "polars"

        def __init__(self, *, fail_load: bool = False) -> None:
            self._fail_load = fail_load

        def create_context(self) -> Any:
            return SimpleNamespace()

        def _load_data_phase(self, **kwargs: Any) -> Any:
            if self._fail_load:
                raise DataLoadingError("disk full", per_table_stats={})
            return {"store": 1}, {
                "store": SimpleNamespace(rows=1, load_time_ms=1.0, status="SUCCESS", error_message=None)
            }

    monkeypatch.setattr(
        "benchbox.platforms.dataframe.benchmark_mixin.validate_dataframe_loaded_tables", lambda *a, **k: None
    )

    load_only_result = _DummyAdapter(fail_load=False).run_benchmark(
        benchmark,
        phases=DataFramePhases(load=True, execute=False),
        options=DataFrameRunOptions(ignore_memory_warnings=True),
        datagen_backend="native",
        validation_mode="disabled",
    )
    assert load_only_result.total_queries == 0
    assert "query_generator" not in (load_only_result.execution_metadata.get("run_config") or {})
    assert constructed == []

    failed_load_result = _DummyAdapter(fail_load=True).run_benchmark(
        benchmark,
        phases=DataFramePhases(load=True, execute=True),
        options=DataFrameRunOptions(ignore_memory_warnings=True),
        datagen_backend="native",
        validation_mode="disabled",
    )
    assert failed_load_result.validation_status == "FAILED"
    assert "query_generator" not in (failed_load_result.execution_metadata.get("run_config") or {})
    assert constructed == []


def test_tpch_native_dataframe_scope_records_provenance_including_cache_hits(
    monkeypatch: pytest.MonkeyPatch, library: FakeLibrary
) -> None:
    from benchbox.core.tpch.dataframe_queries import seeded_parameter_overrides

    sample_parameters = read_corpus_parameters("tpch_random", 1)[0]

    def fake_generate_query(
        benchmark: str,
        query: str,
        template: str,
        distributions: Any,
        scale_factor: float,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        library.calls.append((benchmark, query, template, scale_factor, args, kwargs))
        return RAW_QGEN, list(sample_parameters[query])

    monkeypatch.setattr(library, "generate_query", fake_generate_query)
    parameter_extractor.clear_cache()
    try:
        manager_one = TPCHQueries()
        benchmark_one = bound(manager_one, "native")
        manager_two = TPCHQueries()
        benchmark_two = bound(manager_two, "native")

        with seeded_parameter_overrides(5, 1.0, 0, "native", qgen=resolve_native_query_generator(benchmark_one)):
            pass
        assert resolve_query_generator_provenance(benchmark_one)["name"] == "benchbox-datagen"

        with seeded_parameter_overrides(5, 1.0, 0, "native", qgen=resolve_native_query_generator(benchmark_two)):
            pass
        assert resolve_query_generator_provenance(benchmark_two)["name"] == "benchbox-datagen"
    finally:
        parameter_extractor.clear_cache()


def test_tpcds_native_generate_forwards_stream_id_matching_parameter_log(library: FakeLibrary) -> None:
    manager = TPCDSQueryManager()
    bound(manager, "native")

    sql = manager.get_query(1, seed=42, scale_factor=1.0, stream_id=3)
    log = manager.dsqgen.generate_parameter_log(1, seed=42, scale_factor=1.0, stream_id=3)

    assert sql == "select 1;"
    assert log.stream == 3
    assert len(library.calls) == 2
    assert library.calls[0][4] == (42, 3, False)
    assert library.calls[1][4] == (42, 3, False)


def test_tpch_bound_native_qgen_is_used_without_duplicated_backend_option_and_when_unseeded(
    monkeypatch: pytest.MonkeyPatch, library: FakeLibrary
) -> None:
    from benchbox.core.schemas import BenchmarkConfig
    from benchbox.core.tpch.dataframe_queries import get_tpch_parameters
    from benchbox.platforms.dataframe.benchmark_mixin import BenchmarkExecutionMixin

    sample_parameters = read_corpus_parameters("tpch_random", 1)[0]
    recorded_seeds: list[tuple[str, int | None, bool]] = []

    def fake_generate_query(
        benchmark: str,
        query: str,
        template: str,
        distributions: Any,
        scale_factor: float,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        seed_arg = args[0] if args else kwargs.get("seed")
        recorded_seeds.append((query, seed_arg, bool(kwargs.get("default_params", False))))
        return RAW_QGEN, list(sample_parameters[query])

    monkeypatch.setattr(library, "generate_query", fake_generate_query)
    monkeypatch.setattr(parameter_extractor, "_shared_qgen", lambda: pytest.fail("the C qgen must not run"))
    parameter_extractor.clear_cache()
    try:
        seeded_manager = TPCHQueries()
        seeded_benchmark = bound(seeded_manager, "native")
        seeded_config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={"seed": 7})
        with BenchmarkExecutionMixin._stream_parameter_scope(seeded_config, 0, seeded_benchmark):
            params = get_tpch_parameters(1)
        assert params["delta"] == int(sample_parameters["1"][0])
        assert resolve_query_generator_provenance(seeded_benchmark)["name"] == "benchbox-datagen"

        unseeded_manager = TPCHQueries()
        unseeded_benchmark = bound(unseeded_manager, "native")
        unseeded_config = BenchmarkConfig(name="tpch", display_name="TPC-H", scale_factor=1.0, options={})
        recorded_seeds.clear()
        with BenchmarkExecutionMixin._stream_parameter_scope(unseeded_config, 0, unseeded_benchmark):
            default_params = get_tpch_parameters(1)
        assert default_params["delta"] == int(sample_parameters["1"][0])
        assert len(recorded_seeds) == 22
        assert all(seed is None and is_default for _, seed, is_default in recorded_seeds)
        assert resolve_query_generator_provenance(unseeded_benchmark)["name"] == "benchbox-datagen"
    finally:
        parameter_extractor.clear_cache()


def test_data_only_consumers_never_construct_a_query_generator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from benchbox import TPCDS, TPCH
    from benchbox.core.ai_primitives.benchmark import AIPrimitivesBenchmark

    constructed: list[str] = []

    def refuse(name: str) -> Any:
        def build(*args: Any, **kwargs: Any) -> None:
            constructed.append(name)
            raise AssertionError(f"{name} is absent in a data-only run")

        return build

    monkeypatch.setattr("benchbox.core.tpch.queries.QGenBinary", refuse("qgen"))
    monkeypatch.setattr("benchbox.core.tpcds.queries.DSQGenBinary", refuse("dsqgen"))

    tpch = TPCH(scale_factor=1.0, output_dir=tmp_path / "tpch")
    tpcds = TPCDS(scale_factor=1.0, output_dir=tmp_path / "tpcds")
    ai = AIPrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path / "ai")
    for benchmark in (tpch, tpcds):
        assert benchmark.get_schema()
        assert (
            benchmark.query_generator_provenance() is None if hasattr(benchmark, "query_generator_provenance") else True
        )
    assert ai.generate_data()
    assert constructed == []

    bind_datagen_backend(tpch, "legacy", None)
    with pytest.raises(AssertionError, match="absent in a data-only run"):
        tpch._impl.query_manager.get_query(1, seed=1)
    assert constructed == ["qgen"]


def _native_tpcds_result(validation_status: str) -> Any:
    from benchbox.core.results.models import ExecutionPhases, PowerTestPhase, SetupPhase, ThroughputTestPhase

    provenance = NativeQueryProvenance("1.2.3")
    provenance.record_draw()
    builder = ResultBuilder(
        benchmark=BenchmarkInfoInput(
            name="tpcds",
            scale_factor=1.0,
            test_type="combined",
            benchmark_id="tpcds",
            display_name="TPC-DS",
            compliance_class="official",
        ),
        platform=PlatformInfoInput(
            name="duckdb", platform_version="1", client_library_version="1", execution_mode="sql"
        ),
    )
    builder.set_run_config(RunConfigInput(seed=42))
    builder.set_query_generator_source(provenance.as_dict)
    builder.set_validation_status(validation_status)
    builder.set_execution_phases(
        ExecutionPhases(
            setup=SetupPhase(),
            power_test=PowerTestPhase(
                start_time="2026-01-01T00:00:00",
                end_time="2026-01-01T00:00:01",
                duration_ms=1000,
                query_executions=[],
                geometric_mean_time=1.0,
                power_at_size=100.0,
            ),
            throughput_test=ThroughputTestPhase(
                start_time="2026-01-01T00:00:01",
                end_time="2026-01-01T00:00:02",
                duration_ms=1000,
                num_streams=4,
                streams=[],
                total_queries_executed=396,
                throughput_at_size=200.0,
                success=True,
            ),
        )
    )
    return builder.build()


def test_failed_validation_outranks_the_native_refusal() -> None:
    from benchbox.core.publishing.admission import publish_admission
    from benchbox.core.results.submit_classification import (
        SubmitTerminalState,
        classify_loaded_result,
        result_public_refusal_reason,
    )

    result = _native_tpcds_result("failed")
    assert result_public_refusal_reason(result) == "validation_failed"
    assert publish_admission(result, "unofficial-research").allowed is False
    assert classify_loaded_result(result) is not SubmitTerminalState.unofficial

    clean = _native_tpcds_result("passed")
    assert result_public_refusal_reason(clean) == "unofficial_nonstandard"
    assert classify_loaded_result(clean) is SubmitTerminalState.unofficial


@pytest.mark.parametrize("compliance", ["official", "unofficial_nonstandard"])
def test_native_bundle_still_gets_the_corpus_refusal_checks(compliance: str) -> None:
    from benchbox.validation.bundle import ValidationResult, _validate_compliance_section

    native_cfg = {"query_generator": NativeQueryProvenance("1.2.3").as_dict()}
    vr = ValidationResult(Path("bundle.json"))
    _validate_compliance_section(
        {"benchmark": {"id": "tpcds", "scale_factor": 1.0, "compliance_class": compliance}, "config": native_cfg},
        vr,
        allow_partial_validation=True,
    )
    assert any("undetermined" in err for err in vr.errors)


def _tpcds_reference_count(query: str) -> int:
    from benchbox.core.expected_results.row_count_references import load_row_count_reference

    return load_row_count_reference("tpcds", 1.0).streams[0].row_counts[query]


def _decide_at_sf1(query: str, rows: int, backend: BoundDatagenBackend, wrapped: list[dict[str, Any]] | None = None):
    from benchbox.core.validation.stream_checks import (
        QueryGeneration,
        decide_row_count,
        run_query_backend_context,
    )

    generation = QueryGeneration(seed=1001, streams_index=0)
    with run_query_backend_context(backend, lambda: wrapped or []):
        return decide_row_count(
            "tpcds",
            query,
            rows,
            1.0,
            generation=generation,
        )


def test_verified_native_version_is_checked_exactly_against_the_references() -> None:
    expected = _tpcds_reference_count("9")
    result = _decide_at_sf1("9", expected + 1, BoundDatagenBackend("native", "0.1.0"))
    assert result.is_valid is False
    assert result.expected_row_count == expected


def test_a_recorded_wrap_is_skipped_and_other_queries_stay_checked() -> None:
    wrapped = [{"query": "46", "scale_factor": 1.0, "seed": 1001, "stream": 0}]
    backend = BoundDatagenBackend("native", "0.1.0")
    skipped = _decide_at_sf1("46", 1, backend, wrapped)
    assert skipped.is_valid is True
    assert "wrapped the parameter list" in (skipped.warning_message or "")
    assert "wrapped the parameter list" not in (_decide_at_sf1("9", 1, backend, wrapped).warning_message or "")
    assert "wrapped the parameter list" not in (_decide_at_sf1("46", 1, backend, []).warning_message or "")
    other_seed = [{"query": "46", "scale_factor": 1.0, "seed": 7, "stream": 0}]
    assert "wrapped the parameter list" not in (_decide_at_sf1("46", 1, backend, other_seed).warning_message or "")


@pytest.mark.parametrize("version", ["0.2.0", None])
def test_an_unverified_native_version_gets_no_reference(version: str | None) -> None:
    expected = _tpcds_reference_count("9")
    result = _decide_at_sf1("9", expected + 1, BoundDatagenBackend("native", version))
    assert result.is_valid is True
    assert result.expected_row_count is None
    assert "corpus replay verified" in (result.warning_message or "")


def test_legacy_runs_are_checked_as_before() -> None:
    expected = _tpcds_reference_count("9")
    wrapped = [{"query": "9", "scale_factor": 1.0, "seed": 1001, "stream": 0}]
    result = _decide_at_sf1("9", expected + 1, BoundDatagenBackend("legacy", None), wrapped)
    assert result.is_valid is False
    assert result.expected_row_count == expected


def test_native_result_keeps_its_refusal_after_save_and_reload(tmp_path: Path) -> None:
    from benchbox.core.publishing.admission import publish_admission
    from benchbox.core.results.exporter import ResultExporter
    from benchbox.core.results.loader import load_result_file
    from benchbox.core.results.result_outcome import outcome_for_result
    from benchbox.core.results.submit_classification import result_public_refusal_reason

    result = _native_tpcds_result("passed")
    exported = ResultExporter(output_dir=tmp_path).export_result(result, formats=["json"])
    reloaded, _raw = load_result_file(exported["json"])

    assert result_public_refusal_reason(reloaded) == "unofficial_nonstandard"
    assert publish_admission(reloaded, "maintainer-run").allowed is False
    assert outcome_for_result(reloaded).held_reason == "native_query_generator"
    assert outcome_for_result(reloaded).ranked is False


def test_wrapped_stream_templates_record_the_parts_that_ran(
    monkeypatch: pytest.MonkeyPatch, library: FakeLibrary
) -> None:
    manager = TPCDSQueryManager()
    benchmark = bound(manager, "native")
    dsqgen = manager.dsqgen

    def fake_streams(templates: Any, dialect: str, distributions: Any, scale_factor: float, *args: Any) -> Any:
        queries = [
            ("query14.tpl", "select 14a;\nselect 14b;", {"YEAR.01": "2000"}, True),
            ("query27.tpl", "select 27;", {"STATE.01": "TN"}, True),
            ("query9.tpl", "select 9;", {}, False),
        ]
        return None, [(0, queries)]

    monkeypatch.setattr(library, "generate_tpcds_streams", fake_streams, raising=False)
    streams = dsqgen.generate_streams(1, scale_factor=1.0, seed=5, dialect="netezza")

    assert [(q.query_id, q.variant, q.wrapped) for q in streams[0]] == [
        (14, "a", True),
        (14, "b", True),
        (27, None, True),
        (9, None, False),
    ]
    recorded = resolve_query_generator_provenance(benchmark)["wrapped_queries"]
    assert [(entry["query"], entry["stream"]) for entry in recorded] == [("14a", 0), ("14b", 0), ("27", 0)]
