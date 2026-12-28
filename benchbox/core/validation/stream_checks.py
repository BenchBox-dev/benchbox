from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache, partial

from benchbox.core.expected_results.models import ValidationMode, ValidationResult
from benchbox.core.expected_results.query_generation import current_query_generation_hash
from benchbox.core.expected_results.row_count_references import (
    INTEGRITY_BENCHMARKS,
    QUERY_IDS,
    RowCountReference,
    StreamReference,
    has_reference,
    load_row_count_reference,
)
from benchbox.core.expected_results.structural_bounds import StructuralBound, structural_bound
from benchbox.core.expected_results.tpcds_results import (
    TPCDS_EMPTY_ROLLUP_ENGINES,
    TPCDS_EMPTY_ROLLUP_QUERY_ID,
    tpcds_known_query_ids,
)
from benchbox.core.expected_results.tpch_results import (
    TPCH_LOOSE_QUERY_IDS,
    TPCH_RANGE_ROW_COUNT_BOUNDS,
    TPCH_SCALE_INDEPENDENT_QUERY_IDS,
)
from benchbox.core.results.query_status import (
    DATA_REFRESHED_REASON,
    EMPTY_ROLLUP_REASON,
    NO_REFERENCE_REASON,
    PARAMETER_SENSITIVE_REASON,
    REFERENCE_DATA_DIFFERS_REASON,
)
from benchbox.utils.datagen_backend import BoundDatagenBackend
from benchbox.utils.datagen_contract import installed_contract_problem
from benchbox.utils.datagen_contract_registry import ENTRIES_FIELD, PURPOSE_QUERY_GENERATION, entries_current

CHECK_EXACT = "exact"
CHECK_INVARIANT = "invariant"
CHECK_RANGE = "range"
CHECK_NEVER_EMPTY = "never_empty"
CHECK_STRUCTURAL = "structural"
REFERENCE_CHECK_KINDS = (CHECK_EXACT, CHECK_INVARIANT, CHECK_RANGE, CHECK_NEVER_EMPTY)
ROW_CHECK_KINDS = (CHECK_EXACT, CHECK_INVARIANT, CHECK_RANGE, CHECK_NEVER_EMPTY, CHECK_STRUCTURAL)
TPCH_RANGE_SCALE = 1.0
LOOSE_TOLERANCE = 0.5


@dataclass(frozen=True)
class QueryGeneration:
    seed: int | None = None
    streams_index: int | None = None


UNESTABLISHED_DATA_STAMP = ""

_generation: ContextVar[QueryGeneration | None] = ContextVar("query_generation", default=None)
_run_data_stamp: str | Callable[[], str | None] | None = None
_run_query_backend: BoundDatagenBackend | None = None
_run_wrapped_draws: Callable[[], Sequence[Mapping[str, object]]] | None = None
_run_engine: str | None = None


def current_query_generation() -> QueryGeneration | None:
    return _generation.get()


@contextmanager
def query_generation_context(generation: QueryGeneration | None) -> Iterator[None]:
    token = _generation.set(generation)
    try:
        yield
    finally:
        _generation.reset(token)


def current_run_data_stamp() -> str | None:
    stamp = _run_data_stamp
    if stamp is None or isinstance(stamp, str):
        return stamp
    return stamp()


@contextmanager
def run_data_stamp_context(stamp: str | Callable[[], str | None] | None) -> Iterator[None]:
    global _run_data_stamp
    previous = _run_data_stamp
    _run_data_stamp = stamp
    try:
        yield
    finally:
        _run_data_stamp = previous


@contextmanager
def run_query_backend_context(
    backend: BoundDatagenBackend | None,
    wrapped_draws: Callable[[], Sequence[Mapping[str, object]]] | None = None,
) -> Iterator[None]:
    global _run_query_backend, _run_wrapped_draws
    previous = (_run_query_backend, _run_wrapped_draws)
    _run_query_backend, _run_wrapped_draws = backend, wrapped_draws
    try:
        yield
    finally:
        _run_query_backend, _run_wrapped_draws = previous


