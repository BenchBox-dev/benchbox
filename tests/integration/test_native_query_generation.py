from __future__ import annotations

import gzip
import hashlib
import json
import os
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


def test_tpcds_single_template_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    mismatches: list[str] = []
    flagged: set[tuple[str, float]] = set()
    matched = 0
    for record in read_records("tpcds_single"):
        if record.get("s"):
            continue
        name, seed, scale_factor = record["q"], record["seed"], record["sf"]
        draw = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
        again = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
        assert (draw.sql, draw.parameters.values) == (again.sql, again.parameters.values)
        if draw.parameters.wrapped:
            flagged.add((name, scale_factor))
            continue
        if digest(draw.sql) != record["h"] or dict(draw.parameters.values) != record["p"]:
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}")
        else:
            matched += 1
    assert not mismatches, mismatches[:10]
    assert {("46", 1.0), ("16", 10.0), ("73", 10.0)} <= flagged
    assert matched > 14_000


def test_tpcds_stream_template_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    mismatches: list[str] = []
    for record in read_records("tpcds_stream_template"):
        name, seed, stream = record["q"], record["seed"], record["stream"]
        draw = dsqgen.draw(name, seed=seed, scale_factor=1.0, stream_id=stream)
        if draw.parameters.wrapped:
            continue
        if digest(draw.sql) != record["h"] or dict(draw.parameters.values) != record["p"]:
            mismatches.append(f"q{name} seed {seed} stream {stream}")
    assert not mismatches, mismatches[:10]


def test_tpcds_stream_all_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    groups: dict[tuple[int | None, float], list[dict[str, Any]]] = {}
    for record in read_records("tpcds_stream_all"):
        groups.setdefault((record["seed"], record["sf"]), []).append(record)
    mismatches: list[str] = []
    checked = 0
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
                if entry.wrapped:
                    continue
                checked += 1
                if want is not None and digest(entry.sql) != want:
                    mismatches.append(f"seed {seed} sf {scale_factor} stream {record['stream']} q{order}: text")
                if isinstance(expected_parameters, dict) and entry.parameters != expected_parameters:
                    mismatches.append(f"seed {seed} sf {scale_factor} stream {record['stream']}: parameters")
    assert not mismatches, mismatches[:10]
    assert checked > 30_000


def test_tpcds_explicit_parameter_records_match_the_corpus(dsqgen: NativeDSQGen) -> None:
    mismatches: list[str] = []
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
        seeded = dsqgen.draw(name, seed=seed, scale_factor=scale_factor)
        if record.get("r") is not None and not seeded.parameters.wrapped and digest(seeded.sql) != record["r"]:
            mismatches.append(f"q{name} seed {seed} sf {scale_factor}: seeded round trip")
    assert not mismatches, mismatches[:10]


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
