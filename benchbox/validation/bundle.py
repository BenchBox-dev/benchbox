from __future__ import annotations

import contextlib
import datetime
import functools
import hashlib
import importlib.util
import json
import math
import re
import statistics
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from benchbox.core.expected_results.row_count_references import RowCountReference

FETCH_MODES = ("rows", "arrow")


def _load_schema_policy_helpers():
    try:
        from benchbox.core.results.schema_policy import (
            PUBLIC_SUBMISSION_SCHEMA_POLICY,
            predates_qualification_receipt,
            result_schema_version_value,
            supports_benchbox_build,
            supports_capture_and_vendor_fields,
            supports_qualification_receipt,
            supports_run_timeout_marker,
            supports_stream_checks,
            supports_tpcdi_block,
            tpc_field_problem,
        )

        return (
            predates_qualification_receipt,
            PUBLIC_SUBMISSION_SCHEMA_POLICY,
            result_schema_version_value,
            supports_benchbox_build,
            supports_capture_and_vendor_fields,
            supports_qualification_receipt,
            supports_run_timeout_marker,
            supports_stream_checks,
            supports_tpcdi_block,
            tpc_field_problem,
        )
    except ImportError:
        pass
    helper_path = Path(__file__).resolve().parents[1] / "core" / "results" / "schema_policy.py"
    spec = importlib.util.spec_from_file_location("_benchbox_schema_policy", helper_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load schema version policy from {helper_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return (
        module.predates_qualification_receipt,
        module.PUBLIC_SUBMISSION_SCHEMA_POLICY,
        module.result_schema_version_value,
        module.supports_benchbox_build,
        module.supports_capture_and_vendor_fields,
        module.supports_qualification_receipt,
        module.supports_run_timeout_marker,
        module.supports_stream_checks,
        module.supports_tpcdi_block,
        module.tpc_field_problem,
    )


(
    predates_qualification_receipt,
    PUBLIC_SUBMISSION_SCHEMA_POLICY,
    result_schema_version_value,
    supports_benchbox_build,
    supports_capture_and_vendor_fields,
    supports_qualification_receipt,
    supports_run_timeout_marker,
    supports_stream_checks,
    supports_tpcdi_block,
    tpc_field_problem,
) = _load_schema_policy_helpers()


try:
    from benchbox.core.results.provenance import (
        FUNDING_SOURCES,
        PLAN_TIERS,
        PRODUCERS,
        RESULT_SOURCES,
        VENDOR_PROVENANCE_FIELDS,
    )
except ImportError:
    FUNDING_SOURCES = ("employer", "personal", "free-trial", "vendor-sponsored", "grant", "unspecified")
    PLAN_TIERS = ("paid", "free", "trial", "unspecified")
    VENDOR_PROVENANCE_FIELDS = ("plan_tier", "preview_features", "vendor_permission", "vendor_notice", "self_run")
    RESULT_SOURCES = ("internal", "community", "vendor")
    PRODUCERS = ("ci", "manual")

try:
    from benchbox.core.results.platform_options import is_secret_option_key
except ImportError:

    def is_secret_option_key(key: str) -> bool:
        normalized = re.sub(r"[^a-z0-9]", "", key.lower())
        return any(
            part in normalized
            for part in ("password", "passwd", "pwd", "token", "secret", "credential", "apikey", "accesskey")
        )


try:
    from benchbox.utils.environment import EXECUTION_CLASSES
except ImportError:
    EXECUTION_CLASSES = ("native", "container")

try:
    from benchbox.core.results.power_stream_policy import POWER_STREAM_POLICY_SPEC_SEQUENCE
except ImportError:
    POWER_STREAM_POLICY_SPEC_SEQUENCE = "spec-sequence"

KNOWN_COMPLIANCE_CLASSES = frozenset({"official", "unofficial_nonstandard", "unofficial_subscale"})


def _load_query_status_module():
    helper_path = Path(__file__).resolve().parents[1] / "core" / "results" / "query_status.py"
    spec = importlib.util.spec_from_file_location("_benchbox_query_status", helper_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load failed-query policy from {helper_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_corpus_rule_module():
    helper_path = Path(__file__).resolve().parents[1] / "core" / "results" / "corpus_rule.py"
    spec = importlib.util.spec_from_file_location("_benchbox_corpus_rule", helper_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load corpus rule from {helper_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_query_status = _load_query_status_module()
_corpus_rule = _load_corpus_rule_module()
MIN_THROUGHPUT_STREAMS = _corpus_rule.min_throughput_streams()
bundle_failed_query_count = _query_status.bundle_failed_query_count
documented_exclusions_cover_failures = _query_status.documented_exclusions_cover_failures


def _load_timing_field_helpers():
    helper_path = Path(__file__).resolve().parents[1] / "core" / "results" / "timing_fields.py"
    spec = importlib.util.spec_from_file_location("_benchbox_timing_fields", helper_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load timing field rules from {helper_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (
        module.platform_timing_problems,
        module.run_timing_problems,
        module.net_estimate_problems,
        module.bundle_timing_field_paths,
        module.supports_timing_fields,
        module.client_link_timing_problems,
        module.required_timing_problems,
        module.EXTERNAL_SCAN_FIGURES,
        module.PLATFORM_TIMING_VALID_STATUS,
        module.THROUGHPUT_LOOKUP_SKIPPED,
    )


(
    platform_timing_problems,
    run_timing_problems,
    net_estimate_problems,
    bundle_timing_field_paths,
    supports_timing_fields,
    client_link_timing_problems,
    required_timing_problems,
    EXTERNAL_SCAN_FIGURES,
    PLATFORM_TIMING_VALID_STATUS,
    THROUGHPUT_LOOKUP_SKIPPED,
) = _load_timing_field_helpers()


REDACTED_PLACEHOLDER = "<redacted>"
DEFAULT_PII_PATTERNS = (
    r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b",
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b",
    r"\b\d{3}-\d{2}-\d{4}\b",
)


BEARER_TOKEN_RE = re.compile(r"\b(bearer)\s+[a-z0-9._~+/=-]+", flags=re.IGNORECASE)
_URL_PASSWORD_RE = re.compile(r"://[^/@\s:'\"]*:(?!\*)[^/@\s'\"]+@")
_SECRET_ASSIGNMENT_RE = re.compile(r"\b([a-z0-9][a-z0-9_.-]*)=([^&\s,;)]*)", flags=re.IGNORECASE)


def contains_public_credential(value: Any) -> bool:
    if isinstance(value, dict):
        return any(contains_public_credential(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_public_credential(item) for item in value)
    if not isinstance(value, str):
        return False
    if _URL_PASSWORD_RE.search(value) or BEARER_TOKEN_RE.search(value):
        return True
    for match in _SECRET_ASSIGNMENT_RE.finditer(value):
        assigned = match.group(2).strip("'\"")
        if (
            assigned
            and not assigned.startswith(("*", REDACTED_PLACEHOLDER, "[REDACTED]"))
            and is_secret_option_key(match.group(1))
        ):
            return True
    return False


NEUTRAL_PLACEHOLDERS = frozenset({"/data", "/output"})

_PATH_TAIL = r"[^\s'\",;)]*"
_PATH_BOUNDARY = r"(?=[/\\\s'\",;)\]}]|$)"

PRIVATE_LOCAL_ROOTS = (
    "~",
    "/Users",
    "/home",
    "/root",
    "/private",
    "/var/folders",
    "/var/run",
    "/Volumes",
    "/tmp",
    "/mnt",
    "/opt",
)

PRIVATE_LOCAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    rf"(?:{'|'.join(PRIVATE_LOCAL_ROOTS)})/{_PATH_TAIL}"
    rf"|[A-Za-z]:\\{_PATH_TAIL}"
    rf"|[A-Za-z]:/(?!/){_PATH_TAIL}"
    r")"
    rf"|(?<![A-Za-z0-9_\\])\\{{2,}}[A-Za-z0-9_.$-]+\\+{_PATH_TAIL}"
    rf"|(?<![A-Za-z0-9_:/\\])//[A-Za-z0-9_.$-]+/[A-Za-z0-9_.$-]+{_PATH_TAIL}",
    flags=re.IGNORECASE,
)


def is_neutral_placeholder(text: str) -> bool:
    return text.rstrip("/\\") in NEUTRAL_PLACEHOLDERS


def _root_variants(root: str | Path) -> set[str]:
    text = str(root).rstrip("/\\")
    if not text:
        return set()
    if not (text.startswith(("/", "\\")) or text[1:3] in (":\\", ":/")):
        with contextlib.suppress(OSError, RuntimeError):
            text = str(Path(text).resolve()).rstrip("/\\")
    if len(text) <= 1 or not (text.startswith(("/", "\\")) or text[1:3] in (":\\", ":/")):
        return set()
    if is_neutral_placeholder(text):
        return set()
    variants = {text, text.replace("\\", "/")}
    with contextlib.suppress(OSError, RuntimeError):
        resolved = str(Path(text).resolve()).rstrip("/\\")
        variants |= {resolved, resolved.replace("\\", "/")}
    return {variant for variant in variants if len(variant) > 1 and not is_neutral_placeholder(variant)}


def _root_alternatives(variants: Iterable[str]) -> list[str]:
    alternatives = []
    for variant in sorted(variants, key=len, reverse=True):
        alternatives.append(rf"(?<![A-Za-z0-9_]){re.escape(variant)}")
        if variant.startswith("/") and len(variant.strip("/").split("/")) >= 2:
            alternatives.append(rf"(?<![A-Za-z0-9_/.]){re.escape(variant[1:])}")
    return alternatives


def _is_home_or_ancestor(root: str, home: Path) -> bool:
    with contextlib.suppress(ValueError):
        return home.is_relative_to(Path(root))
    return False


def _keep_closing_brackets(match: re.Match[str]) -> str:
    matched = match.group(0)
    return REDACTED_PLACEHOLDER + matched[len(matched.rstrip("]}")) :]


class LocalPathDetector:
    def __init__(self, roots: Iterable[str | Path] = (), *, redact_home: bool = True):
        home = Path.home() if redact_home else None
        data_variants: set[str] = set()
        for root in roots:
            data_variants |= {v for v in _root_variants(root) if home is None or not _is_home_or_ancestor(v, home)}
        self._data_re = (
            re.compile("(?:" + "|".join(_root_alternatives(data_variants)) + ")" + _PATH_BOUNDARY)
            if data_variants
            else None
        )
        home_variants = _root_variants(home) if home is not None else set()
        self._home_re = (
            re.compile(
                "(?:" + "|".join(_root_alternatives(home_variants)) + ")" + _PATH_BOUNDARY + r"(?:[/\\][^\s'\",;)]*)?"
            )
            if home_variants
            else None
        )

    def contains(self, text: str) -> bool:
        if self._data_re is not None and self._data_re.search(text):
            return True
        if self._home_re is not None and self._home_re.search(text):
            return True
        return any(not is_neutral_placeholder(match.group(0)) for match in PRIVATE_LOCAL_PATH_RE.finditer(text))

    def redact_text(self, text: str) -> str:
        if self._data_re is not None:
            text = self._data_re.sub(REDACTED_PLACEHOLDER, text)
        if self._home_re is not None:
            text = self._home_re.sub(_keep_closing_brackets, text)
        return PRIVATE_LOCAL_PATH_RE.sub(
            lambda match: match.group(0) if is_neutral_placeholder(match.group(0)) else _keep_closing_brackets(match),
            text,
        )

    def redact_value(self, value: Any) -> Any:
        return redact_structure(value, self.redact_text)

    def find_leaks(self, value: Any, key_path: tuple[str, ...] = ()) -> list[str]:
        leaks: list[str] = []
        stack: list[tuple[Any, tuple[str, ...]]] = [(value, key_path)]
        while stack:
            node, path = stack.pop()
            if isinstance(node, dict):
                children = []
                for key, child in node.items():
                    label = str(key)
                    if isinstance(key, str) and self.contains(key):
                        label = "<key>"
                        leaks.append(".".join((*path, label)))
                    children.append((child, (*path, label)))
                stack.extend(reversed(children))
            elif isinstance(node, (list, tuple, set, frozenset)):
                stack.extend(reversed([(child, (*path, str(index))) for index, child in enumerate(node)]))
            elif isinstance(node, str) and self.contains(node):
                leaks.append(".".join(path) or "<root>")
        return leaks


def redact_structure(value: Any, redact_text: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: redact_structure(child, redact_text) for key, child in value.items()}
    if isinstance(value, list):
        return [redact_structure(child, redact_text) for child in value]
    if isinstance(value, tuple):
        return tuple(redact_structure(child, redact_text) for child in value)
    return value


@functools.lru_cache(maxsize=32)
def _cached_detector(roots: tuple[str, ...], redact_home: bool, home: str) -> LocalPathDetector:
    return LocalPathDetector(roots, redact_home=redact_home)


def local_path_detector(roots: Iterable[str | Path] = (), *, redact_home: bool = True) -> LocalPathDetector:
    return _cached_detector(
        tuple(sorted({str(root) for root in roots if root})), redact_home, str(Path.home()) if redact_home else ""
    )


def _public_scan_detector(roots: Iterable[str | Path], home: Path | None) -> LocalPathDetector:
    scan_roots = [*roots]
    if home is not None:
        scan_roots.append(str(home))
    return local_path_detector(scan_roots, redact_home=False)


def public_path_detector(roots: Iterable[str | Path] = ()) -> LocalPathDetector:
    home = None
    with contextlib.suppress(OSError, RuntimeError):
        home = Path.home()
    return _public_scan_detector(roots, home)


def find_public_path_leaks(value: Any, key_path: tuple[str, ...] = (), roots: Iterable[str | Path] = ()) -> list[str]:
    return public_path_detector(roots).find_leaks(value, key_path)


PATH_PRIVACY_CONTRACT_VERSION = 1
_CONTRACT_SYNTHETIC_HOME = "/srv/example-home"

_PATH_PRIVACY_CASES: tuple[dict[str, Any], ...] = (
    {"id": "known-root-users", "text": "/Users/example-user/run/results.json", "leak": True},
    {"id": "known-root-tmp-in-sentence", "text": "wrote plan to /tmp/example-run/plan.txt", "leak": True},
    {"id": "known-root-tilde", "text": "~/example/plan.json", "leak": True},
    {"id": "known-root-opt", "text": "/opt/example/bin", "leak": True},
    {"id": "drive-letter-backslash", "text": "C:\\Example\\run\\plan.json", "leak": True},
    {"id": "drive-letter-forward-slash", "text": "D:/example/run/plan.json", "leak": True},
    {"id": "unc-backslash", "text": "\\\\example-host\\share\\run", "leak": True},
    {"id": "unc-forward-slash", "text": "//example-host/share/run", "leak": True},
    {"id": "placeholder-data", "text": "/data", "leak": False},
    {"id": "placeholder-output-slash", "text": "/output/", "leak": False},
    {"id": "placeholder-redacted", "text": REDACTED_PLACEHOLDER, "leak": False},
    {"id": "relative-path", "text": "results/example/plan.json", "leak": False},
    {"id": "url-with-known-root-segment", "text": "https://example.com/Users/profile", "leak": False},
    {"id": "unknown-absolute-root", "text": "/srv/example-service/data", "leak": False},
    {"id": "no-path", "text": "scan on lineitem uses index", "leak": False},
    {"id": "data-root-match", "text": "/srv/example-data/run/plan.json", "roots": ["/srv/example-data"], "leak": True},
    {
        "id": "data-root-boundary",
        "text": "/srv/example-database/plan.json",
        "roots": ["/srv/example-data"],
        "leak": False,
    },
    {
        "id": "neutral-placeholder-never-a-root",
        "text": "/data/run/plan.json",
        "roots": ["/data"],
        "leak": False,
    },
    {"id": "home-root-match", "text": f"{_CONTRACT_SYNTHETIC_HOME}/run/plan.json", "home": True, "leak": True},
    {"id": "home-root-exact", "text": _CONTRACT_SYNTHETIC_HOME, "home": True, "leak": True},
    {
        "id": "home-ancestor-configured-root-still-scanned",
        "text": "/srv/other-service/run",
        "roots": ["/srv"],
        "home": True,
        "leak": True,
    },
)


def _contract_case_verdict(case: Mapping[str, Any]) -> bool:
    home = Path(_CONTRACT_SYNTHETIC_HOME) if case.get("home") else None
    return _public_scan_detector(case.get("roots", ()), home).contains(case["text"])


def build_path_privacy_contract() -> dict[str, Any]:
    cases = []
    for case in _PATH_PRIVACY_CASES:
        verdict = _contract_case_verdict(case)
        if verdict != case["leak"]:
            raise ValueError(
                f"path privacy contract case {case['id']!r} expects leak={case['leak']} but the detector says {verdict}"
            )
        cases.append(
            {
                "id": case["id"],
                "text": case["text"],
                "roots": list(case.get("roots", ())),
                "home": bool(case.get("home", False)),
                "leak": case["leak"],
            }
        )
    return {
        "schema_version": PATH_PRIVACY_CONTRACT_VERSION,
        "known_roots": sorted(PRIVATE_LOCAL_ROOTS),
        "drive_letter": {"separators": ["\\", "/"], "double_slash_excluded_for_forward": True},
        "unc": {"prefixes": ["\\\\", "//"]},
        "placeholder_allowlist": sorted(NEUTRAL_PLACEHOLDERS),
        "redacted_placeholder": REDACTED_PLACEHOLDER,
        "home_root": {"scanned_as_root": True, "synthetic_home": _CONTRACT_SYNTHETIC_HOME},
        "pattern": {"source": PRIVATE_LOCAL_PATH_RE.pattern, "flags": PRIVATE_LOCAL_PATH_RE.flags},
        "cases": cases,
    }


SUBMISSION_NOTES_MAX_LEN = 500

KNOWN_DEFECT_IDS = frozenset(
    {
        "defective-capped-engine-parallelism",
        "defective-macdbgen-addresses",
        "defective-sqlite-clickbench-row-counts",
        "defective-superseded-sql-translation",
        "defective-tpcds-obt-parameters",
        "defective-tpchavoc-variant-divergence",
        "defective-variant-or-loader-wrong-result",
        "defective-windows-dsdgen-scale",
        "superseded-data-generator",
        "superseded-measurement-method",
    }
)

KNOWN_DEFECT_REASONS = {
    "defective-capped-engine-parallelism": "Ran with the engine's query parallelism capped below its default; replaced by a default-parallelism run.",
    "defective-macdbgen-addresses": "Data came from a defective macOS dbgen build that wrote non-canonical addresses.",
    "defective-sqlite-clickbench-row-counts": "Recorded wrong ClickBench row counts on SQLite.",
    "defective-superseded-sql-translation": "Recorded wrong results from a SQL translation that has since been fixed.",
    "defective-tpcds-obt-parameters": "TPC-DS One Big Table query parameters were rendered wrongly, so queries returned wrong rows.",
    "defective-tpchavoc-variant-divergence": "TPC-Havoc variants of one query returned differing row counts.",
    "defective-variant-or-loader-wrong-result": "A BenchBox query variant or data loader produced wrong values.",
    "defective-windows-dsdgen-scale": "Data came from a Windows dsdgen build with a wrong scale factor.",
    "superseded-data-generator": "Produced by a superseded data generator; not comparable with current bundles.",
    "superseded-measurement-method": "Measured with a method BenchBox has since replaced; not comparable with current results.",
}
KNOWN_DEFECT_REASON_MAX_LEN = 200

APPLIED_RECEIPT_MAX_ENTRIES = 10_000
APPLIED_COMPANION_MAX_BYTES = 8 * 1024 * 1024


REQUIRED_TOP_KEYS = ("result_schema_version", "run", "benchmark", "platform", "summary", "queries")
REQUIRED_RUN_KEYS = {"id", "timestamp", "total_duration_ms"}
REQUIRED_BENCHMARK_KEYS = {"id", "scale_factor"}
REQUIRED_PLATFORM_KEYS = {"name"}
REQUIRED_QUERY_KEYS = {"id", "ms"}

ACCEPTED_VERSION_PREFIX = "2."
NUMERIC_SCHEMA_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")
ROW_COUNT_VALIDATION_SCHEMA_VERSION = (2, 2)
ROW_COUNT_VALIDATION_MESSAGE_MAX_CHARS = 500
ROW_COUNT_VALIDATION_STATUSES = frozenset({"PASSED", "FAILED", "SKIPPED", "UNVALIDATED", "ERROR"})
ROW_COUNT_VALIDATION_FIELDS = frozenset(
    {"status", "expected", "actual", "error", "warning", "check", "bound", "seed", "streams_index"}
)
ROW_COUNT_VALIDATION_REQUIRED_FIELDS = frozenset({"status", "expected", "actual"})
ROW_COUNT_VALIDATION_STREAM_FIELDS = frozenset({"check", "bound", "seed", "streams_index"})
ROW_COUNT_VALIDATION_CHECKS = frozenset({"exact", "invariant", "range", "never_empty", "structural"})
ROW_COUNT_VALIDATION_BOUND_MAX_CHARS = 120
STREAM_CHECKS_BENCHMARKS = frozenset({"tpch", "tpcds", "tpcds_obt"})
STREAM_CHECKS_REFERENCE_FIELDS = frozenset(
    {"benchmark", "scale_factor", "file", "sha256", "data_stamp", "query_generation_hash", "sample_draws"}
)

OVERRIDE_SUFFIX = ".override.json"
FAILED_RUN_SUFFIX = ".failed.json"
COMPANION_SUFFIXES = (".plans.json", ".tuning.json", ".applied.json", OVERRIDE_SUFFIX)
NON_RESULT_SUFFIXES = (*COMPANION_SUFFIXES, FAILED_RUN_SUFFIX)
SUBMISSION_MANIFEST_FILENAME = "submission-manifest.json"
SUBMISSION_MANIFEST_SUFFIX = ".manifest.json"
PUBLIC_CLEAN_VALIDATION_STATUS = "passed"
PUBLIC_NO_REFERENCE_VALIDATION_STATUS = _query_status.NO_REFERENCE_VALIDATION_STATUS.lower()
PUBLIC_ADMITTED_VALIDATION_STATUSES = frozenset({PUBLIC_CLEAN_VALIDATION_STATUS, PUBLIC_NO_REFERENCE_VALIDATION_STATUS})
PUBLIC_MIRROR_ALLOWED_VALIDATION_STATUSES = PUBLIC_ADMITTED_VALIDATION_STATUSES | frozenset({"partial", "not_run"})
PUBLIC_NON_CLEAN_TRANSLATION_STATUSES = {"fallback", "failed"}
TPCDI_BENCHMARK_ID = "tpcdi"


def _load_subscale_policy_module():
    helper_path = Path(__file__).resolve().parents[1] / "core" / "results" / "subscale_policy.py"
    spec = importlib.util.spec_from_file_location("_benchbox_subscale_policy", helper_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load benchmark id normalisation from {helper_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_SUBSCALE_POLICY = _load_subscale_policy_module()
normalize_tpc_benchmark_id = _SUBSCALE_POLICY.normalize_tpc_benchmark_id

CANONICAL_LOGICAL_QUERY_COUNTS: dict[str, int] = {
    "tpch": 22,
    "tpch_skew": 22,
    "tpchavoc": 22,
    "tpcds": 99,
    "ssb": 13,
    "star_schema": 13,
    "clickbench": 43,
}

_TPCH_CANONICAL_IDS = frozenset(str(i) for i in range(1, 23))
_TPCDS_CANONICAL_IDS = frozenset(str(i) for i in range(1, 100))
_SSB_CANONICAL_IDS = frozenset(
    {
        "1.1",
        "1.2",
        "1.3",
        "2.1",
        "2.2",
        "2.3",
        "3.1",
        "3.2",
        "3.3",
        "3.4",
        "4.1",
        "4.2",
        "4.3",
    }
)
_CLICKBENCH_CANONICAL_IDS = frozenset(str(i) for i in range(1, 44))
_TPCDS_OBT_STATEMENT_IDS = (
    _TPCDS_CANONICAL_IDS - {"8", "14", "21", "22", "23", "24", "37", "39", "54", "72", "82", "84"}
) | frozenset(f"{number}{part}" for number in (14, 23, 24) for part in ("a", "b"))

CANONICAL_LOGICAL_QUERY_IDS: dict[str, frozenset[str]] = {
    "tpch": _TPCH_CANONICAL_IDS,
    "tpch_skew": _TPCH_CANONICAL_IDS,
    "tpchavoc": _TPCH_CANONICAL_IDS,
    "tpcds": _TPCDS_CANONICAL_IDS,
    "ssb": _SSB_CANONICAL_IDS,
    "star_schema": _SSB_CANONICAL_IDS,
    "clickbench": _CLICKBENCH_CANONICAL_IDS,
}

TPCHAVOC_CANONICAL_VARIANTS = frozenset(f"{query}_v{variant}" for query in range(1, 23) for variant in range(1, 11))
DUCKDB_HAVOC_RELEASE_VARIANTS = TPCHAVOC_CANONICAL_VARIANTS - {"5_v1"}
DUCKDB_HAVOC_RELEASE_ITERATIONS = 3
TPCHAVOC_DOCUMENTED_SKIPS: dict[str, frozenset[str]] = {
    "sqlite": frozenset(["5_v8"]),
    "starrocks": frozenset(["8_v1"]),
    "datafusion": frozenset(
        [
            "14_v8",
            "16_v10",
            "16_v7",
            "17_v10",
            "17_v7",
            "4_v10",
            "4_v7",
            "7_v1",
            "8_v1",
            "9_v1",
        ]
    ),
    "lakesail": frozenset(
        [
            "10_v1",
            "11_v4",
            "11_v9",
            "12_v1",
            "14_v2",
            "14_v8",
            "16_v1",
            "16_v10",
            "16_v7",
            "17_v10",
            "17_v2",
            "17_v4",
            "17_v7",
            "1_v1",
            "1_v8",
            "2_v5",
            "2_v7",
            "3_v1",
            "4_v10",
            "4_v7",
            "5_v4",
            "6_v2",
            "7_v1",
            "8_v1",
            "9_v1",
        ]
    ),
    "clickhouse-local": frozenset(
        [
            "10_v1",
            "11_v4",
            "13_v8",
            "14_v8",
            "16_v1",
            "17_v10",
            "17_v7",
            "1_v10",
            "3_v1",
            "3_v10",
            "3_v9",
            "4_v10",
            "4_v7",
            "5_v1",
            "5_v10",
            "5_v4",
        ]
    ),
    "clickhouse-server": frozenset(
        [
            "10_v1",
            "11_v4",
            "13_v8",
            "14_v8",
            "16_v1",
            "16_v4",
            "17_v10",
            "17_v7",
            "1_v10",
            "3_v1",
            "3_v10",
            "3_v9",
            "4_v10",
            "4_v7",
            "5_v1",
            "5_v10",
            "5_v4",
        ]
    ),
    "postgres-extensions": frozenset(
        [
            "10_v9",
            "11_v9",
            "13_v9",
            "5_v9",
            "7_v9",
            "9_v9",
        ]
    ),
    "snowflake": frozenset(["2_v2"]),
    "bigquery": frozenset(["2_v2"]),
}


def _tpchavoc_documented_skips(platform_name: Any) -> frozenset[str]:
    if not isinstance(platform_name, str):
        return frozenset()
    platform = re.sub(r"[^a-z0-9]+", "-", platform_name.lower()).strip("-")
    if platform in {"clickhouse", "clickhouse-cloud"}:
        return TPCHAVOC_DOCUMENTED_SKIPS["clickhouse-server"]
    if platform in {"pg-duckdb", "pg-mooncake", "timescaledb"}:
        return TPCHAVOC_DOCUMENTED_SKIPS["postgres-extensions"]
    return TPCHAVOC_DOCUMENTED_SKIPS.get(platform, frozenset())


def _has_positive_timing(query: dict) -> bool:
    raw = query.get("ms")
    if isinstance(raw, bool):
        return False
    try:
        ms = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(ms) and ms > 0


_COVERAGE_PREFIX_PATTERNS = (
    re.compile(r"query_?(?=\d)", re.IGNORECASE),
    re.compile(r"Q(?=\d|[a-z])"),
    re.compile(r"q(?=\d)"),
)


def _normalize_coverage_query_id(raw_id: Any) -> str | None:
    if not isinstance(raw_id, str):
        return None
    text = raw_id.strip()
    if not text:
        return None
    for pattern in _COVERAGE_PREFIX_PATTERNS:
        match = pattern.match(text)
        if match:
            text = text[match.end() :]
            break
    text = text.strip()
    if not text:
        return None
    if "." in text:
        base, _, ext = text.rpartition(".")
        if ext.isalpha():
            text = base.strip()
            if not text:
                return None
    match = re.fullmatch(r"(\d+)([A-Za-z]+)?", text)
    if match:
        digits, suffix = match.groups()
        return f"{digits}{suffix.lower() if suffix else ''}"
    return text


KNOWN_BENCHMARKS = {
    "tpch",
    "tpcds",
    "ssb",
    "star_schema",
    "clickbench",
    "nyctaxi",
    "flightdata",
    "tsbs-devops",
    "tsbs_devops",
    "h2odb",
    "amplab",
    "coffeeshop",
    "joinorder",
    "tpch_skew",
    "tpchavoc",
    "datavault",
    "tpcdi",
    "tpcds_obt",
    "read_primitives",
    "write_primitives",
    "metadata_primitives",
    "transaction_primitives",
    "ai_primitives",
    "vector_search",
    "semi_structured",
}
KNOWN_PLATFORMS = {
    "duckdb",
    "datafusion",
    "ducklake",
    "polars",
    "sqlite",
    "motherduck",
    "clickhouse",
    "clickhouse-local",
    "clickhouse-server",
    "clickhouse-cloud",
    "snowflake",
    "databricks",
    "bigquery",
    "redshift",
    "athena",
    "firebolt",
    "postgresql",
    "cedardb",
    "timescaledb",
    "pg-duckdb",
    "pg_duckdb",
    "pg-mooncake",
    "pg_mooncake",
    "trino",
    "starburst",
    "presto",
    "influxdb",
    "questdb",
    "starrocks",
    "databend",
    "doris",
    "spark",
    "pyspark",
    "lakesail",
    "pandas",
    "cudf",
    "dask",
    "synapse",
    "fabric_dw",
    "fabric-lakehouse",
    "fabric-spark",
    "apache-doris",
    "singlestore",
    "velox",
    "paradedb",
    "citus",
    "gizmosql",
    "hardcharger",
    "databricks-df",
    "glue",
    "emr-serverless",
    "athena-spark",
    "dataproc",
    "dataproc-serverless",
    "synapse-spark",
    "snowpark-connect",
    "quanton",
}

MAX_QUERY_DURATION_MS = 7_200_000
MAX_TOTAL_DURATION_MS = 86_400_000

NORMALIZED_COST_MODEL_SOURCE = "benchbox.core.cost.pricing"
NORMALIZED_COST_REQUIRED_KEYS = {
    "normalized_cost_usd",
    "cost_model_version",
    "cost_model_source",
    "cost_scope",
    "cost_status",
    "billing_unit",
    "pricing_region",
}
NORMALIZED_COST_SCOPES = {"compute_only", "compute_plus_storage"}
NORMALIZED_COST_STATUSES = {"normalized", "not_applicable_local", "unavailable", "estimated", "not_comparable_gateway"}

NORMALIZED_COST_BILLING_UNITS = frozenset(
    {
        "tib_scanned",
        "tb_scanned",
        "credit",
        "node_hour",
        "dbu",
        "dwu_hour",
        "cu_hour",
        "fbu",
        "instance_hour",
    }
)
DIRECT_COST_TOTAL_KEYS = ("total_usd", "total_cost")
TOP_LEVEL_DIRECT_COST_KEYS = ("cost_usd",)


VENDOR_NOTICE_PLATFORMS: Mapping[str, str] = {
    "snowflake": "Snowflake Acceptable Use Policy section IV: share the results with Snowflake reasonably in advance of publishing",
    "redshift": "AWS Service Terms section 1.8: send the replication information to AWS",
    "athena": "AWS Service Terms section 1.8: send the replication information to AWS",
    "clickhouse-cloud": "ClickHouse Acceptable Use Policy section 2: send the replication information to ClickHouse",
    "motherduck": "MotherDuck MSA section 1.5: send the replication information to MotherDuck",
}

TIERED_PLATFORMS: Mapping[str, str] = {
    "snowflake": "Beta or Preview features need Snowflake's approval",
    "redshift": "Beta or Preview features need AWS's approval",
    "athena": "Beta or Preview features need AWS's approval",
    "clickhouse-cloud": "Beta or Preview features need ClickHouse's approval",
    "databricks": "Databricks Free Edition needs express permission; Beta services are excluded from publishable results",
    "motherduck": "Free or trial use needs MotherDuck's permission",
}

SELF_RUN_PLATFORMS: Mapping[str, str] = {
    "bigquery": "BigQuery terms: publish only tests you ran yourself, not on behalf of a hyperscale cloud provider",
}

UNSETTLED_VENDOR_PLATFORMS: frozenset[str] = frozenset(
    {"redshift", "athena", "clickhouse-cloud", "motherduck", "starburst"}
)

MANDATORY_VENDOR_PLATFORMS: frozenset[str] = frozenset({"bigquery", "snowflake", "databricks"})
VENDOR_CONDITION_FIELDS: tuple[str, ...] = ("plan_tier", "vendor_notice", "self_run")
MANDATORY_PLAN_TIERS: tuple[str, ...] = ("paid", "free", "trial")
VENDOR_STATUS_PRE_POLICY = "pre_policy"
VENDOR_STATUS_EVIDENCE_BACKED = "evidence_backed"
VENDOR_STATUS_INCOMPLETE = "incomplete"
VENDOR_STATUS_NOT_APPLICABLE = "not_applicable"
BUNDLE_RUN_TIMESTAMP_KEY = "bundle_run_timestamp"
BUNDLE_SHA256_KEY = "bundle_file_sha256"
BUNDLE_BENCHBOX_BUILD_KEY = "bundle_benchbox_build"
REPEATABLE_VERSION_KEY = "repeatable_with_benchbox_version"
DEVELOPMENT_RUNS_REPEATABLE_WITH: Mapping[str, str] = {
    "70ca07cf71d1f0591a64478258a6daf484417a75d89006e0024f353844c11be2": "0.6.1",
    "5efff45f9dcfa86bb5ef20c83fe99680f7e7d3cbe93eb18a8849c92678cd4c3e": "0.6.1",
    "80a1f09442ed9d450fcbd06100aa9434d3289d954bf2b01902eda53bdc16e8d9": "0.6.1",
}
PUBLISHED_BEFORE_VENDOR_RULES: frozenset[str] = frozenset(
    {
        "013e70550f571129d7bcb90ae87a6351d3b0026602dfe7f7075f24cb783346b1",
        "04ab3d974f90ef046d9de13d9f61af87ab6961f73a655086348e156e82fa0602",
        "05eb026b8983314b0984c874e9f3683f6a7bec556a76978f90a3cfc7567358f0",
        "0724827e372caf1af4257f53ecd009bb71315a3ff480f1daacd7c8e83c6969fc",
        "08319270d02d3c72a360ac11ffa600453c99d9248e457a114917349446bb0f74",
        "08d392e75fa40625a23c913b4f259e4504f9cb551c9e79415308535f4fe774cd",
        "0e8be8ceba555e7e6653bf4bbb0913c5cb0a6f728373da680fd60d5aa5abcbcd",
        "0ea8db8cec4e25efb71d70e41fa3fb23be1c191396a98cd48d00ddf753f7302a",
        "0ed999aeedb299c989676e02605f16c636d53f8d9cca7442859a461aa36ebba2",
        "111bc635cb1babfc8d98de932a481540de1c9a475bad45ff2d5bdb5a5ca4dccb",
        "12488739cca47da9d95e2bab27aca16c7a09a0860fbee2fcee6e4456757145c5",
        "13927168102979e0442fe8fc302ff254c1cbe266c59e930824e70c0024187288",
        "15aac0e036cc2093a084c47d1b999ec0b324f61e5cdf61bfebd1f40a1546e2de",
        "18bac617e25534fa78ad81a73d81e704eff56f83a970a090a83bea236d79a03e",
        "19ed922401b9c292bbfe0385ab57045be882d13605037852f326d61fca06e8fc",
        "19fcf35add0b50c2404f3712cc5245088bbfeea017ec9ddb76ed7892aff8418b",
        "1a77d0354f6ed20da15b4a8ebcb15658a7ce487de4a6a2485a3e1c0d1ae64aba",
        "1b2d33ac77454ae2e0cda247663371ae4171c13395ab816bdebbf90d1c8bca39",
        "1cfe475c3a3fa58e6636849d9fe041512725e7528e0359a83249fdb4685d08d0",
        "1da08002305b877eedb148593212da89501a7eb15cffc2f5ccf9ec0841c1e148",
        "1e73eddf521fda7e5b63bc86d674dda53be4059b446e5d20a05fe69f78b376ce",
        "21c306b8f0ad23d8dfacc850f251410d59dd1fe1f461d6b2f35736dafd5255ee",
        "22e9d6bda2346f567c59d09441e8bfd05f6a416f0c18623ea68dd13fee824e6c",
        "2310a86f759e29d821f82906bd87c05553a10bccd1e533b6a766ad201126760a",
        "24ae1e276158b4007b04d86a8dbcd88c693e40490b42ad2776e00a3ac9612d3d",
        "2505704c1227c6f27c6f6023434961c967eff9fc514ddbbead12c64bf4250559",
        "277db6ea20ec1fecb8166aa6b32b1fd2eae62f9383cc5ff04a937618d6faa67e",
        "2dab70bc39202aaedd9264bb6173319e12ccccc3d01efe1fe8d69e98c2bba48f",
        "2f99b2b78c5bafc797270d9704e1488a7b03080f7a83d4ede2d154debf2250c6",
        "32d307f91048971807177fac687c29e5bb14b00f5658eb9adb582b514c8fc90a",
        "396a864b6a52413b3a48063d8fc6b234f9c0067ee22943f4f2c85de027ef219b",
        "3b9eba6e4186e648c7d657d46e58ea16b63488fea6d0af1331c118b1b1577cd6",
        "3c01e54d5b1f9b3d9cd6c86875f8f76a96fd7397fcaddc1df42fad51cb8547c9",
        "3eeebe24bad274bb218b009375a36038d30150d541284f3060fae685f78d06dd",
        "3fe79bebac0477a2a4fec6108dd9575b05fcf7cc488719eedc9688107dd6d570",
        "408bdababac42ef4c57223cd7fd60afc381068e5e4b87f754001c3a0e15e44b1",
        "41342d9336a7dd205698d676fc4993e238ddc9db2d966a7e17aa0289bdb42b37",
        "41893d3535434d14c963b93dd319462d795197f91e2dac90b4ed242e3ce59d14",
        "4327e3694c45f65af5fdc82d7dd311229d97864461b7e5dae0728416a8e4a248",
        "43e0f5753e8f2581fbca580040e387061d75724dbf43a2c5af436dbb3995ee55",
        "4441e69ffb1ef281521cc24ec3db431589e607a6c7c6fbc99df04deb45029560",
        "4465f261f547144bd1dd7006482d9003fdb6ee06208d96e886122ed2c8d28fff",
        "468770932ab625b51deb9858793c4fa7103dacac5b9b5163729ca0630f90c003",
        "4cb6dd981d811e8536ab38fa281cdc2928807066f1bded12d31d7c1d9946c605",
        "4fe2b13cfc113e8209554879d8ab5014d524d533897e568ed9bb635b3fdecbb7",
        "513e9aafdc5c3d9faa620e37d55adce4d48382b1e3352aa87acf0d5845406952",
        "51db791a1fa5a91beda641fd7228d24c59524217ff68df6e22df6d3feb64b6dd",
        "52178d9201101ad7afe74c94470d1ecbeb69a080596d3ae08cf88e354133ad99",
        "52ea84ec8b3272fea65c93af9545df151a40d96051cbb5070bd5ee3d019d52ea",
        "53dd2783fc80a3090fedb0c2881a2b9ec30ed70c8afe6be1f06af4364b224e7e",
        "55993d797642f303c1f6d44332f7677ea2f8d38be30a48773d9f93440e18d40d",
        "5605a923874eaa3b159b110cd4f94001c4f6dcee55c2ddd7ff7b12e70ad7144c",
        "5b978cab523f1d58cf391c547318977888928cee8a595004608d5e62d85ba8b4",
        "5db25e33edd2845bfd58b57f44e874ff3227c9b1dc0e22eb245028de93f5a0ea",
        "5e9ad890f5bb598869ac88f7bcffdacefdf149c544e1f506abfc2f26bd6d8baf",
        "5f5ccaf2062354fa06d158513d7c4748f377a2b42f0f6d0c8f07d9e81acd5833",
        "5f80e54518ea2566c89c9ff3b3b895d0923df3138dea47b232c78c3faa7ba56c",
        "603530ec76feb51e947cc9179b8cba91f2234a02ae10bba6ac73b6904d232329",
        "632e6bd2503d8735c44f89bb6f7d02a3bc6dfcb7268afa96abfe68b191e7aaff",
        "6a5eb592e6e491a720bdad6ab9c0daa117fc76f5db2624de0131856b60256ebc",
        "6b3ae89c7bf29c932047df8b283406c79566925f235d8554d2efb1154019f0a2",
        "6e5072c7e2ab5eb181006a88afa0a7730e788fc71179f9b1b6c0f7be22846d93",
        "752d592406de95bfa0c4cdc351f6b7db084ac63a3d8050cb54f2335c64809214",
        "761e4ef014410d8b28db80ef919cb8b98d21cb149004294a78c88b5b0c07fcf9",
        "7659f7358f87386c1b664bcd66d7a3ffe9791a2cdb105430ead5543d8243bda8",
        "7771856754bff526fa37e62a606f1d0623963a9b2c7d53a4db37529a4bb31071",
        "79d0287247c6f044992a03facf161a279f2f2597cc61947b271641a3531f5e85",
        "79d8c861395b18d2f8f2c783d069fdde9b9a9cb328f09da2a0f041fbba19f20c",
        "7ae8837e6cea2fae09bc76b5ee85108436ce55ac3dfe59a5d48859a818b68baa",
        "7b9b41027ec26e0098122c270a113be18317b827cc4cd6a5cd9d7f45484b7afd",
        "7d5f2ef43e552cdf6ce232f1771b6e710b9ea574614a6195a9713ed9a2a2929b",
        "819de8622ab5aca0fb51bf9366c44bf8c95020662d1a61f3c4b385a4d9ef260b",
        "83ba93f47da0b841fe1db4152ae1adac807e0a541d820d9a9396c3f0d352cb60",
        "8880ffca0b8f7eb4871c811047e7d12c6923fe800c4b7cbe8c5dc57eedeeecc4",
        "8c3912550b56b6794c083625afee27490664f4fbb7931042d3a3cf536ae16ebe",
        "8d767d1ac4ba6cd4d3f6ab6dc8050ebe0f71adb95654a5e3ba941bfc7d5387ec",
        "922007e29fca5608c12ff0dbc7d71dbd581a513ad7ba9457e2071405c556190b",
        "92776915a182c1a00384bac85d3e0d06ae8f7744def35ccd1b3c1b5ef8b23400",
        "9380b8f7b3807af7385fe9b33a49fe170acc82863b5ba1b3a8825cbc8d07ae0b",
        "94419bc6ba0164de24b62277b66445c6722de962f8765f3eeed18a09d1a8a4ea",
        "9571f6cb15f8eb0e6fa51bb8239d0515c40fbe50d9cd1a25e51b9b6ab243d23d",
        "9643735477b2870e14599212fb5eaa85e91aea6ce21745310d827a403eee072f",
        "965376a0d00c4109a250604ea3d84df9579c0e20813baf41045e22e68d2b4cfc",
        "97662b89526034ef19757ab84010a4a86279a54af0000e1d3354658c0e5ac58c",
        "98c910bd128f0d7c7c0ac302d360436a28b6c93bd105b6085ef972218e985e55",
        "9b56ac5abbbe778d8699b7574a1ba370dbe486d9aa2b1452a0a25b6611c30593",
        "9b756b43f9714debff635b1ecc2f95851c10929463a5c5c2ba522d3d8f35cb44",
        "9c975de1c7bd815cce7b1103a4f903d7647f8850b7d10aa23fe8706f247abd58",
        "9d1e2028f4391a1ea4c6e15f0d61333d3fd78d3bebd1698c92f9040ad8a18d7b",
        "9d9ebc92ea53fea876407b80bec704847d2af1f5f870ba2ad436ce72c4c218c4",
        "9e9d13a02f415cb9be4e3c5ff60c3a3d2bf121618c2de14f7e36333503c8645f",
        "a06ed469b1ca54c725d7bc87e5ef30101650ee028c82f5d7cad4b0680fc72427",
        "a0d57f7b03537aec3be95b74b85e62211b2a19dbecd6ef9e982fe639b3854b9e",
        "a25d144ece3b2cb5387561a4d438090e626c6ec6ebc73012dc03b1404aa7c46e",
        "a278d476536bf6deeda105fecc8388cf54fdf8f2c7b62f7316012d4a5b542796",
        "a35aab13831f75eb93f455ec7c5d161eb85a2de4382d8c2d50833f103af81e76",
        "a4f7be0baff4746ca81f87510c9aff6c44e1d0bea7abbd19c5d596daea77a974",
        "a5cb56c288e2e5aea763ceaa68cc856700bb52fbbcb7627ef4da66ee753b45e3",
        "a6dc5a469ba4ca4d651fcdd13e3c7d8336797f4f571137682b8b93aec69b711a",
        "a884cd219e68d772ecee238e3217eecdf86619c0add253dee84a3ed8d3f90683",
        "ab4880d26b8e61c23ec763b542e8ba2d5c3daf167e3713cafc64cb8fb6b2db57",
        "ac45996a2ce8e932180e84636b28c6988496cf55ea040966963044706d99155c",
        "ad51ff5c4f3d823165060f72f93979ae39e3ea9138c63e6d4075b6754b91de7c",
        "af519c10ce882d402141e14b035c86c011ba003f142f60481ff3db78accbcace",
        "afb5b616c986d78643213e74c6931359b9b874c2ea77429dc9c6f2454ecdcbfe",
        "b2e57e92c73f0a004bac5fac3355fe301377b978b8846f7791b1f62a4ced12b0",
        "b43bdbfb8e82cbbbe55632fcd116466bfd0b05f848a0f6d4db79f0ae06836d2a",
        "b7780640c93bec54baa2f2be0132c47bd94a5754c2082176b8dc6a8508047db1",
        "b79ac4affc6272c8a5d7c00886b4c7c819042215b6b29f0f8fa68f6fcf07a317",
        "b8579144c8286c8ce54ac9a4c0ea1d65194c647bb21e68d5b6e2d64c65314105",
        "ba8e148ad2b375d29d09e6d7f38dd1da098a4a187a2d490f9b5e5b55af7a7bf2",
        "bdb26f4135f216a86fa913015d891f4d11a6bd848333962612319760c032f2d4",
        "bf13acd02279003f4df194d01ff5de452c8107b3cd0c8e30674aa8614e868b15",
        "c5e04a8feb93590aec2d19730d35d7bf0f63b9b6c350b736262e48a510f6a3ad",
        "c66d3b240e6e69adedbb6c12f5949fecdee45086f12d1a97b58c0e725dbee328",
        "c6bd347fcd5ffd8ddcc2ec826ea6cc8f351a10d073385560554f4b0990137f38",
        "c7a73929e42b1b9251268bd983c60fb09a8a875b8dde9dd6a594b0db4217cb24",
        "ccbc7e792beb8f846f49ae8a70380b00e9b6f7b8c0dc630330a5296ade4ca63f",
        "ce50cdc542f8827c200b269fb4cbfda7629a8556687f8ac26e775612ba203c27",
        "d3495b289b5d51d1968917880fcf02751657e7376f850ca4e065590804a3f158",
        "d36b1aa848346ba686a47f31ff6db8e308cb305f51d69f8c0f8f59df0f270ff0",
        "d391f4e8b2c01896ab56d0c6a523a054bb828e2bc080ff06075d6ca2c95b931c",
        "d39bb2e236b0971d25b110924a1cdfc57461653f1fa23bbab99b67da3293d99e",
        "d9adf47f73f52e2edbe88efc6802fd5d045df11783603059cf5b8d15aabe60d9",
        "daa96d004da287dab69450dddc9e849ac2682931c12b25f0628697023bb1094f",
        "e47fa13a2cf5bc6441698b77424294dfdf6d0fbd98fab69aebeebc5fce330662",
        "e8157037ee2a2122ed30e24e050a39278b01b2d7a70eada3f58a520a05e53b19",
        "e90649c3655c424463db29edd2145dbd73f89e8f9b752e172acfcbe33f19b664",
        "ec6c7dbf1ac19db03d6af9b03755efce380ea1bc28cefa9b88b8804304364d81",
        "ee781566c2ee1786071bd8dbe1d027946341677cf6d14714905f768b287595b9",
        "ef199e55c94d4b962ab93f01924382ebbfafd60a90473dd68f4bf757d10a52d6",
        "ef408a5198ea75118a64138e4e6e34b0b1581be097744a4a283f45dc3bdd6862",
        "ef5d5e2bd34c47f4f132a247d74554490b71bc5e43696d41e3ee3d94828e27f1",
        "f25de4d45d6bedbd0cdb86e1f4bb19be6cb0cc2ae43058871c6c2e385c5eec92",
        "f347deb7200943e9547c15397b8aa052be0eb031c0ad852cef59fdaee250ace4",
        "f4820de0b8f0a3180aa6cbe0f327ca2046ee5ec17fd4fb3fb3831e57bd5fb6e0",
        "f520a772342bc112b5ac5fc3228878187bbe4e7d985102a548b40eb9552b08f0",
        "f5efe937271235b6235fc1177b92bbae2dc09aa8fb02166d3bdf321d66e41e1d",
        "f830fa9abf22561ebcc9ba5bc64976aa7adee15e3dcf6cf19343d77cc164a211",
        "fa81287123dc9eba0d1948b3268615b8e75862ad36d4e563c943c23d4feea28c",
        "fa8a31f65f77681e51c48df4868d9c3f6e7fa3a2790376c6e1aa3e4532b331d2",
        "fb47946351a6a1f9bb82f0563ff3b8ce103c84149f5b249bcf4a7c11f005ee59",
    }
)

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


_VENDOR_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("snowflake", "snowflake"),
    ("redshift", "redshift"),
    ("athena", "athena"),
    ("motherduck", "motherduck"),
    ("databricks", "databricks"),
    ("bigquery", "bigquery"),
    ("starburst", "starburst"),
)


def vendor_platform_key(platform: object) -> str:
    token = re.sub(r"[\s_]+", "-", str(platform or "").strip().lower())
    squashed = token.replace("-", "")
    for keyword, key in _VENDOR_KEYWORDS:
        if keyword in squashed:
            return key
    if "clickhouse" in squashed and "cloud" in squashed:
        return "clickhouse-cloud"
    return token


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _notice_errors_and_warnings(manifest: Mapping[str, Any], platform: str) -> tuple[list[str], list[str]]:
    notice = manifest.get("vendor_notice")
    if platform not in VENDOR_NOTICE_PLATFORMS and platform not in MANDATORY_VENDOR_PLATFORMS:
        if notice is not None and not isinstance(notice, Mapping):
            return ["Manifest vendor_notice must be an object with sent_on (YYYY-MM-DD) and a reference"], []
        return [], []
    if notice is None:
        if platform in MANDATORY_VENDOR_PLATFORMS:
            return [], []
        return [], [f"Manifest has no vendor_notice for {platform}: {VENDOR_NOTICE_PLATFORMS[platform]}"]
    if (
        not isinstance(notice, Mapping)
        or not _nonempty_string(notice.get("reference"))
        or not isinstance(notice.get("sent_on"), str)
        or not _DATE_PATTERN.match(notice["sent_on"])
    ):
        return ["Manifest vendor_notice must be an object with sent_on (YYYY-MM-DD) and a non-empty reference"], []
    return [], []


def _self_run_errors_and_warnings(manifest: Mapping[str, Any], platform: str) -> tuple[list[str], list[str]]:
    self_run = manifest.get("self_run")
    if platform in SELF_RUN_PLATFORMS and self_run is False:
        return [f"Manifest self_run is false: {SELF_RUN_PLATFORMS[platform]}"], []
    if self_run is not None and not isinstance(self_run, bool):
        return ["Manifest self_run must be a boolean"], []
    return [], []


def _released_build_errors_and_warnings(manifest: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    released_build = manifest.get("released_build")
    if released_build is not None and not isinstance(released_build, bool):
        return ["Manifest released_build must be a boolean"], []
    return [], []


def _published_before_vendor_rules(manifest: Mapping[str, Any]) -> bool:
    return manifest.get(BUNDLE_SHA256_KEY) in PUBLISHED_BEFORE_VENDOR_RULES


def bundle_benchbox_build(bundle: Mapping[str, Any]) -> Any:
    execution = bundle.get("execution")
    recorded = execution.get("benchbox_build") if isinstance(execution, Mapping) else None
    if recorded is not None:
        return recorded
    try:
        could_record = supports_benchbox_build(result_schema_version_value(bundle))
    except ValueError:
        could_record = True
    return "unrecorded" if could_record else None


def _repeatable_with_release(manifest: Mapping[str, Any]) -> str | None:
    version = DEVELOPMENT_RUNS_REPEATABLE_WITH.get(manifest.get(BUNDLE_SHA256_KEY, ""))
    return version if version is not None and manifest.get(REPEATABLE_VERSION_KEY) == version else None


def _repeatable_version_messages(manifest: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    if REPEATABLE_VERSION_KEY not in manifest:
        return [], []
    version = _repeatable_with_release(manifest)
    if version is None:
        return [
            f"Manifest {REPEATABLE_VERSION_KEY} is accepted only for the listed result files, "
            "with the version checked for that file"
        ], []
    return [], [
        f"Run with a development build; BenchBox {version} was checked to generate the same queries and data files"
    ]


def _from_released_build(manifest: Mapping[str, Any]) -> bool:
    build = manifest.get(BUNDLE_BENCHBOX_BUILD_KEY)
    return build == "release" or (build is None and manifest.get("released_build") is True)


def _notice_mandatory(platform: str) -> bool:
    return platform in MANDATORY_VENDOR_PLATFORMS and platform in VENDOR_NOTICE_PLATFORMS


def _mandatory_fields_present(manifest: Mapping[str, Any], platform: str) -> bool:
    return (
        manifest.get("plan_tier") in MANDATORY_PLAN_TIERS
        and (manifest.get("vendor_notice") is not None or not _notice_mandatory(platform))
        and manifest.get("self_run") is True
    )


def vendor_publication_status(manifest: Mapping[str, Any]) -> str:
    platform = vendor_platform_key(manifest.get("platform"))
    if platform not in MANDATORY_VENDOR_PLATFORMS:
        return VENDOR_STATUS_NOT_APPLICABLE
    if _mandatory_fields_present(manifest, platform):
        return VENDOR_STATUS_EVIDENCE_BACKED
    if _published_before_vendor_rules(manifest):
        return VENDOR_STATUS_PRE_POLICY
    return VENDOR_STATUS_INCOMPLETE


def _mandatory_field_messages(manifest: Mapping[str, Any], platform: str) -> list[str]:
    missing: list[str] = []
    if manifest.get("plan_tier") not in MANDATORY_PLAN_TIERS:
        missing.append("plan_tier (--plan-tier)")
    if manifest.get("vendor_notice") is None and _notice_mandatory(platform):
        missing.append("vendor_notice (--vendor-notice-date and --vendor-notice-ref)")
    self_run = manifest.get("self_run")
    if self_run is None or (self_run is False and platform not in SELF_RUN_PLATFORMS):
        missing.append("self_run (--self-run)")
    if not missing:
        return []
    return [
        f"Submissions for {platform} must record {', '.join(missing)}, whatever the date of the run; "
        "a manifest without them is refused"
    ]


def evaluate_vendor_conditions(
    manifest: Mapping[str, Any], *, require_mandatory_fields: bool = True
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    platform = vendor_platform_key(manifest.get("platform"))

    tier = manifest.get("plan_tier")
    if tier is not None and tier not in PLAN_TIERS:
        errors.append(f"Invalid manifest plan_tier {tier!r}: must be one of {sorted(PLAN_TIERS)}")
        tier = None

    features = manifest.get("preview_features")
    feature_list: list[str] = []
    if features is not None:
        if not isinstance(features, list) or any(not _nonempty_string(item) for item in features):
            errors.append("Manifest preview_features must be a list of non-empty feature name strings")
        else:
            feature_list = [str(item).strip() for item in features]

    if manifest.get("funding") == "free-trial" and tier not in {"free", "trial"}:
        tier = "trial"

    permission = manifest.get("vendor_permission")
    if permission is not None and not _nonempty_string(permission):
        errors.append("Manifest vendor_permission must be a non-empty string naming the vendor's written permission")
        permission = None

    if platform == "databricks" and feature_list:
        errors.append(
            f"Databricks results that use Beta or preview features ({', '.join(feature_list)}) cannot be published: "
            "the Databricks Acceptable Use Policy excludes Beta services, and vendor_permission does not lift the exclusion"
        )
        feature_list = []

    restricted = tier in {"free", "trial"} or bool(feature_list)
    if restricted and not permission:
        parts = []
        if tier in {"free", "trial"}:
            parts.append(f"{tier} plan tier")
        if feature_list:
            parts.append(f"preview features ({', '.join(feature_list)})")
        hint = TIERED_PLATFORMS.get(platform, "vendor terms restrict publishing results from these")
        errors.append(
            f"Results from {' and '.join(parts)} cannot be published without the vendor's written permission "
            f"(record it in vendor_permission): {hint}"
        )

    mandatory = platform in MANDATORY_VENDOR_PLATFORMS
    if platform in TIERED_PLATFORMS and tier in (None, "unspecified") and not mandatory:
        warnings.append(
            f"Manifest does not declare plan_tier for {platform}; free, trial and preview results cannot be "
            f"screened ({TIERED_PLATFORMS[platform]})"
        )

    for check_errors, check_warnings in (
        _notice_errors_and_warnings(manifest, platform),
        _self_run_errors_and_warnings(manifest, platform),
        _released_build_errors_and_warnings(manifest),
        _repeatable_version_messages(manifest),
    ):
        errors.extend(check_errors)
        warnings.extend(check_warnings)

    status = vendor_publication_status(manifest) if require_mandatory_fields else VENDOR_STATUS_NOT_APPLICABLE
    if require_mandatory_fields and platform in UNSETTLED_VENDOR_PLATFORMS:
        errors.append(
            f"Results for {platform} cannot be published yet: the project settles a vendor's publication terms "
            "when its first result is submitted, and this vendor's terms are not settled; open an issue to request it"
        )
    if (
        status in (VENDOR_STATUS_INCOMPLETE, VENDOR_STATUS_EVIDENCE_BACKED)
        and not _published_before_vendor_rules(manifest)
        and not _from_released_build(manifest)
        and _repeatable_with_release(manifest) is None
    ):
        errors.append(
            f"Results for {platform} must come from a released BenchBox version installed from the package index, "
            "so that others can repeat them; this result was run with a development build or does not record its build. "
            "For a result made before BenchBox recorded this, declare a released version with released_build "
            "(--released-build)"
        )
    if status == VENDOR_STATUS_INCOMPLETE:
        errors.extend(_mandatory_field_messages(manifest, platform))
    elif status == VENDOR_STATUS_PRE_POLICY:
        warnings.append(
            f"Status {VENDOR_STATUS_PRE_POLICY}: {platform} result published before vendor-condition checks; "
            "plan_tier, vendor_notice and self_run are not recorded and not required for this file"
        )

    return errors, warnings


class ValidationResult:
    def __init__(self, path: str) -> None:
        self.path = path
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.override_required: list[str] = []
        self.benchmark_id: str = "-"
        self.platform_name: str = "-"
        self.scale_factor: str = "-"

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def require_override(self, rule_id: str, msg: str) -> None:
        if rule_id not in {known_id for known_id, _, _ in RULES}:
            raise ValueError(
                f"unknown rubric rule {rule_id!r}: a typo here would create an "
                "override finding no committed artifact could ever satisfy"
            )
        self.warnings.append(msg)
        if rule_id not in self.override_required:
            self.override_required.append(rule_id)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0


RULES_VERSION = "1"
RULES: tuple[tuple[str, str, str], ...] = (
    ("timing-plateau", "1", "warn-require-override"),
    ("scale-invariant", "1", "warn-require-override"),
    ("floor-outlier", "1", "info"),
    ("small-scale-floor", "1", "warn-require-override"),
)


OVERRIDE_REQUIRED_FIELDS = ("rules", "reason", "evidence", "expires", "approver")
OVERRIDE_OPTIONAL_FIELDS = ("bundles",)
OVERRIDE_RULE_ENTRY_FIELDS = ("rule", "rule_version")


def _override_artifact_path(bundle_path: str | Path) -> Path | None:
    try:
        candidate = Path(bundle_path)
    except (TypeError, ValueError):
        return None
    if not candidate.suffix == ".json":
        return None
    name = candidate.name
    if name.lower().endswith(OVERRIDE_SUFFIX):
        return None
    return candidate.with_name(f"{candidate.stem}{OVERRIDE_SUFFIX}")


def validate_override_document(payload: Any, *, bundle_stem: str) -> list[str]:
    if not isinstance(payload, dict):
        return ["override artifact must be a JSON object"]
    unknown = sorted(k for k in payload if k not in OVERRIDE_REQUIRED_FIELDS + OVERRIDE_OPTIONAL_FIELDS)
    errors = [f"override artifact has unknown fields: {unknown}"] if unknown else []
    missing = [k for k in OVERRIDE_REQUIRED_FIELDS if k not in payload]
    if missing:
        errors.append(f"override artifact missing fields: {missing}")
        return errors
    registry = {rule_id: (version, severity) for rule_id, version, severity in RULES}
    entries = payload["rules"]
    if not isinstance(entries, list) or not entries:
        errors.append("override artifact rules must be a non-empty list")
        return errors
    for index, entry in enumerate(entries):
        errors.extend(_validate_override_rule_entry(entry, index, registry))
    for key in ("reason", "evidence", "approver"):
        if not isinstance(payload[key], str) or not payload[key].strip():
            errors.append(f"override artifact {key} must be a non-empty string")
    if "bundles" in payload:
        bundles = payload["bundles"]
        if (
            not isinstance(bundles, list)
            or not bundles
            or any(not isinstance(b, str) or not b.strip() for b in bundles)
        ):
            errors.append("override artifact bundles must be a non-empty list of non-empty strings")
        elif bundle_stem not in bundles:
            errors.append(f"override artifact bundles does not contain its own stem {bundle_stem!r}")
    expires = payload["expires"]
    if expires == "single-batch":
        return errors
    if not isinstance(expires, str):
        errors.append("override artifact expires must be a YYYY-MM-DD date or 'single-batch'")
        return errors
    try:
        expiry = datetime.date.fromisoformat(expires)
    except ValueError:
        errors.append(f"override artifact expires {expires!r} is not a YYYY-MM-DD date or 'single-batch'")
        return errors
    if expiry < datetime.datetime.now(datetime.timezone.utc).date():
        errors.append(f"override artifact expired on {expires}")
    return errors


def _validate_override_rule_entry(entry: Any, index: int, registry: dict[str, tuple[str, str]]) -> list[str]:
    prefix = f"override artifact rules[{index}]"
    if not isinstance(entry, dict):
        return [f"{prefix} must be an object"]
    errors = []
    unknown_entry = sorted(k for k in entry if k not in OVERRIDE_RULE_ENTRY_FIELDS)
    if unknown_entry:
        errors.append(f"{prefix} has unknown fields: {unknown_entry}")
    if sorted(entry) != ["rule", "rule_version"]:
        return errors + [f"{prefix} must hold exactly rule and rule_version"]
    rule, version = entry["rule"], entry["rule_version"]
    if rule not in registry:
        errors.append(f"{prefix} rule {rule!r} is not a known rubric rule")
    elif registry[rule][1] != "warn-require-override":
        errors.append(
            f"{prefix} rule {rule!r} has severity {registry[rule][1]!r}, "
            "only warn-require-override rules are overridable"
        )
    elif version != registry[rule][0]:
        errors.append(
            f"{prefix} rule_version {version!r} does not match registry version "
            f"{registry[rule][0]!r}; re-review against the current rule"
        )
    return errors


def accepted_override_rules(bundle_path: str | Path) -> tuple[set[str], list[str]]:
    artifact = _override_artifact_path(bundle_path)
    if artifact is None or not artifact.is_file():
        return set(), []
    try:
        payload = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return set(), [f"override artifact {artifact.name} is unreadable: {exc}"]
    errors = validate_override_document(payload, bundle_stem=artifact.name[: -len(OVERRIDE_SUFFIX)])
    if errors:
        return set(), [f"override artifact {artifact.name}: {message}" for message in errors]
    return {entry["rule"] for entry in payload["rules"]}, []


def unsatisfied_override_rules(results: list[ValidationResult]) -> dict[str, list[str]]:
    pending: dict[str, list[str]] = {}
    for vr in results:
        if not vr.override_required:
            continue
        accepted, _artifact_errors = accepted_override_rules(vr.path)
        remaining = [rule for rule in vr.override_required if rule not in accepted]
        if remaining:
            pending[vr.path] = remaining
    return pending


def override_artifact_errors(bundle_path: str | Path) -> list[str]:
    _accepted, errors = accepted_override_rules(bundle_path)
    return errors


def validation_failed(results: list[ValidationResult], *, strict_overrides: bool = True) -> bool:
    if any(not vr.ok for vr in results):
        return True
    return bool(strict_overrides and unsatisfied_override_rules(results))


def _capture_metadata(data: dict, vr: ValidationResult) -> None:
    bm = data.get("benchmark")
    if isinstance(bm, dict):
        vr.benchmark_id = bm.get("id", "-")
        sf = bm.get("scale_factor")
        if sf is not None:
            vr.scale_factor = str(sf)
    pl = data.get("platform")
    if isinstance(pl, dict):
        vr.platform_name = pl.get("name", "-")


def _validate_version(version: Any, vr: ValidationResult) -> None:
    if PUBLIC_SUBMISSION_SCHEMA_POLICY is not None:
        decision = PUBLIC_SUBMISSION_SCHEMA_POLICY.evaluate(version)
        if not decision.accepted:
            vr.error(decision.error_message())
        return

    if (
        not isinstance(version, str)
        or not NUMERIC_SCHEMA_VERSION_RE.fullmatch(version.strip())
        or not version.strip().startswith(ACCEPTED_VERSION_PREFIX)
    ):
        vr.error(
            f"Unsupported schema version for public submission schema policy: {version!r}. "
            "public submission schema policy accepts numeric schema version family 2.x."
        )


def _validate_run_section(run: Any, vr: ValidationResult) -> None:
    if not isinstance(run, dict):
        vr.error("'run' must be a dict")
        return
    missing_run = REQUIRED_RUN_KEYS - set(run.keys())
    if missing_run:
        vr.error(f"Missing keys in 'run': {sorted(missing_run)}")

    _validate_run_timing_fields(run, vr)
    _validate_fetch_mode("run", run, (*FETCH_MODES, "mixed"), vr)

    total_ms = run.get("total_duration_ms")
    if total_ms is None:
        return
    try:
        total_ms_f = float(total_ms)
    except (TypeError, ValueError):
        vr.error(f"Invalid total_duration_ms: {total_ms!r}")
        return
    if total_ms_f < 0:
        vr.error(f"Negative total_duration_ms: {total_ms_f}")
    elif total_ms_f > MAX_TOTAL_DURATION_MS:
        vr.warn(f"Unusually long total_duration_ms: {total_ms_f:.0f} (>{MAX_TOTAL_DURATION_MS})")


def _validate_run_timing_fields(run: dict, vr: ValidationResult) -> None:
    for problem in run_timing_problems(run):
        vr.error(f"run.{problem}")


def _validate_query_timing_fields(index: int, q: dict, vr: ValidationResult) -> None:
    for key in ("request_count", "result_bytes"):
        value = q.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            vr.error(f"queries[{index}].{key} must be a non-negative int, got {value!r}")
    if q.get("platform_timing") is None:
        return
    for problem in platform_timing_problems(q["platform_timing"]):
        vr.error(f"queries[{index}].platform_timing {problem}")


def _validate_capture_and_vendor_fields(
    data: dict, version: Any, vr: ValidationResult, *, manifest_present: bool = False
) -> None:
    gated = supports_capture_and_vendor_fields(version)
    execution = data.get("execution")
    capture = execution.get("config_capture") if isinstance(execution, dict) else None
    if capture is not None:
        if not gated:
            vr.error("execution.config_capture requires schema version 2.5 or later")
        elif isinstance(capture, bool) or not isinstance(capture, int) or capture < 1:
            vr.error(f"execution.config_capture must be a positive integer, got {capture!r}")
    if isinstance(execution, dict) and "timeout" in execution and not supports_run_timeout_marker(version):
        vr.error("execution.timeout requires schema version 2.6 or later")
    if isinstance(execution, dict) and "benchbox_build" in execution:
        if not supports_benchbox_build(version):
            vr.error("execution.benchbox_build requires schema version 2.17 or later")
        elif execution["benchbox_build"] not in ("release", "development"):
            vr.error("execution.benchbox_build must be release or development")
    benchmark = data.get("benchmark")
    if isinstance(benchmark, dict) and "tpcdi" in benchmark and not supports_tpcdi_block(version):
        vr.error("benchmark.tpcdi requires schema version 2.10 or later")
    tpc_problem = tpc_field_problem(data, version)
    if tpc_problem:
        vr.error(tpc_problem)

    provenance = data.get("provenance")
    if not isinstance(provenance, dict):
        return
    present = [name for name in VENDOR_PROVENANCE_FIELDS if name in provenance]
    if not present:
        return
    if not gated:
        vr.error(f"provenance.{present[0]} requires schema version 2.5 or later")
        return
    platform = data.get("platform")
    declared = {
        "platform": platform.get("name") if isinstance(platform, dict) else None,
        "funding": provenance.get("funding"),
        **{name: provenance[name] for name in present},
    }
    if manifest_present:
        declared = {
            "vendor_permission": "declared in the manifest",
            **{k: v for k, v in declared.items() if k in present},
        }
    errors, _ = evaluate_vendor_conditions(declared, require_mandatory_fields=False)
    for message in errors:
        vr.error(message.replace("Manifest ", "Bundle provenance ", 1))


def merge_bundle_vendor_declarations(manifest: dict[str, Any], provenance: Mapping[str, Any]) -> None:
    for name in VENDOR_PROVENANCE_FIELDS:
        if name not in provenance:
            continue
        recorded = provenance[name]
        if name not in manifest:
            manifest[name] = recorded
        elif name == "preview_features" and isinstance(recorded, list) and isinstance(manifest[name], list):
            manifest[name] = [*manifest[name], *(item for item in recorded if item not in manifest[name])]
        elif name == "plan_tier" and recorded in ("free", "trial") and manifest[name] not in ("free", "trial"):
            manifest[name] = recorded
        elif name == "self_run" and recorded is False:
            manifest[name] = False


def _validate_fetch_mode(path: str, block: dict, allowed: tuple[str, ...], vr: ValidationResult) -> None:
    value = block.get("fetch_mode")
    if value is not None and value not in allowed:
        vr.error(f"{path}.fetch_mode must be one of {list(allowed)}, got {value!r}")


def _validate_timing_field_versions(data: dict, version: Any, vr: ValidationResult) -> None:
    if supports_timing_fields(_schema_version_tuple(version)):
        return
    for field_path in bundle_timing_field_paths(data):
        vr.error(f"{field_path} requires schema version 2.4 or later")


def _validate_net_estimate_status(data: dict, vr: ValidationResult) -> None:
    for problem in net_estimate_problems(data):
        vr.error(f"run.{problem}")


def _validate_required_timing_fields(data: dict, version: Any, vr: ValidationResult) -> None:
    if not supports_timing_fields(_schema_version_tuple(version)):
        return
    for problem in required_timing_problems(data):
        vr.error(problem)


def _validate_tpcdi_evidence(data: dict[str, Any], vr: ValidationResult) -> None:
    if not _corpus_rule.carries_tpcdi_evidence(data.get("benchmark")):
        return
    for problem in _corpus_rule.tpcdi_evidence_problems(data):
        vr.error(problem)
    replaced = _corpus_rule.replaced_tpcdi_methods(data)
    if replaced and "superseded-measurement-method" not in _manifest_known_defects(vr.path):
        vr.error(
            f"This result was measured with {', '.join(replaced)}, which BenchBox has replaced on this platform. "
            "Run the benchmark again with BenchBox 0.6.1 or later"
        )
    if not _corpus_rule.tpcdi_open():
        vr.error(_corpus_rule.TPCDI_BUNDLE_REFUSAL)


def _tpcdi_evidence_refusal(facts: Any) -> bool:
    return normalize_tpc_benchmark_id(facts.benchmark) == TPCDI_BENCHMARK_ID and (
        bool(facts.tpcdi_problems) or not _corpus_rule.tpcdi_open()
    )


def _validate_benchmark_section(benchmark: Any, vr: ValidationResult) -> None:
    if not isinstance(benchmark, dict):
        vr.error("'benchmark' must be a dict")
        return
    missing_bm = REQUIRED_BENCHMARK_KEYS - set(benchmark.keys())
    if missing_bm:
        vr.error(f"Missing keys in 'benchmark': {sorted(missing_bm)}")

    bm_id = benchmark.get("id", "")
    if isinstance(bm_id, str) and bm_id and _corpus_rule.normalize_benchmark_id(bm_id) not in KNOWN_BENCHMARKS:
        vr.warn(f"Unknown benchmark id: {bm_id!r}")

    sf = benchmark.get("scale_factor")
    if sf is None:
        return
    try:
        sf_f = float(sf)
    except (TypeError, ValueError):
        vr.error(f"Invalid scale_factor: {sf!r}")
        return
    if sf_f <= 0:
        vr.error(f"scale_factor must be positive: {sf_f}")


TIMING_PLAUSIBILITY_HETEROGENEOUS_BENCHMARKS = frozenset(
    {
        "tpch",
        "tpch_skew",
        "tpchavoc",
        "tpcds",
        "ssb",
        "star_schema",
        "clickbench",
    }
)

PLATEAU_MAX_MIN_RATIO = 2.0
PLATEAU_MAX_CV = 0.15
PLATEAU_MIN_DISTINCT_QUERIES = 3
PLATEAU_MIN_PEAK_MS = 1000.0

SCALE_INVARIANCE_MIN_SPAN = 10.0
SCALE_INVARIANCE_MIN_GEOMEAN_RATIO = 1.5
SCALE_INVARIANCE_MIN_PER_QUERY_MEDIAN_RATIO = 1.3

FLOOR_OUTLIER_PEER_MULTIPLE = 3.0
FLOOR_OUTLIER_MIN_PEERS = 2

SMALL_SCALE_MAX_FACTOR = 0.1
SMALL_SCALE_FLOOR_MIN_MS = 2000.0
SMALL_SCALE_MAX_ROWS_LOADED = 1_000_000

_PASS_TIMING_STATUSES = frozenset({"SUCCESS", "PASS"})


def _measurement_ms_by_query(data: dict[str, Any]) -> dict[str, list[float]]:
    queries = data.get("queries")
    if not isinstance(queries, list):
        return {}
    grouped: dict[str, list[float]] = {}
    for q in queries:
        if not isinstance(q, dict):
            continue
        run_type = str(q.get("run_type") or "measurement").strip().lower()
        if run_type != "measurement":
            continue
        status = q.get("status")
        if not isinstance(status, str) or status.upper() not in _PASS_TIMING_STATUSES:
            continue
        qid = q.get("id")
        if not isinstance(qid, str) or not qid:
            continue
        try:
            ms = float(q.get("ms"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ms) or ms < 1.0:
            continue
        grouped.setdefault(qid, []).append(ms)
    return grouped


def _bundle_benchmark_id(data: dict[str, Any]) -> str | None:
    benchmark = data.get("benchmark")
    if not isinstance(benchmark, dict):
        return None
    bm_id = benchmark.get("id")
    if not isinstance(bm_id, str) or not bm_id.strip():
        return None
    return _corpus_rule.normalize_benchmark_id(bm_id)


def _bundle_platform_key(data: dict[str, Any]) -> str | None:
    platform = data.get("platform")
    if not isinstance(platform, dict):
        return None
    name = platform.get("name")
    return str(name).strip().lower() if name is not None and str(name).strip() else None


def _bundle_scale_factor(data: dict[str, Any]) -> float | None:
    benchmark = data.get("benchmark")
    if not isinstance(benchmark, dict):
        return None
    try:
        sf = float(benchmark.get("scale_factor"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(sf) or sf <= 0:
        return None
    return sf


def _bundle_passed_validation(data: dict[str, Any]) -> bool:
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return False
    return _normalize_status(summary.get("validation")) in PUBLIC_ADMITTED_VALIDATION_STATUSES


def _bundle_geomean_ms(data: dict[str, Any]) -> float | None:
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    timing = summary.get("timing")
    if not isinstance(timing, dict):
        return None
    try:
        value = float(timing.get("geometric_mean_ms"))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _bundle_rows_loaded(data: dict[str, Any]) -> int | None:
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return None
    payload = summary.get("data")
    if not isinstance(payload, dict):
        return None
    rows = payload.get("rows_loaded")
    if isinstance(rows, bool):
        return None
    if isinstance(rows, float) and not math.isfinite(rows):
        return None
    try:
        value = int(rows)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 0 else None


def _warn_timing_plateau(data: dict[str, Any], vr: ValidationResult) -> None:
    bm_id = _bundle_benchmark_id(data)
    if bm_id not in TIMING_PLAUSIBILITY_HETEROGENEOUS_BENCHMARKS:
        return
    grouped = _measurement_ms_by_query(data)
    if len(grouped) < PLATEAU_MIN_DISTINCT_QUERIES:
        return
    means = [statistics.fmean(samples) for samples in grouped.values()]
    peak = max(means)
    floor = min(means)
    if peak < PLATEAU_MIN_PEAK_MS:
        return
    ratio = peak / floor
    cv = statistics.pstdev(means) / statistics.fmean(means)
    if ratio < PLATEAU_MAX_MIN_RATIO and cv < PLATEAU_MAX_CV:
        vr.require_override(
            "timing-plateau",
            f"timing-plateau: benchmark {bm_id!r} per-query means span "
            f"{floor:.0f}-{peak:.0f}ms (max/min {ratio:.2f}, CV {cv:.2f}); "
            "heterogeneous queries should vary more — check for fixed-overhead-dominated "
            "measurement (evidence: queries[].ms grouped by queries[].id)",
        )


def _warn_small_scale_floor(data: dict[str, Any], vr: ValidationResult) -> None:
    sf = _bundle_scale_factor(data)
    if sf is None or sf > SMALL_SCALE_MAX_FACTOR:
        return
    grouped = _measurement_ms_by_query(data)
    if not grouped:
        return
    floor = min(ms for samples in grouped.values() for ms in samples)
    if floor <= SMALL_SCALE_FLOOR_MIN_MS:
        return
    rows = _bundle_rows_loaded(data)
    if rows is not None and rows >= SMALL_SCALE_MAX_ROWS_LOADED:
        return
    rows_note = f"{rows} rows loaded" if rows is not None else "rows_loaded unreported"
    vr.require_override(
        "small-scale-floor",
        f"small-scale-floor: scale factor {sf:g} ({rows_note}) but fastest measurement is "
        f"{floor:.0f}ms — fixed overhead dominates; expected sub-second answers on this "
        "data volume (evidence: queries[].ms, summary.data.rows_loaded)",
    )


def _passed_cohorts(
    entries: list[tuple[dict[str, Any], ValidationResult]],
) -> tuple[
    dict[tuple[str, str], list[tuple[dict[str, Any], ValidationResult]]],
    dict[tuple[str, float], list[tuple[dict[str, Any], ValidationResult]]],
]:
    cohorts: dict[tuple[str, str], list[tuple[dict[str, Any], ValidationResult]]] = {}
    peers: dict[tuple[str, float], list[tuple[dict[str, Any], ValidationResult]]] = {}
    for data, vr in entries:
        if not _bundle_passed_validation(data):
            continue
        bm_id = _bundle_benchmark_id(data)
        if bm_id not in TIMING_PLAUSIBILITY_HETEROGENEOUS_BENCHMARKS:
            continue
        platform = _bundle_platform_key(data)
        sf = _bundle_scale_factor(data)
        if bm_id is None:
            continue
        if platform is not None:
            cohorts.setdefault((bm_id, platform), []).append((data, vr))
        if sf is not None:
            peers.setdefault((bm_id, sf), []).append((data, vr))
    return cohorts, peers


def _warn_scale_invariance(
    cohorts: dict[tuple[str, str], list[tuple[dict[str, Any], ValidationResult]]],
) -> None:
    for (bm_id, _platform), members in cohorts.items():
        scales = sorted({sf for data, _ in members if (sf := _bundle_scale_factor(data)) is not None})
        if len(scales) < 2 or scales[-1] / scales[0] < SCALE_INVARIANCE_MIN_SPAN:
            continue
        lo, hi = scales[0], scales[-1]
        lo_geo = [
            g for data, _ in members if _bundle_scale_factor(data) == lo and (g := _bundle_geomean_ms(data)) is not None
        ]
        hi_geo = [
            g for data, _ in members if _bundle_scale_factor(data) == hi and (g := _bundle_geomean_ms(data)) is not None
        ]
        lo_queries = _merged_query_samples(members, lo)
        hi_queries = _merged_query_samples(members, hi)
        shared = [qid for qid in lo_queries if qid in hi_queries]
        geo_ratio = statistics.fmean(hi_geo) / statistics.fmean(lo_geo) if lo_geo and hi_geo else None
        per_query_ratio = (
            statistics.median(statistics.fmean(hi_queries[qid]) / statistics.fmean(lo_queries[qid]) for qid in shared)
            if shared
            else None
        )
        tripped = (geo_ratio is not None and geo_ratio < SCALE_INVARIANCE_MIN_GEOMEAN_RATIO) or (
            per_query_ratio is not None and per_query_ratio < SCALE_INVARIANCE_MIN_PER_QUERY_MEDIAN_RATIO
        )
        if (geo_ratio is None and per_query_ratio is None) or not tripped:
            continue
        detail = (f"geomean x{geo_ratio:.2f}" if geo_ratio is not None else "geomean unevaluable") + (
            f", per-query median x{per_query_ratio:.2f}" if per_query_ratio is not None else ", per-query unevaluable"
        )
        span = hi / lo
        for data, vr in members:
            if _bundle_scale_factor(data) in (lo, hi):
                vr.require_override(
                    "scale-invariant",
                    f"scale-invariant: benchmark {bm_id!r} grows {span:g}x in scale "
                    f"but timings barely move ({detail}); check for result caching or "
                    "fixed-overhead-dominated measurement",
                )


def _merged_query_samples(
    members: list[tuple[dict[str, Any], ValidationResult]],
    scale: float,
) -> dict[str, list[float]]:
    merged: dict[str, list[float]] = {}
    for data, _vr in members:
        if _bundle_scale_factor(data) != scale:
            continue
        for qid, samples in _measurement_ms_by_query(data).items():
            merged.setdefault(qid, []).extend(samples)
    return merged


def _warn_floor_outlier(
    peers: dict[tuple[str, float], list[tuple[dict[str, Any], ValidationResult]]],
) -> None:
    for (bm_id, sf), members in peers.items():
        if len(members) < FLOOR_OUTLIER_MIN_PEERS + 1:
            continue
        floors = _peer_floor_timings(members)
        platforms = [_bundle_platform_key(data) for data, _ in members]
        for index, (_data, vr) in enumerate(members):
            own = floors.get(index)
            if own is None:
                continue
            own_platform = platforms[index]
            by_platform: dict[str, list[float]] = {}
            for other, value in floors.items():
                if other == index:
                    continue
                key = platforms[other]
                if key is None or key == own_platform:
                    continue
                by_platform.setdefault(key, []).append(value)
            if len(by_platform) < FLOOR_OUTLIER_MIN_PEERS:
                continue
            peer_median = statistics.median(statistics.median(values) for values in by_platform.values())
            if own > FLOOR_OUTLIER_PEER_MULTIPLE * peer_median:
                vr.warn(
                    f"floor-outlier (informational): fastest measurement {own:.0f}ms is "
                    f"more than {FLOOR_OUTLIER_PEER_MULTIPLE:g}x the peer median "
                    f"at benchmark {bm_id!r} scale {sf:g} — never refused on this signal alone"
                )


def _peer_floor_timings(
    members: list[tuple[dict[str, Any], ValidationResult]],
) -> dict[int, float]:
    floors: dict[int, float] = {}
    for index, (data, _vr) in enumerate(members):
        grouped = _measurement_ms_by_query(data)
        if grouped:
            floors[index] = min(ms for samples in grouped.values() for ms in samples)
    return floors


def _warn_cross_bundle_timing(entries: list[tuple[dict[str, Any], ValidationResult]]) -> None:
    cohorts, peers = _passed_cohorts(entries)
    _warn_scale_invariance(cohorts)
    _warn_floor_outlier(peers)


_CACHE_RECEIPT_PLATFORMS = frozenset({"snowflake", "redshift", "databricks"})


def _platform_records_cache_receipt(platform: dict) -> bool:
    name = platform.get("name")
    return isinstance(name, str) and name.lower().replace(" ", "-") in _CACHE_RECEIPT_PLATFORMS


def _validate_cache_control_section(
    platform: Any,
    vr: ValidationResult,
    *,
    allow_partial_validation: bool = False,
) -> None:
    if allow_partial_validation:
        return
    if not isinstance(platform, dict):
        return
    compute = platform.get("compute")
    if not isinstance(compute, dict):
        return
    receipt = compute.get("cache_control")
    if receipt is None:
        if compute.get("result_cache_enabled") and _platform_records_cache_receipt(platform):
            vr.error(
                "platform.compute declares an enabled result cache without a "
                "cache_control receipt; cached timings are not comparable evidence "
                "(rerun with the result cache disabled so session validation records a receipt)"
            )
        return
    if not isinstance(receipt, dict):
        vr.error("platform.compute.cache_control must be an object")
        return
    if receipt.get("validated") is not True:
        vr.error(
            "platform.compute.cache_control is unconfirmed (validated is not true); "
            "rerun with session cache validation before submitting as clean"
        )
        return
    if receipt.get("cache_disabled") is not True:
        vr.error(
            "platform.compute.cache_control confirms the result cache is enabled; "
            "cached timings are not comparable evidence"
        )


def _validate_measured_cache_hits(data: dict, vr: ValidationResult) -> None:
    platform, queries = data.get("platform"), data.get("queries")
    if not isinstance(platform, dict) or not isinstance(queries, list) or not _platform_records_cache_receipt(platform):
        return
    cached = [
        str(q.get("id"))
        for q in queries
        if isinstance(q, dict)
        and str(q.get("run_type") or "measurement").strip().lower() == "measurement"
        and isinstance(q.get("platform_timing"), dict)
        and q["platform_timing"].get("cache_hit") is True
    ]
    if cached:
        vr.error(
            f"{len(cached)} measured queries were served from the result cache ({', '.join(sorted(set(cached))[:5])}); "
            "cached timings are not comparable evidence"
        )
    _validate_recorded_cache_use(data, str(platform["name"]), vr)


def _validate_recorded_cache_use(data: dict, platform_name: str, vr: ValidationResult) -> None:
    name = platform_name.lower()
    writes_only = _bundle_benchmark_id(data) in ROWLESS_DML_BENCHMARKS
    unrecorded = [
        str(q.get("id"))
        for q, timing in _measured_passing_queries(data)
        if not isinstance(timing.get("cache_hit"), bool)
        and not _is_history_lookup_exempt(q, timing, writes_only)
        and (name != "redshift" or _has_trusted_query_id(timing))
    ]
    if not unrecorded:
        return
    message = (
        f"{len(unrecorded)} measured {platform_name} queries have no cache information "
        f"(platform_timing.cache_hit is missing: {', '.join(sorted(set(unrecorded))[:5])}), so BenchBox cannot "
        "confirm that they ran without the result cache"
    )
    if name == "redshift":
        vr.error(f"{message}; rerun and check that the Redshift query history lookup records cache use for every query")
    elif name == "databricks":
        vr.warn(f"{message}; to record it, rerun with access to Databricks query history")
    else:
        vr.warn(f"{message}; BenchBox does not record cache use for {platform_name} yet, so a rerun will not add it")


ROWLESS_DML_BENCHMARKS = frozenset({"write_primitives", "transaction_primitives"})


def _measured_passing_queries(data: dict) -> Iterator[tuple[dict, dict]]:
    queries = data.get("queries")
    for q in queries if isinstance(queries, list) else ():
        if (
            isinstance(q, dict)
            and str(q.get("run_type") or "measurement").strip().lower() == "measurement"
            and str(q.get("status")).upper() in _PASS_TIMING_STATUSES
        ):
            yield q, q["platform_timing"] if isinstance(q.get("platform_timing"), dict) else {}


def _has_trusted_query_id(timing: dict) -> bool:
    requests = timing["requests"] if isinstance(timing.get("requests"), list) else []
    ids = [r.get("id") for r in requests if isinstance(r, dict) and r.get("kind") == "query"]
    return bool(timing.get("status") == PLATFORM_TIMING_VALID_STATUS and ids and all(ids))


def _is_history_lookup_exempt(query: dict, timing: dict, writes_only: bool) -> bool:
    return (
        writes_only
        or query.get("test_type") in ("throughput", "maintenance")
        or timing.get("reason") == THROUGHPUT_LOOKUP_SKIPPED
    )


def _validate_redshift_query_ids(data: dict, vr: ValidationResult) -> None:
    platform = data.get("platform")
    if not isinstance(platform, dict) or str(platform.get("name")).lower() != "redshift":
        return
    writes_only = _bundle_benchmark_id(data) in ROWLESS_DML_BENCHMARKS
    untrusted, not_looked_up = [], 0
    for q, timing in _measured_passing_queries(data):
        if _has_trusted_query_id(timing):
            continue
        if _is_history_lookup_exempt(q, timing, writes_only):
            not_looked_up += 1
        else:
            untrusted.append(str(q.get("id")))
    if untrusted:
        vr.error(
            f"{len(untrusted)} measured Redshift queries have no trusted query ID "
            f"({', '.join(sorted(set(untrusted)))}); their server timing and cache use cannot be confirmed"
        )
    if not_looked_up:
        vr.warn(
            f"{not_looked_up} measured Redshift queries have no query ID because BenchBox does not look up query "
            "history for throughput, refresh, maintenance or write operations"
        )


def _has_external_scan_figures(timing: dict) -> bool:
    return all(
        type(fields.get(name)) in (int, float)
        for request in timing["requests"]
        if isinstance(request, dict) and request.get("kind") == "query"
        for fields in [request["fields"] if isinstance(request.get("fields"), dict) else {}]
        for name in EXTERNAL_SCAN_FIGURES
    )


def _validate_redshift_external_scans(data: dict, vr: ValidationResult) -> None:
    platform, config = data.get("platform"), data.get("config")
    if not isinstance(platform, dict) or str(platform.get("name")).lower() != "redshift":
        return
    if not isinstance(config, dict) or str(config.get("table_mode")).strip().lower() != "external":
        return
    writes_only = _bundle_benchmark_id(data) in ROWLESS_DML_BENCHMARKS
    unmeasured: dict[str, list[str]] = {}
    for q, timing in _measured_passing_queries(data):
        if (
            timing.get("cache_hit") is not True
            and _has_trusted_query_id(timing)
            and not _is_history_lookup_exempt(q, timing, writes_only)
            and not _has_external_scan_figures(timing)
        ):
            reason = str(timing.get("reason") or "the result records no reason")
            unmeasured.setdefault(reason, []).append(str(q.get("id")))
    if not unmeasured:
        return
    causes = "; ".join(f"{', '.join(sorted(set(ids)))}: {reason}" for reason, ids in unmeasured.items())
    vr.error(
        f"{sum(map(len, unmeasured.values()))} measured Redshift queries on external tables have no scan figures "
        f"although they were not served from the result cache ({causes}), so BenchBox cannot confirm how much data "
        "they scanned; rerun and check that BenchBox can read SYS_EXTERNAL_QUERY_DETAIL"
    )


def _warn_empty_result_rows(data: dict[str, Any], vr: ValidationResult) -> None:
    if not isinstance(data, dict):
        return
    if _bundle_benchmark_id(data) in ROWLESS_DML_BENCHMARKS:
        return
    queries = data.get("queries")
    if not isinstance(queries, list):
        return
    success_rows: list[Any] = []
    for q in queries:
        if not isinstance(q, dict):
            continue
        run_type = str(q.get("run_type") or "measurement").strip().lower()
        if run_type != "measurement":
            continue
        status = q.get("status")
        if not isinstance(status, str) or status.upper() not in ("SUCCESS", "PASS"):
            continue
        success_rows.append(q.get("rows"))
    if not success_rows:
        return
    if not all((value or 0) == 0 for value in success_rows):
        return
    loaded = _bundle_rows_loaded(data)
    if loaded is not None and loaded <= 0:
        return
    if loaded is None:
        vr.warn(
            "result-rows-empty: every measurement SUCCESS reports zero or missing rows "
            "with rows_loaded unreported — confirm the run executed against loaded data "
            "(evidence: queries[].rows, summary.data.rows_loaded)"
        )
    else:
        vr.warn(
            f"result-rows-empty: every measurement SUCCESS reports zero rows against "
            f"{loaded} loaded rows — check for silently empty execution "
            "(evidence: queries[].rows, summary.data.rows_loaded)"
        )


def _validate_compliance_section(
    data: dict[str, Any],
    vr: ValidationResult,
    *,
    allow_partial_validation: bool = False,
    internal_source: bool = False,
) -> None:
    benchmark = data.get("benchmark")
    if not isinstance(benchmark, dict):
        return
    compliance = benchmark.get("compliance_class")
    if compliance is not None and not (isinstance(compliance, str) and compliance in KNOWN_COMPLIANCE_CLASSES):
        vr.error(
            f"benchmark.compliance_class={compliance!r} is not a recognised compliance class; "
            f"expected one of {sorted(KNOWN_COMPLIANCE_CLASSES)}"
        )
        return
    config = data.get("config")
    query_generator = config.get("query_generator") if isinstance(config, dict) else None
    if _SUBSCALE_POLICY.unverified_native_query_generator_used(query_generator):
        if compliance == "official":
            vr.error(
                "benchmark.compliance_class='official' is not valid with an unverified benchbox-datagen query "
                "generator version (config.query_generator.version); use the verified version or --datagen-backend legacy"
            )
        elif not (allow_partial_validation or internal_source):
            vr.error(
                "an unverified benchbox-datagen query generator version (config.query_generator.version) is not "
                "accepted for public submissions; use the verified version or --datagen-backend legacy"
            )
    benchmark_id = benchmark.get("id")
    scale_factor = benchmark.get("scale_factor")
    facts = _corpus_rule.facts_from_result(data)
    outcome = _corpus_rule.derive_outcome(facts)
    refusal = _corpus_rule.public_refusal_for_facts(facts)
    if (
        compliance == "official"
        and not predates_qualification_receipt(result_schema_version_value(data))
        and _query_status.qualification_status(data.get("validation")) != _query_status.QUALIFICATION_PASSED_STATUS
    ):
        vr.error("benchmark.compliance_class 'official' requires validation.qualification.status 'passed'")
    if _tpcdi_evidence_refusal(facts) or refusal == _corpus_rule.HELD_UNVERIFIED_NATIVE_QUERY_GENERATOR:
        return
    if refusal is not None:
        if facts.benchmark == TPCDI_BENCHMARK_ID:
            vr.error(f"result admission is refused: {refusal}")
            return
        if refusal in {_corpus_rule.CLASS_SUBSCALE, _corpus_rule.HELD_GATEWAY_ROUTED}:
            if allow_partial_validation or internal_source:
                return
            vr.error(
                f"benchmark scale_factor={scale_factor!r} is not accepted for public submissions ({refusal}); "
                "only results at scale factor 1 or above that were not routed through a gateway may be submitted"
            )
        elif refusal == _corpus_rule.HELD_FAILED_VALIDATION and (allow_partial_validation or internal_source):
            return
        elif refusal == _corpus_rule.CLASS_UNDETERMINED:
            vr.error(f"result admission is undetermined: missing {', '.join(outcome.missing_facts)}")
        elif refusal == _corpus_rule.HELD_NO_TIMED_PHASE:
            vr.error("result admission is refused: no timed phase")
        else:
            vr.error(f"result admission is refused: {refusal}")
        return
    if (
        outcome.class_name == _corpus_rule.CLASS_NONSTANDARD_SCALE
        or _corpus_rule.NONSTANDARD_SCALE_LABEL in outcome.labels
    ):
        vr.warn(
            f"nonstandard-scale: scale_factor={scale_factor!r} is not a standard scale for "
            f"benchmark {benchmark_id!r}; the bundle is accepted and not ranked ({'; '.join(outcome.labels)})"
        )


def _fold_tpcds_variant_observations(observed: set[str]) -> set[str]:
    folded = set(observed)
    for base_id in ("14", "23", "24", "39"):
        folded.discard(base_id)
        if {f"{base_id}a", f"{base_id}b"} <= folded:
            folded.add(base_id)
    return folded


def complete_duckdb_havoc_release(data: dict[str, Any], *, scale: float | None = None) -> bool:
    if _bundle_platform_key(data) != "duckdb" or _bundle_benchmark_id(data) != "tpchavoc":
        return False
    if scale is not None and _bundle_scale_factor(data) != scale:
        return False
    run = data.get("run")
    if not isinstance(run, dict) or run.get("iterations") != DUCKDB_HAVOC_RELEASE_ITERATIONS:
        return False
    subset = run.get("query_subset")
    size = len(DUCKDB_HAVOC_RELEASE_VARIANTS)
    if not isinstance(subset, list) or len(subset) != size or not all(isinstance(q, str) for q in subset):
        return False
    if set(subset) != DUCKDB_HAVOC_RELEASE_VARIANTS:
        return False

    measured = size * DUCKDB_HAVOC_RELEASE_ITERATIONS
    rows = data.get("queries")
    if not isinstance(rows, list) or len(rows) != size + measured:
        return False
    phases = data.get("phases")
    power = phases.get("power_test") if isinstance(phases, dict) else None
    summary = data.get("summary")
    counts = summary.get("queries") if isinstance(summary, dict) else None
    if not isinstance(power, dict) or power.get("status") != "COMPLETED" or power.get("query_count") != len(rows):
        return False
    if not isinstance(counts, dict) or counts.get("total") != measured or counts.get("passed") != measured:
        return False
    if counts.get("failed") != 0 or counts.get("skipped", 0) != 0:
        return False
    return _complete_havoc_power_rounds(rows, size)


def _complete_havoc_power_rounds(rows: list[Any], size: int) -> bool:
    seen: set[str] = set()
    for index, row in enumerate(rows):
        iteration, position = divmod(index, size)
        if position == 0:
            seen.clear()
        if not isinstance(row, dict) or row.get("test_type") != "power" or row.get("run", 1) != 1:
            return False
        variant = row.get("id")
        if not isinstance(variant, str) or variant not in DUCKDB_HAVOC_RELEASE_VARIANTS or variant in seen:
            return False
        if type(row.get("iter")) is not int or row["iter"] != iteration:
            return False
        if row.get("run_type") != ("measurement" if iteration else "warmup"):
            return False
        if row.get("is_warmup", iteration == 0) is not (iteration == 0):
            return False
        if row.get("status") not in ("SUCCESS", "PASS") or not _has_positive_timing(row):
            return False
        seen.add(variant)
    return True


def _validate_query_coverage(
    data: dict[str, Any],
    vr: ValidationResult,
    *,
    allow_partial_validation: bool = False,
    release_gate_runtime_envelopes: bool = False,
) -> None:
    if allow_partial_validation:
        return
    normalized_id = _bundle_benchmark_id(data)
    canonical = CANONICAL_LOGICAL_QUERY_IDS.get(normalized_id or "")
    if not canonical:
        return
    queries = data.get("queries")
    if not isinstance(queries, list):
        return
    observed: set[str] = set()
    uncounted = 0
    for q in queries:
        if not isinstance(q, dict) or not _query_status.is_scored_query_phase(q.get("test_type")):
            continue
        normalized_qid = _normalize_coverage_query_id(q.get("id"))
        if normalized_qid is None:
            uncounted += 1
        else:
            observed.add(normalized_qid)
    if normalized_id == "tpcds":
        observed = _fold_tpcds_variant_observations(observed)
    variant_hint = ""
    if normalized_id == "tpchavoc":
        platform = data.get("platform")
        platform_name = platform.get("name") if isinstance(platform, dict) else None
        documented_skips = _tpchavoc_documented_skips(platform_name)
        if release_gate_runtime_envelopes and _bundle_platform_key(data) == "duckdb":
            if not complete_duckdb_havoc_release(data):
                vr.error(
                    "DuckDB TPC-Havoc release UAT requires 219 variants excluding 5_v1, "
                    "one warmup and three complete power measurements per variant"
                )
            return
        successful = {
            _normalize_coverage_query_id(q.get("id"))
            for q in queries
            if isinstance(q, dict)
            and _query_status.is_scored_query_phase(q.get("test_type"))
            and isinstance(q.get("status"), str)
            and q["status"].upper() in {"SUCCESS", "PASS"}
            and q.get("is_warmup") is not True
            and str(q.get("run_type") or "measurement").strip().lower() == "measurement"
            and _has_positive_timing(q)
        }
        missing_variants = TPCHAVOC_CANONICAL_VARIANTS - documented_skips - successful
        observed = canonical - {variant.split("_v")[0] for variant in missing_variants}
        if missing_variants:
            shown = ", ".join(sorted(missing_variants, key=lambda v: tuple(map(int, v.split("_v"))))[:12])
            if len(missing_variants) > 12:
                shown += f", … (+{len(missing_variants) - 12} more)"
            variant_hint = f" (missing successful or documented-skip variants: {shown})"
    missing = sorted(canonical - observed, key=_canonical_id_sort_key)
    if missing:
        covered = len(observed & canonical)
        shown = ", ".join(missing[:12])
        if len(missing) > 12:
            shown += f", … (+{len(missing) - 12} more)"
        hint = f" ({uncounted} queries carry a non-string or blank id)" if uncounted else ""
        vr.error(
            f"benchmark {normalized_id!r} covers {covered} of {len(canonical)} canonical queries{hint} "
            f"(missing: {shown}){variant_hint}; partial runs remain local artifacts "
            "unless validated through the trusted mirror path"
        )


def _validate_platform_section(platform: Any, vr: ValidationResult) -> None:
    if not isinstance(platform, dict):
        vr.error("'platform' must be a dict")
        return
    missing_pl = REQUIRED_PLATFORM_KEYS - set(platform.keys())
    if missing_pl:
        vr.error(f"Missing keys in 'platform': {sorted(missing_pl)}")

    pl_name = platform.get("name", "")
    if isinstance(pl_name, str) and pl_name:
        normalized = pl_name.lower().replace(" ", "-")
        if normalized not in KNOWN_PLATFORMS:
            vr.warn(f"Unknown platform name: {pl_name!r}")

    _validate_inline_applied_ledger(platform, vr)


def _validate_inline_applied_ledger(platform: dict, vr: ValidationResult) -> None:
    tuning = platform.get("tuning")
    if not isinstance(tuning, dict):
        return
    applied = tuning.get("applied")
    if not isinstance(applied, dict):
        return
    for finding in unanonymized_tuning_findings({"platform": platform}):
        vr.error(f"Public privacy contract rejects unanonymized tuning diagnostics: {finding}")

    for label, count in _oversized_applied_ledger_arrays(applied):
        vr.error(
            f"platform.tuning.applied.{label} exceeds the {APPLIED_RECEIPT_MAX_ENTRIES}-entry limit ({count} entries)"
        )

    try:
        size = len(json.dumps(applied, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return
    if size > APPLIED_COMPANION_MAX_BYTES:
        vr.error(
            f"platform.tuning.applied exceeds the {APPLIED_COMPANION_MAX_BYTES}-byte limit ({size} bytes serialized)"
        )


def _validate_summary_section(
    summary: Any,
    vr: ValidationResult,
    *,
    allow_partial_validation: bool = False,
    data: dict[str, Any] | None = None,
    internal_source: bool = False,
) -> None:
    if not isinstance(summary, dict):
        vr.error("'summary' must be a dict")
        return
    queries_summary = summary.get("queries", {})
    if isinstance(queries_summary, dict):
        total_q = queries_summary.get("total", 0)
        if isinstance(total_q, (int, float)) and total_q == 0:
            vr.error("summary.queries.total must be greater than 0 for a public result")

    validation_status = _normalize_status(summary.get("validation"))
    allowed = (
        PUBLIC_MIRROR_ALLOWED_VALIDATION_STATUSES if allow_partial_validation else PUBLIC_ADMITTED_VALIDATION_STATUSES
    )
    if (
        internal_source
        and validation_status == "partial"
        and data is not None
        and documented_exclusions_cover_failures(data)
    ):
        return
    if validation_status not in allowed:
        if validation_status is None:
            vr.error("summary.validation is required for public submissions and must be 'passed' or 'no_reference'")
        elif allow_partial_validation:
            vr.error(
                f"summary.validation must be one of {sorted(allowed)} for trusted mirror "
                f"validation, got {validation_status!r}"
            )
        else:
            vr.error(
                "summary.validation must be 'passed' for public submissions "
                f"(or 'no_reference' when no row-count reference exists), got {validation_status!r}"
            )


TRANSLATION_RUNTIME_STRING_KEYS = ("distribution", "version", "fork_sha", "upstream_sha", "wheel_sha256")


def _normalize_status(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("status")
    if value is None:
        return None
    normalized = str(value).strip().lower()
    return normalized or None


def _validate_translation_section(data: dict, vr: ValidationResult) -> None:
    execution = data.get("execution")
    if not isinstance(execution, dict):
        return

    translation = execution.get("translation")
    if translation is None:
        return

    translation_status = _normalize_status(translation)
    if translation_status is None:
        vr.error("execution.translation.status is required when execution.translation is present")
    elif translation_status in PUBLIC_NON_CLEAN_TRANSLATION_STATUSES:
        vr.error(f"execution.translation.status={translation_status!r} is not accepted for public submissions")

    if isinstance(translation, dict) and "runtime" in translation:
        _validate_translation_runtime(translation["runtime"], vr)


def _validate_translation_runtime(runtime: Any, vr: ValidationResult) -> None:
    if not isinstance(runtime, dict):
        vr.error(f"execution.translation.runtime must be an object, got {type(runtime).__name__}")
        return
    for key in TRANSLATION_RUNTIME_STRING_KEYS:
        value = runtime.get(key)
        if not isinstance(value, str) or not value.strip():
            vr.error(f"execution.translation.runtime.{key} must be a non-empty string, got {value!r}")


SQL_TRANSLATOR_VERSION_KEY = "sql_translator_version"
SQL_TRANSLATOR_ATTESTATION_KEYS = ("version", "fork_sha", "upstream_sha", "wheel_sha256", "evidence")
SQL_TRANSLATOR_IDENTITY_KEYS = ("version", "fork_sha", "upstream_sha", "wheel_sha256")
TRANSLATOR_VERSION_RECORDED = "recorded"
TRANSLATOR_VERSION_ATTESTED = "attested"
TRANSLATOR_VERSION_NOT_RECORDED = "not_recorded"
TRANSLATOR_VERSION_NOT_APPLICABLE = "not_applicable"
_TRANSLATOR_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")


class TranslatorVersionError(Exception):
    pass


def attested_translator_version(manifest: Any) -> dict[str, str] | None:
    if not isinstance(manifest, dict) or SQL_TRANSLATOR_VERSION_KEY not in manifest:
        return None
    block = manifest[SQL_TRANSLATOR_VERSION_KEY]
    label = f"Manifest {SQL_TRANSLATOR_VERSION_KEY}"
    if not isinstance(block, dict):
        raise TranslatorVersionError(f"{label} must be an object, got {type(block).__name__}")
    unknown = sorted(set(block) - set(SQL_TRANSLATOR_ATTESTATION_KEYS))
    if unknown:
        raise TranslatorVersionError(f"{label} has unknown keys {unknown}")
    for key in SQL_TRANSLATOR_ATTESTATION_KEYS:
        value = block.get(key)
        if not isinstance(value, str) or not value.strip():
            raise TranslatorVersionError(f"{label}.{key} must be a non-empty string, got {value!r}")
    if not _TRANSLATOR_VERSION_RE.fullmatch(block["version"]):
        raise TranslatorVersionError(f"{label}.version must be a dotted numeric version, got {block['version']!r}")
    return {key: block[key] for key in SQL_TRANSLATOR_ATTESTATION_KEYS}


def reconcile_translator_version(bundle: Any, attested: dict[str, str] | None) -> dict[str, str]:
    execution = bundle.get("execution") if isinstance(bundle, dict) else None
    translation = execution.get("translation") if isinstance(execution, dict) else None
    if isinstance(translation, dict) and "runtime" in translation:
        runtime = translation["runtime"]
        if not isinstance(runtime, dict):
            raise TranslatorVersionError(
                f"execution.translation.runtime must be an object, got {type(runtime).__name__}"
            )
        recorded = {key: runtime[key] for key in SQL_TRANSLATOR_IDENTITY_KEYS if isinstance(runtime.get(key), str)}
        if attested is not None:
            for key, value in recorded.items():
                if attested[key] != value:
                    raise TranslatorVersionError(
                        f"Manifest {SQL_TRANSLATOR_VERSION_KEY}.{key} {attested[key]!r} conflicts with the "
                        f"bundle's recorded execution.translation.runtime.{key} {value!r}"
                    )
        return {"source": TRANSLATOR_VERSION_RECORDED, **recorded}
    if attested is not None:
        return {"source": TRANSLATOR_VERSION_ATTESTED, **attested}
    return {"source": TRANSLATOR_VERSION_NOT_RECORDED}


def resolve_translator_version(bundle: Any, bundle_path: Path | None = None) -> dict[str, str]:
    attested = None
    if bundle_path is not None:
        try:
            manifest = json.loads(
                bundle_path.with_name(f"{bundle_path.stem}{SUBMISSION_MANIFEST_SUFFIX}").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            manifest = None
        attested = attested_translator_version(manifest)
    return reconcile_translator_version(bundle, attested)


def _validate_execution_class_fields(block: Any, label: str, vr: ValidationResult) -> None:
    if not isinstance(block, dict):
        return
    execution_class = block.get("execution_class")
    if execution_class is not None and execution_class not in EXECUTION_CLASSES:
        vr.error(f"'{label}.execution_class' must be one of {list(EXECUTION_CLASSES)}, got {execution_class!r}")
    for key in ("container_runtime", "container_host_os"):
        value = block.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            vr.error(f"'{label}.{key}' must be a non-empty string, got {value!r}")
    if execution_class == "native" and (block.get("container_runtime") or block.get("container_host_os")):
        vr.error(f"'{label}' records container details but execution_class is 'native'")


def _validate_environment_execution_class(data: dict, vr: ValidationResult) -> None:
    environment = data.get("environment")
    if not isinstance(environment, dict):
        return
    _validate_execution_class_fields(environment, "environment", vr)
    _validate_execution_class_fields(environment.get("client_host"), "environment.client_host", vr)
    top = environment.get("execution_class")
    nested = (
        environment.get("client_host", {}).get("execution_class")
        if isinstance(environment.get("client_host"), dict)
        else None
    )
    if top is not None and nested is not None and top != nested:
        vr.error(
            f"'environment.execution_class' {top!r} conflicts with 'environment.client_host.execution_class' {nested!r}"
        )


def _validate_environment_client_link(data: dict, vr: ValidationResult) -> None:
    environment = data.get("environment")
    if environment is None:
        return
    if not isinstance(environment, dict):
        vr.error("'environment' must be a dict")
        return

    client_link = environment.get("client_link")
    if client_link is None:
        return
    if not isinstance(client_link, dict):
        vr.error("'environment.client_link' must be a dict")
        return

    collection_status = client_link.get("collection_status")
    if collection_status is None:
        vr.error("'environment.client_link.collection_status' is required when 'environment.client_link' is present")
    elif not isinstance(collection_status, str):
        vr.error(f"'environment.client_link.collection_status' must be a string, got {collection_status!r}")
    elif collection_status not in {"available", "partial", "unavailable", "not_requested"}:
        vr.warn(f"Unknown environment.client_link.collection_status: {collection_status!r}")

    source = client_link.get("source")
    if source is not None and not isinstance(source, str):
        vr.error(f"'environment.client_link.source' must be a string, got {source!r}")

    for key in ("client_region", "client_cloud", "probed_at", "collection_error_class", "collection_error_message"):
        value = client_link.get(key)
        if value is not None and not isinstance(value, str):
            vr.error(f"'environment.client_link.{key}' must be a string, got {value!r}")

    overhead = client_link.get("statement_overhead_ms")
    if overhead is not None:
        _validate_overhead_shape(overhead, vr)
    for problem in client_link_timing_problems(client_link):
        if not problem.startswith("probed_at"):
            vr.error(f"environment.client_link.{problem}")


def _validate_overhead_shape(overhead: Any, vr: ValidationResult) -> None:
    if not isinstance(overhead, dict):
        vr.error("'environment.client_link.statement_overhead_ms' must be a dict")
        return
    samples = overhead.get("samples")
    if samples is not None:
        if isinstance(samples, bool) or not isinstance(samples, int):
            vr.error(f"'environment.client_link.statement_overhead_ms.samples' must be an int, got {samples!r}")
        elif samples < 0:
            vr.error(f"'environment.client_link.statement_overhead_ms.samples' must be non-negative, got {samples!r}")
    for key in ("min", "median"):
        value = overhead.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            vr.error(f"'environment.client_link.statement_overhead_ms.{key}' must be a number, got {value!r}")
        elif not math.isfinite(value):
            vr.error(f"'environment.client_link.statement_overhead_ms.{key}' must be finite, got {value!r}")
        elif value < 0:
            vr.error(f"'environment.client_link.statement_overhead_ms.{key}' must be non-negative, got {value!r}")


def _validate_tables_block(data: dict, vr: ValidationResult) -> None:
    tables = data.get("tables")
    if tables is None:
        return
    if not isinstance(tables, dict):
        vr.error("'tables' must be a dict")
        return

    for name, entry in tables.items():
        if not isinstance(entry, dict):
            vr.error(f"'tables.{name}' must be a dict")
            continue
        rows = entry.get("rows")
        if rows is not None:
            if isinstance(rows, bool) or not isinstance(rows, (int, float)):
                vr.error(f"'tables.{name}.rows' must be a number, got {rows!r}")
            elif not math.isfinite(rows):
                vr.error(f"'tables.{name}.rows' must be finite, got {rows!r}")
            elif rows < 0:
                vr.error(f"'tables.{name}.rows' must be non-negative, got {rows!r}")
        load_ms = entry.get("load_ms")
        if load_ms is None:
            continue
        if isinstance(load_ms, bool) or not isinstance(load_ms, (int, float)):
            vr.error(f"'tables.{name}.load_ms' must be a number, got {load_ms!r}")
        elif not math.isfinite(load_ms):
            vr.error(f"'tables.{name}.load_ms' must be finite, got {load_ms!r}")
        elif load_ms < 0:
            vr.error(f"'tables.{name}.load_ms' must be non-negative, got {load_ms!r}")


_REQUIRED_LOADED_TABLES: dict[str, tuple[str, ...]] = {
    "tpcds_obt": ("tpcds_sales_returns_obt",),
}


def _validate_required_tables(data: dict, vr: ValidationResult) -> None:
    benchmark = data.get("benchmark")
    benchmark_id = str(benchmark.get("id") or "").lower() if isinstance(benchmark, dict) else ""
    required = _REQUIRED_LOADED_TABLES.get(benchmark_id)
    if not required:
        return
    tables = data.get("tables")
    if not isinstance(tables, dict):
        if data.get("queries"):
            vr.error(
                f"benchmark '{benchmark_id}' bundle has measured queries but no 'tables' block, "
                f"so it cannot show that {', '.join(required)} was loaded"
            )
        return
    loaded = {str(name).lower(): entry for name, entry in tables.items()}
    for table in required:
        entry = loaded.get(table)
        rows = entry.get("rows") if isinstance(entry, dict) else None
        if entry is None:
            vr.error(
                f"benchmark '{benchmark_id}' queries table '{table}', which is not in 'tables' "
                f"(loaded: {sorted(loaded)}); the run measured a different dataset"
            )
        elif isinstance(rows, (int, float)) and not isinstance(rows, bool) and rows <= 0:
            vr.error(f"benchmark '{benchmark_id}' queries table '{table}', which was loaded with {rows} rows")


def _validate_platform_config_clustering(data: dict, vr: ValidationResult) -> None:
    platform = data.get("platform")
    if not isinstance(platform, dict):
        return

    config = platform.get("config")
    if config is None:
        return
    if not isinstance(config, dict):
        vr.error("'platform.config' must be a dict")
        return

    strategy = config.get("databricks_clustering_strategy")
    if strategy is None:
        return
    if not isinstance(strategy, str):
        vr.error(f"'platform.config.databricks_clustering_strategy' must be a string, got {strategy!r}")
    elif strategy not in {"z_order", "liquid_clustering", "liquid_clustering_auto", "none"}:
        vr.warn(f"Unknown platform.config.databricks_clustering_strategy: {strategy!r}")


_TUNING_EVIDENCE_KEYS = ("requested", "tuning_source", "requested_config_hash", "hash", "source")


def _warn_pre_cutoff_clustering_claim(data: dict, vr: ValidationResult) -> None:
    platform = data.get("platform")
    if not isinstance(platform, dict):
        return
    if platform.get("name") != "databricks":
        return
    config = platform.get("config")
    if not isinstance(config, dict):
        return
    if config.get("databricks_clustering_strategy") != "z_order":
        return
    tuning = platform.get("tuning")
    if isinstance(tuning, dict) and any(tuning.get(key) for key in _TUNING_EVIDENCE_KEYS):
        return
    export = data.get("export")
    if isinstance(export, dict) and export.get("benchbox_version"):
        return
    vr.warn(
        "platform.config.databricks_clustering_strategy='z_order' on a Databricks "
        "bundle without tuning context or export.benchbox_version predates the "
        "clustering provenance cutoff and may mislabel plain OPTIMIZE compaction; "
        "treat as unknown."
    )


def _raw_normalized_cost_block(data: dict[str, Any]) -> dict[str, Any] | None:
    raw = data.get("normalized_cost")
    if isinstance(raw, dict):
        return raw

    cost = data.get("cost")
    if not isinstance(cost, dict):
        return None

    for key in ("normalized_cost", "normalized"):
        raw = cost.get(key)
        if isinstance(raw, dict):
            return raw

    if NORMALIZED_COST_REQUIRED_KEYS.intersection(cost):
        return cost

    return None


def _parse_decimal(value: Any, field_path: str, vr: ValidationResult) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        vr.error(f"{field_path} must be a finite decimal value; got {value!r}")
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        vr.error(f"{field_path} must be a finite decimal value; got {value!r}")
        return None
    if not parsed.is_finite():
        vr.error(f"{field_path} must be a finite decimal value; got {value!r}")
        return None
    return parsed


def _validate_required_cost_string(raw: dict[str, Any], key: str, vr: ValidationResult) -> str | None:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        vr.error(f"normalized_cost.{key} must be a non-empty string")
        return None
    return value


def _validate_estimated_cost_fields(
    raw: dict[str, Any],
    cost_value: Decimal | None,
    estimated_value: Decimal | None,
    cost_status: str | None,
    vr: ValidationResult,
) -> None:
    if estimated_value is not None and estimated_value < 0:
        vr.error(f"normalized_cost.estimated_cost_usd cannot be negative: {estimated_value}")
    if cost_status == "estimated":
        if cost_value is not None:
            vr.error("normalized_cost.cost_status 'estimated' must not include normalized_cost_usd")
        if estimated_value is None:
            vr.error("normalized_cost.cost_status 'estimated' requires estimated_cost_usd")
        for key in ("cost_estimate_method", "cost_estimate_source", "cost_estimate_pricing_date"):
            _validate_required_cost_string(raw, key, vr)
        assumptions = raw.get("cost_estimate_assumptions")
        if (
            not isinstance(assumptions, list)
            or not assumptions
            or any(not isinstance(assumption, str) or not assumption.strip() for assumption in assumptions)
        ):
            vr.error("normalized_cost.cost_estimate_assumptions must be a non-empty list of strings")
        billing_unit = raw.get("billing_unit")
        if billing_unit not in NORMALIZED_COST_BILLING_UNITS:
            vr.error(
                "normalized_cost.cost_status 'estimated' requires a concrete billing_unit "
                f"in {sorted(NORMALIZED_COST_BILLING_UNITS)}; got {billing_unit!r}"
            )
        pricing_region = raw.get("pricing_region")
        if not isinstance(pricing_region, str) or pricing_region in {"unknown", "not_applicable"}:
            vr.error("normalized_cost.cost_status 'estimated' requires a concrete pricing_region")
        if not isinstance(raw.get("deployment"), dict):
            vr.error("normalized_cost.cost_status 'estimated' requires deployment metadata")
        if raw.get("unavailability_reasons"):
            vr.error("normalized_cost.cost_status 'estimated' must not include unavailability_reasons")
    elif any(
        value is not None
        for value in (
            estimated_value,
            raw.get("cost_estimate_method"),
            raw.get("cost_estimate_source"),
            raw.get("cost_estimate_pricing_date"),
            raw.get("cost_estimate_assumptions"),
        )
    ):
        vr.error("normalized_cost cost estimate fields require cost_status 'estimated'")


def _validate_normalized_cost_block(
    raw: dict[str, Any], vr: ValidationResult
) -> tuple[bool, Decimal | None, str | None, str | None]:
    error_count = len(vr.errors)
    missing = NORMALIZED_COST_REQUIRED_KEYS - set(raw.keys())
    if missing:
        vr.error(f"normalized_cost missing required provenance fields: {sorted(missing)}")

    cost_value = _parse_decimal(raw.get("normalized_cost_usd"), "normalized_cost.normalized_cost_usd", vr)
    estimated_value = _parse_decimal(raw.get("estimated_cost_usd"), "normalized_cost.estimated_cost_usd", vr)
    _validate_required_cost_string(raw, "cost_model_version", vr)
    model_source = _validate_required_cost_string(raw, "cost_model_source", vr)
    cost_scope = _validate_required_cost_string(raw, "cost_scope", vr)
    cost_status = _validate_required_cost_string(raw, "cost_status", vr)
    billing_unit = _validate_required_cost_string(raw, "billing_unit", vr)
    pricing_region = _validate_required_cost_string(raw, "pricing_region", vr)

    if model_source is not None and model_source != NORMALIZED_COST_MODEL_SOURCE:
        vr.error(f"normalized_cost.cost_model_source must be {NORMALIZED_COST_MODEL_SOURCE!r}; got {model_source!r}")
    if cost_scope is not None and cost_scope not in NORMALIZED_COST_SCOPES:
        vr.error(f"normalized_cost.cost_scope must be one of {sorted(NORMALIZED_COST_SCOPES)}; got {cost_scope!r}")
    if cost_status is not None and cost_status not in NORMALIZED_COST_STATUSES:
        vr.error(f"normalized_cost.cost_status must be one of {sorted(NORMALIZED_COST_STATUSES)}; got {cost_status!r}")

    if cost_value is not None and cost_value < 0:
        vr.error(f"normalized_cost.normalized_cost_usd cannot be negative: {cost_value}")
    if cost_status == "normalized" and cost_value is None:
        vr.error("normalized_cost.cost_status 'normalized' requires normalized_cost_usd")
    if cost_status == "not_applicable_local" and cost_value != Decimal("0"):
        vr.error("normalized_cost.cost_status 'not_applicable_local' requires normalized_cost_usd of 0")
    if cost_status in {"unavailable", "not_comparable_gateway"} and cost_value is not None:
        vr.error(f"normalized_cost.cost_status '{cost_status}' must not include normalized_cost_usd")
    _validate_estimated_cost_fields(raw, cost_value, estimated_value, cost_status, vr)
    if cost_status == "normalized" and billing_unit not in NORMALIZED_COST_BILLING_UNITS:
        vr.error(
            "normalized_cost.cost_status 'normalized' requires a concrete billing_unit "
            f"in {sorted(NORMALIZED_COST_BILLING_UNITS)}; got {billing_unit!r}"
        )
    if cost_status == "normalized" and pricing_region in {"unknown", "not_applicable"}:
        vr.error("normalized_cost.cost_status 'normalized' requires a concrete pricing_region")

    deployment = raw.get("deployment")
    if cost_status == "normalized" and not isinstance(deployment, dict):
        vr.error("normalized_cost.cost_status 'normalized' requires deployment metadata")
    elif deployment is not None and not isinstance(deployment, dict):
        vr.error("normalized_cost.deployment must be an object when present")
    elif isinstance(deployment, dict):
        if cost_status == "normalized":
            for key in ("cloud_provider", "cloud_region"):
                value = deployment.get(key)
                if not isinstance(value, str) or not value:
                    vr.error(f"normalized_cost.deployment.{key} must be a non-empty string for normalized cost")
        node_count = deployment.get("node_count")
        if node_count is not None and (isinstance(node_count, bool) or not isinstance(node_count, int)):
            vr.error(f"normalized_cost.deployment.node_count must be an integer when present; got {node_count!r}")

    return len(vr.errors) == error_count, cost_value, cost_status, cost_scope


def _direct_cost_total_fields(data: dict[str, Any]) -> list[tuple[str, Any]]:
    direct_fields: list[tuple[str, Any]] = []
    cost = data.get("cost")
    if isinstance(cost, dict):
        for key in DIRECT_COST_TOTAL_KEYS:
            if key in cost:
                direct_fields.append((f"cost.{key}", cost[key]))

    for key in TOP_LEVEL_DIRECT_COST_KEYS:
        if key in data:
            direct_fields.append((key, data[key]))

    return direct_fields


def _is_gateway_routed(platform: Any) -> bool:
    gateway = platform.get("gateway") if isinstance(platform, dict) else None
    return isinstance(gateway, dict) and bool(gateway.get("routed"))


def _validate_gateway_cost(data: dict[str, Any], vr: ValidationResult) -> None:
    if not _is_gateway_routed(data.get("platform")):
        return
    raw_normalized = _raw_normalized_cost_block(data)
    status = raw_normalized.get("cost_status") if isinstance(raw_normalized, dict) else None
    if status != "not_comparable_gateway":
        vr.error(
            f"gateway-routed results must declare normalized_cost.cost_status 'not_comparable_gateway'; got {status!r}"
        )
    for field_path, _value in _direct_cost_total_fields(data):
        vr.error(f"gateway-routed results must not carry a cost total: {field_path}")


def _validate_public_cost_section(data: dict[str, Any], vr: ValidationResult) -> None:
    _validate_gateway_cost(data, vr)
    direct_fields = _direct_cost_total_fields(data)
    raw_normalized = _raw_normalized_cost_block(data)

    normalized_valid = True
    normalized_value: Decimal | None = None
    cost_status: str | None = None
    cost_scope: str | None = None
    if raw_normalized is not None:
        normalized_valid, normalized_value, cost_status, cost_scope = _validate_normalized_cost_block(
            raw_normalized, vr
        )

    if not direct_fields:
        return

    field_names = ", ".join(path for path, _value in direct_fields)
    if raw_normalized is None or not normalized_valid:
        vr.error(
            "User-supplied public leaderboard cost totals are not accepted: "
            f"{field_names} require BenchBox normalized_cost provenance"
        )
        return

    if cost_status in {"unavailable", "not_comparable_gateway"} or normalized_value is None:
        vr.error(
            "Public leaderboard cost totals require normalized cost availability: "
            f"{field_names} cannot accompany cost_status {cost_status!r}"
        )
        return

    for field_path, value in direct_fields:
        direct_value = _parse_decimal(value, field_path, vr)
        if direct_value is None:
            continue
        if direct_value < 0:
            vr.error(f"{field_path} cannot be negative: {direct_value}")
            continue
        if field_path == "cost_usd" and (cost_status != "normalized" or cost_scope != "compute_only"):
            vr.error("cost_usd is only accepted as a compute_only alias for normalized BenchBox cost")
            continue
        if direct_value != normalized_value:
            vr.error(
                f"{field_path} ({direct_value}) must match normalized_cost.normalized_cost_usd ({normalized_value})"
            )


def _schema_version_tuple(version: Any) -> tuple[int, ...] | None:
    if not isinstance(version, str) or not NUMERIC_SCHEMA_VERSION_RE.fullmatch(version.strip()):
        return None
    return tuple(int(part) for part in version.strip().split("."))


def _validate_passed_evidence(
    index: int, status: Any, check: Any, bound: Any, counts: dict[str, int | None], vr: ValidationResult
) -> None:
    if status != "PASSED":
        return
    if check in ("range", "never_empty"):
        if counts["expected"] is not None:
            vr.error(f"queries[{index}].row_count_validation PASSED {check} check must not carry an expected count")
        if not _query_status.passed_stream_check_matches(check, bound, counts["actual"]):
            vr.error(f"queries[{index}].row_count_validation PASSED {check} actual must satisfy the bound")
    elif check == "structural":
        vr.error(f"queries[{index}].row_count_validation a structural check alone cannot pass")
    elif counts["expected"] is None or counts["actual"] != counts["expected"]:
        vr.error(f"queries[{index}].row_count_validation PASSED requires equal integer expected and actual counts")


def _validate_stream_check_evidence(index: int, evidence: dict[str, Any], version: Any, vr: ValidationResult) -> None:
    present = ROW_COUNT_VALIDATION_STREAM_FIELDS & set(evidence)
    if not present:
        return
    if not supports_stream_checks(version):
        vr.error(f"queries[{index}].row_count_validation.{sorted(present)[0]} requires schema version 2.7 or later")
    if "check" in evidence and evidence["check"] not in ROW_COUNT_VALIDATION_CHECKS:
        vr.error(f"queries[{index}].row_count_validation.check is invalid: {evidence['check']!r}")
    bound = evidence.get("bound")
    if ("check" in evidence) != ("bound" in evidence):
        vr.error(f"queries[{index}].row_count_validation.check and bound must be present together")
    elif "bound" in evidence and (
        not isinstance(bound, str) or not bound or len(bound) > ROW_COUNT_VALIDATION_BOUND_MAX_CHARS
    ):
        vr.error(
            f"queries[{index}].row_count_validation.bound must be a non-empty string of at most "
            f"{ROW_COUNT_VALIDATION_BOUND_MAX_CHARS} characters"
        )
    for field in ("seed", "streams_index"):
        value = evidence.get(field)
        if (
            field in evidence
            and value is not None
            and (isinstance(value, bool) or not isinstance(value, int) or value < 0)
        ):
            vr.error(f"queries[{index}].row_count_validation.{field} must be a non-negative integer or null")


def _validate_qualification_receipt(data: dict, version: Any, vr: ValidationResult) -> None:
    validation = data["validation"]
    if "qualification" not in validation:
        return
    if not supports_qualification_receipt(version):
        vr.error("validation.qualification requires schema version 2.8 or later")
        return
    run = data.get("run") if isinstance(data.get("run"), dict) else {}
    benchmark = data.get("benchmark") if isinstance(data.get("benchmark"), dict) else {}
    platform = data.get("platform") if isinstance(data.get("platform"), dict) else {}
    for problem in _query_status.qualification_receipt_problems(
        validation["qualification"],
        benchmark_id=benchmark.get("id"),
        run_id=run.get("id"),
        run_timestamp=run.get("timestamp"),
        platform=platform.get("name"),
    ):
        vr.error(problem)


def _recomputed_stream_check_counts(queries: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in queries if isinstance(queries, list) else ():
        evidence = row.get("row_count_validation") if isinstance(row, dict) else None
        check = evidence.get("check") if isinstance(evidence, dict) else None
        if isinstance(check, str) and check in ROW_COUNT_VALIDATION_CHECKS:
            counts[check] = counts.get(check, 0) + 1
    return counts


def _validate_stream_checks_section(data: dict, version: Any, vr: ValidationResult) -> None:
    if "validation" not in data:
        return
    if not supports_stream_checks(version):
        vr.error("validation requires schema version 2.7 or later")
        return
    validation = data["validation"]
    allowed = sorted(_query_status.VALIDATION_BLOCK_KEYS)
    if not isinstance(validation, dict) or not validation or set(validation) - set(allowed):
        vr.error(f"validation must hold only {allowed}")
        return
    _validate_qualification_receipt(data, version, vr)
    if "stream_checks" not in validation:
        return
    stream_checks = validation["stream_checks"]
    if not isinstance(stream_checks, dict) or set(stream_checks) != {"references", "checks"}:
        vr.error("validation.stream_checks must hold exactly references and checks")
        return
    references = stream_checks["references"]
    if not isinstance(references, list):
        vr.error("validation.stream_checks.references must be a list")
        references = []
    for position, reference in enumerate(references):
        if not isinstance(reference, dict) or set(reference) != STREAM_CHECKS_REFERENCE_FIELDS:
            vr.error(
                f"validation.stream_checks.references[{position}] must hold {sorted(STREAM_CHECKS_REFERENCE_FIELDS)}"
            )
            continue
        digests = (reference["sha256"], reference["data_stamp"], reference["query_generation_hash"])
        if (
            reference["benchmark"] not in STREAM_CHECKS_BENCHMARKS
            or isinstance(reference["scale_factor"], bool)
            or not isinstance(reference["scale_factor"], (int, float))
            or reference["scale_factor"] <= 0
            or not isinstance(reference["file"], str)
            or not reference["file"]
            or any(not isinstance(d, str) or len(d) != 64 or set(d) - set("0123456789abcdef") for d in digests)
            or isinstance(reference["sample_draws"], bool)
            or not isinstance(reference["sample_draws"], int)
            or reference["sample_draws"] < 1
        ):
            vr.error(f"validation.stream_checks.references[{position}] is malformed")
    checks = stream_checks["checks"]
    if not isinstance(checks, dict) or not set(checks) <= ROW_COUNT_VALIDATION_CHECKS:
        vr.error("validation.stream_checks.checks must count known check kinds")
    elif any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in checks.values()):
        vr.error("validation.stream_checks.checks counts must be positive integers")
    elif isinstance(data.get("queries"), list):
        recomputed = _recomputed_stream_check_counts(data.get("queries"))
        if checks != recomputed:
            vr.error(f"validation.stream_checks.checks {checks} does not match bundle query rows {recomputed}")


def _validate_obt_query_generator(data: Mapping[str, Any], reference: RowCountReference, vr: ValidationResult) -> None:
    identity = reference.provenance["generator"]["query_generation"]
    config = data.get("config")
    qg = config.get("query_generator") if isinstance(config, Mapping) else None
    if (
        not isinstance(qg, Mapping)
        or str(qg.get("backend") or "").strip().lower() != "native"
        or str(qg.get("name") or "").strip().lower() != "benchbox-datagen"
    ):
        vr.error("TPC-DS OBT config.query_generator must be native benchbox-datagen")
        return
    recorded = qg.get(_corpus_rule.ENTRIES_FIELD)
    if isinstance(recorded, Mapping):
        expected = (identity.get(_corpus_rule.ENTRIES_FIELD) or {}).get(_corpus_rule.PURPOSE_QUERY_GENERATION)
        if expected is None or recorded.get(_corpus_rule.PURPOSE_QUERY_GENERATION) != expected:
            vr.error("TPC-DS OBT config.query_generator must record the query-generation cases of the reference")
    elif qg.get("version") != identity.get("native_generator_version"):
        vr.error(
            f"TPC-DS OBT config.query_generator must match native benchbox-datagen "
            f"{identity.get('native_generator_version')}"
        )


def _validate_obt_reference_receipt(data: dict[str, Any], reference: RowCountReference, vr: ValidationResult) -> None:
    from benchbox.core.expected_results.row_count_references import require_current_generation

    try:
        require_current_generation(reference, "TPC-DS OBT")
    except ValueError as exc:
        vr.error(str(exc))
    validation = data.get("validation")
    checks = validation.get("stream_checks") if isinstance(validation, dict) else None
    receipts = checks.get("references") if isinstance(checks, dict) else None
    expected_receipt = {
        "benchmark": reference.benchmark,
        "scale_factor": reference.scale_factor,
        "sha256": reference.receipt_sha256,
        "data_stamp": reference.data_stamp,
        "query_generation_hash": reference.query_generation_hash,
        "sample_draws": reference.integrity.draws if reference.integrity is not None else None,
    }
    recorded = [
        {key: value for key, value in receipt.items() if key != "file"} if isinstance(receipt, dict) else receipt
        for receipt in receipts or []
    ]
    if not isinstance(receipts, list) or recorded != [expected_receipt]:
        vr.error("TPC-DS OBT stream-check receipt must match the shipped row-count reference")
    recorded_checks = checks.get("checks") if isinstance(checks, dict) else None
    recomputed = _recomputed_stream_check_counts(data.get("queries"))
    if recorded_checks != recomputed:
        vr.error(f"TPC-DS OBT stream-check totals {recorded_checks} do not match bundle query rows {recomputed}")
    benchmark = data.get("benchmark")
    if not isinstance(benchmark, dict) or benchmark.get("data_generation_hash") != reference.data_stamp:
        vr.error("TPC-DS OBT benchmark.data_generation_hash must match the shipped reference layout")
    _validate_obt_query_generator(data, reference, vr)


def _validate_obt_phases(data: dict[str, Any], phases: dict[str, Any], vr: ValidationResult) -> None:
    config = data.get("config")
    requested = set()
    for field in ("test_type", "mode"):
        mode = str(data["benchmark"].get(field, "")).strip().lower()
        if mode == "combined":
            requested.update(("power", "throughput"))
        elif mode == "standard":
            requested.add("power")
        elif mode in ("power", "throughput", "maintenance"):
            requested.add(mode)
    for section in (config, data.get("execution")):
        if isinstance(section, Mapping) and "phases" in section:
            names = section["phases"]
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                vr.error("TPC-DS OBT requires a list of requested phases")
                continue
            requested.update(name.strip().lower() for name in names)
    if "maintenance" in requested:
        vr.error("TPC-DS OBT does not support requested maintenance")
    for name in ("maintenance_test", "maintenance_test_2"):
        if name in phases and phases[name] != {"status": "NOT_RUN"}:
            vr.error(f"TPC-DS OBT does not support phases.{name}")
    expected = requested & {"power", "throughput"}
    for phase in ("power", "throughput"):
        name = f"{phase}_test"
        second = f"{name}_2"
        if second in phases and phases[second] != {"status": "NOT_RUN"}:
            expected.add(phase)
            if _completed_throughput_block(data, second) is None:
                vr.error(f"TPC-DS OBT requires completed phases.{second}")
        if phase in expected or (name in phases and phases[name] != {"status": "NOT_RUN"}):
            if _completed_throughput_block(data, name) is None:
                vr.error(f"TPC-DS OBT requires completed phases.{name}")


def _declared_obt_streams(data: dict[str, Any], vr: ValidationResult) -> set[tuple[str, int, int]]:
    from benchbox.core.results.corpus_score import _positive_ms

    declared: set[tuple[str, int, int]] = set()
    phases = data.get("phases")
    if not isinstance(phases, dict):
        vr.error("TPC-DS OBT requires completed execution phases")
        return declared
    _validate_obt_phases(data, phases, vr)
    config = data.get("config")
    first_id = 1
    for run, suffix in ((1, ""), (2, "_2")):
        power = _completed_throughput_block(data, f"power_test{suffix}")
        if power is not None:
            if _positive_ms(power) is None:
                vr.error(f"TPC-DS OBT requires positive phases.power_test{suffix}.duration_ms")
            declared.add(("power", run, 0))
        name = f"throughput_test{suffix}"
        block = _completed_throughput_block(data, name)
        if block is None:
            continue
        if _positive_ms(block) is None:
            vr.error(f"TPC-DS OBT requires positive phases.{name}.duration_ms")
        if not _combined_throughput_block_clean(block, _configured_streams(data)):
            vr.error(f"TPC-DS OBT requires successful streams without errors or outstanding work in phases.{name}")
        ids = _validated_throughput_stream_ids(block.get("stream_results"), vr, first_id, name)
        if ids is None:
            continue
        requested_count = config.get("streams") if isinstance(config, Mapping) else None
        if type(requested_count) is not int or requested_count < 1:
            vr.error("TPC-DS OBT throughput requires a positive integer config.streams")
        for count in (block.get("num_streams"), _configured_streams(data), requested_count):
            if count is not None and _coerce_stream_id(count) != len(ids):
                vr.error(f"phases.{name} declares {count} streams but records {len(ids)}")
        declared.update(("throughput", run, stream_id) for stream_id in ids)
        first_id += len(ids)
    return declared


def _validate_obt_row_evidence(
    index: int,
    query: dict[str, Any],
    statement: str,
    workload: tuple[str, int, int, int],
    reference: RowCountReference,
    expected_power_seed: Any,
    vr: ValidationResult,
) -> None:
    evidence = query.get("row_count_validation")
    if (
        not isinstance(evidence, dict)
        or evidence.get("status") != "PASSED"
        or evidence.get("check") != "exact"
        or not {"seed", "streams_index"} <= evidence.keys()
    ):
        vr.error(f"queries[{index}] requires exact TPC-DS OBT row-count evidence")
        return
    draw = (evidence["seed"], evidence["streams_index"])
    entry = reference.exact_stream(*draw)
    if entry is None:
        vr.error(f"queries[{index}] names an unknown TPC-DS OBT reference draw {draw}")
        return
    if workload[0] == "power":
        expected_draw = reference.exact_stream(expected_power_seed, None)
    else:
        expected_draw = reference.stream_reference(workload[3])
    if entry is not expected_draw:
        vr.error(f"queries[{index}] TPC-DS OBT draw {draw} does not match executed workload {workload}")
        return
    expected = entry.row_counts[statement]
    counts = (query.get("rows"), evidence.get("expected"), evidence.get("actual"))
    if (
        any(type(count) is not int or count != expected for count in counts)
        or evidence.get("bound") != f"exactly {expected}"
    ):
        vr.error(f"queries[{index}] TPC-DS OBT statement {statement!r} must return {expected} rows for draw {draw}")


def _is_dataframe_obt(data: Mapping[str, Any]) -> bool:
    config = data.get("config")
    return isinstance(config, Mapping) and str(config.get("mode") or "").strip().lower() == "dataframe"


def _obt_exact_reference(data: Mapping[str, Any]) -> RowCountReference | None:
    from benchbox.core.validation.stream_checks import reference_for

    scale = _bundle_scale_factor(dict(data))
    reference = reference_for("tpcds_obt", scale) if scale is not None else None
    if reference is None:
        return None
    benchmark = data.get("benchmark")
    validation = data.get("validation")
    checks = validation.get("stream_checks") if isinstance(validation, Mapping) else None
    receipts = checks.get("references") if isinstance(checks, Mapping) else None
    generations = (
        {r.get("query_generation_hash") for r in receipts if isinstance(r, Mapping)}
        if isinstance(receipts, list)
        else set()
    )
    config = data.get("config")
    seed = config.get("seed") if isinstance(config, Mapping) else None
    if (
        not isinstance(benchmark, Mapping)
        or benchmark.get("data_generation_hash") != reference.data_stamp
        or reference.query_generation_hash not in generations
        or reference.exact_stream(seed, None) is None
    ):
        return None
    return reference


def _validate_obt_workloads(data: dict[str, Any], vr: ValidationResult) -> None:
    if _bundle_benchmark_id(data) != "tpcds_obt":
        return
    if not isinstance(data.get("queries"), list):
        vr.error("TPC-DS OBT requires scored query rows")
        return

    reference = None if _is_dataframe_obt(data) else _obt_exact_reference(data)
    if reference is None:
        summary = data.get("summary")
        if isinstance(summary, dict) and _normalize_status(summary.get("validation")) == PUBLIC_CLEAN_VALIDATION_STATUS:
            vr.error(
                "TPC-DS OBT passed validation must match the shipped row-count reference "
                "(data stamp, query generation and layout)"
            )
        return
    _validate_obt_reference_receipt(data, reference, vr)

    config = data.get("config")
    expected_power_seed = config.get("seed") if isinstance(config, Mapping) else None
    declared = _declared_obt_streams(data, vr)
    workloads: dict[tuple[str, int, int, int], set[str]] = {}
    elapsed: dict[tuple[str, int, int, int], float] = {}
    for index, query in enumerate(data["queries"]):
        if not isinstance(query, dict):
            vr.error(f"queries[{index}] must be a TPC-DS OBT query record")
            continue
        phase = query.get("test_type")
        if not _query_status.is_scored_query_phase(phase):
            vr.error(f"queries[{index}] records unsupported TPC-DS OBT maintenance")
            continue
        run_type = query.get("run_type")
        if run_type != "measurement":
            if run_type != "warmup":
                vr.error(f"queries[{index}] has invalid TPC-DS OBT run_type")
            continue
        run = _coerce_stream_id(query.get("run", 1))
        iteration = _coerce_stream_id(query.get("iter", query.get("iteration")))
        stream = _coerce_stream_id(query.get("stream", query.get("stream_id", 0)))
        if (
            phase not in ("power", "throughput")
            or run not in (1, 2)
            or iteration is None
            or iteration < 1
            or stream is None
            or (phase == "power" and stream not in (0, iteration))
            or (phase == "throughput" and stream < 1)
        ):
            vr.error(f"queries[{index}] has invalid TPC-DS OBT workload coordinates")
            continue
        workload = (phase, run, iteration, 0 if phase == "power" else stream)
        observed = workloads.setdefault(workload, set())
        statement = query.get("id")
        if not isinstance(statement, str) or statement not in _TPCDS_OBT_STATEMENT_IDS:
            vr.error(f"queries[{index}] has unexpected TPC-DS OBT statement {query.get('id')!r}")
            continue
        if query.get("status") not in ("PASS", "SUCCESS", "pass", "success"):
            vr.error(f"queries[{index}] requires a passing TPC-DS OBT measurement")
            continue
        if _has_positive_timing(query):
            elapsed[workload] = elapsed.get(workload, 0.0) + float(query["ms"])
        else:
            vr.error(f"queries[{index}] has nonpositive or nonfinite duration for TPC-DS OBT statement {statement!r}")
        if statement in observed:
            vr.error(f"queries[{index}] duplicates TPC-DS OBT statement {statement!r} in workload {workload}")
        observed.add(statement)
        _validate_obt_row_evidence(index, query, statement, workload, reference, expected_power_seed, vr)

    _validate_obt_coverage(data, declared, workloads, vr)
    _validate_obt_round_elapsed(data, elapsed, vr)


def _validate_obt_round_elapsed(
    data: dict[str, Any], elapsed: dict[tuple[str, int, int, int], float], vr: ValidationResult
) -> None:
    from benchbox.core.results.corpus_score import _positive_ms

    longest: dict[tuple[str, int], float] = {}
    for (phase, run, _iteration, _stream), total in elapsed.items():
        longest[(phase, run)] = max(longest.get((phase, run), 0.0), total)
    for (phase, run), total in sorted(longest.items()):
        name = f"{phase}_test" + ("_2" if run == 2 else "")
        block = _completed_throughput_block(data, name)
        duration = _positive_ms(block) if block is not None else None
        if duration is not None and duration < total:
            vr.error(
                f"TPC-DS OBT phases.{name}.duration_ms {duration:g} is shorter than "
                f"its longest sequential stream of measurements ({total:g} ms)"
            )


def _validate_obt_coverage(
    data: dict[str, Any],
    declared: set[tuple[str, int, int]],
    workloads: dict[tuple[str, int, int, int], set[str]],
    vr: ValidationResult,
) -> None:
    iterations: dict[tuple[str, int, int], set[int]] = {}
    for phase, run, iteration, stream in workloads:
        iterations.setdefault((phase, run, stream), set()).add(iteration)
    for key in iterations.keys() - declared:
        vr.error(f"Undeclared TPC-DS OBT workload {key}")
    run_info = data.get("run")
    count = run_info.get("iterations") if isinstance(run_info, Mapping) else None
    if type(count) is not int or count < 1:
        vr.error("TPC-DS OBT requires the requested measurement count in run.iterations")
    for key in sorted(declared):
        observed_iterations = iterations.get(key)
        if not observed_iterations:
            phase, run, stream = key
            workloads[(phase, run, 1, stream)] = set()
        elif max(observed_iterations) != len(observed_iterations) or count != len(observed_iterations):
            vr.error(f"Incomplete TPC-DS OBT iterations for {key}: {sorted(observed_iterations)}")
    if not workloads:
        vr.error("TPC-DS OBT requires a scored workload")
    for workload, observed in workloads.items():
        missing = _TPCDS_OBT_STATEMENT_IDS - observed
        if missing:
            shown = ", ".join(sorted(missing, key=_canonical_id_sort_key)[:12])
            vr.error(
                f"TPC-DS OBT workload {workload} covers {len(observed)} of "
                f"{len(_TPCDS_OBT_STATEMENT_IDS)} catalog statements (missing: {shown})"
            )


def obt_eligibility_errors(data: Mapping[str, Any], *, allow_retained: bool = False) -> list[str]:
    payload = dict(data)
    if _bundle_benchmark_id(payload) != "tpcds_obt":
        return []
    if allow_retained and (
        _corpus_rule.retained_obt_no_reference(payload) or _corpus_rule.retained_legacy_obt(payload)
    ):
        return []
    vr = ValidationResult("tpcds_obt")
    if _is_dataframe_obt(payload) or _obt_exact_reference(payload) is None:
        _validate_obt_workloads(payload, vr)
        return vr.errors
    _validate_validation_phase_consistency(payload, vr)
    _validate_execution_consistency(payload, vr)
    if not _bundle_passed_validation(payload):
        vr.error("TPC-DS OBT requires passed validation")
    _validate_obt_workloads(payload, vr)
    return vr.errors


def _validate_row_count_validation(index: int, q: dict[str, Any], version: Any, vr: ValidationResult) -> None:
    if "row_count_validation" not in q:
        return

    version_tuple = _schema_version_tuple(version)
    if version_tuple is None or version_tuple < ROW_COUNT_VALIDATION_SCHEMA_VERSION:
        vr.error(f"queries[{index}].row_count_validation requires schema version 2.2 or later")

    evidence = q.get("row_count_validation")
    if not isinstance(evidence, dict):
        vr.error(f"queries[{index}].row_count_validation must be an object")
        return

    unknown = set(evidence) - ROW_COUNT_VALIDATION_FIELDS
    if unknown:
        vr.error(f"queries[{index}].row_count_validation has unknown fields: {sorted(unknown)}")
    missing = ROW_COUNT_VALIDATION_REQUIRED_FIELDS - set(evidence)
    if missing:
        vr.error(f"queries[{index}].row_count_validation missing fields: {sorted(missing)}")

    status = evidence.get("status")
    if not isinstance(status, str) or status not in ROW_COUNT_VALIDATION_STATUSES:
        vr.error(f"queries[{index}].row_count_validation.status is invalid: {status!r}")

    normalized_counts: dict[str, int | None] = {}
    for field in ("expected", "actual"):
        value = evidence.get(field)
        if value is None:
            normalized_counts[field] = None
        elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
            vr.error(f"queries[{index}].row_count_validation.{field} must be a non-negative integer or null")
            normalized_counts[field] = None
        else:
            normalized_counts[field] = value

    rows = q.get("rows")
    if rows is not None and (isinstance(rows, bool) or not isinstance(rows, int) or rows < 0):
        vr.error(f"queries[{index}].rows must be a non-negative integer or null when row-count evidence is present")
        rows = None
    if normalized_counts["actual"] != rows:
        vr.error(f"queries[{index}].row_count_validation.actual must match queries[{index}].rows")
    _validate_stream_check_evidence(index, evidence, version, vr)
    _validate_passed_evidence(index, status, evidence.get("check"), evidence.get("bound"), normalized_counts, vr)
    if status == "UNVALIDATED" and normalized_counts["expected"] is not None:
        vr.error(f"queries[{index}].row_count_validation UNVALIDATED must not carry an expected count")

    for field in ("error", "warning"):
        if field not in evidence:
            continue
        message = evidence[field]
        if not isinstance(message, str):
            vr.error(f"queries[{index}].row_count_validation.{field} must be a string")
        elif len(message) > ROW_COUNT_VALIDATION_MESSAGE_MAX_CHARS:
            vr.error(
                f"queries[{index}].row_count_validation.{field} exceeds "
                f"{ROW_COUNT_VALIDATION_MESSAGE_MAX_CHARS} characters"
            )


def _validate_single_query(index: int, q: Any, version: Any, vr: ValidationResult) -> bool:
    if not isinstance(q, dict):
        vr.error(f"queries[{index}] is not a dict")
        return False

    missing_qk = REQUIRED_QUERY_KEYS - set(q.keys())
    if missing_qk:
        vr.error(f"queries[{index}] missing keys: {sorted(missing_qk)}")
        return False

    _validate_row_count_validation(index, q, version, vr)
    _validate_query_timing_fields(index, q, vr)
    _validate_fetch_mode(f"queries[{index}]", q, FETCH_MODES, vr)

    ms = q.get("ms")
    if ms is None:
        return False
    try:
        ms_f = float(ms)
    except (TypeError, ValueError):
        vr.error(f"queries[{index}] invalid ms value: {ms!r}")
        return False
    if ms_f < 0:
        vr.error(f"queries[{index}] negative duration: {ms_f}")
    elif ms_f > MAX_QUERY_DURATION_MS:
        vr.warn(f"queries[{index}] unusually long: {ms_f:.0f}ms")
    return ms_f > 0


def _validate_queries_section(queries: Any, version: Any, vr: ValidationResult) -> None:
    if not isinstance(queries, list):
        vr.error("'queries' must be a list")
        return
    if len(queries) == 0:
        vr.error("queries array must not be empty for a public result")
        return

    any_nonzero = False
    any_nonzero_measurement = False
    for i, q in enumerate(queries):
        if _validate_single_query(i, q, version, vr):
            any_nonzero = True
            run_type = str(q.get("run_type") or "measurement").strip().lower() if isinstance(q, dict) else ""
            if run_type == "measurement":
                any_nonzero_measurement = True

    unvalidated = [
        str(q.get("id"))
        for q in queries
        if isinstance(q, dict)
        and str(q.get("run_type") or "measurement").strip().lower() == "measurement"
        and isinstance(q.get("row_count_validation"), dict)
        and q["row_count_validation"].get("status") == "UNVALIDATED"
    ]
    if unvalidated:
        shown = ", ".join(unvalidated[:10]) + (", ..." if len(unvalidated) > 10 else "")
        noun = "query" if len(unvalidated) == 1 else "queries"
        vr.warn(
            f"{len(unvalidated)} {noun} unvalidated: no reference answers for this benchmark and scale factor, "
            f"row counts were not checked and are not counted as passed ({shown})"
        )
    if not any_nonzero:
        vr.error("All query timings are 0ms - likely invalid data")
    elif not any_nonzero_measurement:
        vr.error("queries must contain at least one positive measurement timing")


_THROUGHPUT_STREAM_QUERY_BENCHMARKS = frozenset({"tpch", "tpcds"})
_POWER_PHASE_STREAM_ID = 0


def _canonical_id_sort_key(value: str) -> list[int | str]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", value)]


def _coerce_stream_id(raw_id: Any) -> int | None:
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        return raw_id
    if isinstance(raw_id, float) and raw_id.is_integer():
        return int(raw_id)
    if isinstance(raw_id, str) and raw_id.strip().isascii() and raw_id.strip().isdigit():
        return int(raw_id.strip())
    return None


def _completed_throughput_block(data: dict[str, Any], name: str = "throughput_test") -> dict[str, Any] | None:
    phases = data.get("phases")
    if not isinstance(phases, dict):
        return None
    block = phases.get(name)
    if not isinstance(block, dict):
        return None
    if str(block.get("status") or "").upper() != "COMPLETED":
        return None
    return block


def _validated_throughput_stream_ids(
    streams: Any, vr: ValidationResult, first_stream_id: int = 1, phase_name: str = "throughput_test"
) -> list[int] | None:
    if not isinstance(streams, list) or not streams:
        vr.error(f"phases.{phase_name}.status='COMPLETED' requires a non-empty stream_results list")
        return None
    stream_ids: list[int] = []
    for entry in streams:
        raw_id = entry.get("stream_id") if isinstance(entry, dict) else None
        stream_id = _coerce_stream_id(raw_id)
        if stream_id is None:
            vr.error(f"throughput stream_id must be an integer, got {raw_id!r}")
            return None
        if not isinstance(entry, dict) or entry.get("success") is not True:
            vr.error(f"throughput stream {stream_id} did not succeed")
            return None
        stream_ids.append(stream_id)
    expected = list(range(first_stream_id, first_stream_id + len(stream_ids)))
    if sorted(stream_ids) != expected:
        vr.error(f"throughput stream_ids must be contiguous {expected[0]}..{expected[-1]}, got {sorted(stream_ids)}")
        return None
    return stream_ids


def _throughput_measurement_queries(queries: Any) -> list[dict[str, Any]]:
    if not isinstance(queries, list):
        return []
    selected: list[dict[str, Any]] = []
    for query in queries:
        if not isinstance(query, dict) or not _query_status.is_scored_query_phase(query.get("test_type")):
            continue
        if not isinstance(query.get("status"), str):
            continue
        if query["status"].upper() not in _PASS_TIMING_STATUSES:
            continue
        try:
            recorded_ms = float(query.get("ms"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(recorded_ms) or recorded_ms < 0.0:
            continue
        if str(query.get("run_type") or "measurement").strip().lower() != "measurement":
            continue
        if _normalize_coverage_query_id(query.get("id")) is None:
            continue
        selected.append(query)
    return selected


def _grouped_throughput_observations(queries: list[dict[str, Any]], vr: ValidationResult) -> dict[int, set[str]] | None:
    observed_by_stream: dict[int, set[str]] = {}
    for query in queries:
        stream_key = _coerce_stream_id(query.get("stream", query.get("stream_id", 0)))
        if stream_key is None:
            vr.error(f"throughput query stream must be an integer, got {query.get('stream')!r}")
            return None
        if stream_key == _POWER_PHASE_STREAM_ID:
            continue
        normalized_query = _normalize_coverage_query_id(query.get("id"))
        if normalized_query is None:
            continue
        observed_by_stream.setdefault(stream_key, set()).add(normalized_query)
    return observed_by_stream


def _validate_throughput_stream_coverage(
    stream_ids: list[int],
    observed_by_stream: dict[int, set[str]],
    benchmark_id: str,
    vr: ValidationResult,
) -> None:
    canonical = CANONICAL_LOGICAL_QUERY_IDS.get(benchmark_id)
    if not canonical:
        return
    if len(stream_ids) < MIN_THROUGHPUT_STREAMS:
        vr.error(f"throughput requires at least {MIN_THROUGHPUT_STREAMS} streams, got {len(stream_ids)}")
        return
    if benchmark_id == "tpcds":
        observed_by_stream = {key: _fold_tpcds_variant_observations(value) for key, value in observed_by_stream.items()}
    known_ids = set(stream_ids)
    for stream_key in sorted(observed_by_stream):
        if stream_key not in known_ids:
            vr.error(f"throughput query references unknown stream_id {stream_key}")
    for stream_id in sorted(known_ids):
        missing = sorted(
            canonical - observed_by_stream.get(stream_id, set()),
            key=_canonical_id_sort_key,
        )
        if not missing:
            continue
        shown = ", ".join(missing[:12])
        if len(missing) > 12:
            shown += f", … (+{len(missing) - 12} more)"
        vr.error(
            f"throughput stream {stream_id} covers {len(canonical) - len(missing)} of {len(canonical)}"
            f" canonical queries (missing: {shown})"
        )


def _refresh_sets_of_run(power: Any, throughput: Any) -> set[int]:
    sets: set[int] = set()
    first_set = power.get("refresh_first_set") if isinstance(power, dict) else None
    if isinstance(first_set, int) and not isinstance(first_set, bool):
        sets.add(first_set)
    refresh_stream = throughput.get("refresh_stream") if isinstance(throughput, dict) else None
    pairs = refresh_stream.get("pairs") if isinstance(refresh_stream, dict) else None
    for pair in pairs if isinstance(pairs, list) else []:
        update_set = pair.get("update_set") if isinstance(pair, dict) else None
        if isinstance(update_set, int) and not isinstance(update_set, bool):
            sets.add(update_set)
    return sets


def _validate_tpch_second_run(data: dict[str, Any], phases: dict[str, Any], vr: ValidationResult) -> None:
    second_power = phases.get("power_test_2")
    second_throughput = phases.get("throughput_test_2")
    if second_power is None and second_throughput is None:
        benchmark = data.get("benchmark")
        if (
            isinstance(benchmark, dict)
            and benchmark.get("compliance_class") == "official"
            and benchmark.get("power_stream_policy") == POWER_STREAM_POLICY_SPEC_SEQUENCE
        ):
            vr.error(
                "an official spec-sequence TPC-H result must record phases.power_test_2 and phases.throughput_test_2"
            )
        return
    if not isinstance(second_power, dict) or not isinstance(second_throughput, dict):
        vr.error("phases.power_test_2 and phases.throughput_test_2 must be recorded together")
        return
    first_power = phases.get("power_test")
    first_throughput = phases.get("throughput_test")
    if not isinstance(first_power, dict) or not isinstance(first_throughput, dict):
        vr.error("phases.power_test_2 and phases.throughput_test_2 require the first run's phases")
        return
    first_streams = first_throughput.get("stream_results")
    second_streams = second_throughput.get("stream_results")
    if (
        isinstance(first_streams, list)
        and isinstance(second_streams, list)
        and len(first_streams) != len(second_streams)
    ):
        vr.error(f"throughput_test_2 ran {len(second_streams)} streams but throughput_test ran {len(first_streams)}")
    first_sets = _refresh_sets_of_run(first_power, first_throughput)
    second_sets = _refresh_sets_of_run(second_power, second_throughput)
    if first_sets and second_sets and min(second_sets) <= max(first_sets):
        vr.error("power_test_2 and throughput_test_2 must use refresh sets that follow the first run")


def _validate_second_round_phases(data: dict[str, Any], vr: ValidationResult) -> None:
    phases = data.get("phases")
    if not isinstance(phases, dict):
        return
    if _bundle_benchmark_id(data) == "tpcds_obt" and not _is_dataframe_obt(data) and _obt_exact_reference(data):
        return
    if _bundle_benchmark_id(data) == "tpch":
        _validate_tpch_second_run(data, phases, vr)
        return
    second_throughput = phases.get("throughput_test_2")
    second_maintenance = phases.get("maintenance_test_2")
    if second_throughput is None and second_maintenance is None:
        return
    if not isinstance(second_throughput, dict) or not isinstance(second_maintenance, dict):
        vr.error("phases.throughput_test_2 and phases.maintenance_test_2 must be recorded together")
        return
    first_throughput = phases.get("throughput_test")
    first_streams = (first_throughput or {}).get("stream_results") if isinstance(first_throughput, dict) else None
    second_streams = second_throughput.get("stream_results")
    if (
        isinstance(first_streams, list)
        and isinstance(second_streams, list)
        and len(first_streams) != len(second_streams)
    ):
        vr.error(f"throughput_test_2 ran {len(second_streams)} streams but throughput_test ran {len(first_streams)}")
    first_maintenance = phases.get("maintenance_test")
    if not isinstance(first_maintenance, dict):
        vr.error("phases.maintenance_test_2 requires phases.maintenance_test")
        return

    def refresh_sets(block: dict[str, Any]) -> set[int]:
        return {
            op["refresh_set"]
            for op in block.get("operations") or []
            if isinstance(op, dict) and isinstance(op.get("refresh_set"), int)
        }

    first_sets, second_sets = refresh_sets(first_maintenance), refresh_sets(second_maintenance)
    if first_sets and second_sets and min(second_sets) <= max(first_sets):
        vr.error("maintenance_test_2 must use refresh sets that follow maintenance_test")


def _validate_throughput_stream_completeness(data: dict[str, Any], vr: ValidationResult) -> None:
    _validate_second_round_phases(data, vr)
    block = _completed_throughput_block(data)
    second = _completed_throughput_block(data, "throughput_test_2")
    if block is None and second is None:
        return
    stream_ids: list[int] = []
    rounds: list[tuple[str, list[int]]] = []
    first_id = 1
    for name, candidate in (("throughput_test", block), ("throughput_test_2", second)):
        if candidate is None:
            continue
        ids = _validated_throughput_stream_ids(candidate.get("stream_results"), vr, first_id, name)
        if ids is None:
            return
        rounds.append((name, ids))
        stream_ids.extend(ids)
        first_id += len(ids)
    normalized_benchmark = _bundle_benchmark_id(data)
    if normalized_benchmark not in _THROUGHPUT_STREAM_QUERY_BENCHMARKS:
        return
    observed_by_stream = _grouped_throughput_observations(_throughput_measurement_queries(data.get("queries")), vr)
    if observed_by_stream is None:
        return
    for _name, ids in rounds:
        _validate_throughput_stream_coverage(
            ids, {key: value for key, value in observed_by_stream.items() if key in set(ids)}, normalized_benchmark, vr
        )
    known = set(stream_ids)
    for stream_key in sorted(observed_by_stream):
        if stream_key not in known:
            vr.error(f"throughput query references unknown stream_id {stream_key}")


def throughput_stream_defects(data: dict[str, Any]) -> list[str]:
    vr = ValidationResult("<in-memory>")
    _validate_throughput_stream_completeness(data, vr)
    return vr.errors


COMBINED_THROUGHPUT_NOT_CLEAN = "combined_throughput_not_clean"
COMBINED_REFRESH_NOT_CLEAN = "combined_refresh_not_clean"
_COMBINED_THROUGHPUT_PHASES = {"tpch": ("throughput_test",), "tpcds": ("throughput_test", "throughput_test_2")}
_TPCH_RUN_PHASES = (("power_test", "throughput_test"), ("power_test_2", "throughput_test_2"))


def _tpch_second_run_recorded(phases: dict[str, Any]) -> bool:
    return any(name in phases for name in _TPCH_RUN_PHASES[1])


def _configured_streams(data: dict[str, Any]) -> int | None:
    for section_name in ("run", "config"):
        section = data.get(section_name)
        streams = section.get("streams") if isinstance(section, dict) else None
        if isinstance(streams, int) and not isinstance(streams, bool):
            return streams
    return None


def _combined_throughput_block_clean(block: Any, configured: int | None) -> bool:
    if not isinstance(block, dict) or str(block.get("status") or "").upper() != "COMPLETED":
        return False
    streams = block.get("stream_results")
    if not isinstance(streams, list) or not streams:
        return False
    if configured is not None and len(streams) != configured:
        return False
    if not all(isinstance(stream, dict) and stream.get("success") is True for stream in streams):
        return False
    return not block.get("errors") and not block.get("outstanding_work")


def _tpch_run_refresh_clean(phases: dict[str, Any], power_name: str, throughput_name: str) -> bool:
    power = phases.get(power_name)
    functions = power.get("refresh_functions") if isinstance(power, dict) else None
    if (
        not isinstance(functions, list)
        or len(functions) != 2
        or not all(isinstance(function, dict) and function.get("status") == "SUCCESS" for function in functions)
    ):
        return False
    throughput = phases.get(throughput_name)
    refresh_stream = throughput.get("refresh_stream") if isinstance(throughput, dict) else None
    if not isinstance(refresh_stream, dict) or refresh_stream.get("status") != "COMPLETED":
        return False
    pairs = refresh_stream.get("pairs")
    return (
        isinstance(pairs, list)
        and bool(pairs)
        and all(isinstance(pair, dict) and pair.get("status") == "SUCCESS" for pair in pairs)
    )


def _tpch_refresh_clean(phases: dict[str, Any]) -> bool:
    runs = _TPCH_RUN_PHASES if _tpch_second_run_recorded(phases) else _TPCH_RUN_PHASES[:1]
    return all(_tpch_run_refresh_clean(phases, power_name, throughput_name) for power_name, throughput_name in runs)


def _tpcds_maintenance_clean(phases: dict[str, Any]) -> bool:
    for name in ("maintenance_test", "maintenance_test_2"):
        block = phases.get(name)
        if not isinstance(block, dict) or str(block.get("status") or "").upper() != "COMPLETED":
            return False
        operations = block.get("operations")
        if not isinstance(operations, list) or not operations:
            return False
        if not all(isinstance(op, dict) and str(op.get("status") or "").upper() == "SUCCESS" for op in operations):
            return False
    return True


def combined_evidence_defects(data: dict[str, Any]) -> list[str]:
    benchmark_id = _bundle_benchmark_id(data)
    phase_names = _COMBINED_THROUGHPUT_PHASES.get(benchmark_id or "")
    if phase_names is None:
        return []
    phases = data.get("phases")
    if not isinstance(phases, dict):
        phases = {}
    configured = _configured_streams(data)
    defects: list[str] = []
    if benchmark_id == "tpch" and _tpch_second_run_recorded(phases):
        phase_names = _TPCH_RUN_PHASES[0][1:] + _TPCH_RUN_PHASES[1][1:]
    if not all(_combined_throughput_block_clean(phases.get(name), configured) for name in phase_names) or (
        throughput_stream_defects(data)
    ):
        defects.append(COMBINED_THROUGHPUT_NOT_CLEAN)
    refresh_clean = _tpch_refresh_clean(phases) if benchmark_id == "tpch" else _tpcds_maintenance_clean(phases)
    if not refresh_clean:
        defects.append(COMBINED_REFRESH_NOT_CLEAN)
    return defects


def _manifest_sidecar_payload(bundle_path: str | Path) -> dict[str, Any]:
    try:
        candidate = Path(bundle_path)
    except (TypeError, ValueError):
        return {}
    if candidate.suffix != ".json" or _is_submission_manifest_path(candidate):
        return {}
    sidecar = candidate.with_name(f"{candidate.stem}{SUBMISSION_MANIFEST_SUFFIX}")
    if not sidecar.is_file():
        return {}
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _manifest_known_defects(bundle_path: str | Path) -> set[str]:
    defects = _manifest_sidecar_payload(bundle_path).get("known_defects")
    if not isinstance(defects, list):
        return set()
    return {item for item in defects if isinstance(item, str)}


def known_defect_reason(payload: dict[str, Any]) -> str | None:
    defects = payload.get("known_defects")
    if not isinstance(defects, list) or not any(isinstance(item, str) and item for item in defects):
        return None
    recorded = payload.get("known_defect_reason")
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip()
    reasons = [KNOWN_DEFECT_REASONS[item] for item in defects if isinstance(item, str) and item in KNOWN_DEFECT_REASONS]
    return " ".join(dict.fromkeys(reasons)) or None


def manifest_known_defect_reason(bundle_path: str | Path) -> str | None:
    return known_defect_reason(_manifest_sidecar_payload(bundle_path))


CPU_ATTESTATION_KEYS = frozenset({"cpu_model", "cpu_vendor", "cpu_identity_provenance", "attested_by", "note"})
CPU_ATTESTATION_NOTE_MAX_LEN = 500


def cpu_attestation(payload: dict[str, Any]) -> dict[str, str] | None:
    recorded = payload.get("cpu_attestation")
    if not isinstance(recorded, dict):
        return None
    model = recorded.get("cpu_model")
    if not isinstance(model, str) or not model.strip() or recorded.get("cpu_identity_provenance") != "user_attested":
        return None
    if recorded.get("attested_by") != "maintainer" or payload.get("result_source") != "internal":
        return None
    return {key: value.strip() for key, value in recorded.items() if isinstance(value, str) and value.strip()}


def manifest_cpu_attestation(bundle_path: str | Path) -> dict[str, str] | None:
    return cpu_attestation(_manifest_sidecar_payload(bundle_path))


def _validate_manifest_cpu_attestation(manifest: dict[str, Any], primary_path: Path, vr: ValidationResult) -> None:
    recorded = manifest.get("cpu_attestation")
    if recorded is None:
        return
    if not isinstance(recorded, dict) or set(recorded) - CPU_ATTESTATION_KEYS:
        vr.error(f"Manifest cpu_attestation must be an object with keys from {sorted(CPU_ATTESTATION_KEYS)}")
        return
    if recorded.get("attested_by") != "maintainer" or manifest.get("result_source") != "internal":
        vr.error("Manifest cpu_attestation is accepted only from the maintainer on an internal result_source")
        return
    if cpu_attestation(manifest) is None:
        vr.error("Manifest cpu_attestation needs a non-empty cpu_model and cpu_identity_provenance 'user_attested'")
        return
    note = recorded.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > CPU_ATTESTATION_NOTE_MAX_LEN):
        vr.error(f"Manifest cpu_attestation note must be a string of at most {CPU_ATTESTATION_NOTE_MAX_LEN} characters")
    try:
        bundle = json.loads(primary_path.read_text(encoding="utf-8")) if primary_path.is_file() else {}
    except (OSError, ValueError):
        return
    environment = bundle.get("environment") if isinstance(bundle, dict) else None
    environment = environment if isinstance(environment, dict) else {}
    client_host = environment.get("client_host") if isinstance(environment.get("client_host"), dict) else {}
    for block in (environment, client_host):
        bundle_model = block.get("cpu_model")
        if isinstance(bundle_model, str) and bundle_model.strip():
            vr.error("Manifest cpu_attestation is only valid for a bundle that records no cpu_model")
            break


def _validate_tpchavoc_variant_row_counts(
    data: dict[str, Any],
    vr: ValidationResult,
    *,
    allow_partial_validation: bool = False,
) -> None:
    if _bundle_benchmark_id(data) != "tpchavoc":
        return
    queries = data.get("queries")
    if not isinstance(queries, list):
        return

    by_base: dict[str, dict[str, set[int]]] = {}
    for query in queries:
        if not isinstance(query, dict) or not _query_status.is_scored_query_phase(query.get("test_type")):
            continue
        if str(query.get("run_type") or "measurement").strip().lower() != "measurement":
            continue
        status = query.get("status")
        if not isinstance(status, str) or status.upper() not in _PASS_TIMING_STATUSES:
            continue
        normalized_qid = _normalize_coverage_query_id(query.get("id"))
        if normalized_qid not in TPCHAVOC_CANONICAL_VARIANTS:
            continue
        rows = query.get("rows")
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
            vr.error(
                f"tpchavoc query {normalized_qid} has successful status {status!r} but missing or invalid rows: {rows!r}"
            )
            continue
        base_id = normalized_qid.split("_v")[0]
        by_base.setdefault(base_id, {}).setdefault(normalized_qid, set()).add(rows)

    exempted = allow_partial_validation and "defective-tpchavoc-variant-divergence" in _manifest_known_defects(vr.path)
    for base_id in sorted(by_base, key=int):
        variant_rows = by_base[base_id]
        distinct_counts = {count for counts in variant_rows.values() for count in counts}
        if len(distinct_counts) <= 1:
            continue
        summary_parts = [
            f"{vid}={next(iter(counts)) if len(counts) == 1 else sorted(counts)}"
            for vid, counts in sorted(variant_rows.items(), key=lambda item: int(item[0].split("_v")[1]))
        ]
        msg = f"tpchavoc query {base_id} variants report inconsistent row counts ({', '.join(summary_parts)})"
        if exempted:
            vr.warn(msg)
        else:
            vr.error(msg)


def _validate_execution_consistency(
    data: dict[str, Any], vr: ValidationResult, *, allow_partial_validation: bool = False
) -> None:
    summary = data.get("summary")
    if not isinstance(summary, dict):
        return
    status = _normalize_status(summary.get("validation"))
    no_reference = status == PUBLIC_NO_REFERENCE_VALIDATION_STATUS
    documented = status == "partial" and documented_exclusions_cover_failures(data)
    if status != PUBLIC_CLEAN_VALIDATION_STATUS and not documented and not no_reference:
        return
    claim = (
        f"summary.validation={PUBLIC_NO_REFERENCE_VALIDATION_STATUS!r}"
        if no_reference
        else "summary.validation='passed'"
    )
    queries = data.get("queries")
    failed = 0 if documented else bundle_failed_query_count(data)
    retained = no_reference and allow_partial_validation and _corpus_rule.retained_obt_no_reference(data)
    reference_exists = _corpus_rule.row_count_reference_exists(
        _bundle_benchmark_id(data), _bundle_scale_factor(data), dataframe=_is_dataframe_obt(data)
    )
    rolled, reason = _query_status.row_evidence_roll_up(
        queries,
        reference_exists=reference_exists and not retained,
        failed_queries=failed,
        validation=data.get("validation"),
    )
    recorded = _query_status.NO_REFERENCE_VALIDATION_STATUS if no_reference else _query_status.PASSED_VALIDATION_STATUS
    carries_evidence = isinstance(queries, list) and any(
        isinstance(q, dict) and isinstance(q.get("row_count_validation"), dict) for q in queries
    )
    unevidenced_exempt = (
        not carries_evidence
        and (
            (recorded == _query_status.PASSED_VALIDATION_STATUS and (allow_partial_validation or documented))
            or _bundle_benchmark_id(data) == TPCDI_BENCHMARK_ID
        )
        and rolled in {_query_status.NO_REFERENCE_VALIDATION_STATUS, _query_status.NOT_VALIDATED_VALIDATION_STATUS}
    )
    if rolled != recorded and not unevidenced_exempt:
        vr.error(f"{claim} contradicts the recorded row-count evidence: {reason}")
    _validate_throughput_stream_completeness(data, vr)


def _validate_validation_phase_consistency(data: dict[str, Any], vr: ValidationResult) -> None:
    if problem := _corpus_rule.validation_phase_problem(data):
        vr.error(problem)


def _validate_bundle(
    data: dict,
    vr: ValidationResult,
    *,
    allow_partial_validation: bool = False,
    release_gate_runtime_envelopes: bool = False,
    internal_source: bool = False,
    manifest_present: bool = False,
) -> None:
    _capture_metadata(data, vr)

    try:
        version = result_schema_version_value(data)
    except ValueError as exc:
        vr.error(str(exc))
        return
    missing_top = set(REQUIRED_TOP_KEYS) - set(data.keys())
    if version is not None:
        missing_top.discard("result_schema_version")
    else:
        missing_top.add("result_schema_version")

    if missing_top:
        vr.error(f"Missing required top-level keys: {sorted(missing_top)}")
        return

    _validate_version(version, vr)
    _validate_run_section(data.get("run", {}), vr)
    _validate_benchmark_section(data.get("benchmark", {}), vr)
    _validate_tpcdi_evidence(data, vr)
    _validate_compliance_section(
        data,
        vr,
        allow_partial_validation=allow_partial_validation,
        internal_source=internal_source,
    )
    _validate_platform_section(data.get("platform", {}), vr)
    _validate_cache_control_section(
        data.get("platform", {}),
        vr,
        allow_partial_validation=allow_partial_validation,
    )
    if not allow_partial_validation:
        _validate_measured_cache_hits(data, vr)
        _validate_redshift_query_ids(data, vr)
        _validate_redshift_external_scans(data, vr)
    _validate_summary_section(
        data.get("summary", {}),
        vr,
        allow_partial_validation=allow_partial_validation,
        data=data,
        internal_source=internal_source,
    )
    _validate_translation_section(data, vr)
    _validate_environment_client_link(data, vr)
    _validate_environment_execution_class(data, vr)
    _validate_tables_block(data, vr)
    _validate_required_tables(data, vr)
    _validate_platform_config_clustering(data, vr)
    _warn_pre_cutoff_clustering_claim(data, vr)
    _validate_public_cost_section(data, vr)
    _validate_queries_section(data.get("queries", []), version, vr)
    _validate_timing_field_versions(data, version, vr)
    _validate_net_estimate_status(data, vr)
    _validate_required_timing_fields(data, version, vr)
    _validate_capture_and_vendor_fields(data, version, vr, manifest_present=manifest_present)
    _validate_stream_checks_section(data, version, vr)
    if not (
        allow_partial_validation
        and (_corpus_rule.retained_obt_no_reference(data) or _corpus_rule.retained_legacy_obt(data))
    ):
        _validate_obt_workloads(data, vr)
    _warn_empty_result_rows(data, vr)
    _warn_timing_plateau(data, vr)
    _warn_small_scale_floor(data, vr)
    _validate_query_coverage(
        data,
        vr,
        allow_partial_validation=allow_partial_validation,
        release_gate_runtime_envelopes=release_gate_runtime_envelopes,
    )
    _validate_execution_consistency(data, vr, allow_partial_validation=allow_partial_validation)
    _validate_tpchavoc_variant_row_counts(data, vr, allow_partial_validation=allow_partial_validation)
    for message in override_artifact_errors(vr.path):
        vr.error(message)
    _validate_validation_phase_consistency(data, vr)


def _hash_file(file_path: Path) -> str:
    return _hash_bytes(file_path.read_bytes())


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_safe_bundle_filename(name: str) -> bool:
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    parts = Path(name).parts
    if Path(name).is_absolute() or ".." in parts or len(parts) != 1:
        return False
    return True


def _find_manifest_path(bundle_path: Path) -> Path | None:
    per_bundle_manifest = bundle_path.parent / f"{bundle_path.stem}{SUBMISSION_MANIFEST_SUFFIX}"
    legacy_manifest = bundle_path.parent / SUBMISSION_MANIFEST_FILENAME
    if per_bundle_manifest.exists():
        return per_bundle_manifest
    if legacy_manifest.exists():
        return legacy_manifest
    return None


def verify_source_hashes(manifest: dict[str, Any], primary_hash: str | None, companion_hashes: dict[str, str]) -> None:
    if "bundle_hash" in manifest and (primary_hash is None or manifest["bundle_hash"] != primary_hash):
        raise ValueError("source bundle hash mismatch")
    recorded = manifest.get("companion_hashes", {})
    if not isinstance(recorded, dict):
        raise ValueError("expected a companion hash map in the submission manifest")
    for name, expected in recorded.items():
        if name not in companion_hashes or companion_hashes[name] != expected:
            raise ValueError("source companion hash mismatch")


def _manifest_covers_bundle(bundle_path: Path) -> bool:
    manifest_path = _find_manifest_path(bundle_path)
    if manifest_path is None:
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("bundle_file") == bundle_path.name


def _manifest_declares_internal_source(bundle_path: Path) -> bool:
    manifest_path = _find_manifest_path(bundle_path)
    if manifest_path is None:
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False
    return manifest.get("result_source") == "internal" and manifest.get("bundle_file") == bundle_path.name


def _validate_manifest_hash(manifest_path: Path, bundle_dir: Path, vr: ValidationResult) -> None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        vr.error(f"Cannot parse submission manifest JSON: {exc}")
        return
    except OSError as exc:
        vr.error(f"Cannot read submission manifest file: {exc}")
        return

    bundle_file = manifest.get("bundle_file")
    expected_hash = manifest.get("bundle_hash")
    missing_fields: list[str] = []
    if not isinstance(bundle_file, str) or not bundle_file:
        missing_fields.append("bundle_file")
    if not isinstance(expected_hash, str) or not expected_hash:
        missing_fields.append("bundle_hash")
    if missing_fields:
        for field in missing_fields:
            vr.error(f"Submission manifest has no {field} field")
        return

    if not _is_safe_bundle_filename(bundle_file):
        vr.error(f"Unsafe bundle_file in manifest: {bundle_file!r} (must be a plain filename)")
        return

    primary_path = bundle_dir / bundle_file
    if primary_path.is_symlink():
        vr.error(f"Bundle file is a symlink, not a regular file: {bundle_file} (symlinks not allowed)")
        return
    if not primary_path.is_file():
        vr.error(f"Bundle file declared in manifest not found in PR: {bundle_file}")
        return

    _validate_manifest_provenance(manifest, primary_path, vr)

    actual_hash = _hash_file(primary_path)
    if actual_hash != expected_hash:
        vr.error(
            f"Bundle hash mismatch for {bundle_file}: manifest says "
            f"{expected_hash[:16]}..., computed {actual_hash[:16]}..."
        )

    companion_hashes = manifest.get("companion_hashes") or {}
    if not isinstance(companion_hashes, dict):
        vr.error("companion_hashes field must be an object (filename -> hash)")
        return

    for comp_name, comp_expected in companion_hashes.items():
        _validate_manifest_companion(comp_name, comp_expected, bundle_dir, vr)


def changed_companion_rejections(changed_paths: list[str]) -> list[str]:
    bound_suffixes = (".plans.json", ".tuning.json", ".applied.json")
    rejections: list[str] = []
    for changed in changed_paths:
        suffixes = (*COMPANION_SUFFIXES, SUBMISSION_MANIFEST_SUFFIX)
        suffix = next((suffix for suffix in suffixes if changed.endswith(suffix)), None)
        if suffix is None:
            continue
        path = Path(changed)
        owner = path.with_name(f"{path.name[: -len(suffix)]}.json")
        if not owner.is_file():
            continue
        manifest_path = _find_manifest_path(owner)
        result = ValidationResult(str(owner))
        if manifest_path is not None:
            _validate_manifest_hash(manifest_path, owner.parent, result)
        if not result.errors:
            manifest = {} if manifest_path is None else json.loads(manifest_path.read_text(encoding="utf-8"))
            recorded = manifest.get("companion_hashes") or {}
            for bound in bound_suffixes:
                companion = owner.with_name(f"{owner.stem}{bound}")
                if suffix in (bound, SUBMISSION_MANIFEST_SUFFIX) and companion.is_file():
                    if companion.name not in recorded:
                        result.error(f"no manifest records the hash of {companion.name}")
        rejections.extend(f"{changed}: {error}" for error in result.errors)
    return rejections


def _validate_manifest_companion(
    comp_name: object,
    comp_expected: object,
    bundle_dir: Path,
    vr: ValidationResult,
) -> None:
    if not isinstance(comp_name, str) or not _is_safe_bundle_filename(comp_name):
        vr.error(f"Unsafe companion filename in manifest: {comp_name!r} (must be a plain filename)")
        return
    comp_path = bundle_dir / comp_name
    if comp_path.is_symlink():
        vr.error(f"Companion file is a symlink, not a regular file: {comp_name} (symlinks not allowed)")
        return
    if not comp_path.is_file():
        vr.error(f"Companion file declared in manifest not found in PR: {comp_name}")
        return
    if not isinstance(comp_expected, str) or not comp_expected:
        vr.error(f"Empty companion hash for {comp_name}")
        return
    if not _validate_applied_companion_limits(comp_path, vr):
        return
    comp_actual = _hash_file(comp_path)
    if comp_actual != comp_expected:
        vr.error(
            f"Companion hash mismatch for {comp_name}: manifest says "
            f"{comp_expected[:16]}..., computed {comp_actual[:16]}..."
        )


def _validate_applied_companion_limits(companion: Path, vr: ValidationResult) -> bool:
    comp_lower = companion.name.lower()
    if not (comp_lower.endswith(".applied.json") or comp_lower.endswith(".tuning.json")):
        return True
    try:
        size = companion.stat().st_size
    except OSError as exc:
        vr.error(f"Cannot inspect applied companion {companion.name}: {exc}")
        return False
    if size > APPLIED_COMPANION_MAX_BYTES:
        vr.error(
            f"Applied companion {companion.name} exceeds the {APPLIED_COMPANION_MAX_BYTES}-byte limit ({size} bytes)"
        )
        return False
    try:
        payload = json.loads(companion.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        vr.error(f"Diagnostic companion {companion.name} is unreadable: {exc}")
        return False
    if not isinstance(payload, dict):
        vr.error(f"Diagnostic companion {companion.name} must contain a JSON object")
        return False
    oversized = _oversized_applied_ledger_arrays(payload)
    for label, count in oversized:
        vr.error(
            f"Applied receipt {companion.name} exceeds the {APPLIED_RECEIPT_MAX_ENTRIES}-entry limit "
            f"at {label} ({count} entries)"
        )
    unanonymized = unanonymized_tuning_findings(payload)
    for finding in unanonymized:
        vr.error(f"Public privacy contract rejects unanonymized tuning diagnostics in {companion.name}: {finding}")
    return not oversized and not unanonymized


def _oversized_applied_ledger_arrays(applied: dict) -> list[tuple[str, int]]:
    receipt = applied.get("receipt") if isinstance(applied.get("receipt"), dict) else {}
    drift = applied.get("drift_check") if isinstance(applied.get("drift_check"), dict) else {}
    candidates = (
        ("statements", applied.get("statements")),
        ("dropped", applied.get("dropped")),
        ("satisfied", applied.get("satisfied")),
        ("receipt.entries", receipt.get("entries")),
        ("receipt.observed", receipt.get("observed")),
        ("receipt.dropped", receipt.get("dropped")),
        ("drift_check.errors", drift.get("errors")),
        ("drift_check.warnings", drift.get("warnings")),
        ("drift_check.configuration_mismatches", drift.get("configuration_mismatches")),
        ("drift_check.missing_tables", drift.get("missing_tables")),
        ("drift_check.extra_tables", drift.get("extra_tables")),
    )
    return [
        (label, len(value))
        for label, value in candidates
        if isinstance(value, list) and len(value) > APPLIED_RECEIPT_MAX_ENTRIES
    ]


_UNANONYMIZED_STATEMENT_KEYS = ("statement", "error", "table")
_UNANONYMIZED_RECEIPT_ENTRY_KEYS = (
    "statement",
    "reason",
    "error",
    "diff",
    "detail",
    "evidence",
    "table",
    "name",
    "expected_columns",
    "observed_columns",
)
_UNANONYMIZED_OBSERVED_KEYS = ("table", "name", "columns", "evidence")
_UNANONYMIZED_DRIFT_KEYS = (
    "errors",
    "warnings",
    "configuration_mismatches",
    "missing_tables",
    "extra_tables",
)


def _applied_payload_for_privacy_scan(data: Any) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(data, dict):
        return None, "applied"
    platform = data.get("platform")
    tuning = platform.get("tuning") if isinstance(platform, dict) else None
    candidate = tuning.get("applied") if isinstance(tuning, dict) else None
    if isinstance(candidate, dict):
        return candidate, "platform.tuning.applied"
    if "platform" not in data and (isinstance(data.get("receipt"), dict) or isinstance(data.get("statements"), list)):
        return data, "applied"
    return None, "applied"


def _unanonymized_key_findings(entries: Any, keys: tuple[str, ...], where: str) -> list[str]:
    findings: list[str] = []
    if not isinstance(entries, list):
        return findings
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        for key in keys:
            if key in entry:
                findings.append(f"{where}[{index}] exposes unanonymized tuning {key}")
    return findings


def _unanonymized_intent_findings(items: Any, where: str) -> list[str]:
    if not isinstance(items, list):
        return []
    return [
        f"{where}[{index}] exposes unanonymized tuning intent detail"
        for index, item in enumerate(items)
        if isinstance(item, dict) and ("intent" in item or "reason" in item)
    ]


def _unanonymized_receipt_findings(receipt: Any, prefix: str) -> list[str]:
    if not isinstance(receipt, dict):
        return []
    findings: list[str] = []
    if "error" in receipt:
        findings.append(f"{prefix}.receipt exposes an unanonymized tuning error")
    findings.extend(
        _unanonymized_key_findings(
            receipt.get("entries"), _UNANONYMIZED_RECEIPT_ENTRY_KEYS, f"{prefix}.receipt.entries"
        )
    )
    findings.extend(
        _unanonymized_key_findings(receipt.get("observed"), _UNANONYMIZED_OBSERVED_KEYS, f"{prefix}.receipt.observed")
    )
    findings.extend(_unanonymized_intent_findings(receipt.get("dropped"), f"{prefix}.receipt.dropped"))
    return findings


def unanonymized_tuning_findings(data: Any) -> list[str]:
    applied, prefix = _applied_payload_for_privacy_scan(data)
    if applied is None:
        return []
    findings = _unanonymized_key_findings(
        applied.get("statements"), _UNANONYMIZED_STATEMENT_KEYS, f"{prefix}.statements"
    )
    for section in ("dropped", "satisfied"):
        findings.extend(_unanonymized_intent_findings(applied.get(section), f"{prefix}.{section}"))
    findings.extend(_unanonymized_receipt_findings(applied.get("receipt"), prefix))
    drift = applied.get("drift_check")
    if isinstance(drift, dict):
        for key in _UNANONYMIZED_DRIFT_KEYS:
            if key in drift:
                findings.append(f"{prefix}.drift_check exposes unanonymized tuning {key}")
    return findings


_PLAN_DIAGNOSTIC_KEYS = frozenset(
    {"error", "errors", "error_message", "message", "diagnostic", "diagnostics", "exception", "traceback", "stderr"}
)


def _private_capture_field(name: str, value: Any) -> bool:
    if name == "raw_explain_output":
        return value is not None
    if name == "plan_capture_error":
        return value not in (None, "", PUBLIC_PLAN_ERROR)
    if name == "plan_capture_reason":
        return value != public_plan_reason(value)
    return False


def _has_private_plan_diagnostics(
    value: Any, *, envelope: bool = False, primary_row: bool = False, legacy_plan: Any = None
) -> bool:
    if isinstance(value, list):
        return any(_has_private_plan_diagnostics(item, primary_row=primary_row) for item in value)
    if not isinstance(value, dict):
        return False
    for key, field in value.items():
        if envelope and key in ("errors", "queries", "plans"):
            continue
        name = key.casefold()
        if _private_capture_field(name, field):
            return True
        if field is not None:
            if name in {"query_plan", "query_plan_raw"} or (primary_row and name in {"plan", "plans"}):
                return True
            if name in {"plan_text", "plan_data"} and (value is not legacy_plan or key != name):
                return True
        if not primary_row and name in _PLAN_DIAGNOSTIC_KEYS and field:
            return True
        if isinstance(field, (dict, list)) and _has_private_plan_diagnostics(
            field, primary_row=primary_row, legacy_plan=legacy_plan
        ):
            return True
    return False


def _unanonymized_operator_metadata_findings(node: Any, where: str) -> list[str]:
    if node is None:
        return []
    if not isinstance(node, dict):
        return [f"{where} contains an invalid logical operator object"]
    findings: list[str] = []
    physical = node.get("physical_operator")
    if physical is not None and not isinstance(physical, dict):
        findings.append(f"{where} contains an invalid physical operator object")
    elif isinstance(physical, dict):
        if physical.get("platform_metadata"):
            findings.append(f"{where} exposes unanonymized operator platform_metadata")
    children = node.get("children")
    if children is not None and not isinstance(children, list):
        findings.append(f"{where} contains invalid operator children")
    elif isinstance(children, list):
        for child in children:
            findings.extend(_unanonymized_operator_metadata_findings(child, where))
    return findings


PUBLIC_PLAN_ERROR = "Plan capture failed; details withheld."
_PLAN_FAILURE_REASONS = frozenset(
    {
        "not_supported",
        "unsupported",
        "not_selected",
        "not_captured",
        "explain_failed",
        "timeout",
        "parser_unavailable",
        "parse_error",
        "serialization_error",
        "raw_plan_withheld",
        "private_path_withheld",
        "credential_withheld",
    }
)


def public_plan_reason(value: Any) -> str | None:
    return value if isinstance(value, str) and value in _PLAN_FAILURE_REASONS else None


def _public_plan_query_id(value: Any) -> bool:
    if type(value) is int:
        return True
    if not isinstance(value, str) or not re.fullmatch(r"[\w.:-]+", value):
        return False
    return not any(re.search(pattern, value, re.IGNORECASE) for pattern in DEFAULT_PII_PATTERNS)


def _public_plan_error(record: dict[str, Any], query_ids: set[str]) -> dict[str, Any]:
    public: dict[str, Any] = {"error": PUBLIC_PLAN_ERROR}
    query_id = record.get("query_id")
    if _plan_identity(query_id) in query_ids:
        public["query_id"] = query_id
    if reason := public_plan_reason(record.get("reason")):
        public["reason"] = reason
    for key in ("stream_id", "iteration", "run"):
        value = record.get(key)
        if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()):
            public[key] = value
    if record.get("test_type") in ("power", "throughput", "maintenance"):
        public["test_type"] = record["test_type"]
    if record.get("run_type") in ("warmup", "measurement", "metadata", "summary"):
        public["run_type"] = record["run_type"]
    return public


def _plan_identity(value: Any) -> str | None:
    if not _public_plan_query_id(value):
        return None
    text = str(value)
    if "." in text and text.rpartition(".")[2].isalpha() and not text.lower().endswith(".sql"):
        return text
    normalized = _normalize_coverage_query_id(text)
    variant = re.fullmatch(r"(\d+)v(\d+)", normalized or "")
    if variant:
        return f"{variant[1]}_v{variant[2]}"
    return normalized


def _plan_query_ids(primary: dict[str, Any] | None) -> set[str]:
    query_ids: set[str] = set()
    if primary:
        for row in primary.get("queries") or ():
            if not isinstance(row, dict):
                continue
            value = row.get("id")
            if value is None or value == "":
                value = row.get("query_id")
            if query_id := _plan_identity(value):
                query_ids.add(query_id)
    return query_ids


def public_plan_errors(errors: Any, *, primary: dict[str, Any] | None = None) -> Any:
    if isinstance(errors, str):
        return PUBLIC_PLAN_ERROR
    if not errors or not isinstance(errors, (dict, list)):
        return errors
    query_ids = _plan_query_ids(primary)
    if isinstance(errors, list):
        return [_public_plan_error(item, query_ids) if isinstance(item, dict) else PUBLIC_PLAN_ERROR for item in errors]
    verified = {key for key in errors if _plan_identity(key) in query_ids}
    if errors.keys() == verified:
        return dict.fromkeys(errors, PUBLIC_PLAN_ERROR)
    return [
        {"query_id": key, "error": PUBLIC_PLAN_ERROR} if key in verified else {"error": PUBLIC_PLAN_ERROR}
        for key in errors
    ]


def _plan_diagnostic_findings(payload: dict[str, Any], prefix: str, primary: dict[str, Any] | None) -> list[str]:
    queries = payload.get("queries")
    if payload is primary:
        if queries is not None and not isinstance(queries, list):
            return [f"{prefix}primary queries must be a list"]
        if _has_private_plan_diagnostics(queries, primary_row=True):
            return [f"{prefix}queries contains private plan capture diagnostics"]
    else:
        if _has_private_plan_diagnostics(payload, envelope=True):
            return [f"{prefix}plan contains private diagnostics"]
        if (errors := payload.get("errors")) and errors != public_plan_errors(errors, primary=primary):
            return [f"{prefix}errors contains private plan capture diagnostics"]
        if queries is not None and not isinstance(queries, dict):
            return [f"{prefix}plan queries must be an object"]
    return []


def _raw_plan_entry(entry: dict[str, Any]) -> bool:
    plan = entry.get("plan")
    if entry.get("plan_format") == "text" or isinstance(plan, str):
        return True
    return any(
        container.get(key) is not None
        for container in (entry, plan)
        if isinstance(container, dict)
        for key in ("plan_text", "plan_data")
    )


def contains_raw_plan_text(data: dict[str, Any]) -> bool:
    for payload in (data, data.get("plans")):
        queries = payload.get("queries") if isinstance(payload, dict) else None
        if isinstance(queries, dict) and any(_raw_plan_entry(e) for e in queries.values() if isinstance(e, dict)):
            return True
    return False


def unanonymized_plans_findings(data: Any, *, primary: dict[str, Any] | None = None) -> list[str]:
    if not isinstance(data, dict):
        return []
    findings = _plan_diagnostic_findings(data, "", primary)
    query_sources = [data.get("queries")]
    plans = data.get("plans")
    if plans is not None and not isinstance(plans, dict):
        findings.append("plans must be an object")
    elif isinstance(plans, dict):
        if "plans" in plans:
            findings.append("unsupported nested plans envelope")
        findings.extend(_plan_diagnostic_findings(plans, "plans.", primary))
        query_sources.append(plans.get("queries"))
    primary_ids = None
    for queries in query_sources:
        if not isinstance(queries, dict) or not queries:
            continue
        if primary is not None and primary_ids is None:
            primary_ids = _plan_query_ids(primary)
        for query_id, entry in queries.items():
            base, separator, suffix = query_id.partition("#")
            identity = _plan_identity(base)
            if (
                not identity
                or (primary_ids is not None and identity not in primary_ids)
                or (separator and not re.fullmatch(r"[0-9]+(?::(?:(?:power|throughput|maintenance)(?::2)?)?)?", suffix))
            ):
                findings.append("plans.queries key is unsafe or does not identify a primary result query")
                query_id = REDACTED_PLACEHOLDER
            if not isinstance(entry, dict):
                findings.append("plans.queries contains a non-object plan entry")
                continue
            findings.extend(_plan_entry_findings(query_id, entry))
    return findings


def _plan_entry_findings(query_id: str, entry: dict[str, Any]) -> list[str]:
    plan = entry.get("plan")
    if isinstance(plan, dict) and plan.get("raw_explain_output") is not None:
        return [f"plans.queries[{query_id}].plan exposes unanonymized raw_explain_output"]
    for container in (entry, plan):
        if isinstance(container, dict) and "query_id" in container:
            embedded = _plan_identity(container["query_id"])
            if not embedded or embedded != _plan_identity(query_id.partition("#")[0]):
                return ["plans.queries contains no matching logical plan for its query ID"]
    findings = _unsafe_plan_text_findings(query_id, entry, plan)
    if _has_private_plan_diagnostics(entry, legacy_plan=plan if entry.get("plan_format") == "text" else None):
        findings.append("plans.queries contains private engine diagnostics")
    if isinstance(plan, dict):
        findings.extend(
            _unanonymized_operator_metadata_findings(plan.get("logical_root"), f"plans.queries[{query_id}].plan")
        )
    elif plan is not None and not isinstance(plan, str):
        findings.append("plans.queries contains an invalid plan value")
    return findings


def _unsafe_plan_text_findings(query_id: str, entry: dict[str, Any], plan: Any) -> list[str]:
    fields = [entry.get(key) for key in ("plan_text", "plan_data", "optimization_hints")]
    if isinstance(plan, dict):
        fields += [plan.get(key) for key in ("plan_text", "plan_data", "optimization_hints", "logical_root")]
    findings: list[str] = []
    if contains_public_credential([plan if isinstance(plan, str) else None, *fields]):
        findings.append(f"plans.queries[{query_id}].plan exposes a credential")
    if not _raw_plan_entry(entry):
        return findings
    if (
        entry.get("plan_format") != "text"
        or entry.get("plan_text") is not None
        or entry.get("plan_data") is not None
        or not isinstance(plan, dict)
        or plan.get("platform") != "polars"
        or not _is_structural_polars_text(query_id, plan)
    ):
        findings.append(f"plans.queries[{query_id}].plan holds unrecognised raw engine plan text")
    return findings


def _is_structural_polars_text(query_id: str, plan: dict[str, Any]) -> bool:
    plan_data = plan.get("plan_data")
    if plan_data is not None and not isinstance(plan_data, dict):
        return False
    try:
        from benchbox.core.errors import PlanParseError
        from benchbox.core.query_plans.parsers.polars import PolarsQueryPlanParser
    except ImportError:
        return False

    parser = PolarsQueryPlanParser()
    for text in (plan.get("plan_text"), *(plan_data or {}).values()):
        if not isinstance(text, str):
            return False
        try:
            parser.parse_explain_output(query_id, text)
        except PlanParseError:
            return False
    return True


def export_anonymized_errors(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return ["Corpus bundles must carry an export section with anonymized set"]
    export = payload.get("export")
    if not isinstance(export, dict):
        return ["Corpus bundles must carry an export section with anonymized set"]
    if export.get("anonymized") is not True:
        return ["Corpus bundles must be anonymized before they merge"]
    findings: list[str] = []
    for leak in sorted(set(find_public_path_leaks(payload))):
        findings.append(f"Corpus bundle contains unanonymized private path leak at {leak}")
    for finding in unanonymized_plans_findings(payload, primary=payload):
        findings.append(f"Corpus bundle contains unanonymized plans diagnostics: {finding}")
    for finding in unanonymized_tuning_findings(payload):
        findings.append(f"Corpus bundle contains unanonymized tuning diagnostics: {finding}")
    return findings


def _validate_manifest_class_matches_bundle(manifest: dict[str, Any], primary_path: Path, vr: ValidationResult) -> None:
    attested = manifest.get("execution_class")
    if attested is None or not primary_path.is_file():
        return
    try:
        environment = json.loads(primary_path.read_text(encoding="utf-8")).get("environment")
    except (OSError, ValueError, AttributeError):
        return
    if not isinstance(environment, dict):
        return
    host = environment.get("client_host") if isinstance(environment.get("client_host"), dict) else {}
    recorded = host.get("execution_class") or environment.get("execution_class")
    source = host.get("execution_class_source") or environment.get("execution_class_source")
    if recorded is not None and recorded != attested and source != "inferred":
        vr.error(f"Manifest execution_class {attested!r} conflicts with the bundle's recorded {recorded!r}")


def _validate_manifest_translator_version(manifest: dict[str, Any], primary_path: Path, vr: ValidationResult) -> None:
    try:
        attested = attested_translator_version(manifest)
        if attested is None or not primary_path.is_file():
            return
        try:
            bundle = json.loads(primary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        reconcile_translator_version(bundle, attested)
    except TranslatorVersionError as exc:
        vr.error(str(exc))


def _manifest_with_bundle_identity(manifest: dict[str, Any], primary_path: Path) -> dict[str, Any]:
    from_bundle_only = (BUNDLE_RUN_TIMESTAMP_KEY, BUNDLE_BENCHBOX_BUILD_KEY, BUNDLE_SHA256_KEY)
    merged = {key: value for key, value in manifest.items() if key not in from_bundle_only}
    try:
        content = primary_path.read_bytes() if primary_path.is_file() else b"{}"
        bundle = json.loads(content.decode("utf-8"))
    except (OSError, ValueError):
        return merged
    if not isinstance(bundle, dict):
        return merged
    merged[BUNDLE_SHA256_KEY] = _hash_bytes(content)
    platform = bundle.get("platform")
    platform_name = platform.get("name") if isinstance(platform, dict) else None
    if isinstance(platform_name, str) and platform_name.strip():
        merged["platform"] = platform_name
    provenance = bundle.get("provenance")
    bundle_funding = provenance.get("funding") if isinstance(provenance, dict) else None
    if bundle_funding == "free-trial":
        merged["funding"] = "free-trial"
    if isinstance(provenance, dict):
        merge_bundle_vendor_declarations(merged, provenance)
    run = bundle.get("run")
    run_timestamp = run.get("timestamp") if isinstance(run, dict) else None
    if run_timestamp is not None:
        merged[BUNDLE_RUN_TIMESTAMP_KEY] = run_timestamp
    build = bundle_benchbox_build(bundle)
    if build is not None:
        merged[BUNDLE_BENCHBOX_BUILD_KEY] = build
    return merged


def bundle_vendor_publication_status(manifest: dict[str, Any], primary_path: Path) -> str:
    return vendor_publication_status(_manifest_with_bundle_identity(manifest, primary_path))


def _validate_manifest_known_defects(manifest: dict[str, Any], vr: ValidationResult) -> None:
    known_defects = manifest.get("known_defects")
    if known_defects is not None:
        if (
            not isinstance(known_defects, list)
            or not known_defects
            or any(not isinstance(item, str) for item in known_defects)
        ):
            vr.error("Manifest known_defects must be a non-empty list of defect id strings")
        else:
            for defect in known_defects:
                if defect not in KNOWN_DEFECT_IDS:
                    vr.error(f"Unknown manifest known_defects id {defect!r}: must be one of {sorted(KNOWN_DEFECT_IDS)}")

    defect_reason = manifest.get("known_defect_reason")
    if defect_reason is not None:
        if known_defects is None:
            vr.error("Manifest known_defect_reason requires known_defects")
        elif (
            not isinstance(defect_reason, str)
            or not defect_reason.strip()
            or len(defect_reason) > KNOWN_DEFECT_REASON_MAX_LEN
        ):
            vr.error(
                f"Manifest known_defect_reason must be a non-empty string of at most {KNOWN_DEFECT_REASON_MAX_LEN} characters"
            )


def _validate_manifest_provenance(manifest: dict[str, Any], primary_path: Path, vr: ValidationResult) -> None:
    funding = manifest.get("funding")
    if funding is not None and funding not in FUNDING_SOURCES:
        vr.error(f"Invalid manifest funding {funding!r}: must be one of {sorted(FUNDING_SOURCES)}")

    notes = manifest.get("submission_notes")
    if notes is not None:
        if not isinstance(notes, str):
            vr.error("Manifest submission_notes must be a string")
        elif len(notes) > SUBMISSION_NOTES_MAX_LEN:
            vr.error(f"Manifest submission_notes exceeds {SUBMISSION_NOTES_MAX_LEN} characters ({len(notes)})")

    producer = manifest.get("producer")
    if producer is not None and producer not in PRODUCERS:
        vr.error(f"Invalid manifest producer {producer!r}: must be one of {sorted(PRODUCERS)}")

    result_source = manifest.get("result_source")
    if result_source is not None:
        if result_source not in RESULT_SOURCES:
            vr.error(f"Invalid manifest result_source {result_source!r}: must be one of {sorted(RESULT_SOURCES)}")
        elif result_source == "vendor" and primary_path.parent.name != "vendor":
            vr.error(
                "Manifest result_source 'vendor' is only valid for bundles directly "
                "under a maintainer-controlled results-data/bundles/vendor/ path; a "
                "community submission cannot self-assert the vendor-supplied label."
            )

    vendor_errors, vendor_warnings = evaluate_vendor_conditions(_manifest_with_bundle_identity(manifest, primary_path))
    for message in vendor_errors:
        vr.error(message)
    for message in vendor_warnings:
        vr.warn(message)

    _validate_execution_class_fields(manifest, "manifest", vr)
    if manifest.get("execution_class") is not None:
        evidence = manifest.get("execution_class_evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            vr.error("Manifest execution_class requires a non-empty execution_class_evidence string")

    _validate_manifest_class_matches_bundle(manifest, primary_path, vr)
    _validate_manifest_translator_version(manifest, primary_path, vr)

    _validate_manifest_known_defects(manifest, vr)
    _validate_manifest_cpu_attestation(manifest, primary_path, vr)


def discover_bundles(path: Path) -> list[Path]:
    return [candidate for candidate in sorted(path.rglob("*")) if is_primary_bundle_file(candidate)]


def is_primary_bundle_file(path: Path) -> bool:
    if not path.is_file():
        return False
    name = path.name.lower()
    if not name.endswith(".json"):
        return False
    if any(name.endswith(suffix) for suffix in COMPANION_SUFFIXES):
        return False
    if name == "corpus-inventory.json":
        return False
    return not _is_submission_manifest_path(path)


def _is_submission_manifest_path(path: Path) -> bool:
    name = path.name.lower()
    return name == SUBMISSION_MANIFEST_FILENAME or name.endswith(SUBMISSION_MANIFEST_SUFFIX)


def validate_bundles(
    paths: list[Path],
    require_manifest: bool = False,
    *,
    allow_partial_validation: bool = False,
    release_gate_runtime_envelopes: bool = False,
    trust_internal_source: bool = False,
    vendor_conditions_declared: bool = False,
) -> list[ValidationResult]:
    results = []
    parsed: list[tuple[dict[str, Any], ValidationResult]] = []
    for bundle_path in paths:
        if _is_submission_manifest_path(bundle_path):
            continue

        vr = ValidationResult(str(bundle_path))

        if not bundle_path.exists():
            vr.error(f"File not found: {bundle_path}")
            results.append(vr)
            continue
        if not bundle_path.is_file():
            vr.error(f"Bundle path is not a regular file: {bundle_path}")
            results.append(vr)
            continue

        try:
            data = json.loads(bundle_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            vr.error(f"Invalid JSON: {exc}")
            results.append(vr)
            continue

        if not isinstance(data, dict):
            vr.error("Top-level value must be a JSON object")
            results.append(vr)
            continue

        _validate_bundle(
            data,
            vr,
            allow_partial_validation=allow_partial_validation,
            release_gate_runtime_envelopes=release_gate_runtime_envelopes,
            internal_source=trust_internal_source and _manifest_declares_internal_source(bundle_path),
            manifest_present=vendor_conditions_declared or _manifest_covers_bundle(bundle_path),
        )
        parsed.append((data, vr))

        applied_name = f"{bundle_path.stem}.applied.json".lower()
        tuning_name = f"{bundle_path.stem}.tuning.json".lower()
        plans_name = f"{bundle_path.stem}.plans.json".lower()
        for companion in bundle_path.parent.iterdir():
            comp_lower = companion.name.lower()
            if comp_lower not in (applied_name, tuning_name, plans_name):
                continue
            if companion.is_symlink():
                vr.error(f"Companion file is a symlink, not a regular file: {companion.name} (symlinks not allowed)")
            elif companion.is_file():
                if comp_lower in (applied_name, tuning_name):
                    _validate_applied_companion_limits(companion, vr)
                elif comp_lower == plans_name:
                    try:
                        plans_payload = json.loads(companion.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as exc:
                        vr.error(f"Plans companion {companion.name} is unreadable: {exc}")
                        continue
                    if not isinstance(plans_payload, dict):
                        vr.error(f"Plans companion {companion.name} must contain a JSON object")
                        continue
                    for finding in unanonymized_plans_findings(plans_payload, primary=data):
                        vr.error(
                            f"Public privacy contract rejects unanonymized plans diagnostics in {companion.name}: {finding}"
                        )
        manifest_path = _find_manifest_path(bundle_path)
        if manifest_path is not None:
            _validate_manifest_hash(manifest_path, bundle_path.parent, vr)
        elif require_manifest:
            vr.error(
                f"Submission manifest not found for {bundle_path.name}: expected "
                f"{bundle_path.stem}{SUBMISSION_MANIFEST_SUFFIX} alongside the bundle. "
                "Community submissions must include the manifest produced by "
                "`benchbox submit` (it carries the bundle-hash contract and the "
                "community-submission trust label)."
            )

        results.append(vr)

    _warn_cross_bundle_timing(parsed)
    return results


def format_summary(results: list[ValidationResult]) -> str:
    lines: list[str] = []
    total_errors = 0
    total_warnings = 0
    total_overrides = 0

    for vr in results:
        total_errors += len(vr.errors)
        total_warnings += len(vr.warnings)
        total_overrides += len(vr.override_required)

        status = "PASS" if vr.ok else "FAIL"
        lines.append(f"  {status}  {vr.path}")
        for e in vr.errors:
            lines.append(f"        ERROR: {e}")
        for w in vr.warnings:
            lines.append(f"        WARN:  {w}")
        for rule_id in vr.override_required:
            lines.append(f"        OVERRIDE-REQUIRED: {rule_id}")

    header = (
        f"Validated {len(results)} bundle(s): {total_errors} error(s), "
        f"{total_warnings} warning(s), {total_overrides} override(s) required"
    )
    return header + "\n" + "\n".join(lines)


def format_pr_comment(results: list[ValidationResult], *, strict_overrides: bool = True) -> str:
    pending = unsatisfied_override_rules(results)
    all_pass = all(vr.ok for vr in results) and not (strict_overrides and pending)

    if all_pass:
        lines = ["## Submission Validation: PASSED"]
    else:
        lines = ["## Submission Validation: FAILED"]

    lines.append("")
    lines.append(f"Validated **{len(results)}** bundle(s).")
    lines.append("")

    lines.append("| Bundle | Status | Benchmark | Platform | Scale |")
    lines.append("|--------|--------|-----------|----------|-------|")

    for vr in results:
        status = "PASS" if vr.ok else "FAIL"
        name = Path(vr.path).name.replace("|", "\\|")
        bm_id = vr.benchmark_id.replace("|", "\\|")
        pl_name = vr.platform_name.replace("|", "\\|")
        sf = vr.scale_factor.replace("|", "\\|")
        lines.append(f"| `{name}` | {status} | {bm_id} | {pl_name} | SF {sf} |")

    has_issues = any(vr.errors or vr.warnings for vr in results)
    if has_issues:
        lines.append("")
        lines.append("### Details")
        lines.append("")
        for vr in results:
            if not vr.errors and not vr.warnings:
                continue
            lines.append(f"**`{Path(vr.path).name}`**")
            for e in vr.errors:
                lines.append(f"- ERROR: {e}")
            for w in vr.warnings:
                lines.append(f"- WARN: {w}")
            lines.append("")

    if pending:
        lines.append("")
        lines.append(f"### Overrides required (rules v{RULES_VERSION})")
        lines.append("")
        lines.append("| Bundle | Rule |")
        lines.append("|--------|------|")
        for path, rule_ids in sorted(pending.items()):
            name = Path(path).name.replace("|", "\\|")
            for rule_id in sorted(rule_ids):
                lines.append(f"| `{name}` | `{rule_id}` |")
        lines.append("")
        if strict_overrides:
            lines.append("Add a committed override artifact for each rule to proceed.")
        else:
            lines.append("Mirror lane: advisory only, no override required.")

    return "\n".join(lines)