@contextmanager
def run_engine_context(engine: str | None) -> Iterator[None]:
    global _run_engine
    previous = _run_engine
    _run_engine = engine.strip().lower() if engine else None
    try:
        yield
    finally:
        _run_engine = previous


def _engine_omits_empty_rollup_row() -> bool:
    engine = _run_engine
    return engine is not None and any(
        engine == name or engine.startswith(f"{name}-") for name in TPCDS_EMPTY_ROLLUP_ENGINES
    )


def _native_run_backend() -> BoundDatagenBackend | None:
    backend = _run_query_backend
    return backend if backend is not None and backend.is_native else None


def reference_registry_key(benchmark_type: str) -> str:
    from benchbox.core.expected_results.ssb_results import SSB_NATIVE_PROVIDER_KEY

    if benchmark_type.strip().lower() == "ssb" and _native_run_backend() is not None:
        return SSB_NATIVE_PROVIDER_KEY
    return benchmark_type


def unverified_native_query_generator() -> str | None:
    for benchmark in ("tpch", "tpcds"):
        problem = installed_contract_problem(benchmark, (PURPOSE_QUERY_GENERATION,))
        if problem is not None:
            return problem
    return None


def native_draw_wrapped(statement: str, scale: float, generation: QueryGeneration) -> bool:
    if _run_wrapped_draws is None:
        return False
    for draw in _run_wrapped_draws():
        if draw.get("query") != statement or draw.get("scale_factor") != scale:
            continue
        if draw.get("seed") != generation.seed:
            continue
        if generation.streams_index is not None and draw.get("stream") != generation.streams_index:
            continue
        return True
    return False


def canonical_benchmark(benchmark_type: str) -> str | None:
    name = benchmark_type.strip().lower().replace("-", "")
    return name if name in INTEGRITY_BENCHMARKS else None


def normalize_statement_id(benchmark: str, query_id: str | int) -> str:
    text = str(query_id).strip()
    if benchmark in {"tpcds", "tpcds_obt"}:
        match = re.fullmatch(r"[Qq]?(\d+)([a-dA-D]?)", text)
        return f"{int(match.group(1))}{match.group(2).lower()}" if match else text
    match = re.search(r"(\d+)", text)
    return str(int(match.group(1))) if match else text


@lru_cache(maxsize=16)
def reference_for(benchmark: str, scale_factor: float) -> RowCountReference | None:
    if not has_reference(benchmark, scale_factor):
        return None
    return load_row_count_reference(benchmark, scale_factor, require_current=False)


def clear_reference_cache() -> None:
    reference_for.cache_clear()


def _short(stamp: str | None) -> str:
    return (stamp or "unknown")[:12]


def _result(
    statement: str,
    actual: int,
    generation: QueryGeneration,
    *,
    valid: bool,
    check: str | None = None,
    bound: str | None = None,
    expected: int | None = None,
    skip: str | None = None,
    unvalidated: bool = False,
    error: str | None = None,
    reference: RowCountReference | None = None,
) -> ValidationResult:
    result = ValidationResult(
        is_valid=valid,
        query_id=statement,
        expected_row_count=expected,
        actual_row_count=actual,
        validation_mode=ValidationMode.SKIP if skip or unvalidated else ValidationMode.EXACT,
        error_message=error,
        warning_message=skip,
        unvalidated=unvalidated,
    )
    result.check = check
    result.bound = bound
    result.stream_checked = True
    result.seed = generation.seed
    result.streams_index = generation.streams_index
    if reference is not None and valid and not skip and not unvalidated:
        result.reference_kind = reference.kind
        result.reference_label = reference.label
    return result


def _failure(
    statement: str,
    benchmark: str,
    actual: int,
    generation: QueryGeneration,
    check: str,
    bound: str,
    detail: str,
    reference: RowCountReference | None,
    expected: int | None = None,
) -> ValidationResult:
    if reference is not None and reference.integrity is not None and check in (CHECK_INVARIANT, CHECK_NEVER_EMPTY):
        basis = f"sample of {reference.integrity.draws} draws"
    elif check == CHECK_STRUCTURAL:
        basis = "template-derived bound"
    else:
        basis = "recorded reference"
    stamp = _short(reference.data_stamp if reference is not None else None)
    message = (
        f"Stream check FAILED: {benchmark} query {statement} returned {actual} rows; {check} check requires {bound} "
        f"({detail}; {basis}; data stamp {stamp})."
    )
    return _result(
        statement,
        actual,
        generation,
        valid=False,
        check=check,
        bound=bound,
        expected=expected,
        error=message,
        reference=reference,
    )


