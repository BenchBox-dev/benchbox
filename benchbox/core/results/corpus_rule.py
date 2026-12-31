from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, Decimal
from fractions import Fraction
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

DATA_PATH = Path(__file__).with_name("corpus_rule_data.json")
RETAINED_OBT_NO_REFERENCE_DIGESTS = frozenset(
    {
        "01ebc97013cce9f0afae4b2d2b7ec6889abfba5a4634e59f85ba477d7909d9f5",
        "efc25e03e05fd863d01ea49938fbaaac3eda59e7ba98a91d3cdce39d9cf2ff2d",
        "a960b2c762b1c41d0a18981e1bd5902c0030e3ed684c6272badc2a3498a01363",
        "efe0035ece7ff5f1877b19f8f97795f2566185f19fb85fe00e58f2ab1a5b9327",
        "a7bcedee34bd4bfb9745a3b28ddf8499431a035839f53176f8c660590a0af4fb",
        "8b8ab94a8a4b34450806828aede51f8a64899318bc285ca488836d8308b80b73",
        "64df371e9406ef847e277129a977d1c9001a6a8515d93e78d2edfa663508d27b",
        "ee9edcdb513d4ff5fe3a3d2cdf6c74bbe40f2d25b80bec1592227ce8973f5574",
        "2290648c3f47bd71e35f7347b1a93cf61e344a1a17e4ab57f36929d48a0d51f3",
        "58777e124eb8ef8fe8a75516166a6678665ee9bfecd617095ef695fe74849932",
        "cca2d114f97a54e6a1d5c59c8aeafd9b334096f857ecd380812d02d5496d7b72",
    }
)


RETAINED_LEGACY_OBT_DIGESTS = frozenset(
    {
        "0d576c05c00b8f0aeafcff64464c38f6fee48b269b4cff69f99b55c08a5a5d1e",
        "1b4c236aecfbf1d4048ea6a6a652215aaa891452b75dfd1d8a1a1a5573fc3f45",
        "245990ab6592fe7237477a28929f3532f7cbb24073bb499cb532e9797b6df989",
        "3596a78e818b1af79e282dfdf944b3318cf0eff3ace68401fe9dbbfdd9f00ddb",
        "7769420b13db05ce09210c3a98266dc24bd2ec84134ac724023fe764f4cae68f",
        "e3c5abd8d65b53b6979639fe957246c70373fd6c60e4ab225df68e36294aff5b",
        "8cad51b88f970a7f5eb9d45b08470362ea768da2086929bef0ad7843328547ff",
        "97cb3ba70e3ada1aa81eff6cd46d7e1f54e0bb6f5fd68661a2e5a9707e7d295b",
        "9ee395192edf85a69b6d4e5c2351944a56076c6af59029cb469b36fce5036abe",
        "a02a05172e0c3c49ba6c78cb52c889153883009f857dc31d5353bb89b1afc80f",
        "a940d0de8a4cb6d11218a470065820af695f9a5e7739b00aceb0dfcb0176a3d1",
        "b4f7d181ae45862d367ed8c069548ad8006e2379b139b6d75781decb2e7f5c70",
        "b555d672a5b7cd66d568dc5d94ecd1452fbc7983fda41472095e231dc5182ade",
        "c67db0b33b689ddcf6bec21b9d0ccaebeeb220cf90f42e543c15bb60252417ea",
        "c7d909e6896ded8f9d4c932d2ecff10757bd3751290b924781f3e3290174fb61",
        "cbae49f3727180e9f8d4599af1e6528cec28f8b3eb02a153f4a609ced6b14781",
        "d4d215bb92fe9d2f0d6c8f1631c1affe71c7e87a75ab1b78db15356f9c601055",
        "f4b0ca8133b832630147e7d7e89debcdf3a0179c3499f8a584c4467f7fd6ac6c",
        "f8e264b46620da9d60daf831bc756e3267d23514526d814830ec42ff33b7d189",
    }
)


def obt_archive_digest(payload: Mapping[str, Any]) -> str | None:
    benchmark = payload.get("benchmark")
    if not isinstance(benchmark, dict) or benchmark.get("id") != "tpcds_obt":
        return None
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def retained_legacy_obt(payload: Mapping[str, Any]) -> bool:
    return obt_archive_digest(payload) in RETAINED_LEGACY_OBT_DIGESTS


def retained_obt_no_reference(payload: Mapping[str, Any]) -> bool:
    return obt_archive_digest(payload) in RETAINED_OBT_NO_REFERENCE_DIGESTS


def _load_sibling(name: str, directory: Path | None = None) -> ModuleType:
    path = (directory or Path(__file__).parent) / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_benchbox_corpus_rule_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_QUERY_STATUS = _load_sibling("query_status")
_SCHEMA_POLICY = _load_sibling("schema_policy")
_COMPARISON_IDENTITY = _load_sibling("comparison_identity")


def _load_shared(name: str) -> ModuleType:
    here = Path(__file__).resolve().parent
    directory = next(
        (candidate for candidate in (here, here.parent.parent / "utils") if (candidate / f"{name}.py").is_file()), here
    )
    return _load_sibling(name, directory)


_CONTRACT_REGISTRY = _load_shared("datagen_contract_registry")
_FROZEN_HISTORY = _load_shared("datagen_frozen_history")
ENTRIES_FIELD = _CONTRACT_REGISTRY.ENTRIES_FIELD
BUNDLE_FIELD = _CONTRACT_REGISTRY.BUNDLE_FIELD
PURPOSE_CORPUS = _CONTRACT_REGISTRY.PURPOSE_CORPUS
PURPOSE_INTEGRITY = _CONTRACT_REGISTRY.PURPOSE_INTEGRITY
PURPOSE_QUERY_GENERATION = _CONTRACT_REGISTRY.PURPOSE_QUERY_GENERATION
query_generator_entries_known = _CONTRACT_REGISTRY.query_generator_entries_known
bundle_entries_known = _CONTRACT_REGISTRY.bundle_entries_known
TPCDI_VERIFIED_NATIVE_VERSIONS = _FROZEN_HISTORY.TPCDI_VERIFIED_NATIVE_VERSIONS
VERIFIED_QUERY_GENERATOR_VERSIONS = _FROZEN_HISTORY.VERIFIED_QUERY_GENERATOR_VERSIONS

PHASE_POWER = "power"
PHASE_THROUGHPUT = "throughput"
PHASE_REFRESH = "refresh"
PHASE_OTHER_TIMED = "other_timed"
TIMED_PHASES = frozenset({PHASE_POWER, PHASE_THROUGHPUT, PHASE_REFRESH, PHASE_OTHER_TIMED})

CLASS_FULL_SPEC = "full_spec"
CLASS_PARTIAL = "partial"
CLASS_POWER_ONLY = "power_only"
CLASS_THROUGHPUT_ONLY = "throughput_only"
CLASS_SUBSCALE = "subscale"
CLASS_NONSTANDARD_SCALE = "nonstandard_scale"
CLASS_NONE = "none"
CLASS_UNDETERMINED = "undetermined"

LANE_COMBINED = "combined"
LANE_POWER_ONLY = "power_only"
LANE_THROUGHPUT = "throughput"
LANE_SUBSCALE = "subscale"
LANE_OWN = "own"

SCORE_QPH_AND_POWER = "qph_and_power_at_size"
SCORE_FROM_TIMINGS = "from_timings"
SCORE_POWER_QUERY_TIMINGS_ONLY = "power_at_size_from_query_timings_only"
SCORE_POWER_FROM_TIMINGS = "power_at_size_from_timings"
SCORE_THROUGHPUT_FROM_TIMINGS = "throughput_from_timings"
SCORE_TIMINGS_ONLY = "timings_only"
SCORE_OWN = "own"
SCORE_TPC_DI_RPS = "tpc_di_rps"

HELD_NO_TIMED_PHASE = "no_timed_phase"
HELD_GATEWAY_ROUTED = "gateway_routed"
HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR = "unverified_native_query_generator"
HELD_KNOWN_DEFECT = "known_defect"
HELD_FAILED_VALIDATION = "failed_validation"
HELD_RETIRED_XML_READER = "retired_xml_reader"
HELD_RETIRED_TABLE_PUBLICATION = "retired_table_publication"
HELD_RETIRED_MARKET_HISTORY = "retired_market_history"

BAND_STANDARD = "standard"
BAND_SUBSCALE = "subscale"
BAND_NONSTANDARD = "nonstandard"

KIND_TPC = "tpc"
KIND_TPCDI = "tpcdi"
TPCDI_RESULT_LABEL = "Derived from TPC-DI. Not an audited TPC result; not comparable to TPC Benchmark Results."
KIND_OTHER = "other"

MISSING_PHASES = "phases"
MISSING_BENCHMARK = "benchmark"
MISSING_SCALE_FACTOR = "scale_factor"
MISSING_SCALE_REGISTRY = "scale_registry_entry"
MISSING_STREAMS = "streams"
MISSING_TPCDI_RULE = "tpcdi_admission_rule"

TPCDI_RESULT_BLOCK_MISSING = "The benchmark.tpcdi block is missing."
TPCDI_DIGEST_NOT_ACCEPTED = "The ETL provenance digest is not accepted for the shipped TPC-DI profile yet."
TPCDI_SCALE_MISSING = "The scale factor is missing."
TPCDI_CLOSED_REFUSAL = "TPC-DI results are not accepted until BenchBox reopens TPC-DI."
TPCDI_BUNDLE_REFUSAL = "TPC-DI bundles are not accepted while BenchBox reworks TPC-DI."
TPCDI_CLOSED_STATUS = "document_only"
TPCDI_UPDATE_LIMIT_SECONDS = 3600
TPCDI_INCREMENTAL_TARGET_SECONDS = 1800
TPCDI_TENTHS_PER_SECOND = 10
TPCDI_ELAPSED_KEYS = ("eh", "ei1", "ei2")
TPCDI_ROW_COUNT_KEYS = ("rh", "ri1", "ri2")
TPCDI_TIMED_ROWS = ("TDI_HISTORICAL", "TDI_INCREMENTAL_1", "TDI_INCREMENTAL_2")
TPCDI_MONOTONIC_SLACK_SECONDS = 1e-3
TPCDI_TIMED_ROW_REL_TOL = 1e-6
TPCDI_VISIBILITY_PAIRS = (
    ("Visibility_1", "phase_start"),
    ("Visibility_2", "interval"),
    ("Visibility_2", "boundary"),
    ("Visibility_1", "audit"),
)

DELEGATE_TPCDI = "tpcdi"

NON_CLEAN_VALIDATION_STATUSES = frozenset(
    {"failed", "interrupted", "timed_out", "partial", "error", "not_run", "not_validated", "uncertain", "unknown"}
)

