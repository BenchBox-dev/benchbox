from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any

import pytest

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from _project.scripts import capture_tpc_query_replay as replay_inputs
from benchbox.core.tpcds.c_tools import DSQGenBinary
from benchbox.core.tpcds.native_dsqgen import NativeDSQGen
from benchbox.core.tpcds.power_test import TPCDSPowerTest
from benchbox.core.tpcds.queries import TPCDSQueryManager
from benchbox.core.tpch import throughput_test as tpch_throughput
from benchbox.core.tpch.benchmark import TPCHBenchmark
from benchbox.core.tpch.native_qgen import NativeQGen
from benchbox.core.tpch.parameter_extractor import _extract_query_params, _from_values
from benchbox.core.tpch.power_test import TPCHPowerTest
from benchbox.core.tpch.queries import QGenBinary, clean_qgen_sql
from benchbox.utils.datagen_manifest import MANIFEST_FILENAME
from benchbox.utils.native_datagen import bind_datagen_backend
from tests.native_parity_inventory import generation_paths

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.data_generation,
]

CORPUS_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "tpc_query_corpus"
MAX_SEED = 2**31 - 2
EXTRACTOR_SEEDS = 300


def read_records(stem: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(CORPUS_DIR.glob(f"{stem}-*.jsonl.gz")):
        with gzip.open(path, "rb") as handle:
            records.extend(json.loads(line) for line in handle.read().decode("utf-8").splitlines())
    return records


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture(scope="module")
def qgen() -> NativeQGen:
    return NativeQGen()


@pytest.fixture(scope="module")
def dsqgen() -> NativeDSQGen:
    return NativeDSQGen()


def tpch_template(qgen: NativeQGen, name: str) -> str:
    directory = "variants" if name == "15a" else "queries"
    return (qgen.templates_dir / directory / f"{name}.sql").read_text(encoding="utf-8")


def tpch_corpus_run(qgen: NativeQGen, name: str, seed: int | None, scale_factor: float) -> tuple[str, list[str]]:
    text, parameters = benchbox_datagen.generate_query(
        "tpch",
        name,
        tpch_template(qgen, name),
        qgen._distributions,
        scale_factor,
        seed,
        default_params=seed is None,
    )
    return clean_qgen_sql(text), parameters


def test_tpch_named_cases_match_the_corpus(qgen: NativeQGen) -> None:
    mismatches: list[str] = []
    matched = timeouts = 0
    for record in read_records("tpch_named"):
        name, seed, scale_factor = record["q"], record["seed"], record["sf"]
        if record.get("s") == "timeout":
            with pytest.raises(ValueError, match="does not terminate"):
                tpch_corpus_run(qgen, name, seed, scale_factor)
            timeouts += 1
            continue
        text, parameters = tpch_corpus_run(qgen, name, seed, scale_factor)
        if digest(text) != record["h"] or parameters != record["p"]:
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}")
        elif name != "15":
            query_id = 15 if name == "15a" else int(name)
            assert qgen.generate(query_id, seed=seed, scale_factor=scale_factor) == text
            matched += 1
    assert not mismatches, mismatches[:10]
    assert timeouts == 2
    assert matched > 1800


def test_tpch_random_seed_digests_all_match(qgen: NativeQGen) -> None:
    records = read_records("tpch_random")
    assert len(records) == 10_000
    mismatches: list[int] = []
    for record in records:
        seed = record["seed"]
        stream = hashlib.sha256()
        for name, expected in record["p"].items():
            text, parameters = tpch_corpus_run(qgen, name, seed, 1.0)
            if parameters != expected:
                mismatches.append(seed)
                break
            stream.update(f"{name}\n{text}\n".encode())
        else:
            if stream.hexdigest() != record["h"]:
                mismatches.append(seed)
    assert not mismatches, mismatches[:10]


def test_tpch_dataframe_parameters_from_the_library_match_the_text_derivation(qgen: NativeQGen) -> None:
    for record in read_records("tpch_random")[:EXTRACTOR_SEEDS]:
        for query_id in range(1, 23):
            native = qgen.generate_with_parameters(query_id, seed=record["seed"])
            assert _from_values(query_id, native.parameters) == _extract_query_params(query_id, native.text), (
                query_id,
                record["seed"],
            )


def test_tpch_seed_zero_that_never_terminates_is_refused(qgen: NativeQGen) -> None:
    for query_id in (7, 12):
        with pytest.raises(ValueError, match="does not terminate"):
            qgen.generate(query_id, seed=0)


@dataclass(frozen=True)
class ExpectedWrap:
    list_prefix: str
    held: int
    affected_keys: frozenset[str]