def _structural(
    benchmark: str, statement: str, actual: int, generation: QueryGeneration, reference: RowCountReference | None
) -> tuple[StructuralBound, ValidationResult | None]:
    bound = structural_bound(benchmark, statement)
    if bound.one_row and actual != 1:
        return bound, _failure(
            statement, benchmark, actual, generation, CHECK_STRUCTURAL, "exactly 1", bound.describe(), reference
        )
    if bound.limit is not None and actual > bound.limit:
        return bound, _failure(
            statement,
            benchmark,
            actual,
            generation,
            CHECK_STRUCTURAL,
            f"at most {bound.limit}",
            bound.describe(),
            reference,
        )
    return bound, None


def _structural_bound_text(bound: StructuralBound) -> str:
    return "exactly 1" if bound.one_row else f"at most {bound.limit}"


def _skip(
    statement: str,
    actual: int,
    generation: QueryGeneration,
    bound: StructuralBound,
    reason: str,
    text: str,
) -> ValidationResult:
    return _result(
        statement,
        actual,
        generation,
        valid=True,
        check=CHECK_STRUCTURAL if bound else None,
        bound=_structural_bound_text(bound) if bound else None,
        skip=f"{reason}: {text} Actual rows returned: {actual}",
    )


def _range_bounds(
    benchmark: str, statement: str, scale_factor: float, reference: RowCountReference
) -> tuple[int, int] | None:
    if benchmark != "tpch" or scale_factor != TPCH_RANGE_SCALE:
        return None
    if statement in TPCH_RANGE_ROW_COUNT_BOUNDS:
        return TPCH_RANGE_ROW_COUNT_BOUNDS[statement]
    if statement in TPCH_LOOSE_QUERY_IDS:
        default = reference.exact_stream(None, None)
        if default is not None:
            count = default.row_counts[statement]
            return int(count * (1 - LOOSE_TOLERANCE)), int(count * (1 + LOOSE_TOLERANCE))
    return None


def _query_backend_mismatch(
    benchmark: str, statement: str, scale: float, generation: QueryGeneration, reference: RowCountReference | None
) -> str | None:
    native = _native_run_backend()
    if benchmark == "tpcds_obt" and reference is not None:
        recorded = reference.provenance["generator"]["query_generation"].get(ENTRIES_FIELD) or {}
        if native is None or not entries_current(
            "tpcds", PURPOSE_QUERY_GENERATION, recorded.get(PURPOSE_QUERY_GENERATION)
        ):
            return "the OBT reference requires the native parameter generator used to record its counts."
    if native is None:
        return None
    if (problem := unverified_native_query_generator()) is not None:
        return f"the native query generator's output contract is not the one the corpus replay verified: {problem}"
    if benchmark == "tpcds" and native_draw_wrapped(statement, scale, generation):
        return (
            f"native query generation wrapped the parameter list of query {statement!r} at scale factor "
            f"{scale:g}, so the row counts recorded from dsqgen do not apply."
        )
    return None


