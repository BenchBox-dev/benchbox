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
from benchbox.utils.datagen_backend import DatagenBackendError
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

    with pytest.raises(DatagenBackendError, match="native-datagen"):
        tpch.get_query(1, seed=1)
    with pytest.raises(DatagenBackendError, match="native-datagen"):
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