EXPECTED_TPCDS_WRAPS: dict[tuple[str, float], ExpectedWrap] = {
    ("16", 10.0): ExpectedWrap(
        "COUNTYNUMBER",
        3,
        frozenset({"COUNTYNUMBER.04", "COUNTYNUMBER.05", "COUNTY_D.01", "COUNTY_E.01"}),
    ),
    ("27", 10.0): ExpectedWrap(
        "STATENUMBER",
        3,
        frozenset({"STATENUMBER.04", "STATENUMBER.05", "STATENUMBER.06", "STATE_D.01", "STATE_E.01", "STATE_F.01"}),
    ),
    ("27a", 10.0): ExpectedWrap(
        "STATENUMBER",
        3,
        frozenset({"STATENUMBER.04", "STATENUMBER.05", "STATENUMBER.06", "STATE_D.01", "STATE_E.01", "STATE_F.01"}),
    ),
    ("34", 10.0): ExpectedWrap(
        "COUNTYNUMBER",
        3,
        frozenset(
            {
                "COUNTYNUMBER.04",
                "COUNTYNUMBER.05",
                "COUNTYNUMBER.06",
                "COUNTYNUMBER.07",
                "COUNTYNUMBER.08",
                "COUNTY_D.01",
                "COUNTY_E.01",
                "COUNTY_F.01",
                "COUNTY_G.01",
                "COUNTY_H.01",
            }
        ),
    ),
    ("36", 10.0): ExpectedWrap(
        "STATENUMBER",
        3,
        frozenset(
            {
                "STATENUMBER.04",
                "STATENUMBER.05",
                "STATENUMBER.06",
                "STATENUMBER.07",
                "STATENUMBER.08",
                "STATE_D.01",
                "STATE_E.01",
                "STATE_F.01",
                "STATE_G.01",
                "STATE_H.01",
            }
        ),
    ),
    ("46", 1.0): ExpectedWrap(
        "CITYNUMBER",
        2,
        frozenset({"CITYNUMBER.03", "CITYNUMBER.04", "CITYNUMBER.05", "CITY_C.01", "CITY_D.01", "CITY_E.01"}),
    ),
    ("73", 10.0): ExpectedWrap(
        "COUNTYNUMBER",
        3,
        frozenset(
            {
                "COUNTYNUMBER.04",
                "COUNTYNUMBER.05",
                "COUNTYNUMBER.06",
                "COUNTYNUMBER.07",
                "COUNTYNUMBER.08",
                "COUNTY_D.01",
            }
        ),
    ),
}

SINGLE_VALUE_ULIST_CELLS: frozenset[tuple[str, float]] = frozenset(
    {
        ("46", 0.01),
        ("46", 0.5),
        ("16", 1.0),
        ("27", 1.0),
        ("27a", 1.0),
        ("34", 1.0),
        ("36", 1.0),
        ("73", 1.0),
        ("68", 0.01),
    }
)


def valid_wrapped_list(values: Mapping[str, str], spec: ExpectedWrap) -> bool:
    prefix = f"{spec.list_prefix}."
    listed = [value for key, value in sorted(values.items()) if key.startswith(prefix)]
    return (
        len(listed) > spec.held
        and len(set(listed[: spec.held])) == spec.held
        and all(value == listed[index % spec.held] for index, value in enumerate(listed))
    )


def unaffected_parameters(values: Mapping[str, str], spec: ExpectedWrap) -> dict[str, str]:
    return {key: value for key, value in values.items() if key not in spec.affected_keys}


def test_tpcds_single_template_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    mismatches: list[str] = []
    wrapped_cells: set[tuple[str, float]] = set()
    verified_nonwrapped_cells: set[tuple[str, float]] = set()
    matched = wrapped_checked = nondeterministic = 0
    for record in read_records("tpcds_single"):
        name, seed, scale_factor = record["q"], record["seed"], record["sf"]
        expected_wrap = EXPECTED_TPCDS_WRAPS.get((name, scale_factor))
        draw = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
        again = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
        assert (draw.sql, draw.parameters.values, draw.parameters.wrapped) == (
            again.sql,
            again.parameters.values,
            again.parameters.wrapped,
        )
        if record.get("s"):
            if record["s"] != "nondeterministic" or (name, scale_factor) != ("34", 10.0) or expected_wrap is None:
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: unexpected status {record['s']!r}")
                continue
            if not draw.parameters.wrapped or not valid_wrapped_list(draw.parameters.values, expected_wrap):
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: invalid wrap for nondeterministic record")
                continue
            if (
                dsqgen.generate_with_parameters(name, dict(draw.parameters.values), scale_factor=scale_factor, seed=99)
                != draw.sql
            ):
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: SQL disagrees with logged parameters")
                continue
            nondeterministic += 1
            continue
        if expected_wrap is None:
            if draw.parameters.wrapped:
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: unexpected wrapped=True")
            elif digest(draw.sql) != record["h"] or dict(draw.parameters.values) != record["p"]:
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}")
            else:
                verified_nonwrapped_cells.add((name, scale_factor))
                matched += 1
            continue
        if not draw.parameters.wrapped:
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: expected wrapped=True")
        elif not valid_wrapped_list(draw.parameters.values, expected_wrap):
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: wrap invariant failed")
        elif unaffected_parameters(draw.parameters.values, expected_wrap) != unaffected_parameters(
            record["p"], expected_wrap
        ):
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: unaffected parameters differ")
        elif (
            dsqgen.generate_with_parameters(name, dict(draw.parameters.values), scale_factor=scale_factor, seed=99)
            != draw.sql
        ):
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: wrapped SQL disagrees with parameters")
        else:
            wrapped_cells.add((name, scale_factor))
            wrapped_checked += 1
    assert not mismatches, mismatches[:10]
    assert nondeterministic == 13
    assert wrapped_cells == set(EXPECTED_TPCDS_WRAPS) - {("34", 10.0)}
    assert wrapped_checked == 170
    assert matched == 14_120
    assert verified_nonwrapped_cells >= SINGLE_VALUE_ULIST_CELLS