def decide_row_count(
    benchmark_type: str,
    query_id: str | int,
    actual_row_count: int,
    scale_factor: float | None,
    *,
    generation: QueryGeneration | None = None,
    data_refreshed: bool = False,
    run_data_stamp: str | None = None,
    run_query_generation_hash: str | None = None,
) -> ValidationResult:
    benchmark = canonical_benchmark(benchmark_type)
    if benchmark is None:
        raise ValueError(f"stream checks cover TPC-H and TPC-DS, not {benchmark_type!r}")
    scale = float(scale_factor or 1.0)
    statement = normalize_statement_id(benchmark, query_id)
    if benchmark == "tpcds_obt" and statement not in QUERY_IDS[benchmark]:
        from benchbox.core.tpcds_obt.dataframe_queries import REGISTRY

        if statement in REGISTRY:
            return ValidationResult(
                is_valid=True,
                query_id=statement,
                expected_row_count=None,
                actual_row_count=actual_row_count,
                validation_mode=ValidationMode.SKIP,
                warning_message="The TPC-DS OBT SQL reference does not cover DataFrame queries.",
            )
    reference = reference_for(benchmark, scale)
    multi_part_parent = benchmark == "tpcds" and statement in tpcds_known_query_ids()
    if reference is not None and statement not in QUERY_IDS[benchmark] and not multi_part_parent:
        return ValidationResult(
            is_valid=False,
            query_id=str(query_id),
            expected_row_count=None,
            actual_row_count=actual_row_count,
            validation_mode=ValidationMode.EXACT,
            error_message=(
                f"Row-count lookup failed: query '{query_id}' (normalized '{statement}') is not a {benchmark} "
                f"statement. Check the query id and variant key. The query is not treated as validated. "
                f"Actual rows returned: {actual_row_count}"
            ),
        )
    generation = generation or QueryGeneration()

    bound, failure = _structural(benchmark, statement, actual_row_count, generation, reference)
    if failure is not None:
        return failure
    refreshed_skip = (
        partial(
            _skip,
            statement,
            actual_row_count,
            generation,
            bound,
            DATA_REFRESHED_REASON,
            f"query {query_id!r} ran after refresh functions changed the {benchmark} data, so exact and range counts "
            "taken from the base data do not apply.",
        )
        if data_refreshed
        else None
    )
    mismatch = _query_backend_mismatch(benchmark, statement, scale, generation, reference)
    if mismatch is not None:
        return _skip(statement, actual_row_count, generation, bound, REFERENCE_DATA_DIFFERS_REASON, mismatch)
    if reference is not None and statement not in QUERY_IDS[benchmark]:
        return _result(
            statement,
            actual_row_count,
            generation,
            valid=True,
            unvalidated=True,
            skip=(
                f"Unvalidated: query '{query_id}' is a multi-part {benchmark} template whose row counts are "
                f"recorded per part. The row count was not checked and is not counted as passed. "
                f"Actual rows returned: {actual_row_count}"
            ),
        )
    if reference is None:
        if refreshed_skip is not None:
            return refreshed_skip()
        fallback = _scale_independent_decision(
            benchmark, statement, actual_row_count, generation, bound, run_query_generation_hash
        )
        if fallback is not None:
            return fallback
        result = _result(
            statement,
            actual_row_count,
            generation,
            valid=True,
            check=CHECK_STRUCTURAL if bound else None,
            bound=_structural_bound_text(bound) if bound else None,
            unvalidated=True,
            skip=(
                f"Unvalidated: {NO_REFERENCE_REASON} (benchmark '{benchmark}', scale factor {scale:g}, "
                f"query '{query_id}'). The row count was not checked and is not counted as passed. Actual rows returned: {actual_row_count}"
            ),
        )
        return result

    stamp = run_data_stamp if run_data_stamp is not None else current_run_data_stamp()
    generation_hash = run_query_generation_hash or current_query_generation_hash(benchmark)
    inapplicable = reference.inapplicable_reason(stamp, generation_hash)
    if inapplicable is not None:
        if (
            refreshed_skip is None
            and stamp == UNESTABLISHED_DATA_STAMP
            and benchmark == "tpch"
            and scale == TPCH_RANGE_SCALE
            and reference.inapplicable_reason(None, generation_hash) is None
        ):
            answer_set = _decide_against_reference(
                benchmark, statement, actual_row_count, scale, generation, reference, bound, data_independent_only=True
            )
            if answer_set is not None:
                return answer_set
        return (
            refreshed_skip()
            if refreshed_skip is not None
            else _skip(
                statement,
                actual_row_count,
                generation,
                bound,
                REFERENCE_DATA_DIFFERS_REASON,
                inapplicable.removeprefix(f"{REFERENCE_DATA_DIFFERS_REASON}: ") + ".",
            )
        )
    return _decide_against_reference(
        benchmark, statement, actual_row_count, scale, generation, reference, bound, refreshed_skip
    )