NON_CLEAN_TRANSLATION_STATUSES = frozenset({"fallback", "failed"})

BENCHMARK_LABELS = {"tpch": "TPC-H", "tpcds": "TPC-DS"}
CLASS_WORDS = {
    CLASS_FULL_SPEC: "Full specification run: power, throughput and refresh",
    CLASS_PARTIAL: "Partial run: not every required phase ran",
    CLASS_POWER_ONLY: "Power test only",
    CLASS_THROUGHPUT_ONLY: "Throughput test only",
    CLASS_SUBSCALE: "Subscale",
}
NONSTANDARD_SCALE_LABEL = "Non-standard scale: compared only at the same scale"
ROW_COUNTS_NOT_CHECKED_LABEL = "Row counts not checked"
SINGLE_ITERATION_LABEL = "Single iteration"
MIN_MEASURED_ITERATIONS = 3
MEDIAN_OF_RUNS_LABEL = "Median of {runs} runs; individual runs not published"
HELD_LABELS = {
    HELD_GATEWAY_ROUTED: "Not ranked: routed through a gateway",
    HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR: "Not ranked: queries generated by a benchbox-datagen version without parity evidence",
    HELD_KNOWN_DEFECT: "Not ranked: known defect",
    HELD_FAILED_VALIDATION: "Not ranked: validation did not pass",
}


class RetiredStrategy(NamedTuple):
    platform: str | None
    field: str
    value: str
    held_reason: str
    label: str


_RETIRED_PUBLICATION_LABEL = (
    "Not ranked: published its tables by swapping them, which hid them from other sessions; "
    "not comparable with current results"
)
RETIRED_STRATEGIES = (
    RetiredStrategy(
        None,
        "xml",
        "webbed",
        HELD_RETIRED_XML_READER,
        "Not ranked: measured with an XML reader BenchBox no longer uses; not comparable with current results",
    ),
    RetiredStrategy("starrocks", "apply", "shadow_swap", HELD_RETIRED_TABLE_PUBLICATION, _RETIRED_PUBLICATION_LABEL),
    RetiredStrategy("doris", "apply", "shadow_swap", HELD_RETIRED_TABLE_PUBLICATION, _RETIRED_PUBLICATION_LABEL),
)
_SF3_MARKET_HISTORY_SELF_JOIN_RUNS = (
    ("5484ad8d", "2026-12-20T05:41:57.761620"),
    ("08a780dd", "2026-12-23T10:23:38.897740"),
    ("5e494e70", "2026-12-24T08:14:26.462213"),
)
_RETIRED_LABELS = {
    **{row.held_reason: row.label for row in RETIRED_STRATEGIES},
    HELD_RETIRED_MARKET_HISTORY: "Not ranked: the earlier market history query is not comparable with the current one",
}
RETIRED_HELD_REASONS = frozenset(_RETIRED_LABELS)
HELD_LABELS.update(_RETIRED_LABELS)


def derived_results_disclaimer(benchmark: str) -> str:
    return (
        f"Derived from {benchmark}. These results do not comply with the {benchmark} Specification "
        f"and must not be compared with official {benchmark} results."
    )


@dataclass(frozen=True)
class Facts:
    benchmark: str | None
    scale_factor: float | None
    phases: frozenset[str] | None
    streams: int | None = None
    gateway_routed: bool = False
    known_defect: bool = False
    validation_failed: bool = False
    row_counts_checked: bool = True
    public_validation_refused: bool = False
    measured_iterations: int | None = None
    unverified_native_query_generator: bool = False
    tpcdi_problems: tuple[str, ...] | None = None
    median_of_runs: int | None = None
    retired_strategy: str | None = None


@dataclass(frozen=True)
class Outcome:
    class_name: str
    public_admission: bool
    maintainer_admission: bool
    lanes: tuple[str, ...]
    score_source: str | None
    labels: tuple[str, ...]
    held_reason: str | None = None
    missing_facts: tuple[str, ...] = ()
    row: str | None = None

    @property
    def ranked(self) -> bool:
        return bool(self.lanes) and self.held_reason is None and self.class_name != CLASS_UNDETERMINED


@dataclass(frozen=True)
class Context:
    kind: str | None
    band: str | None
    streams_ok: bool | None
    power: bool
    throughput: bool
    refresh: bool
    timed: bool
    registry_known: bool


@dataclass(frozen=True)
class Row:
    name: str
    matches: Callable[[Context], bool]
    class_name: str
    public_admission: bool
    maintainer_admission: bool
    lanes: tuple[str, ...]
    score_source: str | None
    delegate: str | None = None


def _standard_tpc(context: Context) -> bool:
    return context.kind == KIND_TPC and context.band == BAND_STANDARD


RULE_TABLE: tuple[Row, ...] = (
    Row("no_timed_phase", lambda c: not c.timed, CLASS_NONE, False, False, (), None),
    Row("tpcdi", lambda c: c.kind == KIND_TPCDI, CLASS_NONE, False, False, (), None, DELEGATE_TPCDI),
    Row(
        "tpc_subscale",
        lambda c: c.kind == KIND_TPC and c.band == BAND_SUBSCALE,
        CLASS_SUBSCALE,
        False,
        True,
        (LANE_SUBSCALE,),
        SCORE_POWER_FROM_TIMINGS,
    ),
    Row(
        "nonstandard_scale",
        lambda c: c.band == BAND_NONSTANDARD,
        CLASS_NONSTANDARD_SCALE,
        True,
        True,
        (),
        SCORE_TIMINGS_ONLY,
    ),
    Row(
        "tpc_full_spec",
        lambda c: _standard_tpc(c) and c.power and c.throughput and c.refresh and c.streams_ok is True,
        CLASS_FULL_SPEC,
        True,
        True,
        (LANE_COMBINED,),
        SCORE_QPH_AND_POWER,
    ),
    Row(
        "tpc_power_throughput_partial",
        lambda c: _standard_tpc(c) and c.power and c.throughput and (not c.refresh or c.streams_ok is False),
        CLASS_PARTIAL,
        True,
        True,
        (LANE_POWER_ONLY, LANE_THROUGHPUT),
        SCORE_FROM_TIMINGS,
    ),
    Row(
        "tpc_power_refresh_partial",
        lambda c: _standard_tpc(c) and c.power and c.refresh and not c.throughput,
        CLASS_PARTIAL,
        True,
        True,
        (LANE_POWER_ONLY,),
        SCORE_POWER_QUERY_TIMINGS_ONLY,
    ),
    Row(
        "tpc_power_only",
        lambda c: _standard_tpc(c) and c.power and not c.throughput and not c.refresh,
        CLASS_POWER_ONLY,
        True,
        True,
        (LANE_POWER_ONLY,),
        SCORE_POWER_FROM_TIMINGS,
    ),
    Row(
        "tpc_throughput_only",
        lambda c: _standard_tpc(c) and c.throughput and not c.power,
        CLASS_THROUGHPUT_ONLY,
        True,
        True,
        (LANE_THROUGHPUT,),
        SCORE_THROUGHPUT_FROM_TIMINGS,
    ),
    Row(
        "tpc_no_ranked_phase",
        lambda c: _standard_tpc(c) and not c.power and not c.throughput,
        CLASS_PARTIAL,
        True,
        True,
        (),
        None,
    ),
    Row(
        "other_standard_scale",
        lambda c: c.kind == KIND_OTHER and c.band == BAND_STANDARD,
        CLASS_NONE,
        True,
        True,
        (LANE_OWN,),
        SCORE_OWN,
    ),
)