def test_tpcds_stream_template_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    mismatches: list[str] = []
    wrapped_cells: set[tuple[str, float]] = set()
    matched = wrapped_checked = 0
    for record in read_records("tpcds_stream_template"):
        name, seed, stream = record["q"], record["seed"], record["stream"]
        expected_wrap = EXPECTED_TPCDS_WRAPS.get((name, 1.0))
        draw = dsqgen.draw(name, seed=seed, scale_factor=1.0, stream_id=stream)
        if expected_wrap is None:
            if draw.parameters.wrapped:
                mismatches.append(f"q{name} seed {seed} stream {stream}: unexpected wrapped=True")
            elif digest(draw.sql) != record["h"] or dict(draw.parameters.values) != record["p"]:
                mismatches.append(f"q{name} seed {seed} stream {stream}")
            else:
                matched += 1
            continue
        if not draw.parameters.wrapped:
            mismatches.append(f"q{name} seed {seed} stream {stream}: expected wrapped=True")
        elif not valid_wrapped_list(draw.parameters.values, expected_wrap):
            mismatches.append(f"q{name} seed {seed} stream {stream}: wrap invariant failed")
        elif unaffected_parameters(draw.parameters.values, expected_wrap) != unaffected_parameters(
            record["p"], expected_wrap
        ):
            mismatches.append(f"q{name} seed {seed} stream {stream}: unaffected parameters differ")
        else:
            wrapped_cells.add((name, 1.0))
            wrapped_checked += 1
    assert not mismatches, mismatches[:10]
    assert wrapped_cells == {("46", 1.0)}
    assert wrapped_checked == 168
    assert matched == 18_648