def _scale_independent_decision(
    benchmark: str,
    statement: str,
    actual: int,
    generation: QueryGeneration,
    bound: StructuralBound | None,
    run_query_generation_hash: str | None,
) -> ValidationResult | None:
    if benchmark != "tpch" or statement not in TPCH_SCALE_INDEPENDENT_QUERY_IDS:
        return None
    recorded = reference_for(benchmark, TPCH_RANGE_SCALE)
    if recorded is None:
        return None
    generation_hash = run_query_generation_hash or current_query_generation_hash(benchmark)
    inapplicable = recorded.inapplicable_reason(None, generation_hash)
    if inapplicable is not None:
        return _skip(
            statement,
            actual,
            generation,
            bound,
            REFERENCE_DATA_DIFFERS_REASON,
            inapplicable.removeprefix(f"{REFERENCE_DATA_DIFFERS_REASON}: ") + ".",
        )
    expected = recorded.streams[0].row_counts[statement]
    if actual != expected:
        return _failure(
            statement,
            benchmark,
            actual,
            generation,
            CHECK_EXACT,
            f"exactly {expected}",
            "scale-independent count from the scale factor 1 reference",
            None,
            expected,
        )
    return _result(
        statement, actual, generation, valid=True, check=CHECK_EXACT, bound=f"exactly {expected}", expected=expected
    )


def _empty_rollup_skip(
    statement: str, benchmark: str, actual: int, expected: int, generation: QueryGeneration, bound: StructuralBound
) -> ValidationResult | None:
    if not (
        actual == 0
        and expected == 1
        and benchmark == "tpcds"
        and statement == TPCDS_EMPTY_ROLLUP_QUERY_ID
        and _engine_omits_empty_rollup_row()
    ):
        return None
    return _skip(
        statement,
        actual,
        generation,
        bound,
        EMPTY_ROLLUP_REASON,
        f"query {statement!r} groups by ROLLUP over no input rows here; the reference count {expected} is the "
        "grand-total row that SQL-standard engines return, and this engine returns no row for an empty ROLLUP.",
    )


def _unshipped_draw_skip(
    statement: str, actual: int, generation: QueryGeneration, bound: StructuralBound
) -> ValidationResult:
    text = f"OBT query {statement!r} has no shipped exact draw for seed {generation.seed}."
    return _skip(statement, actual, generation, bound, PARAMETER_SENSITIVE_REASON, text)


def _exact_entry(
    reference: RowCountReference, generation: QueryGeneration, refreshed: bool, data_independent_only: bool
) -> StreamReference | None:
    default_parameters = generation.seed is None and generation.streams_index is None
    if refreshed or (data_independent_only and not default_parameters):
        return None
    return reference.exact_stream(generation.seed, generation.streams_index)


def _decide_against_reference(
    benchmark: str,
    statement: str,
    actual: int,
    scale: float,
    generation: QueryGeneration,
    reference: RowCountReference,
    bound: StructuralBound,
    refreshed_skip: Callable[[], ValidationResult] | None = None,
    data_independent_only: bool = False,
) -> ValidationResult | None:
    result = _check_against_reference(
        benchmark, statement, actual, scale, generation, reference, bound, refreshed_skip, data_independent_only
    )
    if (
        benchmark == "tpcds_obt"
        and result is not None
        and result.is_valid
        and _exact_entry(reference, generation, refreshed_skip is not None, data_independent_only) is None
    ):
        return _unshipped_draw_skip(statement, actual, generation, bound)
    return result


def _decide_exact(
    benchmark: str,
    statement: str,
    actual: int,
    generation: QueryGeneration,
    reference: RowCountReference,
    bound: StructuralBound,
    entry: StreamReference,
) -> ValidationResult:
    expected = entry.row_counts[statement]
    if actual != expected:
        return _empty_rollup_skip(statement, benchmark, actual, expected, generation, bound) or _failure(
            statement,
            benchmark,
            actual,
            generation,
            CHECK_EXACT,
            f"exactly {expected}",
            f"reference stream {entry.query_parameters}",
            reference,
            expected,
        )
    return _result(
        statement,
        actual,
        generation,
        valid=True,
        check=CHECK_EXACT,
        bound=f"exactly {expected}",
        expected=expected,
        reference=reference,
    )