@cache
def load_data(path: Path = DATA_PATH) -> Mapping[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["schema_version"] != 1 or not isinstance(data["scales"], dict) or not data["scales"]:
            raise ValueError("invalid corpus rule data")
        return data
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(
            "corpus rule data benchbox/core/results/corpus_rule_data.json is missing or unreadable"
        ) from error


def min_throughput_streams(data: Mapping[str, Any] | None = None) -> int:
    data = data if data is not None else load_data()
    return int(data["min_throughput_streams"])


def row_count_reference_exists(
    benchmark_id: Any, scale_factor: Any, data: Mapping[str, Any] | None = None, *, dataframe: bool = False
) -> bool:
    data = data if data is not None else load_data()
    benchmark = normalize_benchmark_id(benchmark_id)
    scale = _scale_value(scale_factor)
    if benchmark is None or scale is None or not math.isfinite(scale):
        return False
    if dataframe and benchmark == "tpcds_obt":
        return False
    scales = data["row_count_reference_scales"].get(benchmark, ())
    return any(abs(scale - recorded) < 1e-9 for recorded in scales)


BENCHMARK_ALIASES = {"star_schema": "ssb"}


def normalize_benchmark_id(benchmark_id: Any) -> str | None:
    if not isinstance(benchmark_id, str) or not benchmark_id.strip():
        return None
    lowered = benchmark_id.strip().lower()
    squashed = "".join(character for character in lowered if character.isalnum())
    if squashed in ("tpch", "tpcds", "tpcdi"):
        return squashed
    return BENCHMARK_ALIASES.get(lowered, lowered)


def is_vector_search_section(benchmark: Mapping[str, Any]) -> bool:
    candidate = benchmark.get("id") or benchmark.get("name", "")
    squashed = re.sub(r"[ _-]+", "_", str(candidate).strip().lower()).removesuffix("_benchmark")
    return normalize_benchmark_id(squashed) == "vector_search"


def _scale_value(scale_factor: Any) -> float | None:
    if isinstance(scale_factor, bool) or not isinstance(scale_factor, int | float):
        return None
    return float(scale_factor)


def is_standard_scale(benchmark_id: Any, scale_factor: float, data: Mapping[str, Any] | None = None) -> bool | None:
    data = data if data is not None else load_data()
    benchmark = normalize_benchmark_id(benchmark_id)
    entry = data["scales"].get(benchmark)
    if entry is None:
        return None
    return math.isfinite(scale_factor) and any(abs(scale_factor - option) < 1e-9 for option in entry["standard"])


def is_test_scale(benchmark_id: Any, scale_factor: float, data: Mapping[str, Any] | None = None) -> bool:
    data = data if data is not None else load_data()
    entry = data["scales"].get(normalize_benchmark_id(benchmark_id))
    return (
        entry is not None
        and math.isfinite(scale_factor)
        and any(abs(scale_factor - option) < 1e-9 for option in entry.get("test", ()))
    )


def _scale_band(benchmark: str, scale: float, data: Mapping[str, Any]) -> str | None:
    if benchmark in data["tpc_benchmarks"] and 0 < scale < 1.0:
        return BAND_SUBSCALE
    standard = is_standard_scale(benchmark, scale, data)
    if standard is None:
        return None
    return BAND_STANDARD if standard else BAND_NONSTANDARD


def _streams_ok(benchmark: str, scale: float, streams: int | None, data: Mapping[str, Any]) -> bool | None:
    minima = data["stream_minimum"].get(benchmark, {})
    minimum = next((value for key, value in minima.items() if abs(float(key) - scale) < 1e-9), None)
    if streams is None or minimum is None:
        return None
    return streams >= minimum


def build_context(facts: Facts, data: Mapping[str, Any] | None = None) -> Context:
    data = data if data is not None else load_data()
    phases = facts.phases or frozenset()
    benchmark = normalize_benchmark_id(facts.benchmark)
    kind: str | None = None
    band: str | None = None
    streams_ok: bool | None = None
    registry_known = False
    if benchmark is not None:
        if benchmark in data["tpc_benchmarks"]:
            kind = KIND_TPC
        elif benchmark == "tpcdi":
            kind = KIND_TPCDI
        else:
            kind = KIND_OTHER
        registry_known = benchmark in data["scales"]
        scale = _scale_value(facts.scale_factor)
        if scale is not None:
            band = _scale_band(benchmark, scale, data)
            streams_ok = _streams_ok(benchmark, scale, facts.streams, data)
    return Context(
        kind=kind,
        band=band,
        streams_ok=streams_ok,
        power=PHASE_POWER in phases,
        throughput=PHASE_THROUGHPUT in phases,
        refresh=PHASE_REFRESH in phases,
        timed=bool(phases & TIMED_PHASES),
        registry_known=registry_known,
    )


def missing_facts(facts: Facts, context: Context) -> tuple[str, ...]:
    if facts.phases is None:
        return (MISSING_PHASES,)
    if normalize_benchmark_id(facts.benchmark) is None:
        return (MISSING_BENCHMARK,)
    if _scale_value(facts.scale_factor) is None:
        return (MISSING_SCALE_FACTOR,)
    if not context.registry_known or context.band is None:
        return (MISSING_SCALE_REGISTRY,)
    if (
        _standard_tpc(context)
        and context.power
        and context.throughput
        and context.refresh
        and context.streams_ok is None
    ):
        return (MISSING_STREAMS,)
    return ()


def _undetermined(missing: tuple[str, ...], row: str | None = None) -> Outcome:
    return Outcome(CLASS_UNDETERMINED, False, False, (), None, (), None, missing, row)


def carries_tpcdi_evidence(benchmark: Any) -> bool:
    return isinstance(benchmark, Mapping) and (
        "tpcdi" in benchmark
        or normalize_benchmark_id(benchmark.get("id")) == "tpcdi"
        or normalize_benchmark_id(benchmark.get("name")) == "tpcdi"
    )


def _tpcdi_scale_problem(data: Mapping[str, Any]) -> str | None:
    benchmark = data.get("benchmark")
    scale = _scale_value(benchmark.get("scale_factor")) if isinstance(benchmark, Mapping) else None
    if scale is None:
        return TPCDI_SCALE_MISSING
    return None if math.isfinite(scale) and scale > 0 else "The scale factor must be finite and positive."


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _names(value: Any) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _tpcdi_audit_problems(audit: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    total, ok = audit.get("tests_total"), audit.get("tests_ok")
    counted = isinstance(total, int) and isinstance(ok, int)
    if not counted:
        problems.append("The audit test counts are missing.")
    elif total == 0:
        problems.append("The audit ran no tests.")
    elif ok != total:
        problems.append(f"The audit passed {ok} of {total} tests.")
    failed, excluded = audit.get("failed"), audit.get("excluded")
    if not isinstance(failed, list) or failed:
        problems.append(f"The audit has failed tests: {', '.join(_names(failed)) or 'unreadable'}.")
    if not isinstance(excluded, list) or excluded:
        problems.append(f"The audit excluded tests: {', '.join(_names(excluded)) or 'unreadable'}.")
    complete = counted and total > 0 and ok == total
    if (audit.get("status") == "OK") != complete:
        problems.append(f"The audit status {audit.get('status')!r} disagrees with the recorded test counts.")
    return problems


def _audit_row_key(row: Any) -> tuple[str, int | None] | None:
    if not isinstance(row, Mapping) or not isinstance(row.get("test"), str):
        return None
    batch = row.get("batch")
    if batch is None or (isinstance(batch, int) and not isinstance(batch, bool)):
        return row["test"], batch
    return None


def _audit_row_label(key: tuple[str, int | None]) -> str:
    return key[0] if key[1] is None else f"{key[0]} (batch {key[1]})"


def _audit_row_order(key: tuple[str, int | None]) -> tuple[str, int]:
    return key[0], -1 if key[1] is None else key[1]


def _named_sample(keys: Sequence[tuple[str, int | None]]) -> str:
    shown = ", ".join(_audit_row_label(key) for key in sorted(keys, key=_audit_row_order)[:5])
    return shown + (f" and {len(keys) - 5} more" if len(keys) > 5 else "")


def tpcdi_execution_mode(data: Mapping[str, Any]) -> str | None:
    config = _mapping(data.get("config"))
    execution = _mapping(data.get("execution"))
    platform = _mapping(_mapping(data.get("platform")).get("config"))
    return consistent_tpcdi_mode(
        config.get("mode"),
        execution.get("mode"),
        config.get("execution_mode"),
        execution.get("execution_mode"),
        platform.get("execution_mode"),
    )


def consistent_tpcdi_mode(*declarations: Any) -> str | None:
    mode = None
    for value in declarations:
        if value is not None:
            if value not in ("sql", "dataframe") or (mode is not None and value != mode):
                return None
            mode = value
    return mode


def _tpcdi_audit_receipt_problems(
    data: Mapping[str, Any],
    audit: Mapping[str, Any],
    inventory: Mapping[str, Any],
    platform: str,
    version: Any,
) -> list[str]:
    problems: list[str] = []
    mode = tpcdi_execution_mode(data)
    roles = _mapping(inventory.get("roles_by_mode"))
    role = audit.get("engine")
    if role not in roles.values():
        problems.append("The audit engine is not a known TPC-DI audit role.")
    elif roles.get(mode) != role:
        problems.append("The audit engine role does not match the run mode.")
    substitutions = audit.get("substitutions")
    if (
        not isinstance(substitutions, list)
        or substitutions != inventory.get("substitutions")
        or any(type(_mapping(step).get("occurrences")) is not int for step in substitutions)
    ):
        problems.append("The audit substitutions do not match the shipped TPC-DI audit SQL pre-steps.")
    if not _predates_audit_receipt(inventory, platform, mode, version):
        accepted = _accepted_for(inventory.get("accepted_audit_receipts"), platform, mode)
        modifications = audit.get("approved_modifications")
        paired = [
            receipt["modifications"]
            for receipt in accepted
            if receipt["sql_sha256"] == audit.get("executed_sql_sha256")
        ]
        if not accepted:
            problems.append("The platform's executed audit SQL digest is missing from the rule data.")
        elif not paired:
            problems.append("The executed audit SQL receipt is missing or does not match the shipped TPC-DI profile.")
        elif modifications not in paired and modifications in [receipt["modifications"] for receipt in accepted]:
            problems.append("The audit modifications do not belong to the executed audit SQL receipt.")
    return problems


def _tpcdi_audit_detail_problems(audit: Mapping[str, Any], inventory: Mapping[str, Any]) -> list[str]:
    expected_tests = inventory.get("tests")
    if not isinstance(expected_tests, Mapping) or not isinstance(inventory.get("sql_sha256"), str):
        return ["The expected TPC-DI audit inventory is missing from the rule data."]
    problems: list[str] = []
    if audit.get("sql_sha256") != inventory["sql_sha256"]:
        problems.append("The audit SQL is not the shipped TPC-DI audit SQL.")
    rows = audit.get("tests")
    if not isinstance(rows, list):
        return [*problems, "The audit test details are missing."]
    keys = [_audit_row_key(row) for row in rows]
    if None in keys:
        problems.append("The audit test details have a row without a test name or a whole-number batch.")
    recorded = [key for key in keys if key is not None]
    expected = {(name, batch) for name, batches in expected_tests.items() for batch in batches}
    duplicated = sorted({key for key in recorded if recorded.count(key) > 1}, key=_audit_row_order)
    if duplicated:
        problems.append(f"The audit repeats tests: {_named_sample(duplicated)}.")
    missing = [key for key in expected if key not in set(recorded)]
    if missing:
        problems.append(
            f"The audit is missing {len(missing)} of the {len(expected)} tests in the appendix SQL: "
            f"{_named_sample(missing)}."
        )
    unknown = [key for key in set(recorded) if key not in expected]
    if unknown:
        problems.append(f"The audit has tests the appendix SQL does not define: {_named_sample(unknown)}.")
    passed = sum(
        isinstance(row, Mapping) and row.get("evaluable") is True and row.get("result") == "OK" for row in rows
    )
    if (audit.get("tests_total"), audit.get("tests_ok")) != (len(rows), passed):
        problems.append("The audit test counts do not match the test details.")
    return problems


def _tpcdi_approved_modification_problems(
    audit: Mapping[str, Any], inventory: Mapping[str, Any], platform: str, mode: str | None
) -> list[str]:
    receipts = _accepted_for(inventory.get("accepted_audit_receipts"), platform, mode)
    recorded = [_mapping(receipt).get("modifications") for receipt in receipts]
    sequences = [sequence for sequence in recorded if isinstance(sequence, list)]
    if not sequences or len(sequences) != len(recorded):
        return ["The approved audit modifications registry is missing from the rule data."]
    registry = [item for sequence in sequences for item in sequence]
    modifications = audit.get("approved_modifications")
    if not isinstance(modifications, list):
        return ["The audit approved modifications are missing or not a list."]
    problems: list[str] = []
    repeated = sorted({str(item) for item in modifications if modifications.count(item) > 1})
    if repeated:
        problems.append(f"The audit repeats approved modifications: {', '.join(repeated)}.")
    unknown = sorted({str(item) for item in modifications if item not in registry})
    if unknown:
        problems.append(f"The audit names modifications that are not in the approved registry: {', '.join(unknown)}.")
    elif not repeated and modifications not in sequences:
        problems.append("The audit modifications do not match the platform's approved sequence.")
    return problems


def _tpcdi_update_problems(block: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    reported = _mapping(_mapping(block.get("timing")).get("reported_seconds"))
    for key, label in (("ei1", "first"), ("ei2", "second")):
        seconds = _number(reported.get(key))
        if seconds is None:
            problems.append(f"The reported time of the {label} incremental update is missing.")
        elif seconds > TPCDI_UPDATE_LIMIT_SECONDS:
            problems.append(
                f"The {label} incremental update took {seconds:g} s, over the {TPCDI_UPDATE_LIMIT_SECONDS} s limit."
            )
    updates = _mapping(block.get("validity")).get("incremental_updates")
    for update in updates if isinstance(updates, list) else ():
        if isinstance(update, Mapping) and update.get("over_limit"):
            problems.append(
                f"The incremental update for BatchID {update.get('batch_id')} is over the "
                f"{TPCDI_UPDATE_LIMIT_SECONDS} s limit."
            )
    return problems


def _tpcdi_visibility_problems(visibility: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    for key in ("missing", "late"):
        entries = visibility.get(key)
        if not isinstance(entries, list):
            problems.append(f"The visibility {key} list is missing.")
        elif entries:
            problems.append(f"Visibility evidence has {len(entries)} {key} entries.")
    interval, lateness = (
        _number(visibility.get("interval_seconds")),
        _number(visibility.get("allowed_lateness_seconds")),
    )
    gaps = visibility.get("gaps")
    if interval is None or lateness is None or not isinstance(gaps, list):
        problems.append("The visibility interval or gaps are missing.")
    else:
        for gap in gaps:
            seconds = _number(_mapping(gap).get("seconds"))
            if seconds is not None and seconds < 0:
                problems.append("A visibility gap has a negative duration.")
            if seconds is None or seconds > interval + lateness:
                problems.append(
                    f"The visibility gap from {_mapping(gap).get('from')} to {_mapping(gap).get('to')} "
                    f"is over {interval + lateness:g} s."
                )
            if _mapping(gap).get("late") is not False:
                problems.append(
                    f"The visibility gap from {_mapping(gap).get('from')} to {_mapping(gap).get('to')} is marked late."
                )
    raw = visibility.get("executions")
    executions = [_mapping(item) for item in raw] if isinstance(raw, list) else []
    if any(item.get("error") for item in executions):
        problems.append("A visibility query failed.")
    if not any(item.get("trigger") == "audit" for item in executions):
        problems.append("No visibility query ran in the audit phase.")
    return problems


def _tpcdi_visibility_constant_problems(visibility: Mapping[str, Any], reference: Mapping[str, Any]) -> list[str]:
    interval, lateness = _number(reference.get("interval_seconds")), _number(reference.get("allowed_lateness_seconds"))
    if interval is None or lateness is None:
        return ["The expected TPC-DI visibility constants are missing from the rule data."]
    problems: list[str] = []
    if _number(visibility.get("interval_seconds")) != interval:
        problems.append(f"The visibility interval does not match the {interval:g} s reference.")
    if _number(visibility.get("allowed_lateness_seconds")) != lateness:
        problems.append(f"The visibility allowed lateness does not match the {lateness:g} s reference.")
    return problems


def _tpcdi_visibility_window_problems(
    window: Sequence[tuple[str, str, float, float, bool]], gaps: Sequence[Any]
) -> list[str]:
    problems: list[str] = []
    if sum(execution[:2] == ("Visibility_1", "phase_start") for execution in window) != 1:
        problems.append("The visibility evidence does not show exactly one phase-start Visibility_1 query.")
    elif window[0][:2] != ("Visibility_1", "phase_start"):
        problems.append("The first visibility query must be the phase-start Visibility_1 query.")
    if not any(execution[0] == "Visibility_2" for execution in window):
        problems.append("No Visibility_2 query ran during the incremental updates.")
    previous_label = "incremental update 1 start"
    counters: dict[str, int] = {}
    for index, ((kind, trigger, *_timing), raw_gap) in enumerate(zip(window, gaps), start=1):
        counters[kind] = counters.get(kind, 0) + 1
        label = f"{kind} #{counters[kind]} ({trigger})"
        gap = _mapping(raw_gap)
        if (gap.get("from"), gap.get("to")) != (previous_label, label):
            problems.append(f"The visibility gap {index} labels do not match the recorded executions.")
        previous_label = label
    gap = _mapping(gaps[-1])
    if (gap.get("from"), gap.get("to")) != (previous_label, "incremental update 2 end"):
        problems.append("The last visibility gap labels do not match the recorded executions.")
    return problems


def _tpcdi_visibility_schedule_problems(visibility: Mapping[str, Any], timing: Mapping[str, Any]) -> list[str]:
    raw, raw_gaps = visibility.get("executions"), visibility.get("gaps")
    if not isinstance(raw, list) or not isinstance(raw_gaps, list):
        return []
    executions: list[tuple[str, str, float, float, bool]] = []
    problems: list[str] = []
    for item in raw:
        entry = _mapping(item)
        start = _number(entry.get("start_monotonic_seconds"))
        end = _number(entry.get("end_monotonic_seconds"))
        seconds = _number(entry.get("seconds"))
        if start is None or end is None or seconds is None:
            return ["A visibility execution has a missing or non-numeric time."]
        if end < start or seconds != end - start:
            problems.append("A visibility execution's seconds do not match its start and end.")
        pair = (entry.get("kind"), entry.get("trigger"))
        if pair not in TPCDI_VISIBILITY_PAIRS:
            problems.append(f"A visibility execution has a kind and trigger the runner does not produce: {pair}.")
        executions.append((str(pair[0]), str(pair[1]), start, end, entry.get("error") is None))
    if any(after[2] < before[2] for before, after in zip(executions, executions[1:])):
        problems.append("The visibility executions are not in start order.")
    interval = _number(visibility.get("interval_seconds"))
    if interval is not None and any(
        after[1] == "interval" and after[2] < before[2] + interval - TPCDI_MONOTONIC_SLACK_SECONDS
        for before, after in zip(executions, executions[1:])
    ):
        problems.append("An interval visibility query started before the next interval was due.")
    gaps = [_number(_mapping(gap).get("seconds")) for gap in raw_gaps]
    in_updates = [execution for execution in executions if execution[1] != "audit" and execution[4]]
    if not any(execution[:2] == ("Visibility_2", "boundary") for execution in in_updates):
        problems.append("The visibility evidence has no successful boundary Visibility_2 query.")
    count = len(gaps) - 1
    if None in gaps or count < 1 or count > len(in_updates):
        return [*problems, "The visibility gaps do not match the recorded executions."]
    window = in_updates[:count]
    problems.extend(_tpcdi_visibility_window_problems(window, raw_gaps))
    for index in range(1, count):
        if gaps[index] != window[index][2] - window[index - 1][2]:
            problems.append(f"The visibility gap {index + 1} does not match the execution start times.")
    update_end = window[-1][2] + gaps[count]
    update_start = window[0][2] - gaps[0]
    measured = _mapping(timing.get("monotonic_seconds"))
    first, second = _number(measured.get("ei1")), _number(measured.get("ei2"))
    if first is not None and any(
        execution[1] == "boundary" and execution[2] < update_start + first - TPCDI_MONOTONIC_SLACK_SECONDS
        for execution in in_updates
    ):
        problems.append("A boundary visibility query started before the first incremental update ended.")
    if (
        first is not None
        and second is not None
        and abs((update_end - update_start) - (first + second)) > TPCDI_MONOTONIC_SLACK_SECONDS
    ):
        problems.append("The visibility span does not match the measured incremental update times.")
    if any(execution[2] < update_end - TPCDI_MONOTONIC_SLACK_SECONDS for execution in in_updates[count:]):
        problems.append("A visibility query counted after the incremental updates started before they ended.")
    audits = [execution for execution in executions if execution[1] == "audit"]
    if audits:
        latest_other = max((execution[3] for execution in executions if execution[1] != "audit"), default=None)
        audit = audits[0]
        if len(audits) != 1 or audit[0] != "Visibility_1" or not audit[4]:
            problems.append("The visibility evidence does not show exactly one successful audit-phase query.")
        elif (latest_other is not None and audit[2] < latest_other) or audit[
            2
        ] < update_end - TPCDI_MONOTONIC_SLACK_SECONDS:
            problems.append("The audit-phase visibility query did not start after the updates and other queries ended.")
    return problems


def _tpcdi_timing_problems(data: Mapping[str, Any], block: Mapping[str, Any]) -> list[str]:
    timing = _mapping(block.get("timing"))
    measured, reported = _mapping(timing.get("monotonic_seconds")), _mapping(timing.get("reported_seconds"))
    values = {key: (_number(measured.get(key)), _number(reported.get(key))) for key in TPCDI_ELAPSED_KEYS}
    if any(None in pair for pair in values.values()):
        return ["The measured or reported TPC-DI times are missing."]
    problems: list[str] = []
    expected = [
        {
            "batch_id": batch,
            "elapsed_seconds": values[key][0],
            "reported_seconds": values[key][1],
            "over_limit": values[key][1] > TPCDI_UPDATE_LIMIT_SECONDS,
            "below_1800_seconds": values[key][1] < TPCDI_INCREMENTAL_TARGET_SECONDS,
        }
        for batch, key in ((2, "ei1"), (3, "ei2"))
    ]
    if _mapping(block.get("validity")).get("incremental_updates") != expected:
        problems.append("The validity incremental update records do not match the measured and reported times.")
    if timing.get("below_1800_seconds") is not any(update["below_1800_seconds"] for update in expected):
        problems.append("The below-1800-seconds flag does not match the reported update times.")
    queries = data.get("queries")
    rows = [query if isinstance(query, Mapping) else {} for query in queries] if isinstance(queries, list) else []
    for row in rows:
        key = dict(zip(TPCDI_TIMED_ROWS, TPCDI_ELAPSED_KEYS)).get(row.get("id"))
        if key is None:
            continue
        duration = _number(row.get("ms", row.get("execution_time_ms")))
        if (
            row.get("status") != "SUCCESS"
            or row.get("run_type") != "measurement"
            or duration is None
            or not math.isclose(duration, 1000.0 * values[key][0], rel_tol=TPCDI_TIMED_ROW_REL_TOL)
        ):
            problems.append(f"The timed row {row.get('id')} does not match its measured time, status or run type.")
    return problems


def _tpcdi_native_source_verified(benchmark: Mapping[str, Any], version: Any, scale: float | int | None) -> bool:
    if isinstance(benchmark.get(BUNDLE_FIELD), Mapping):
        return scale is not None and bool(bundle_entries_known("tpcdi", benchmark, PURPOSE_CORPUS, scale))
    return isinstance(version, str) and version in TPCDI_VERIFIED_NATIVE_VERSIONS


def _tpcdi_downsample_reference_problems(
    block: Mapping[str, Any], source: Mapping[str, Any], downsample: Mapping[str, Any], scale: float | None
) -> list[str]:
    sampler = source.get("downsampler_version")
    if not isinstance(sampler, str) or scale is None:
        return []
    by_scale = _mapping(_mapping(downsample.get("references")).get(sampler))
    pinned = _mapping(by_scale.get(repr(float(scale))))
    if not pinned:
        return ["The downsampled result has no pinned reference for its sampler version and scale."]
    problems: list[str] = []
    if source.get("seed") != pinned.get("seed") or isinstance(source.get("seed"), bool):
        problems.append("The downsampling seed is not the pinned seed.")
    if source.get("manifest_hash") != pinned.get("manifest_hash"):
        problems.append("The downsampled manifest hash is not the pinned reference for this scale factor.")
    counts = _mapping(block.get("row_counts"))
    if {key: counts.get(key) for key in TPCDI_ROW_COUNT_KEYS} != pinned.get("row_counts"):
        problems.append("The downsampled row counts are not the pinned reference for this scale factor.")
    return problems


def _tpcdi_downsample_problems(
    data: Mapping[str, Any], block: Mapping[str, Any], source: Mapping[str, Any], downsample: Mapping[str, Any]
) -> list[str]:
    benchmark = _mapping(data.get("benchmark"))
    problems: list[str] = []
    if source.get("downsampler_version") not in downsample.get("downsampler_versions", ()):
        problems.append("The downsampler version is not one BenchBox accepts.")
    seed = source.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int):
        problems.append("The downsampling seed is missing.")
    target, scale = _number(source.get("target_scale")), _scale_value(benchmark.get("scale_factor"))
    if target is None or scale is None or not math.isclose(target, scale, rel_tol=1e-9):
        problems.append("The downsampled target scale does not match the benchmark scale factor.")
    if source.get("source_scale_factor") != downsample.get("source_scale_factor"):
        problems.append("The downsampled source is not the verified source scale factor.")
    version = source.get("source_library_version")
    if not _tpcdi_native_source_verified(benchmark, version, downsample.get("source_scale_factor")):
        problems.append("The native TPC-DI library version has no verified source evidence.")
    if source.get("source_data_sha256") != downsample.get("source_data_sha256"):
        problems.append("The source staging data is not the verified native source for its scale factor.")
    if (
        benchmark.get("data_generator_backend") != downsample.get("source_provider")
        or benchmark.get("data_generator_backend_version") != version
    ):
        problems.append("The benchmark generator does not match the native TPC-DI source provider and version.")
    if source.get("manifest_hash") != benchmark.get("data_generation_hash"):
        problems.append("The downsampled manifest hash does not match the data generation hash.")
    test_scales = downsample.get("target_scales")
    if scale is not None and not (
        isinstance(test_scales, list)
        and any(math.isclose(scale, float(option), rel_tol=1e-9) for option in test_scales)
    ):
        shown = ", ".join(f"{float(option):g}" for option in test_scales) if isinstance(test_scales, list) else ""
        problems.append(f"A downsampled source supplies only the test scales {shown}.")
    problems.extend(_tpcdi_downsample_reference_problems(block, source, downsample, scale))
    return problems


def _tpcdi_source_problems(
    data: Mapping[str, Any], block: Mapping[str, Any], reference: Mapping[str, Any]
) -> list[str]:
    providers, tools, references = (
        reference.get("providers"),
        _mapping(reference.get("tools")),
        reference.get("references"),
    )
    if not isinstance(providers, list) or not isinstance(references, Mapping) or not tools:
        return ["The expected TPC-DI source references are missing from the rule data."]
    source = _mapping(block.get("source"))
    provider = source.get("provider")
    if provider not in providers:
        return [f"The data source provider {provider!r} is not one BenchBox accepts."]
    downsample = _mapping(reference.get("downsample"))
    if provider == downsample.get("provider"):
        return _tpcdi_downsample_problems(data, block, source, downsample)
    scale = _scale_value(_mapping(data.get("benchmark")).get("scale_factor"))
    test_scales = downsample.get("target_scales")
    if (
        scale is not None
        and isinstance(test_scales, list)
        and any(math.isclose(scale, float(option), rel_tol=1e-9) for option in test_scales)
    ):
        return ["A test scale factor needs a downsampled source."]
    provider_references = _mapping(references.get(provider))
    if not provider_references:
        return ["The expected TPC-DI source references are missing from the rule data."]
    benchmark = _mapping(data.get("benchmark"))
    legacy = provider == tools.get("provider")
    label = "DIGen" if legacy else "native"
    problems: list[str] = []
    digest = source.get("report_sha256")
    if not isinstance(digest, str) or re.fullmatch("[0-9a-f]{64}", digest) is None:
        problems.append(f"The {label} report SHA-256 digest is missing or malformed.")
    if legacy and (source.get("tools_sha256"), source.get("digen_version"), source.get("pdgf_version")) != (
        tools.get("sha256"),
        tools.get("digen_version"),
        tools.get("pdgf_version"),
    ):
        problems.append("The DIGen tools hash and versions do not match the reference.")
    if legacy:
        if (
            benchmark.get("data_generator_backend") not in (None, "legacy")
            or benchmark.get("data_generator_backend_version") is not None
        ):
            problems.append("The benchmark generator does not match the DIGen source provider.")
    else:
        version = source.get("library_version")
        if not _tpcdi_native_source_verified(benchmark, version, _scale_value(benchmark.get("scale_factor"))):
            problems.append("The native TPC-DI library version has no verified source evidence.")
        if (
            benchmark.get("data_generator_backend") != provider
            or benchmark.get("data_generator_backend_version") != version
        ):
            problems.append("The benchmark generator does not match the native TPC-DI source provider and version.")
    counts = _mapping(block.get("row_counts"))
    shown = {key: counts.get(key) for key in TPCDI_ROW_COUNT_KEYS}
    scale = _scale_value(benchmark.get("scale_factor"))
    own = repr(float(scale)) if scale is not None else None
    for key, entry in provider_references.items():
        expected = _mapping(entry)
        same = source.get("report_sha256") == expected.get("report_sha256"), shown == expected.get("row_counts")
        if key == own:
            if not same[0]:
                problems.append(f"The {label} report hash does not match the reference for scale factor {key}.")
            if not same[1]:
                problems.append(f"The source row counts do not match the reference for scale factor {key}.")
        else:
            if same[0]:
                problems.append(
                    f"The {label} report hash is the reference for scale factor {key}, not this scale factor."
                )
            if same[1]:
                problems.append(
                    f"The source row counts are the reference for scale factor {key}, not this scale factor."
                )
    return problems


def tpcdi_reported_tenths(elapsed: float) -> int:
    return int((Decimal(str(elapsed)) * TPCDI_TENTHS_PER_SECOND).to_integral_value(rounding=ROUND_CEILING))


def tpcdi_throughputs(row_counts: Sequence[int], tenths: Sequence[int]) -> tuple[Fraction, Fraction, Fraction, int]:
    historical, update_1, update_2 = row_counts
    eh_tenths, ei1_tenths, ei2_tenths = tenths
    floor_tenths = TPCDI_INCREMENTAL_TARGET_SECONDS * TPCDI_TENTHS_PER_SECOND
    th = Fraction(historical * TPCDI_TENTHS_PER_SECOND, eh_tenths)
    ti1 = Fraction(update_1 * TPCDI_TENTHS_PER_SECOND, max(ei1_tenths, floor_tenths))
    ti2 = Fraction(update_2 * TPCDI_TENTHS_PER_SECOND, max(ei2_tenths, floor_tenths))
    product = th * min(ti1, ti2)
    return th, ti1, ti2, math.isqrt(product.numerator // product.denominator)


def _tpcdi_recomputed_metric_problems(metrics: Mapping[str, Any], block: Mapping[str, Any]) -> list[str]:
    counts = _mapping(block.get("row_counts"))
    rows = [counts.get(key) for key in TPCDI_ROW_COUNT_KEYS]
    if any(isinstance(count, bool) or not isinstance(count, int) or count < 0 for count in rows):
        return ["The row counts rh, ri1 and ri2 are missing or not whole numbers."]
    timing = _mapping(block.get("timing"))
    measured = _mapping(timing.get("monotonic_seconds"))
    reported = _mapping(timing.get("reported_seconds"))
    tenths: list[int] = []
    problems: list[str] = []
    for key in TPCDI_ELAPSED_KEYS:
        seconds, shown = _number(measured.get(key)), _number(reported.get(key))
        if seconds is None or seconds <= 0 or shown is None:
            return [f"The measured or reported time {key} is missing."]
        tenths.append(tpcdi_reported_tenths(seconds))
        if shown != tenths[-1] / TPCDI_TENTHS_PER_SECOND:
            problems.append(f"The reported time {key} is not its measured time rounded up to 0.1 s.")
    if problems:
        return problems
    th, ti1, ti2, rps = tpcdi_throughputs(rows, tenths)
    if metrics.get("tpc_di_rps") != rps:
        problems.append("The metric tpc_di_rps does not follow from the row counts and reported times.")
    for key, value in (("th", th), ("ti1", ti1), ("ti2", ti2)):
        if not math.isclose(float(metrics[key]), float(value), rel_tol=1e-9):
            problems.append(f"The metric {key} does not follow from the row counts and reported times.")
    return problems


def _tpcdi_metric_problems(data: Mapping[str, Any], block: Mapping[str, Any]) -> list[str]:
    metrics = _mapping(_mapping(data.get("summary")).get("tpc_metrics"))
    rps = metrics.get("tpc_di_rps")
    problems: list[str] = []
    if isinstance(rps, bool) or not isinstance(rps, int) or rps <= 0:
        problems.append("The metric tpc_di_rps is missing or not a positive integer.")
    for key in ("th", "ti1", "ti2"):
        value = _number(metrics.get(key))
        if value is None or value <= 0:
            problems.append(f"The metric {key} is missing or not positive.")
    return problems or _tpcdi_recomputed_metric_problems(metrics, block)


def _tpcdi_answer_key_rows(
    value: list[Any], targets: Mapping[str, Any], *, corrections: bool
) -> dict[tuple[int, str], tuple[int, int]] | None:
    rows = {}
    for row in value:
        if not isinstance(row, Mapping) or row.get("data_set") != targets.get("data_set"):
            return None
        batch, attribute = row.get("batch"), row.get("attribute")
        if type(batch) is not int or not isinstance(attribute, str):
            return None
        clause = _mapping(_mapping(targets.get("clauses")).get(str(batch))).get(attribute)
        if clause is None or row.get("clause") != clause or (batch, attribute) in rows:
            return None
        digen, recount = row.get("digen_value"), row.get("recount_value")
        if type(digen) is not int or type(recount) is not int or recount < 0 or digen == recount:
            return None
        if corrections and row.get("applied") is not True:
            return None
        rows[batch, attribute] = digen, recount
    return rows


def _platform_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", _COMPARISON_IDENTITY.platform_name_key(name)) if isinstance(name, str) else ""


def tpcdi_evidence_key(platform: str, execution_mode: str) -> str:
    return f"{platform}:{execution_mode}"


def _by_platform_mode(history: Any) -> dict[tuple[str, str], Any]:
    split = ((str(key).partition(":"), value) for key, value in _mapping(history).items())
    return {(_platform_key(platform), mode): value for (platform, _, mode), value in split}


def _accepted_for(history: Any, platform: str, mode: str | None) -> list[Any]:
    accepted = _by_platform_mode(history).get((platform, mode))
    return accepted if isinstance(accepted, list) else []


def _predates_audit_receipt(inventory: Mapping[str, Any], platform: str, mode: str | None, version: Any) -> bool:
    unmodified = _by_platform_mode(inventory.get("approved_modifications")).get((platform, mode)) == []
    return unmodified and not _SCHEMA_POLICY.supports_tpcdi_executed_audit(version)


def _tpcdi_provenance_problems(
    block: Mapping[str, Any], rule: Mapping[str, Any], platform: Any, version: Any, mode: str | None
) -> list[str]:
    problems = []
    etl = _mapping(block.get("etl"))
    profile = _mapping(rule.get("tpcdi_etl"))
    recorded, named = _platform_key(etl.get("platform")), _platform_key(platform)
    agreed = ("platform" not in etl or bool(recorded)) and not (recorded and named and recorded != named)
    accepted = _accepted_for(profile.get("accepted_strategies"), recorded or named, mode) if agreed else []
    strategies = _mapping(etl.get("strategies"))
    departures = etl.get("departures_kept")
    digest = etl.get("sql_sha256")
    if not isinstance(digest, str) or re.fullmatch("[0-9a-f]{64}", digest) is None:
        problems.append("The ETL provenance is missing or incomplete.")
    else:
        if not (
            profile
            and agreed
            and all(etl.get(key) == profile[key] for key in ("base", "canonical_dialect"))
            and any(all(strategies.get(key) == value for key, value in labels.items()) for labels in accepted)
            and isinstance(departures, list)
            and all(isinstance(departure, str) for departure in departures)
            and sorted(departures) == sorted(profile["departures_kept"])
        ):
            problems.append("The ETL provenance does not match the shipped TPC-DI profile.")
        if digest not in _accepted_for(profile.get("accepted_sql_sha256"), recorded or named, mode):
            problems.append(TPCDI_DIGEST_NOT_ACCEPTED)
    key = _mapping(block.get("answer_key"))
    recorded_defects, recorded_corrections = key.get("defects"), key.get("corrections")
    if not isinstance(recorded_defects, list) or not isinstance(recorded_corrections, list):
        problems.append("The answer-key defects or corrections are missing or incomplete.")
        return problems
    targets = _mapping(rule.get("tpcdi_answer_key"))
    defects = _tpcdi_answer_key_rows(recorded_defects, targets, corrections=False)
    corrections = _tpcdi_answer_key_rows(recorded_corrections, targets, corrections=True)
    if defects is None or defects != corrections:
        problems.append("The answer-key defects and applied corrections do not match one-to-one on approved targets.")
    return problems


def _digest_refusal_last(problems: list[str], scale: float | None, rule: Mapping[str, Any]) -> tuple[str, ...]:
    others = [problem for problem in problems if problem != TPCDI_DIGEST_NOT_ACCEPTED]
    subscale = _mapping(_mapping(rule.get("scales")).get("tpcdi")).get("test", ())
    if len(others) == len(problems) or (not others and scale in subscale):
        return tuple(others)
    return (*others, TPCDI_DIGEST_NOT_ACCEPTED)


def tpcdi_native_scan_problems(data: Mapping[str, Any], rule_data: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    platform = _mapping(data.get("platform"))
    rule = rule_data if rule_data is not None else load_data()
    minima = _by_platform_mode(_mapping(rule.get("tpcdi_etl")).get("minimum_native_scan_percent"))
    percent = minima.get((_platform_key(platform.get("name")), tpcdi_execution_mode(data)))
    if percent is None:
        return ()
    engine = _mapping(platform.get("execution_engine"))
    share = _mapping(engine.get("observed_native_share"))
    problem = (
        "The result must record the share of operators and table scans that the native engine ran in the ETL and the "
        f"audit, with at least {percent}% of the table scans native.",
    )
    if engine.get("observed_source") != "runtime_state" or engine.get("observed") in (None, "standard", "not_captured"):
        return problem
    native = fallback = 0
    for phase in ("etl", "audit"):
        fraction = _number(share.get(phase))
        scans, others = share.get(f"{phase}_native_delta_scans"), share.get(f"{phase}_fallback_scans")
        if fraction is None or not 0 <= fraction <= 1:
            return problem
        if type(scans) is not int or type(others) is not int or min(scans, others) < 0:
            return problem
        if phase == "etl" and (scans == 0 or fraction == 0 or 100 * scans < percent * (scans + others)):
            return problem
        native += scans
        fallback += others
    total = native + fallback
    if 100 * native < percent * total or _number(share.get("table_scans")) != round(native / total, 4):
        return problem
    return ()


def tpcdi_evidence_problems(data: Mapping[str, Any], rule_data: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    problems: list[str] = []
    if normalize_benchmark_id(_mapping(data.get("benchmark")).get("id")) != "tpcdi":
        problems.append("The benchmark ID does not identify the TPC-DI evidence.")
    if problem := validation_phase_problem(data):
        problems.append(problem)
    scale = _tpcdi_scale_problem(data)
    if scale is not None:
        problems.append(scale)
    benchmark = _mapping(data.get("benchmark"))
    block = benchmark.get("tpcdi")
    if not isinstance(block, Mapping):
        problems.append(TPCDI_RESULT_BLOCK_MISSING)
        return tuple(problems)
    version = _SCHEMA_POLICY.result_schema_version_value(data)
    if not _SCHEMA_POLICY.supports_tpcdi_block(version):
        problems.append("The benchmark.tpcdi block requires result schema version 2.10 or later.")
    if version_problem := _SCHEMA_POLICY.tpcdi_version_problem(benchmark, version):
        problems.append(version_problem)
    rule = rule_data if rule_data is not None else load_data()
    platform = _mapping(data.get("platform")).get("name")
    mode = tpcdi_execution_mode(data)
    problems.extend(_tpcdi_provenance_problems(block, rule, platform, version, mode))
    problems.extend(tpcdi_native_scan_problems(data, rule))
    audit = _mapping(block.get("audit"))
    inventory = _mapping(rule.get("tpcdi_audit"))
    audit_problems = [*_tpcdi_audit_problems(audit), *_tpcdi_audit_detail_problems(audit, inventory)]
    problems.extend(audit_problems)
    audit_platform = _platform_key(_mapping(block.get("etl")).get("platform") or platform)
    problems.extend(_tpcdi_approved_modification_problems(audit, inventory, audit_platform, mode))
    problems.extend(_tpcdi_audit_receipt_problems(data, audit, inventory, audit_platform, version))
    problems.extend(_tpcdi_update_problems(block))
    visibility = _mapping(block.get("visibility"))
    problems.extend(_tpcdi_visibility_problems(visibility))
    problems.extend(_tpcdi_visibility_constant_problems(visibility, _mapping(rule.get("tpcdi_visibility"))))
    problems.extend(_tpcdi_visibility_schedule_problems(visibility, _mapping(block.get("timing"))))
    problems.extend(_tpcdi_timing_problems(data, block))
    problems.extend(_tpcdi_source_problems(data, block, _mapping(rule.get("tpcdi_source"))))
    if _mapping(block.get("source")).get("input_layout") is not None:
        problems.append("The ETL read a tuned copy of the source files; the run is not a standard TPC-DI result.")
    if _mapping(block.get("source")).get("staging_unchanged") is not True:
        problems.append("The DIGen staging files were not shown unchanged after loading.")
    generation_hash = benchmark.get("data_generation_hash")
    if not isinstance(generation_hash, str) or not generation_hash:
        problems.append("The data generation hash is missing.")
    if _mapping(block.get("source")).get("provider") in ("benchbox-datagen", "benchbox-datagen-downsampled"):
        if (
            isinstance(generation_hash, str)
            and generation_hash
            and (len(generation_hash) != 64 or any(char not in "0123456789abcdef" for char in generation_hash))
        ):
            problems.append("The native data generation hash is not a SHA-256 digest.")
        manifest_hash = benchmark.get("manifest_hash")
        if manifest_hash is not None and manifest_hash != generation_hash:
            problems.append("The staging manifest hash does not match the data generation hash.")
    validity = _mapping(block.get("validity"))
    run_valid = validity.get("valid") is True and validity.get("reasons") == []
    if not run_valid:
        problems.append(
            "The run is not valid: " + ("; ".join(_names(validity.get("reasons"))) or "no validity record.")
        )
    if run_valid and not audit_problems:
        problems.extend(_tpcdi_metric_problems(data, block))
    queries = data.get("queries")
    ids = (
        [query.get("id") if isinstance(query, Mapping) else None for query in queries]
        if isinstance(queries, list)
        else []
    )
    absent = [row for row in TPCDI_TIMED_ROWS if row not in ids]
    if absent:
        problems.append(f"The timed query rows are missing: {', '.join(absent)}.")
    unexpected = sorted({str(row) for row in ids if row not in TPCDI_TIMED_ROWS})
    repeated = [row for row in TPCDI_TIMED_ROWS if ids.count(row) > 1]
    if unexpected or repeated:
        problems.append(
            "The query rows are not exactly the three timed rows: "
            + "; ".join(
                part
                for part in (
                    f"unexpected {', '.join(unexpected)}" if unexpected else "",
                    f"repeated {', '.join(repeated)}" if repeated else "",
                )
                if part
            )
            + "."
        )
    if block.get("label") != TPCDI_RESULT_LABEL:
        problems.append("The result label is not the TPC-DI derived-result label.")
    return _digest_refusal_last(problems, _scale_value(benchmark.get("scale_factor")), rule)


def tpcdi_open(rule_data: Mapping[str, Any] | None = None) -> bool:
    rule_data = rule_data if rule_data is not None else load_data()
    status = _mapping(rule_data.get("support_status")).get("tpcdi")
    return isinstance(status, str) and status != TPCDI_CLOSED_STATUS


def tpcdi_admission(facts: Facts, data: Mapping[str, Any] | None = None) -> Outcome:
    data = data if data is not None else load_data()
    problems = facts.tpcdi_problems if facts.tpcdi_problems is not None else (TPCDI_RESULT_BLOCK_MISSING,)
    if problems or not tpcdi_open(data):
        return Outcome(CLASS_NONE, False, False, (), None, (), None, (), "tpcdi")
    scale = _scale_value(facts.scale_factor)
    if scale in data["scales"].get("tpcdi", {}).get("test", ()):
        return Outcome(
            CLASS_SUBSCALE,
            False,
            True,
            (LANE_SUBSCALE,),
            SCORE_TPC_DI_RPS,
            (TPCDI_RESULT_LABEL, CLASS_WORDS[CLASS_SUBSCALE]),
            None,
            (),
            "tpcdi",
        )
    if scale in data["scales"].get("tpcdi", {}).get("standard", ()):
        return Outcome(CLASS_NONE, True, True, (LANE_OWN,), SCORE_TPC_DI_RPS, (TPCDI_RESULT_LABEL,), None, (), "tpcdi")
    return Outcome(
        CLASS_NONE,
        True,
        True,
        (),
        SCORE_TIMINGS_ONLY,
        (TPCDI_RESULT_LABEL, NONSTANDARD_SCALE_LABEL),
        None,
        (),
        "tpcdi",
    )


def _labels(row: Row, benchmark: str | None, data: Mapping[str, Any]) -> tuple[str, ...]:
    labels: list[str] = []
    base = benchmark if benchmark in BENCHMARK_LABELS else data["tpc_derived_benchmarks"].get(benchmark)
    if row.lanes and base in BENCHMARK_LABELS:
        labels.append(derived_results_disclaimer(BENCHMARK_LABELS[base]))
        if row.class_name in CLASS_WORDS:
            labels.append(CLASS_WORDS[row.class_name])
    if row.class_name == CLASS_NONSTANDARD_SCALE:
        labels.append(NONSTANDARD_SCALE_LABEL)
    return tuple(labels)


def _held_reason(facts: Facts) -> str | None:
    if facts.gateway_routed:
        return HELD_GATEWAY_ROUTED
    if facts.unverified_native_query_generator:
        return HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR
    if facts.known_defect:
        return HELD_KNOWN_DEFECT
    if facts.validation_failed:
        return HELD_FAILED_VALIDATION
    if facts.retired_strategy:
        return facts.retired_strategy
    return None


def _hold(outcome: Outcome, reason: str, *, validation_failed: bool = False) -> Outcome:
    keeps_admission = (
        reason in (HELD_KNOWN_DEFECT, *RETIRED_HELD_REASONS)
        and not validation_failed
        and outcome.class_name != CLASS_UNDETERMINED
    )
    return replace(
        outcome,
        public_admission=keeps_admission and outcome.public_admission,
        maintainer_admission=keeps_admission and outcome.maintainer_admission,
        lanes=(),
        score_source=None,
        labels=(*outcome.labels, HELD_LABELS[reason]),
        held_reason=reason,
    )


def _derive(
    facts: Facts,
    *,
    table: Sequence[Row] = RULE_TABLE,
    delegates: Mapping[str, Callable[[Facts], Outcome]] | None = None,
    data: Mapping[str, Any] | None = None,
) -> Outcome:
    data = data if data is not None else load_data()
    if facts.phases is None:
        outcome = _undetermined((MISSING_PHASES,))
        held = _held_reason(facts)
        return _hold(outcome, held, validation_failed=facts.validation_failed) if held else outcome
    context = build_context(facts, data)
    row = next((candidate for candidate in table if candidate.matches(context)), None)
    held = _held_reason(facts)
    if row is None:
        outcome = _undetermined(missing_facts(facts, context))
        return _hold(outcome, held, validation_failed=facts.validation_failed) if held else outcome
    if row.name == "no_timed_phase":
        return Outcome(row.class_name, False, False, (), None, (), HELD_NO_TIMED_PHASE, (), row.name)
    if missing_facts(facts, context):
        outcome = _undetermined(missing_facts(facts, context), row.name)
        return _hold(outcome, held, validation_failed=facts.validation_failed) if held else outcome
    if row.delegate is not None:
        delegate = (delegates or {}).get(row.delegate)
        outcome = delegate(facts) if delegate is not None else tpcdi_admission(facts, data)
    else:
        benchmark = normalize_benchmark_id(facts.benchmark)
        outcome = Outcome(
            row.class_name,
            row.public_admission,
            row.maintainer_admission,
            row.lanes,
            row.score_source,
            _labels(row, benchmark, data),
            None,
            (),
            row.name,
        )
    if facts.public_validation_refused:
        outcome = replace(outcome, public_admission=False)
    if held is not None:
        return _hold(outcome, held, validation_failed=facts.validation_failed)
    if outcome.class_name == CLASS_UNDETERMINED or row.delegate == DELEGATE_TPCDI:
        return outcome
    return replace(outcome, labels=(*outcome.labels, *_evidence_labels(facts)))


def _evidence_labels(facts: Facts) -> tuple[str, ...]:
    labels: list[str] = []
    if not facts.row_counts_checked:
        labels.append(ROW_COUNTS_NOT_CHECKED_LABEL)
    if facts.measured_iterations is not None and facts.measured_iterations < MIN_MEASURED_ITERATIONS:
        labels.append(SINGLE_ITERATION_LABEL)
    return tuple(labels)


def derive_outcome(
    facts: Facts,
    *,
    table: Sequence[Row] = RULE_TABLE,
    delegates: Mapping[str, Callable[[Facts], Outcome]] | None = None,
    data: Mapping[str, Any] | None = None,
) -> Outcome:
    outcome = _derive(facts, table=table, delegates=delegates, data=data)
    if (
        facts.median_of_runs is None
        or outcome.class_name == CLASS_UNDETERMINED
        or outcome.held_reason == HELD_NO_TIMED_PHASE
    ):
        return outcome
    return replace(outcome, labels=(*outcome.labels, MEDIAN_OF_RUNS_LABEL.format(runs=facts.median_of_runs)))


def _executed(block: Any) -> bool:
    return isinstance(block, Mapping) and bool(block) and str(block.get("status") or "").upper() != "NOT_RUN"


def _status_completed(block: Any) -> bool:
    return isinstance(block, Mapping) and str(block.get("status") or "").upper() == "COMPLETED"


def _all_succeed(items: Any, expected: int | None = None) -> bool:
    return (
        isinstance(items, list)
        and bool(items)
        and (expected is None or len(items) == expected)
        and all(isinstance(item, Mapping) and str(item.get("status") or "").upper() == "SUCCESS" for item in items)
    )


TPCH_RUN_PHASES = {1: ("power_test", "throughput_test"), 2: ("power_test_2", "throughput_test_2")}


def row_run(query: Any) -> int:
    run = query.get("run") if isinstance(query, Mapping) else getattr(query, "run", None)
    return 2 if run == 2 else 1


def _second_run_recorded(phases: Any) -> bool:
    return isinstance(phases, Mapping) and any(_executed(phases.get(name)) for name in TPCH_RUN_PHASES[2])


def tpch_runs(data: Mapping[str, Any]) -> tuple[int, ...]:
    return (1, 2) if _second_run_recorded(data.get("phases")) else (1,)


def _tpch_run_refresh_clean(phases: Mapping[str, Any], run: int) -> bool:
    power_name, throughput_name = TPCH_RUN_PHASES[run]
    power = phases.get(power_name)
    functions = power.get("refresh_functions") if isinstance(power, Mapping) else None
    if not _all_succeed(functions, 2):
        return False
    throughput = phases.get(throughput_name)
    if not _executed(throughput):
        return True
    refresh_stream = throughput.get("refresh_stream") if isinstance(throughput, Mapping) else None
    return (
        isinstance(refresh_stream, Mapping)
        and str(refresh_stream.get("status") or "") == "COMPLETED"
        and _all_succeed(refresh_stream.get("pairs"))
    )


def _tpch_refresh_clean(phases: Mapping[str, Any]) -> bool:
    runs = (1, 2) if _second_run_recorded(phases) else (1,)
    return all(_tpch_run_refresh_clean(phases, run) for run in runs)


def _tpcds_maintenance_clean(phases: Mapping[str, Any]) -> bool:
    for name in ("maintenance_test", "maintenance_test_2"):
        block = phases.get(name)
        if not _status_completed(block) or not _all_succeed(block.get("operations")):
            return False
    return True


def _refresh_evidence(data: Mapping[str, Any], phases: Mapping[str, Any]) -> bool:
    benchmark = normalize_benchmark_id(_benchmark_id(data))
    if benchmark == "tpch":
        return _tpch_refresh_clean(phases)
    if benchmark == "tpcds":
        return _tpcds_maintenance_clean(phases)
    return _tpch_refresh_clean(phases) or _tpcds_maintenance_clean(phases)


def _failed(block: Any, success: str) -> bool:
    status = str(block.get("status") or "").upper() if isinstance(block, Mapping) else ""
    return status not in ("", "NOT_RUN", success)


def _any_failed(items: Any) -> bool:
    return isinstance(items, list) and any(_failed(item, "SUCCESS") for item in items)


def _phase_block(data: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    phases = data.get("phases")
    block = phases.get(name) if isinstance(phases, Mapping) else None
    return block if isinstance(block, Mapping) else {}


def power_refresh_failed(data: Mapping[str, Any], run: int = 1) -> bool:
    return _any_failed(_phase_block(data, TPCH_RUN_PHASES[run][0]).get("refresh_functions"))


def throughput_refresh_failed(data: Mapping[str, Any], run: int = 1) -> bool:
    stream = _phase_block(data, TPCH_RUN_PHASES[run][1]).get("refresh_stream")
    return _failed(stream, "COMPLETED") or (isinstance(stream, Mapping) and _any_failed(stream.get("pairs")))


def _maintenance_failed(data: Mapping[str, Any]) -> bool:
    for name in ("maintenance_test", "maintenance_test_2"):
        block = _phase_block(data, name)
        if _failed(block, "COMPLETED") or _any_failed(block.get("operations")):
            return True
    return False


def _refresh_failed(data: Mapping[str, Any]) -> bool:
    benchmark = normalize_benchmark_id(_benchmark_id(data))
    tpch = any(power_refresh_failed(data, run) or throughput_refresh_failed(data, run) for run in tpch_runs(data))
    if benchmark == "tpch":
        return tpch
    if benchmark == "tpcds":
        return _maintenance_failed(data)
    return tpch or _maintenance_failed(data)


def _benchmark_id(data: Mapping[str, Any]) -> Any:
    benchmark = data.get("benchmark")
    return benchmark.get("id") if isinstance(benchmark, Mapping) else None


def _measured_iterations(data: Mapping[str, Any]) -> frozenset[int]:
    queries = data.get("queries")
    if not isinstance(queries, list):
        return frozenset()
    iterations: set[int] = set()
    for query in queries:
        if not isinstance(query, Mapping) or (query.get("run_type") or "measurement") != "measurement":
            continue
        iteration = query.get("iter", query.get("iteration", 1))
        duration = query.get("ms", query.get("execution_time_ms"))
        status = query.get("status")
        if isinstance(iteration, bool) or not isinstance(iteration, int) or iteration <= 0:
            continue
        if (
            isinstance(duration, bool)
            or not isinstance(duration, int | float)
            or not math.isfinite(duration)
            or duration <= 0
        ):
            continue
        if status is not None and str(status).upper() not in {"SUCCESS", "PASS"}:
            continue
        iterations.add(iteration)
    return frozenset(iterations)


def legacy_query_timing_defaults(data: Mapping[str, Any]) -> bool:
    version = data.get("result_schema_version", data.get("version"))
    return version in ("2.0", "2.1", "2.2", "2.3")


def phases_ran(data: Mapping[str, Any]) -> frozenset[str] | None:
    phases = data.get("phases")
    if "phases" not in data:
        if legacy_query_timing_defaults(data) and _measured_iterations(data):
            return frozenset({PHASE_OTHER_TIMED})
        return None
    if not isinstance(phases, Mapping):
        return None
    ran: set[str] = set()
    if _executed(phases.get("power_test")):
        ran.add(PHASE_POWER)
    if _executed(phases.get("throughput_test")):
        ran.add(PHASE_THROUGHPUT)
    if _refresh_evidence(data, phases) or _refresh_failed(data):
        ran.add(PHASE_REFRESH)
    if not ran & {PHASE_POWER, PHASE_THROUGHPUT} and _measured_iterations(data):
        ran.add(PHASE_OTHER_TIMED)
    return frozenset(ran)


def _succeeded_streams(block: Any) -> int | None:
    streams = block.get("stream_results") if isinstance(block, Mapping) else None
    if not isinstance(streams, list) or not streams:
        return None
    return sum(1 for stream in streams if isinstance(stream, Mapping) and stream.get("success") is True)


def throughput_stream_count(data: Mapping[str, Any], run: int = 1) -> int | None:
    phases = data.get("phases")
    return _succeeded_streams(phases.get(TPCH_RUN_PHASES[run][1])) if isinstance(phases, Mapping) else None


def executed_stream_count(data: Mapping[str, Any]) -> int | None:
    first = throughput_stream_count(data)
    if first is None:
        return first
    benchmark = normalize_benchmark_id(_benchmark_id(data))
    if benchmark == "tpcds":
        return min(first, _succeeded_streams(data["phases"].get("throughput_test_2")) or 0)
    if benchmark == "tpch" and tpch_runs(data) == (1, 2):
        return min(first, throughput_stream_count(data, 2) or 0)
    return first


def _gateway_routed(data: Mapping[str, Any]) -> bool:
    platform = data.get("platform")
    gateway = platform.get("gateway") if isinstance(platform, Mapping) else None
    return isinstance(gateway, Mapping) and bool(gateway.get("routed"))


def unverified_native_query_generator_used(generator: Any) -> bool:
    if not isinstance(generator, Mapping):
        return False
    if (
        str(generator.get("backend") or "").strip().lower() != "native"
        and str(generator.get("name") or "").strip().lower() != "benchbox-datagen"
    ):
        return False
    recorded = generator.get(ENTRIES_FIELD)
    if isinstance(recorded, Mapping):
        return not query_generator_entries_known(recorded.get(PURPOSE_QUERY_GENERATION))
    version = generator.get("version")
    return not (isinstance(version, str) and version.strip() in VERIFIED_QUERY_GENERATOR_VERSIONS)


def _unverified_native_query_generator(data: Mapping[str, Any]) -> bool:
    config = data.get("config")
    return unverified_native_query_generator_used(
        config.get("query_generator") if isinstance(config, Mapping) else None
    )


def row_counts_checked(data: Mapping[str, Any]) -> bool:
    return _QUERY_STATUS.row_counts_checked(data.get("queries"))


def _status_text(value: Any) -> str | None:
    if isinstance(value, Mapping):
        value = value.get("status")
    if value is None:
        return None
    return str(value).strip().lower() or None


def _recorded_validation_status(data: Mapping[str, Any]) -> str | None:
    summary = data.get("summary")
    return _status_text(summary.get("validation")) if isinstance(summary, Mapping) else None


def validation_phase_problem(data: Mapping[str, Any]) -> str | None:
    summary = _recorded_validation_status(data)
    if summary not in ("passed", "partial", "no_reference") or "phases" not in data:
        return None
    phase = _mapping(_mapping(data["phases"]).get("validation")).get("status")
    status = phase.strip().lower() if isinstance(phase, str) and phase.strip() else "unknown"
    if status not in ("passed", summary):
        return f"summary.validation={summary!r} contradicts phases.validation.status={status!r}"
    return None


def _translation_non_clean(data: Mapping[str, Any]) -> bool:
    execution = data.get("execution")
    status = _status_text(execution.get("translation")) if isinstance(execution, Mapping) else None
    return status in NON_CLEAN_TRANSLATION_STATUSES


def median_run_count(data: Mapping[str, Any]) -> int | None:
    export = data.get("export")
    aggregation = export.get("aggregation") if isinstance(export, Mapping) else None
    if not isinstance(aggregation, Mapping) or aggregation.get("method") != "median":
        return None
    runs = aggregation.get("source_run_ids")
    if not isinstance(runs, list) or not all(isinstance(run, str) and run for run in runs):
        return None
    count = len(set(runs))
    if count < 2 or count != len(runs) or aggregation.get("repetitions", count) != count:
        return None
    return count


def _retired_strategy(data: Mapping[str, Any], benchmark: Mapping[str, Any]) -> str | None:
    etl = _mapping(_mapping(benchmark.get("tpcdi")).get("etl"))
    strategies = _mapping(etl.get("strategies"))
    platform = _platform_key(etl.get("platform") or _mapping(data.get("platform")).get("name"))
    if etl and benchmark.get("scale_factor") == 3:
        run = _mapping(data.get("run"))
        if (run.get("id"), run.get("timestamp")) in _SF3_MARKET_HISTORY_SELF_JOIN_RUNS:
            return HELD_RETIRED_MARKET_HISTORY
    return next(
        (
            row.held_reason
            for row in RETIRED_STRATEGIES
            if strategies.get(row.field) == row.value and (row.platform is None or row.platform == platform)
        ),
        None,
    )


def facts_from_result(
    data: Mapping[str, Any],
    *,
    known_defects: Sequence[str] = (),
    validation_status: str | None = None,
    failed_queries: int | None = None,
) -> Facts:
    benchmark = data.get("benchmark")
    benchmark = benchmark if isinstance(benchmark, Mapping) else {}
    benchmark_id = "tpcdi" if carries_tpcdi_evidence(benchmark) else benchmark.get("id")
    status = _status_text(validation_status) if validation_status is not None else _recorded_validation_status(data)
    failed = failed_queries if failed_queries is not None else _QUERY_STATUS.bundle_failed_query_count(data)
    return Facts(
        benchmark=benchmark_id if isinstance(benchmark_id, str) else None,
        scale_factor=_scale_value(benchmark.get("scale_factor")),
        phases=phases_ran(data),
        streams=executed_stream_count(data),
        gateway_routed=_gateway_routed(data),
        unverified_native_query_generator=_unverified_native_query_generator(data),
        known_defect=any(isinstance(item, str) and item for item in known_defects),
        validation_failed=(
            status in NON_CLEAN_VALIDATION_STATUSES
            or (
                benchmark_id == "tpcdi"
                and (status != "passed" or not _status_completed(_phase_block(data, "power_test")))
            )
            or failed > 0
            or _QUERY_STATUS.has_failed_query_validation(data.get("queries"))
            or _QUERY_STATUS.qualification_failed(data.get("validation"))
            or _translation_non_clean(data)
        ),
        row_counts_checked=row_counts_checked(data),
        public_validation_refused=status == "no_reference"
        and row_count_reference_exists(
            benchmark_id,
            benchmark.get("scale_factor"),
            dataframe=str(_mapping(data.get("config")).get("mode") or "").strip().lower() == "dataframe",
        )
        and not retained_obt_no_reference(data),
        measured_iterations=len(_measured_iterations(data)) or None,
        tpcdi_problems=tpcdi_evidence_problems(data) if normalize_benchmark_id(benchmark_id) == "tpcdi" else None,
        median_of_runs=median_run_count(data),
        retired_strategy=_retired_strategy(data, benchmark),
    )


def sidecar_known_defects(result_path: Path) -> list[str]:
    try:
        payload = json.loads(result_path.with_name(f"{result_path.stem}.manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    recorded = payload.get("known_defects") if isinstance(payload, dict) else None
    return [item for item in recorded if isinstance(item, str) and item] if isinstance(recorded, list) else []


def facts_from_path(result_path: Path) -> Facts:
    data = json.loads(result_path.read_text(encoding="utf-8"))
    return facts_from_result(data if isinstance(data, dict) else {}, known_defects=sidecar_known_defects(result_path))


def composite_scale_refusal(
    benchmark_id: str | None, scale_factor: float | None, *, gateway_routed: bool = False
) -> str | None:
    if gateway_routed:
        return "routed through a gateway"
    outcome = derive_outcome(Facts(benchmark_id, scale_factor, frozenset({PHASE_POWER})))
    if outcome.class_name == CLASS_SUBSCALE:
        return "below the standard scale"
    if outcome.class_name == CLASS_NONSTANDARD_SCALE:
        return "at a non-standard scale"
    return None


def public_refusal(benchmark_id: str | None, scale_factor: float | None, *, gateway_routed: bool = False) -> str | None:
    if gateway_routed:
        return HELD_GATEWAY_ROUTED
    outcome = derive_outcome(Facts(benchmark_id, scale_factor, frozenset({PHASE_POWER})))
    if outcome.class_name == CLASS_SUBSCALE and not outcome.public_admission:
        return CLASS_SUBSCALE
    return None


def tpcdi_public_refusal(bundle: Mapping[str, Any]) -> str | None:
    if not carries_tpcdi_evidence(bundle.get("benchmark")):
        return None
    return public_refusal_for_facts(facts_from_result(bundle))


def public_refusal_for_facts(facts: Facts, data: Mapping[str, Any] | None = None) -> str | None:
    if normalize_benchmark_id(facts.benchmark) == "tpcdi":
        if facts.tpcdi_problems is None:
            return TPCDI_RESULT_BLOCK_MISSING
        if facts.tpcdi_problems:
            return facts.tpcdi_problems[0]
        if not tpcdi_open(data):
            return TPCDI_CLOSED_REFUSAL
    if facts.phases is None:
        return CLASS_UNDETERMINED
    if facts.validation_failed or facts.public_validation_refused:
        return HELD_FAILED_VALIDATION
    outcome = derive_outcome(facts, data=data)
    held = _held_reason(facts)
    if held in (HELD_GATEWAY_ROUTED, HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR):
        return held
    if outcome.class_name == CLASS_SUBSCALE and not outcome.public_admission:
        return CLASS_SUBSCALE
    if outcome.held_reason not in (None, HELD_KNOWN_DEFECT) and not outcome.public_admission:
        return outcome.held_reason
    if not outcome.public_admission:
        return outcome.class_name
    return None