def test_tpcds_stream_all_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    groups: dict[tuple[int | None, float], list[dict[str, Any]]] = {}
    for record in read_records("tpcds_stream_all"):
        groups.setdefault((record["seed"], record["sf"]), []).append(record)
    mismatches: list[str] = []
    wrapped_cells: set[tuple[str, float]] = set()
    checked = wrapped_checked = 0
    for (seed, scale_factor), records in groups.items():
        streams = dsqgen.generate_streams(21, scale_factor=scale_factor, seed=seed, dialect="netezza")
        for record in records:
            entries = streams[record["stream"]]
            order = [f"{entry.query_id}{entry.variant or ''}" for entry in entries]
            if order != record["order"] or len(entries) != len(record["h"]):
                mismatches.append(f"seed {seed} sf {scale_factor} stream {record['stream']}: order")
                continue
            template_index = -1
            previous: tuple[int, str | None] | None = None
            for entry, want in zip(entries, record["h"]):
                continues_template = entry.variant == "b" and previous is not None and previous == (entry.query_id, "a")
                template_index += 0 if continues_template else 1
                previous = (entry.query_id, entry.variant)
                expected_parameters = record["templates"][template_index][1]
                label = f"{entry.query_id}{entry.variant or ''}"
                expected_wrap = EXPECTED_TPCDS_WRAPS.get((label, scale_factor))
                if want is None or not isinstance(expected_parameters, dict):
                    mismatches.append(
                        f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: missing oracle"
                    )
                    continue
                if expected_wrap is None:
                    if entry.wrapped:
                        mismatches.append(
                            f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: unexpected wrapped=True"
                        )
                    elif digest(entry.sql) != want:
                        mismatches.append(f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: text")
                    elif entry.parameters != expected_parameters:
                        mismatches.append(
                            f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: parameters"
                        )
                    else:
                        checked += 1
                    continue
                if not entry.wrapped:
                    mismatches.append(
                        f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: expected wrapped=True"
                    )
                elif not valid_wrapped_list(entry.parameters, expected_wrap):
                    mismatches.append(
                        f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: wrap invariant failed"
                    )
                elif unaffected_parameters(entry.parameters, expected_wrap) != unaffected_parameters(
                    expected_parameters, expected_wrap
                ):
                    mismatches.append(
                        f"seed {seed} sf {scale_factor} stream {record['stream']} q{label}: unaffected parameters differ"
                    )
                else:
                    wrapped_cells.add((label, scale_factor))
                    wrapped_checked += 1
    assert not mismatches, mismatches[:10]
    assert wrapped_cells == set(EXPECTED_TPCDS_WRAPS) - {("27a", 10.0)}
    assert wrapped_checked == 252
    assert checked == 34_356


def test_tpcds_explicit_parameter_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    mismatches: list[str] = []
    wrapped_cells: set[tuple[str, float]] = set()
    round_trip_matched = wrapped_round_trip_checked = 0
    for record in read_records("tpcds_explicit"):
        name, seed, scale_factor = record["q"], record["seed"], record["sf"]
        parameters = record["p"]
        explicit = dsqgen.generate_with_parameters(name, parameters, scale_factor=scale_factor, seed=seed)
        if digest(explicit) != record["h"]:
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: explicit text")
        if record.get("h_alt") is not None:
            alternate = dsqgen.generate_with_parameters(name, parameters, scale_factor=scale_factor, seed=99)
            if digest(alternate) != record["h_alt"]:
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: alternate-seed text")
        expected_wrap = EXPECTED_TPCDS_WRAPS.get((name, scale_factor))
        seeded = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
        if expected_wrap is None:
            if seeded.parameters.wrapped:
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: unexpected wrapped=True")
            elif record.get("r") is not None:
                if digest(seeded.sql) != record["r"] or dict(seeded.parameters.values) != parameters:
                    mismatches.append(f"q{name} seed {seed} sf {scale_factor}: seeded round trip")
                else:
                    round_trip_matched += 1
            continue
        if not seeded.parameters.wrapped:
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: expected wrapped=True")
        elif not valid_wrapped_list(seeded.parameters.values, expected_wrap):
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: wrap invariant failed")
        elif (
            dsqgen.generate_with_parameters(name, dict(seeded.parameters.values), scale_factor=scale_factor, seed=99)
            != seeded.sql
        ):
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: wrapped SQL disagrees with parameters")
        elif record.get("r") is not None:
            if unaffected_parameters(seeded.parameters.values, expected_wrap) != unaffected_parameters(
                parameters, expected_wrap
            ):
                mismatches.append(f"q{name} seed {seed} sf {scale_factor}: unaffected parameters differ")
            else:
                wrapped_cells.add((name, scale_factor))
                wrapped_round_trip_checked += 1
    assert not mismatches, mismatches[:10]
    assert wrapped_cells == set(EXPECTED_TPCDS_WRAPS) - {("27a", 10.0)}
    assert wrapped_round_trip_checked == 6
    assert round_trip_matched == 715


def test_a_ulist_longer_than_its_permutation_wraps_in_order(dsqgen: NativeDSQGen) -> None:
    for name, scale_factor, prefix, held in (("46", 1.0, "CITYNUMBER", 2), ("34", 10.0, "COUNTYNUMBER", 3)):
        for seed in (1, 42, 1_339_962_585):
            draw = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
            assert draw.parameters.wrapped
            values = [value for key, value in sorted(draw.parameters.values.items()) if key.startswith(f"{prefix}.")]
            assert len(values) > held
            assert all(value == values[index % held] for index, value in enumerate(values))
    assert dsqgen.provenance.as_dict()["wrapped_queries"]


def test_sql_text_and_parameters_come_from_one_draw(dsqgen: NativeDSQGen) -> None:
    draw = dsqgen.draw("34", seed=None, scale_factor=10.0)
    assert draw.parameters.wrapped
    assert dsqgen.generate("34", seed=None, scale_factor=10.0) == draw.sql
    assert dsqgen.generate_parameter_log("34", seed=None, scale_factor=10.0).values == draw.parameters.values
    counties = [value for key, value in sorted(draw.parameters.values.items()) if key.startswith("COUNTY")]
    assert counties
    assert all(f"'{value}'" in draw.sql or value in draw.sql for value in counties)


def test_tpch_qgen_seed_zero_for_other_queries_is_allowed(qgen: NativeQGen) -> None:
    assert qgen.generate(6, seed=0)


REPLAY_MANIFEST = replay_inputs.read_manifest()
REPLAY = replay_inputs.read_archive(REPLAY_MANIFEST)
REPLAY_ORDER = replay_inputs.read_order()
REPLAYABLE = [entry for entry in REPLAY["entries"] if entry["replayable"]]


REPLAY_DIR = CORPUS_DIR.with_name("tpc_query_replay")
TPCH_THROUGHPUT_SEED_SLOTS = 23


@cache
def tpch_named_draws() -> dict[tuple[str, int | None, float], dict[str, Any]]:
    return replay_inputs.read_named_draws(REPLAY_MANIFEST)


@cache
def supplemental_replay_draws() -> dict[tuple[str, str, int | None, float], dict[str, Any]]:
    records = replay_inputs.read_supplemental_draws()
    return {(r["benchmark"], r["q"], r["seed"], r["sf"]): r for r in records}


@cache
def wrapped_replay_draws() -> dict[tuple[str, int, float], dict[str, Any]]:
    lines = replay_inputs.read_pinned(REPLAY_DIR / "wrapped.jsonl", replay_inputs.WRAPPED_SHA).splitlines()
    return {(r["q"], r["seed"], r["sf"]): r for r in map(json.loads, lines)}


def replay_expectation(benchmark: str, query: str, seed: int | None, scale: float) -> dict[str, Any]:
    if benchmark == "tpch":
        if (query, seed, scale) in (named := tpch_named_draws()):
            return named[query, seed, scale]
    return supplemental_replay_draws()[(benchmark, query, seed, scale)]


@pytest.fixture
def without_c_query_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("Archived query replay has no C query tools")

    def unexpected_launch(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Archived query replay tried to launch a C query tool")

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(QGenBinary, "_find_qgen_or_fail", unavailable)
    monkeypatch.setattr(DSQGenBinary, "_find_dsqgen_or_fail", unavailable)
    monkeypatch.setattr("benchbox.core.tpch.queries.run_child", unexpected_launch)
    monkeypatch.setattr("benchbox.core.tpcds.c_tools.run_child", unexpected_launch)


def assert_tpch_draw(qgen: NativeQGen, query: str, seed: int | None, scale: float, expected: dict[str, Any]) -> None:
    result = qgen.generate_with_parameters(int(query), seed=seed, scale_factor=scale)
    context = f"TPC-H SF{scale:g} Q{query} seed {seed}"
    assert digest(result.text) == expected["h"], f"{context}: SQL"
    assert list(result.parameters) == expected["p"], f"{context}: parameters"
    assert digest(qgen.generate(int(query), seed=seed, scale_factor=scale)) == expected["h"], f"{context}: SQL-only API"


def assert_tpcds_draw(dsqgen: NativeDSQGen, query: str, seed: int, scale: float, expected: dict[str, Any]) -> None:
    context = f"TPC-DS SF{scale:g} Q{query} seed {expected['seed']}"
    assert seed == expected["seed"], f"{context}: input seed"
    draw = dsqgen.draw(query, seed=seed, scale_factor=scale)
    values = draw.parameters.values
    wrap = EXPECTED_TPCDS_WRAPS.get((query, scale))
    assert draw.parameters.wrapped == (wrap is not None), f"{context}: wrapped flag"
    if wrap is not None:
        assert valid_wrapped_list(values, wrap), context
        expected = wrapped_replay_draws()[(expected["q"], expected["seed"], expected["sf"])]
    assert digest(draw.sql) == expected["h"], f"{context}: SQL"
    assert dict(values) == expected["p"], f"{context}: parameters"


def archive_seed(entry: dict[str, Any], stream: int, position: int) -> int | None:
    seeds = entry["qgen_seeds"]
    stream_index = stream - entry["first_stream_id"]
    if entry["benchmark"] == "tpcds":
        return entry["seed"] + stream + 1000
    if entry["test_type"] == "throughput":
        return seeds[stream_index * TPCH_THROUGHPUT_SEED_SLOTS + position]
    return seeds[stream_index] if seeds else None


def archive_sql_hash(benchmark: str, query: str, seed: int | None, scale: float) -> str:
    if benchmark == "tpcds" and (query, scale) in EXPECTED_TPCDS_WRAPS:
        assert seed is not None
        return wrapped_replay_draws()[(query, seed, scale)]["h"]
    name = "15a" if benchmark == "tpch" and query == "15" else query
    return replay_expectation(benchmark, name, seed, scale)["h"]


class ReplayTpchBinding(TPCHBenchmark):
    def translate_query_text(self, query: str, source_dialect: str, target_dialect: str) -> str:
        return query


class ReplayQueryInputs:
    def __init__(self, benchmark: str) -> None:
        self.binding = ReplayTpchBinding() if benchmark == "tpch" else TPCDSQueryManager()
        bind_datagen_backend(self.binding, "native", benchbox_datagen.__version__)

    @property
    def query_manager(self) -> ReplayQueryInputs:
        return self

    def get_queries(self) -> dict[str, str]:
        return dict.fromkeys(map(str, range(1, 100)), "")

    def get_query(
        self, query_id: int, *, seed: int | None, variant: str | None = None, scale_factor: float = 1.0, **kwargs: Any
    ) -> str:
        if isinstance(self.binding, TPCHBenchmark):
            sql = self.binding.get_query(query_id, seed=seed, scale_factor=scale_factor, **kwargs)
        else:
            sql = self.binding.get_query(query_id, seed=seed, scale_factor=scale_factor, variant=variant, **kwargs)
        sql_seed = seed if seed is not None else "NULL"
        return f"SELECT {query_id}, {sql_seed}, '{variant or ''}', {scale_factor:g}, '{digest(sql)}'"


def replay_connection(observed: list[str]) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.set_trace_callback(observed.append)
    return connection


def assert_tpch_throughput_positions(entry: dict[str, Any], order: dict[str, list[str]]) -> None:
    config = tpch_throughput.TPCHThroughputTestConfig(
        scale_factor=entry["scale_factor"],
        num_streams=entry["streams"],
        first_stream_id=entry["first_stream_id"],
        base_seed=entry["seed"],
        max_workers=1,
        official=False,
    )
    observations: list[list[str]] = []

    def connect() -> sqlite3.Connection:
        execution: list[str] = []
        observations.append(execution)
        return replay_connection(execution)

    test = tpch_throughput.TPCHThroughputTest(
        benchmark=ReplayQueryInputs("tpch"), connection_factory=connect, dialect="netezza"
    )
    result = test.run(config)
    streams = range(config.first_stream_id, config.first_stream_id + config.num_streams)
    assert {stream.stream_id for stream in result.stream_results} == set(streams)
    assert len(result.stream_results) == len(streams)
    expected_observations = []
    for stream in streams:
        expected = []
        for position, query in enumerate(order[str(stream)]):
            seed = archive_seed(entry, stream, position)
            want = archive_sql_hash("tpch", query, seed, config.scale_factor)
            sql = f"SELECT {query}, {seed}, '', {config.scale_factor:g}, '{want}'"
            expected.append((f"Stream_{stream}_Position_{position + 1}_Query_{query}", sql))
        actual_labels = [label for label, _ in test.captured_items if label.startswith(f"Stream_{stream}_")]
        assert actual_labels == [label for label, _ in expected], (
            f"TPC-H throughput stream {stream}: archived query/seed positions"
        )
        expected_observations.append([sql for _, sql in expected])
    assert sorted(observations) == sorted(expected_observations), "TPC-H throughput SQL observed by SQLite"
    assert result.success and result.streams_successful == len(streams), result.errors
    assert all(stream.queries_successful == len(order[str(stream.stream_id)]) for stream in result.stream_results)


def assert_power_positions(entry: dict[str, Any], stream: int, sequence: list[str]) -> None:
    inputs = ReplayQueryInputs(entry["benchmark"])
    observed: list[str] = []
    if entry["benchmark"] == "tpch":
        with closing(replay_connection(observed)) as connection:
            tpch = TPCHPowerTest(
                inputs,
                connection,
                scale_factor=entry["scale_factor"],
                seed=entry["seed"],
                stream_id=stream,
                dialect="netezza",
                warm_up=False,
                validation=False,
            )
            outcome = tpch.run()
        actual = tpch.captured_items
    else:
        tpcds = TPCDSPowerTest(
            inputs,
            lambda: replay_connection(observed),
            scale_factor=entry["scale_factor"],
            seed=entry["seed"],
            stream_id=stream,
            dialect="netezza",
            warm_up=False,
            validation=False,
        )
        random_state = random.getstate()
        try:
            outcome = tpcds.run()
        finally:
            random.setstate(random_state)
        actual = tpcds.captured_items
    expected = []
    for position, query in enumerate(sequence):
        seed = archive_seed(entry, stream, position)
        number = query.rstrip("ab")
        variant = query[len(number) :]
        sql_seed = seed if seed is not None else "NULL"
        want = archive_sql_hash(entry["benchmark"], query, seed, entry["scale_factor"])
        sql = f"SELECT {number}, {sql_seed}, '{variant}', {entry['scale_factor']:g}, '{want}'"
        expected.append((f"Position_{position + 1}_Query_{query}", sql))
    context = f"{entry['benchmark']} power stream {stream}: archived query/seed positions"
    assert [label for label, _ in actual] == [label for label, _ in expected], context
    assert observed == [sql for _, sql in expected], f"{context} observed by SQLite"
    assert outcome.success and outcome.queries_successful == len(sequence), outcome.errors


@pytest.mark.usefixtures("without_c_query_tools")
@pytest.mark.parametrize(("suite", "stream"), [("tpch", 1), ("tpcds", 0)])
@pytest.mark.parametrize("mutation", ["seed", "scale"])
def test_frozen_replay_rejects_wrong_power_execution_inputs(
    suite: str, stream: int, mutation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = next(
        e for e in REPLAYABLE if e["benchmark"] == suite and e["scale_factor"] == 10 and e["test_type"] == "power"
    )
    sequence = REPLAY_ORDER[suite][str(stream)]
    assert_power_positions(entry, stream, sequence)
    binding = TPCHBenchmark if suite == "tpch" else TPCDSQueryManager
    generate = binding.get_query

    def wrong_input(
        consumer: Any,
        query_id: int,
        *,
        seed: int | None,
        scale_factor: float = 1.0,
        **kwargs: Any,
    ) -> str:
        if mutation == "seed" and seed is not None:
            seed += 1
        if mutation == "scale":
            scale_factor = 1.0
        return generate(consumer, query_id, seed=seed, scale_factor=scale_factor, **kwargs)

    monkeypatch.setattr(binding, "get_query", wrong_input)
    with pytest.raises(AssertionError, match=f"{suite} power stream {stream}: archived query/seed positions"):
        assert_power_positions(entry, stream, sequence)


def test_replay_file_classifies_archive_bundles() -> None:
    excluded = [entry for entry in REPLAY["entries"] if not entry["replayable"]]
    assert len(REPLAYABLE) == 8
    assert len({bundle for entry in REPLAYABLE for bundle in entry["bundles"]}) == 39
    assert len({bundle for entry in excluded for bundle in entry["bundles"]}) == 96
    assert all(entry["seed"] is None and entry["query_parameters"] is None for entry in excluded)


@pytest.mark.parametrize(
    "entry",
    REPLAYABLE,
    ids=[
        f"{entry['benchmark']}-sf{entry['scale_factor']:g}-{entry['test_type']}-seed{entry['seed']}"
        f"-streams{entry['streams']}"
        for entry in REPLAYABLE
    ],
)
@pytest.mark.usefixtures("without_c_query_tools")
def test_recorded_bundle_parameters_replay_through_the_library(entry: dict[str, Any]) -> None:
    benchmark = entry["benchmark"]
    order = REPLAY_ORDER[benchmark]
    scale = entry["scale_factor"]
    qgen = NativeQGen() if benchmark == "tpch" else None
    if benchmark == "tpch" and entry["test_type"] == "throughput":
        assert_tpch_throughput_positions(entry, order)
    dsqgen = NativeDSQGen() if benchmark == "tpcds" else None
    first = entry["first_stream_id"]
    for stream in range(first, first + entry["streams"]):
        sequence = order[str(stream)]
        assert len(set(sequence)) == len(sequence) == (22 if benchmark == "tpch" else 103)
        if entry["test_type"] == "power":
            assert_power_positions(entry, stream, sequence)
        for position, query in enumerate(sequence):
            seed = archive_seed(entry, stream, position)
            assert seed is None or 0 <= seed <= MAX_SEED
            if qgen is not None:
                name = "15a" if query == "15" else query
                assert_tpch_draw(qgen, query, seed, scale, replay_expectation(benchmark, name, seed, scale))
            else:
                assert dsqgen is not None and seed is not None
                assert_tpcds_draw(
                    dsqgen,
                    query,
                    seed,
                    scale,
                    replay_expectation(benchmark, query, seed, scale),
                )


@pytest.mark.usefixtures("without_c_query_tools")
@pytest.mark.parametrize(("mutation", "mismatch"), [("sql", "SQL"), ("parameter", "parameters"), ("seed", "SQL")])
def test_frozen_replay_rejects_changed_native_draw(
    mutation: str, mismatch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    qgen = NativeQGen()
    generate = qgen.generate_with_parameters

    def changed(query_id: int, *, seed: int, scale_factor: float) -> Any:
        draw = generate(query_id, seed=seed + (mutation == "seed"), scale_factor=scale_factor)
        if mutation == "sql":
            return replace(draw, text=draw.text.replace("sum(", "max(", 1))
        if mutation == "parameter":
            return replace(draw, parameters=("bad", *draw.parameters[1:]))
        return draw

    monkeypatch.setattr(qgen, "generate_with_parameters", changed)
    with pytest.raises(AssertionError, match=f"Q6 seed 42: {mismatch}"):
        assert_tpch_draw(qgen, "6", 42, 1.0, replay_expectation("tpch", "6", 42, 1.0))


@pytest.mark.usefixtures("without_c_query_tools")
def test_frozen_replay_checks_tpch_sql_only_api(monkeypatch: pytest.MonkeyPatch) -> None:
    qgen = NativeQGen()
    expected = replay_expectation("tpch", "11", 1042, 10.0)
    assert_tpch_draw(qgen, "11", 1042, 10.0, expected)
    generate = qgen.generate

    def wrong_scale(query_id: int, *, seed: int, scale_factor: float) -> str:
        return generate(query_id, seed=seed, scale_factor=1.0)

    monkeypatch.setattr(qgen, "generate", wrong_scale)
    with pytest.raises(AssertionError, match="TPC-H SF10 Q11 seed 1042: SQL-only API"):
        assert_tpch_draw(qgen, "11", 1042, 10.0, expected)


@pytest.mark.usefixtures("without_c_query_tools")
def test_frozen_replay_rejects_swapped_throughput_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = next(entry for entry in REPLAYABLE if entry["test_type"] == "throughput")
    order = REPLAY_ORDER["tpch"]
    assert_tpch_throughput_positions(entry, order)
    swapped = tpch_throughput._stream_permutation(1, None)
    swapped[0], swapped[1] = swapped[1], swapped[0]
    qgen = NativeQGen()
    for position in range(2):
        query, seed = str(swapped[position]), archive_seed(entry, 1, position)
        assert_tpch_draw(qgen, query, seed, 1.0, replay_expectation("tpch", query, seed, 1.0))
    permutation = tpch_throughput._stream_permutation
    execute = tpch_throughput.TPCHThroughputTest._execute_stream

    def wrong_execution_order(test: Any, stream: int, seed: int, config: Any) -> Any:
        with monkeypatch.context() as patch:
            patch.setattr(
                tpch_throughput,
                "_stream_permutation",
                lambda logical, subset: swapped if logical == 1 else permutation(logical, subset),
            )
            return execute(test, stream, seed, config)

    monkeypatch.setattr(tpch_throughput.TPCHThroughputTest, "_execute_stream", wrong_execution_order)
    with pytest.raises(AssertionError, match="stream 1: archived query/seed positions"):
        assert_tpch_throughput_positions(entry, order)


@pytest.mark.usefixtures("without_c_query_tools")
@pytest.mark.parametrize("mutation", ["wrapper", "rendering", "seed"])
def test_frozen_replay_rejects_wrapped_sql_regression(mutation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    dsqgen = NativeDSQGen()
    expected = replay_expectation("tpcds", "34", 1042, 10.0)
    assert_tpcds_draw(dsqgen, "34", 1042, 10.0, expected)
    if mutation == "seed":
        with pytest.raises(AssertionError, match="TPC-DS SF10 Q34 seed 1042: input seed"):
            assert_tpcds_draw(dsqgen, "34", 1043, 10.0, expected)
        return
    draw = dsqgen.draw

    def changed(*args: Any, **kwargs: Any) -> Any:
        generated = draw(*args, **kwargs)
        if mutation == "wrapper":
            return replace(generated, parameters=replace(generated.parameters, wrapped=False))
        return replace(generated, sql=generated.sql.replace("count(", "sum(", 1))

    monkeypatch.setattr(dsqgen, "draw", changed)
    mismatch = "TPC-DS SF10 Q34 seed 1042: " + ("SQL" if mutation == "rendering" else "wrapped flag")
    with pytest.raises(AssertionError, match=mismatch):
        assert_tpcds_draw(dsqgen, "34", 1042, 10.0, expected)


@pytest.mark.parametrize(("benchmark_name", "scale"), [("tpch", "0.01"), ("tpcds", "1")])
def test_native_datagen_command_runs_without_any_query_generator(
    benchmark_name: str, scale: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from click.testing import CliRunner

    from benchbox.cli.app import cli

    monkeypatch.setenv("BENCHBOX_NO_COMPRESSION", "1")
    constructed: list[str] = []

    def refuse(target: str) -> Any:
        def build(*args: Any, **kwargs: Any) -> None:
            constructed.append(target)
            raise RuntimeError(f"{target} was constructed by benchbox datagen")

        return build

    for target in (
        "benchbox.core.tpch.queries.QGenBinary",
        "benchbox.core.tpcds.c_tools.DSQGenBinary",
        "benchbox.core.tpcds.queries.DSQGenBinary",
        "benchbox.core.tpcds.DSQGenBinary",
        "benchbox.core.tpcds_obt.queries.dsqgen_for_backend",
        "benchbox.core.tpcds.dataframe_queries.parameter_adapters.dsqgen_for_backend",
        "benchbox.core.tpch.native_qgen.NativeQGen",
        "benchbox.core.tpcds.native_dsqgen.NativeDSQGen",
    ):
        monkeypatch.setattr(target, refuse(target))

    output = tmp_path / benchmark_name
    result = CliRunner().invoke(
        cli,
        [
            "datagen",
            "--benchmark",
            benchmark_name,
            "--scale",
            scale,
            "--datagen-backend",
            "native",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    assert constructed == []
    (manifest_path,) = output.rglob(MANIFEST_FILENAME)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
    assert len(generation_paths(manifest_path.parent, manifest, "tbl")) == (8 if benchmark_name == "tpch" else 24)