def _check_against_reference(
    benchmark: str,
    statement: str,
    actual: int,
    scale: float,
    generation: QueryGeneration,
    reference: RowCountReference,
    bound: StructuralBound,
    refreshed_skip: Callable[[], ValidationResult] | None = None,
    data_independent_only: bool = False,
) -> ValidationResult | None:
    entry = _exact_entry(reference, generation, refreshed_skip is not None, data_independent_only)
    if entry is not None:
        return _decide_exact(benchmark, statement, actual, generation, reference, bound, entry)
    integrity = reference.integrity
    if (
        refreshed_skip is None
        and not data_independent_only
        and integrity is not None
        and statement in integrity.invariant_counts
    ):
        expected = integrity.invariant_counts[statement]
        if actual != expected:
            return _failure(
                statement,
                benchmark,
                actual,
                generation,
                CHECK_INVARIANT,
                f"exactly {expected}",
                "count never varied across the sample",
                reference,
                expected,
            )
        return _result(
            statement,
            actual,
            generation,
            valid=True,
            check=CHECK_INVARIANT,
            bound=f"exactly {expected}",
            expected=expected,
            reference=reference,
        )
    bounds = None if refreshed_skip is not None else _range_bounds(benchmark, statement, scale, reference)
    if bounds is not None:
        low, high = bounds
        text = f"{low} to {high}"
        if not low <= actual <= high:
            return _failure(
                statement,
                benchmark,
                actual,
                generation,
                CHECK_RANGE,
                text,
                "range from the parameter domain",
                reference,
            )
        return _result(statement, actual, generation, valid=True, check=CHECK_RANGE, bound=text, reference=reference)
    if data_independent_only:
        return None
    if integrity is not None and statement in integrity.never_empty:
        if actual < 1:
            return _failure(
                statement,
                benchmark,
                actual,
                generation,
                CHECK_NEVER_EMPTY,
                "at least 1 row",
                "never returned zero rows across the sample",
                reference,
            )
        return _result(
            statement,
            actual,
            generation,
            valid=True,
            check=CHECK_NEVER_EMPTY,
            bound="at least 1 row",
            reference=reference,
        )
    return (
        refreshed_skip()
        if refreshed_skip is not None
        else _skip(
            statement,
            actual,
            generation,
            bound,
            PARAMETER_SENSITIVE_REASON,
            f"query {statement!r} row count at scale factor {scale:g} depends on the substitution parameters; "
            "no exact, invariant, range or must-return-rows check applies.",
        )
    )


def stream_checks_record(benchmark_id: str, scale_factor: float, query_rows: list[dict] | None) -> dict | None:
    benchmark = canonical_benchmark(benchmark_id)
    if benchmark is None or not isinstance(query_rows, list):
        return None
    counts: dict[str, int] = {}
    for row in query_rows:
        evidence = row.get("row_count_validation") if isinstance(row, dict) else None
        check = evidence.get("check") if isinstance(evidence, dict) else None
        if check in ROW_CHECK_KINDS:
            counts[check] = counts.get(check, 0) + 1
    if not counts:
        return None
    reference = reference_for(benchmark, float(scale_factor))
    if reference is None and benchmark == "tpch" and "exact" in counts:
        reference = reference_for(benchmark, TPCH_RANGE_SCALE)
    references = []
    reference_applied = any(kind in counts for kind in REFERENCE_CHECK_KINDS)
    if reference_applied and reference is not None and reference.receipt_sha256 and reference.integrity is not None:
        references.append(
            {
                "benchmark": benchmark,
                "scale_factor": reference.scale_factor,
                "file": f"{benchmark}_row_counts_sf{reference.scale_factor:g}.json",
                "sha256": reference.receipt_sha256,
                "data_stamp": reference.data_stamp,
                "query_generation_hash": reference.query_generation_hash,
                "sample_draws": reference.integrity.draws,
            }
        )
    return {"references": references, "checks": {kind: counts[kind] for kind in ROW_CHECK_KINDS if kind in counts}}
