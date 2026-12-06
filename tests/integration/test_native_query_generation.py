from __future__ import annotations

import gzip
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pytest

if os.environ.get("BENCHBOX_REQUIRE_NATIVE_DATAGEN") == "1":
    import benchbox_datagen
else:
    benchbox_datagen = pytest.importorskip("benchbox_datagen", reason="benchbox-datagen is not installed")

from benchbox.core.tpcds.dataframe_queries.production_binding import power_parameter_seed
from benchbox.core.tpcds.native_dsqgen import NativeDSQGen
from benchbox.core.tpch.native_qgen import NativeQGen
from benchbox.core.tpch.parameter_extractor import _extract_query_params, _from_values
from benchbox.core.tpch.queries import clean_qgen_sql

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


REPLAY = json.loads((CORPUS_DIR / "replay.json").read_text(encoding="utf-8"))
REPLAYABLE = [entry for entry in REPLAY["entries"] if entry["replayable"]]


@cache
def tpch_random_by_seed() -> dict[int, dict[str, Any]]:
    return {record["seed"]: record for record in read_records("tpch_random")}


def replay_tpch(qgen: NativeQGen, entry: dict[str, Any]) -> int:
    scale_factor = entry["scale_factor"]
    seeds = entry["qgen_seeds"] if entry["qgen_seeds"] else [None]
    generated = 0
    for seed in seeds:
        for query_id in range(1, 23):
            result = qgen.generate_with_parameters(query_id, seed=seed, scale_factor=scale_factor)
            assert result.text and result.parameters
            assert result.text == qgen.generate(query_id, seed=seed, scale_factor=scale_factor)
            generated += 1
        recorded = tpch_random_by_seed().get(seed) if scale_factor == 1.0 and seed is not None else None
        if recorded is not None:
            for name, expected in recorded["p"].items():
                if name == "15":
                    continue
                query_id = 15 if name == "15a" else int(name)
                assert list(qgen.generate_with_parameters(query_id, seed=seed, scale_factor=1.0).parameters) == expected
    return generated


def replay_tpcds(dsqgen: NativeDSQGen, entry: dict[str, Any]) -> int:
    generated = 0
    for stream_id in range(entry["first_stream_id"], entry["first_stream_id"] + entry["streams"]):
        rngseed = power_parameter_seed(entry["seed"], stream_id)
        for query_id in range(1, 100):
            draw = dsqgen.draw(query_id, seed=rngseed, scale_factor=entry["scale_factor"])
            again = dsqgen.draw(query_id, seed=rngseed, scale_factor=entry["scale_factor"])
            assert draw.sql
            assert draw.parameters.values
            assert (draw.sql, draw.parameters.values, draw.parameters.wrapped) == (
                again.sql,
                again.parameters.values,
                again.parameters.wrapped,
            )
            generated += 1
    return generated


def test_replay_file_classes_a_known_number_of_entries_as_replayable() -> None:
    assert len(REPLAYABLE) == 8
    assert all(entry["benchmark"] in {"tpch", "tpcds"} for entry in REPLAYABLE)
    assert sum(len(entry["bundles"]) for entry in REPLAYABLE) == 39


@pytest.mark.parametrize(
    "entry",
    REPLAYABLE,
    ids=[
        f"{entry['benchmark']}-sf{entry['scale_factor']:g}-{entry['test_type']}-seed{entry['seed']}"
        f"-streams{entry['streams']}"
        for entry in REPLAYABLE
    ],
)
def test_recorded_bundle_parameters_replay_through_the_library(
    entry: dict[str, Any], qgen: NativeQGen, dsqgen: NativeDSQGen
) -> None:
    if entry["benchmark"] == "tpch":
        assert entry["seed"] is not None or entry["query_parameters"].startswith("qgen -d")
        generated = replay_tpch(qgen, entry)
        assert generated == 22 * max(1, len(entry["qgen_seeds"]))
        for seed in entry["qgen_seeds"]:
            assert 0 <= seed <= MAX_SEED
    else:
        assert entry["seed"] is not None
        assert replay_tpcds(dsqgen, entry) == 99 * entry["streams"]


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
    manifest_paths = list(output.rglob("_datagen_manifest.json"))
    assert len(manifest_paths) == 1
    manifest = json.loads(manifest_paths[0].read_text(encoding="utf-8"))
    assert manifest["generator_backend"] == "benchbox-datagen"
