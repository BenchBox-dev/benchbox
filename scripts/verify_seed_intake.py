#!/usr/bin/env python3

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from copy import deepcopy
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple
from zipfile import BadZipFile, ZipFile

import yaml

from benchbox.core.execution_variant import resolve_variant_platform_id, without_sql_mode_suffix
from benchbox.core.platform_manifest import get_platform_alias_modes
from benchbox.core.results.corpus_rule import row_run
from benchbox.core.results.loader import (
    _attach_plan,
    _index_plan_entries,
    plan_entry_for_execution,
    reconstruct_benchmark_results,
)
from benchbox.core.results.plans_companion import (
    NON_POWER_PHASES,
    PLAN_CAPTURE_SCOPE_POWER,
    PLAN_CAPTURE_SCOPES,
    RAW_EXPLAIN_OMITTED_KEY,
)
from benchbox.core.results.query_execution import query_execution_from_compact_v2
from benchbox.core.results.query_normalizer import normalize_query_id
from benchbox.core.results.query_plan_models import FINGERPRINT_VERSION, FingerprintIntegrity
from benchbox.core.results.schema_policy import LOADER_SCHEMA_POLICY, result_schema_version_value
from benchbox.core.ssb.schema import TABLES as SSB_TABLES
from benchbox.core.tpcds.schema.registry import TABLES_BY_NAME as TPCDS_TABLES
from benchbox.core.tpch.schema import TABLES_BY_NAME as TPCH_TABLES
from benchbox.validation.bundle import (
    TranslatorVersionError,
    ValidationResult,
    _validate_bundle,
    contains_raw_plan_text,
    export_anonymized_errors,
    find_public_path_leaks,
    resolve_translator_version,
    unanonymized_plans_findings,
)

REPORT_VERSION = 2
BUNDLES_PREFIX = "results-data/bundles/"
INVENTORY_PATH = "results-data/corpus-inventory.json"
COMPLIANCE_PATH = "results-data/compliance-classes.json"
LEDGER_PATH = "publication/ledger-seed.json"
DERIVED_ROLES = {INVENTORY_PATH: "inventory", COMPLIANCE_PATH: "compliance", LEDGER_PATH: "ledger"}
CONTROL_SUFFIXES = (".applied.json", ".override.json", ".tuning.json")
PLANS_SUFFIX = ".plans.json"
MANIFEST_SUFFIX = ".manifest.json"
CI_PRODUCER = "ci"
MANIFEST_KEYS = frozenset(
    {
        "bundle_file",
        "bundle_hash",
        "companion_hashes",
        "funding",
        "known_defects",
        "manifest_version",
        "producer",
        "result_source",
        "submitted_by",
    }
)
MANIFEST_ATTRIBUTION = {"funding": "unspecified", "result_source": "internal", "submitted_by": "maintainer"}
MANIFEST_VERSION = "1.0"
REGULAR_MODE = "100644"
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
RUN_ID_RE = re.compile(r"[a-f0-9]{8}")
SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BUNDLE_DATA_PATH = re.compile(rf"(?:{SEGMENT_RE.pattern}/)*{SEGMENT_RE.pattern}\.json")
MAX_CORPUS_FILES = 10_000
MAX_CORPUS_BLOB_BYTES = 16 * 1024**2
MAX_CORPUS_BYTES = 256 * 1024**2
ARTIFACT_RE = re.compile(r"seed-(bundle|status)--[A-Za-z0-9][A-Za-z0-9._-]*")
ELIGIBLE = "eligible"
LEDGER_FREE_FIELDS = ("generated_at", "source_resolved_at")
LEDGER_MAIN_SOURCE = "working-tree"
PLAN_MODELS_PATH = "benchbox/core/results/query_plan_models.py"
SEED_WORKFLOW = ".github/workflows/seed-corpus.yml"
CAPTURE_POLICY_KEYS = ("benchmark", "platform", "scale_factor", "official", "plan_capture", "capture_plans")
BASE_TABLES = {
    "ssb": frozenset(SSB_TABLES),
    "tpcds": frozenset(TPCDS_TABLES) - {"dbgen_version"},
    "tpch": frozenset(TPCH_TABLES),
}
TABLE_NAMING_PLATFORMS = frozenset({"cedardb", "clickhouse-local", "datafusion", "duckdb"})


class Refusal(Exception):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(payload: Any) -> str:
    return sha256_hex(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


@cache
def load_repo_module(relative_path: str) -> Any:
    path = Path(__file__).resolve().parents[1] / relative_path
    spec = importlib.util.spec_from_file_location(f"verify_seed_intake_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise Refusal(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_ledger_module() -> Any:
    return load_repo_module("scripts/publication/create_ledger_seed.py")


def load_compliance_module() -> Any:
    return load_repo_module("scripts/corpus_compliance_snapshot.py")


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def refuse_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant {value!r}")


def finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("JSON number exceeds the finite floating-point range")
    return value


class Git:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env["GIT_OPTIONAL_LOCKS"] = "0"

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        proc = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(self.repo), *args],
            capture_output=True,
            check=False,
            env=self.env,
        )
        if check and proc.returncode != 0:
            raise Refusal(f"git {' '.join(args)} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
        return proc

    def commit(self, rev: str) -> str:
        return self.run("rev-parse", "--verify", f"{rev}^{{commit}}").stdout.decode().strip()

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return self.run("merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0

    def blob(self, commit: str, path: str) -> bytes:
        return self.run("cat-file", "blob", f"{commit}:{path}").stdout

    def project_bundle_data(self, commit: str, destination: Path) -> None:
        tree = self.run("ls-tree", "-rlz", commit, "--", BUNDLES_PREFIX).stdout
        blobs: dict[str, tuple[str, int, str]] = {}
        total_size = 0
        for entry in tree.split(b"\0")[:-1]:
            metadata, raw_path = entry.split(b"\t", 1)
            mode, kind, oid, raw_size = metadata.decode().split()
            path = raw_path.decode().removeprefix(BUNDLES_PREFIX)
            if mode != REGULAR_MODE or kind != "blob":
                raise Refusal(f"non-regular corpus input: {path!r}")
            if path == ".gitkeep":
                continue
            if len(path) > 512 or not BUNDLE_DATA_PATH.fullmatch(path) or path.casefold() in blobs:
                raise Refusal(f"unexpected or ambiguous corpus input: {path!r}")
            size = int(raw_size)
            total_size += size
            if size > MAX_CORPUS_BLOB_BYTES or total_size > MAX_CORPUS_BYTES or len(blobs) >= MAX_CORPUS_FILES:
                raise Refusal("candidate bundle data exceeds the projection limits")
            blobs[path.casefold()] = (oid, size, path)

        with tempfile.TemporaryFile() as requests:
            requests.write("".join(f"{oid}\n" for oid, _, _ in blobs.values()).encode())
            requests.seek(0)
            with subprocess.Popen(
                ["git", "--no-replace-objects", "-C", str(self.repo), "cat-file", "--batch"],
                stdin=requests,
                stdout=subprocess.PIPE,
                env=self.env,
            ) as proc:
                assert proc.stdout is not None
                for oid, size, path in blobs.values():
                    if proc.stdout.readline() != f"{oid} blob {size}\n".encode():
                        raise Refusal(f"unexpected Git object for {path}")
                    data = proc.stdout.read(size)
                    if len(data) != size or proc.stdout.read(1) != b"\n":
                        raise Refusal(f"incomplete Git blob for {path}")
                    target = destination / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as output:
                        output.write(data)
                if proc.wait() != 0:
                    raise Refusal("could not read candidate bundle blobs")

    def diff(self, base: str, head: str) -> list[tuple[str, str, str, str]]:
        out = self.run("diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", base, head).stdout
        fields = out.split(b"\0")
        changes: list[tuple[str, str, str, str]] = []
        for index in range(0, len(fields) - 1, 2):
            meta = fields[index].decode().lstrip(":").split(" ")
            changes.append((meta[4], meta[0], meta[1], fields[index + 1].decode("utf-8")))
        return changes


def producer_fingerprint_version(git: Git, source: str) -> int:
    label = f"cannot read the producer fingerprint version from {source}:{PLAN_MODELS_PATH}"
    try:
        module = ast.parse(git.blob(source, PLAN_MODELS_PATH))
    except (Refusal, SyntaxError, ValueError, RecursionError) as exc:
        raise Refusal(f"{label}: {exc}") from exc
    values = [
        statement.value
        for statement in module.body
        if isinstance(statement, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "FINGERPRINT_VERSION" for target in statement.targets)
    ]
    if len(values) != 1 or not isinstance(values[0], ast.Constant) or type(values[0].value) is not int:
        raise Refusal(f"{label}: expected one integer literal assignment to FINGERPRINT_VERSION")
    return values[0].value


def json_object(data: bytes, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=refuse_constant,
            parse_float=finite_float,
        )
    except ValueError as exc:
        raise Refusal(f"{label} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise Refusal(f"{label} is not a JSON object")
    return payload


def read_flat_directory(directory: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for entry in sorted(os.scandir(directory), key=lambda item: item.name):
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            raise Refusal(f"{entry.path} is not a regular file")
        files[entry.name] = Path(entry.path).read_bytes()
    return files


def read_flat_archive(archive: Path) -> dict[str, bytes]:
    with ZipFile(archive) as bundle:
        files: dict[str, bytes] = {}
        for entry in bundle.infolist():
            name = entry.orig_filename
            mode = (entry.external_attr >> 16) & 0o170000
            if not SEGMENT_RE.fullmatch(name) or mode not in (0, 0o100000) or name in files:
                raise Refusal(f"{archive.name}: duplicate or non-regular flat archive entry {name!r}")
            files[name] = bundle.read(entry)
    if not files:
        raise Refusal(f"{archive.name}: empty artifact")
    return files


class Cell:
    def __init__(self, suffix: str, files: dict[str, bytes], status: dict[str, bytes] | None) -> None:
        parts = suffix.split("--")
        if (
            len(parts) != 3
            or not parts[2].startswith("sf")
            or not all(SEGMENT_RE.fullmatch(p) for p in (*parts[:2], parts[2][2:]))
        ):
            raise Refusal(f"artifact suffix {suffix!r} is not <benchmark>--<platform>--sf<scale>")
        self.benchmark, self.platform, self.scale = parts[0], parts[1], parts[2][2:]
        self.label = f"{self.benchmark} / {self.platform} / sf{self.scale}"
        self.prefix = f"{BUNDLES_PREFIX}{self.benchmark}/{self.platform}/sf{self.scale}/"
        self.files = files
        if status is None:
            raise Refusal(f"{suffix}: bundle artifact has no status artifact")
        if set(status) != {f"{suffix}.txt"}:
            raise Refusal(f"{suffix}: status artifact must contain exactly {suffix}.txt")
        text = status[f"{suffix}.txt"].decode("utf-8")
        fields = text.removesuffix("\n").split("\t")
        if (
            not text.endswith("\n")
            or text.count("\n") != 1
            or len(fields) != 2
            or not fields[1].strip()
            or not fields[1].isprintable()
        ):
            raise Refusal(f"{suffix}: status file is not a single <cell>\\t<reason> line")
        if fields[0] != self.label:
            raise Refusal(f"{suffix}: status file names cell {fields[0]!r}")
        self.reason = fields[1]


def scan_cells(root: Path, *, archives: bool = False) -> list[Cell]:
    if root.is_symlink() or not root.is_dir():
        raise Refusal(f"artifacts root {root} is not a real directory")
    bundles: dict[str, dict[str, bytes]] = {}
    statuses: dict[str, dict[str, bytes]] = {}
    for entry in sorted(os.scandir(root), key=lambda item: item.name):
        name = entry.name.removesuffix(".zip") if archives else entry.name
        regular = entry.is_file(follow_symlinks=False) if archives else entry.is_dir(follow_symlinks=False)
        if not regular or not ARTIFACT_RE.fullmatch(name) or (archives and entry.name == name):
            raise Refusal(f"unexpected artifacts root entry {entry.name}")
        read = read_flat_archive if archives else read_flat_directory
        for prefix, target in (("seed-bundle--", bundles), ("seed-status--", statuses)):
            if name.startswith(prefix):
                target[name[len(prefix) :]] = read(Path(entry.path))
                break
    return [Cell(suffix, bundles.get(suffix, {}), statuses.get(suffix)) for suffix in sorted(bundles | statuses)]


def file_role(name: str) -> str | None:
    if not SEGMENT_RE.fullmatch(name) or not name.endswith(".json"):
        return None
    if name.endswith(PLANS_SUFFIX):
        return "plans"
    if name.lower().endswith(MANIFEST_SUFFIX) and name.lower() != "submission-manifest.json":
        return "manifest" if name.endswith(MANIFEST_SUFFIX) else None
    if name.lower() == "submission-manifest.json" or name.lower().endswith((*CONTROL_SUFFIXES, PLANS_SUFFIX)):
        return None
    return "primary"


def primary_name(name: str) -> str:
    return name.removesuffix(PLANS_SUFFIX).removesuffix(MANIFEST_SUFFIX) + ".json"


def check_manifest(manifest: dict[str, Any], owner: str, files: dict[str, bytes]) -> None:
    if set(manifest) - MANIFEST_KEYS:
        raise Refusal(f"manifest keys {sorted(set(manifest) - MANIFEST_KEYS)} are not produced by the seed workflow")
    if manifest.get("producer") != CI_PRODUCER:
        raise Refusal(f"a seed-corpus manifest must record producer {CI_PRODUCER!r}")
    if {key: manifest.get(key) for key in MANIFEST_ATTRIBUTION} != MANIFEST_ATTRIBUTION:
        raise Refusal("manifest does not carry the maintainer attribution the stager writes")
    if manifest.get("manifest_version") != MANIFEST_VERSION or manifest.get("bundle_file") != owner:
        raise Refusal(f"manifest does not describe {owner}")
    companions = {
        name: sha256_hex(data) for name, data in files.items() if name != owner and file_role(name) != "manifest"
    }
    if manifest.get("bundle_hash") != sha256_hex(files[owner]) or manifest.get("companion_hashes") != companions:
        raise Refusal("manifest hashes differ from the staged bytes")


def check_primary(cell: Cell, name: str, payload: dict[str, Any], corpus: Any) -> None:
    run_id = payload["run"]["id"]
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id) or not name.endswith(f"_{run_id}.json"):
        raise Refusal(f"run.id {run_id!r} does not match the file name run ID")
    benchmark = payload["benchmark"]
    scale = benchmark["scale_factor"]
    config = payload["config"]
    platform = resolve_variant_platform_id(
        (payload["platform"]["name"],), config.get("execution_mode") or config.get("mode")
    )
    if (
        benchmark["id"] != cell.benchmark
        or platform != cell.platform
        or isinstance(scale, bool)
        or not isinstance(scale, (int, float))
        or scale != float(cell.scale)
    ):
        raise Refusal("result benchmark, platform or scale does not match the producer cell")
    findings = export_anonymized_errors(payload)
    if findings:
        raise Refusal("; ".join(findings))
    version = LOADER_SCHEMA_POLICY.evaluate(result_schema_version_value(payload))
    if not version.accepted:
        raise Refusal(version.error_message())
    resolve_translator_version(payload)
    if reason := corpus.admission_reason(payload):
        raise Refusal(f"result is not eligible for the curated corpus: {reason}")
    with tempfile.TemporaryDirectory() as directory:
        validation = ValidationResult(str(Path(directory) / name))
        _validate_bundle(payload, validation, internal_source=True)
    if validation.errors or validation.override_required:
        raise Refusal("; ".join([*validation.errors, *validation.override_required]))
    reconstruct_benchmark_results(payload)


def _finite_measurement(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def _check_capture_metadata(key: str, entry: dict[str, Any]) -> None:
    if "capture_time_ms" in entry and not _finite_measurement(entry["capture_time_ms"]):
        raise Refusal(f"plan entry {key!r} has an invalid capture duration")
    if "stream_id" in entry or "test_type" in entry:
        raise Refusal(f"plan entry {key!r} must identify stream and test type in its key, not entry fields")


def check_plans(
    primary: dict[str, Any], payload: dict[str, Any], *, producer_version: int = FINGERPRINT_VERSION
) -> None:
    if payload.get("run_id") != primary["run"]["id"]:
        raise Refusal("run_id does not match primary run")
    version = payload.get("version")
    if not isinstance(version, str) or version != result_schema_version_value(primary):
        raise Refusal("plans version does not match primary result")
    if payload.get("truncated", False) is not False:
        raise Refusal("companion declares truncated or indeterminate plan evidence")
    omitted = payload.get(RAW_EXPLAIN_OMITTED_KEY)
    if omitted is not None and omitted is not True:
        raise Refusal(f"companion {RAW_EXPLAIN_OMITTED_KEY} must be true when present")
    if contains_raw_plan_text(payload):
        raise Refusal("companion holds raw engine plan text; a new seed requires a structural plan")
    findings = unanonymized_plans_findings(payload, primary=primary)
    findings.extend(f"private path leak at {path}" for path in sorted(set(find_public_path_leaks(payload))))
    if findings:
        raise Refusal("; ".join(findings))
    queries = payload.get("queries")
    diagnostics = payload.get("errors")
    if diagnostics is not None and (
        not isinstance(diagnostics, list)
        or any(
            not isinstance(error, dict)
            or type(error.get("query_id")) not in (str, int)
            or not isinstance(error.get("error"), str)
            or not error["error"].strip()
            for error in diagnostics
        )
    ):
        raise Refusal("invalid plan capture diagnostics")
    if not isinstance(queries, dict) or not (queries or diagnostics):
        raise Refusal("plans must contain captured queries or diagnostics")
    captured = {normalize_query_id(key.rpartition("#")[0] if "#" in key else key) for key in queries}
    failures = {normalize_query_id(error["query_id"]) for error in diagnostics or ()}
    for field, count in (("plans_captured", len(captured)), ("capture_failures", len(failures))):
        if type(payload.get(field)) is not int or payload[field] != count:
            raise Refusal(f"{field} does not match the distinct queries in the companion")
    platform = primary["platform"]["name"].lower()
    mode = primary["config"].get("execution_mode") or primary["config"].get("mode")
    expected_platform = resolve_variant_platform_id((platform,), mode)
    for key, entry in queries.items():
        query_id = key.rpartition("#")[0] if "#" in key else key
        plan = entry.get("plan") if isinstance(entry, dict) else None
        if not isinstance(plan, dict):
            raise Refusal(f"plan entry {key!r} is not a plan object")
        _check_capture_metadata(key, entry)
        if "fingerprint_varied" in entry or "fingerprint_variants" in entry:
            raise Refusal(f"plan entry {key!r} contains earlier fingerprints without their plan bodies")
        if (
            entry.get("plan_format") != "dag"
            or not isinstance(plan.get("logical_root"), dict)
            or not plan["logical_root"]
            or not _plan_identifier(plan.get("platform"))
            or resolve_variant_platform_id((plan["platform"],), mode) != expected_platform
            or (mode and _named_mode(plan["platform"]) not in (None, mode))
            or not _plan_identifier(plan.get("query_id"))
            or normalize_query_id(plan["query_id"]) != normalize_query_id(query_id)
        ):
            raise Refusal(f"plan entry {key!r} has no matching logical plan")
        _check_serialized_dag(key, entry, plan, producer_version)

    check_plan_attachments(
        primary["queries"],
        payload,
        power_only=_power_only_capture(primary, queries),
        producer_version=producer_version,
    )
    _check_scanned_tables(primary["benchmark"]["id"], expected_platform, payload)


def _check_scanned_tables(benchmark: str, platform: str, payload: dict[str, Any]) -> None:
    pending = [entry["plan"]["logical_root"] for entry in payload["queries"].values()]
    if not pending or platform not in TABLE_NAMING_PLATFORMS:
        return
    expected = BASE_TABLES.get(benchmark, frozenset())
    named: set[str] = set()
    while pending:
        node = pending.pop()
        if table := node.get("table_name"):
            named.add(table.rpartition(".")[2].strip('"`').lower())
        pending.extend(node.get("children", []))
    if missing := expected - named:
        raise Refusal(f"captured plans name no scan of expected base tables: {', '.join(sorted(missing))}")


def _power_only_capture(primary: dict[str, Any], queries: dict[str, Any]) -> bool:
    config = primary.get("config")
    scope = config.get("plan_capture_scope") if isinstance(config, dict) else None
    if scope is not None and scope not in PLAN_CAPTURE_SCOPES:
        raise Refusal(f"unknown plan_capture_scope {scope!r}")
    power_only = scope == PLAN_CAPTURE_SCOPE_POWER
    if power_only and any(
        key.partition("#")[2].partition(":")[2].partition(":")[0] in NON_POWER_PHASES for key in queries
    ):
        raise Refusal("companion declares power-only capture but holds entries outside the power phase")
    return power_only


def _named_mode(platform: str) -> str | None:
    token = platform.strip().lower().replace(" ", "-")
    if without_sql_mode_suffix(token) != token:
        return "sql"
    return get_platform_alias_modes("cli").get(token)


def _plan_identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _check_serialized_dag(
    key: str, entry: dict[str, Any], plan: dict[str, Any], producer_version: int = FINGERPRINT_VERSION
) -> None:
    version = plan.get("fingerprint_version")
    outer = entry.get("fingerprint_version", version)
    if type(version) is not int or version != producer_version or type(outer) is not int or outer != version:
        raise Refusal(
            f"plan entry {key!r} has a mismatching fingerprint version (the producer commit uses {producer_version})"
        )
    for container, field in ((plan, "plan_fingerprint"), (entry, "fingerprint"), (entry, "fingerprint_normalized")):
        if field == "fingerprint_normalized" and field not in container:
            continue
        if not isinstance(container.get(field), str):
            raise Refusal(f"plan entry {key!r} has a mismatching fingerprint ({field} must be text)")
    _check_plan_estimates(key, plan)

    pending = [plan["logical_root"]]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            raise Refusal(f"plan entry {key!r} has an invalid logical operator object")
        if "truncated_at_depth" in node or "children_omitted" in node:
            raise Refusal(f"plan entry {key!r} has a truncated logical operator")
        _check_operator_fields(key, node)
        children = node.get("children", [])
        if not isinstance(children, list):
            raise Refusal(f"plan entry {key!r} has invalid logical operator children")
        pending.extend(children)


def _check_operator_fields(key: str, node: dict[str, Any]) -> None:
    for field in ("operator_id", "operator_type"):
        if not _plan_identifier(node.get(field)):
            raise Refusal(f"plan entry {key!r} has invalid logical operator {field}")
    if not isinstance(node.get("properties", {}), dict):
        raise Refusal(f"plan entry {key!r} has invalid logical operator properties")
    for field in ("table_name", "join_type"):
        if (value := node.get(field)) is not None and not isinstance(value, str):
            raise Refusal(f"plan entry {key!r} has invalid logical operator {field}")
    for field in ("limit_count", "offset_count"):
        if (value := node.get(field)) is not None and type(value) is not int:
            raise Refusal(f"plan entry {key!r} has invalid logical operator {field}")
    for field in (
        "join_conditions",
        "filter_expressions",
        "aggregation_functions",
        "group_by_keys",
        "projection_expressions",
    ):
        if (value := node.get(field)) is not None and (
            not isinstance(value, list) or any(not isinstance(item, str) for item in value)
        ):
            raise Refusal(f"plan entry {key!r} has invalid logical operator {field}")
    sort_keys = node.get("sort_keys")
    if sort_keys is not None and (
        not isinstance(sort_keys, list)
        or any(
            not isinstance(term, dict)
            or term.keys() != {"expr", "direction"}
            or not isinstance(term["expr"], str)
            or term["direction"] not in ("ASC", "DESC")
            for term in sort_keys
        )
    ):
        raise Refusal(f"plan entry {key!r} has invalid logical operator sort_keys")
    if (physical := node.get("physical_operator")) is not None:
        _check_physical_operator(key, physical)


def _check_plan_estimates(key: str, properties: dict[str, Any]) -> None:
    cost = properties.get("estimated_cost")
    rows = properties.get("estimated_rows")
    if cost is not None and not _finite_measurement(cost):
        raise Refusal(f"plan entry {key!r} has an invalid estimated cost")
    if rows is not None and (type(rows) is not int or rows < 0):
        raise Refusal(f"plan entry {key!r} has an invalid estimated row count")


def _check_physical_operator(key: str, physical: Any) -> None:
    if not isinstance(physical, dict):
        raise Refusal(f"plan entry {key!r} has an invalid physical operator object")
    for field in ("operator_id", "operator_type"):
        if not _plan_identifier(physical.get(field)):
            raise Refusal(f"plan entry {key!r} has invalid physical operator {field}")
    for field in ("properties", "platform_metadata"):
        if not isinstance(physical.get(field, {}), dict):
            raise Refusal(f"plan entry {key!r} has invalid physical operator {field}")
    _check_plan_estimates(key, physical.get("properties", {}))


_PLAN_ROW_SELECTORS = (
    ("iteration", "iter"),
    ("stream_id", "stream"),
    ("test_type", "test_type"),
    ("run_type", "run_type"),
)
_CoverageKey = tuple[str, str, str, int]


def _diagnostic_coverage(
    uncaptured: dict[str, list[tuple[_CoverageKey, dict[str, Any]]]], diagnostics: list[dict[str, Any]]
) -> set[_CoverageKey]:
    bound: set[tuple[str, int]] = set()
    observed: set[_CoverageKey] = set()
    unmatched = ambiguous = False
    for error in diagnostics:
        qid = normalize_query_id(error["query_id"])
        matches = [
            (index, group, cause)
            for index, (group, row) in enumerate(uncaptured.get(qid, ()))
            if ((cause := row.get("plan_capture_error")) is None or cause == error["error"])
            and _matches_row(error, row)
        ]
        if not matches:
            unmatched = True
            continue
        qualified = "run" in error or any(key in error for key, _ in _PLAN_ROW_SELECTORS)
        if qualified or any(cause is not None for _, _, cause in matches):
            execution = (qid, matches[0][0])
            if len(matches) != 1 or execution in bound:
                ambiguous = True
                continue
            bound.add(execution)
        groups = {group for _, group, _ in matches}
        if len(groups) == 1:
            observed.update(groups)
    if unmatched:
        raise Refusal("plan capture diagnostics do not identify an uncaptured primary result query execution")
    if ambiguous:
        raise Refusal("primary result query execution has ambiguous companion diagnostics")
    if any(
        row.get("plan_capture_error") is not None and (qid, index) not in bound
        for qid, rows in uncaptured.items()
        for index, (_, row) in enumerate(rows)
    ):
        raise Refusal("recorded execution capture failure has no corresponding companion diagnostic")
    return observed


def check_plan_attachments(
    rows: list[dict[str, Any]],
    payload: dict[str, Any],
    *,
    power_only: bool = False,
    producer_version: int = FINGERPRINT_VERSION,
) -> None:
    recomputable = producer_version == FINGERPRINT_VERSION
    indexed = _index_plan_entries(payload)
    pending = {id(entry): key for key, entry in payload["queries"].items()}
    uncaptured: dict[str, list[tuple[_CoverageKey, dict[str, Any]]]] = {}
    executions = [query_execution_from_compact_v2(row) for row in rows]
    measurement = any(execution.status == "SUCCESS" and execution.run_type == "measurement" for execution in executions)
    expected: set[_CoverageKey] = set()
    observed: set[_CoverageKey] = set()
    for row, execution in zip(rows, executions, strict=True):
        eligible = execution.status == "SUCCESS" and (
            not measurement or execution.run_type == "measurement" or row.get("run_type") is None
        )
        qid = normalize_query_id(execution.query_id)
        stream, test_type = row.get("stream", 0), row.get("test_type")
        if power_only and test_type in NON_POWER_PHASES:
            eligible = False
        group = (qid, str(stream), str(test_type or ""), row_run(row))
        if eligible:
            expected.add(group)
        entry = plan_entry_for_execution(indexed, row)
        result: dict[str, Any] = {}
        _attach_plan(result, entry)
        if entry is None or not result:
            if execution.plan_capture_error is not None and not eligible:
                raise Refusal("capture diagnostic cannot be bound to an eligible primary result query execution")
            if eligible:
                uncaptured.setdefault(qid, []).append((group, row))
            continue
        if execution.plan_capture_error is not None:
            raise Refusal("a plan was attached to an execution with a recorded capture failure")
        if execution.status != "SUCCESS" or not _matches_row(entry, row):
            raise Refusal("loaded plan does not match the claimed successful primary result query execution")
        if id(entry) not in pending:
            raise Refusal("loaded plan is ambiguous across primary result query executions")
        if eligible:
            observed.add(group)
        if "query_plan_raw" in result or entry.get("plan_format") == "text":
            del pending[id(entry)]
        elif (decoded := result.get("query_plan")) is not None:
            key = pending.pop(id(entry))
            if entry.get("fingerprint") != decoded.plan_fingerprint or (
                recomputable
                and (
                    decoded.fingerprint_integrity != FingerprintIntegrity.VERIFIED
                    or (
                        "fingerprint_normalized" in entry
                        and entry["fingerprint_normalized"] != decoded.normalized_fingerprint
                    )
                )
            ):
                raise Refusal(f"plan entry {key!r} has a mismatching fingerprint")
    if pending:
        raise Refusal(f"plan entry {min(pending.values())!r} does not identify a primary result query execution")
    observed.update(_diagnostic_coverage(uncaptured, payload.get("errors") or []))
    if missing := expected - observed:
        queries = len({group[0] for group in missing})
        raise Refusal(
            f"{queries} eligible queries have {len(missing)} run/stream/test-type groups without plan evidence"
        )


def _matches_row(claim: dict[str, Any], row: dict[str, Any]) -> bool:
    if "run" in claim and (type(claim["run"]) is not int or claim["run"] != row_run(row)):
        return False
    for key, column in _PLAN_ROW_SELECTORS:
        if key in claim and (
            claim[key] is None or type(claim[key]) is not type(row.get(column)) or claim[key] != row[column]
        ):
            return False
    return True


def _capture_policy(workflow: bytes) -> tuple[list[dict[str, Any]], list[str]]:
    matrix = yaml.safe_load(workflow)["jobs"]["generate-seed-corpus"]["strategy"]["matrix"]
    if set(matrix) != {"include"}:
        raise ValueError("the seed matrix must list its cells under include only")
    cells = matrix["include"]
    return cells, sorted(json.dumps([item.get(key) for key in CAPTURE_POLICY_KEYS]) for item in cells)


def _uncaptured_cells(workflow: bytes) -> set[tuple[str, str, str]]:
    trusted = Path(__file__).resolve().parents[1] / SEED_WORKFLOW
    try:
        matrix, policy = _capture_policy(workflow)
        _, trusted_policy = _capture_policy(trusted.read_bytes())
    except (yaml.YAMLError, KeyError, TypeError, AttributeError, ValueError) as exc:
        raise Refusal(f"cannot establish plan capture requirements for the producer workflow: {exc}") from exc
    if policy != trusted_policy:
        raise Refusal("cannot establish plan capture requirements: the producer workflow's capture policy differs")
    return {
        (item["benchmark"], item["platform"], str(item["scale_factor"]))
        for item in matrix
        if (item.get("plan_capture") != "power" if item.get("official") is True else item.get("capture_plans") is False)
    }


def _may_omit_plans(cell: tuple[str, str, str], uncaptured: set[tuple[str, str, str]]) -> bool:
    return cell[0] == "tpcdi" or cell in uncaptured


def check_cell_manifests(cell: Cell, primaries: dict[str, dict[str, Any]], errors: list[str]) -> None:
    for name in cell.files:
        if file_role(name) == "manifest" and primary_name(name) not in primaries:
            errors.append(f"{cell.prefix + name}: manifest has no primary {primary_name(name)} in the same cell")
    for owner in primaries:
        manifest_name = owner.removesuffix(".json") + MANIFEST_SUFFIX
        try:
            if manifest_name not in cell.files:
                raise Refusal(f"missing manifest recording producer {CI_PRODUCER!r}")
            check_manifest(json_object(cell.files[manifest_name], cell.prefix + manifest_name), owner, cell.files)
        except (Refusal, ValueError, TypeError, KeyError, AttributeError) as exc:
            errors.append(f"{cell.prefix + manifest_name}: {exc}")


def collect_new_files(
    cells: list[Cell], errors: list[str], git: Git, source: str, producer_version: int
) -> dict[str, bytes]:
    corpus = load_repo_module("results-data/validate_corpus.py")
    new_files: dict[str, bytes] = {}
    uncaptured: set[tuple[str, str, str]] | None = None
    for cell in cells:
        if cell.reason != ELIGIBLE:
            if cell.files:
                errors.append(f"{cell.label}: status {cell.reason!r} but files were uploaded")
            continue
        primaries: dict[str, dict[str, Any]] = {}
        names: set[str] = set()
        for name, data in cell.files.items():
            path = cell.prefix + name
            role = file_role(name)
            if role is None:
                errors.append(f"{path}: file name is not an allowed primary or plans companion")
                continue
            if name.casefold() in names:
                errors.append(f"{path}: duplicate file name")
                continue
            names.add(name.casefold())
            new_files[path] = data
            if role != "primary":
                continue
            try:
                payload = json_object(data, path)
                check_primary(cell, name, payload, corpus)
                if name.removesuffix(".json") + PLANS_SUFFIX not in cell.files:
                    if uncaptured is None:
                        uncaptured = _uncaptured_cells(git.blob(source, SEED_WORKFLOW))
                    if (
                        payload["execution"].get("capture_plans") is True
                        or any(row.get("plan_capture_error") is not None for row in payload["queries"])
                        or not _may_omit_plans((cell.benchmark, cell.platform, cell.scale), uncaptured)
                    ):
                        raise Refusal("capture requested but no plans companion or capture diagnostics were published")
                primaries[name] = payload
            except (
                Refusal,
                TranslatorVersionError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                RuntimeError,
            ) as exc:
                errors.append(f"{path}: {exc}")
        if len(primaries) != 1:
            errors.append(f"{cell.label}: eligible cell must contribute exactly one valid primary file")
        check_cell_manifests(cell, primaries, errors)
        for name, data in cell.files.items():
            if file_role(name) != "plans":
                continue
            owner = primary_name(name)
            try:
                if owner not in primaries:
                    raise Refusal(f"companion has no primary {owner} in the same cell")
                check_plans(primaries[owner], json_object(data, cell.prefix + name), producer_version=producer_version)
            except (Refusal, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
                errors.append(f"{cell.prefix + name}: {exc}")
    return new_files


def check_diff(
    git: Git, base: str, head: str, new_files: dict[str, bytes], errors: list[str]
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    added: set[str] = set()
    roles: dict[str, str] = {}
    for status, old_mode, new_mode, path in git.diff(base, head):
        if path in DERIVED_ROLES and (status, old_mode, new_mode) == ("M", REGULAR_MODE, REGULAR_MODE):
            roles[path] = DERIVED_ROLES[path]
        elif path in new_files and (status, new_mode) == ("A", REGULAR_MODE):
            added.add(path)
            role = file_role(path.rpartition("/")[2])
            if role is not None:
                roles[path] = role
        else:
            errors.append(f"{path}: disallowed change ({status} {old_mode}->{new_mode})")
    for path in sorted(set(new_files) - added):
        errors.append(f"{path}: in the trusted artifacts but not added by the head commit")
    for path in sorted(added):
        if git.blob(head, path) != new_files[path]:
            errors.append(f"{path}: head bytes differ from the trusted artifact")
    for commit in (base, head):
        modes = git.run("ls-tree", commit, "--", *DERIVED_ROLES).stdout.decode().splitlines()
        if len(modes) != len(DERIVED_ROLES) or any(not entry.startswith("100644 blob ") for entry in modes):
            raise Refusal(f"{commit}: expected regular, non-executable derived documents")
    return {
        path: {"base_sha256": sha256_hex(git.blob(base, path)), "head_sha256": sha256_hex(git.blob(head, path))}
        for path in DERIVED_ROLES
    }, roles


def check_inventory(
    base_doc: dict[str, Any], head_doc: dict[str, Any], new_primaries: set[str], errors: list[str]
) -> None:
    try:
        datetime.fromisoformat(head_doc["generated_at"])
    except (KeyError, TypeError, ValueError):
        errors.append(f"{INVENTORY_PATH}: generated_at is not an ISO timestamp")
    base_by_file = {entry["file"]: entry for entry in base_doc["bundles"]}
    head_by_file = {entry["file"]: entry for entry in head_doc["bundles"]}
    if len(head_by_file) != len(head_doc["bundles"]):
        errors.append(f"{INVENTORY_PATH}: duplicate inventory entries")
    if head_by_file.keys() - base_by_file.keys() != new_primaries:
        errors.append(f"{INVENTORY_PATH}: added entries differ from the new primary files")
    for path, entry in base_by_file.items():
        if head_by_file.get(path) != entry:
            errors.append(f"{INVENTORY_PATH}: existing entry {path} is removed or changed")


class RankSlot(NamedTuple):
    rank: Any
    total: Any
    cohort: Any
    awaits_platform: bool


def may_replace(old: RankSlot, new: RankSlot, joined_cohorts: set[Any]) -> bool:
    if isinstance(old.rank, int) == isinstance(new.rank, int):
        return old.awaits_platform == new.awaits_platform
    return old.awaits_platform and not new.awaits_platform and new.cohort in joined_cohorts


def split_ranks(entry: Any, below_minimum: str) -> tuple[Any, dict[tuple[str, str], RankSlot]]:
    stripped = deepcopy(entry)
    slots: dict[tuple[str, str], RankSlot] = {}
    for section in ("today", "rule"):
        ranks = stripped.get(section, {}).get("ranks") if isinstance(stripped, dict) else None
        for lane, rank in ranks.items() if isinstance(ranks, dict) else ():
            if isinstance(rank, dict):
                awaits_platform = rank.get("exclusion_reason") == below_minimum
                if awaits_platform:
                    rank["exclusion_reason"] = None
                slots[(section, lane)] = RankSlot(
                    rank.pop("rank", None), rank.pop("total", None), rank.get("cohort"), awaits_platform
                )
    return stripped, slots


def check_compliance(
    base_doc: dict[str, Any], head_doc: dict[str, Any], new_primaries: set[str], errors: list[str]
) -> dict[str, Any]:
    if base_doc.get("schema_version") != head_doc.get("schema_version"):
        errors.append(f"{COMPLIANCE_PATH}: schema_version changed")
    base_results = base_doc.get("results", {})
    head_results = head_doc.get("results", {})
    for name in sorted(set(base_results) - set(head_results)):
        errors.append(f"{COMPLIANCE_PATH}: withdraws {name}")
    added = set(head_results) - set(base_results)
    if added != new_primaries:
        errors.append(f"{COMPLIANCE_PATH}: added results differ from the new primary files")
    for name in sorted(added & new_primaries):
        if head_results[name].get("identity") is None:
            errors.append(f"{COMPLIANCE_PATH}: Explorer skipped new primary {name}")
    below_minimum = load_compliance_module().BELOW_COHORT_MINIMUM
    joined_cohorts = {
        slot.cohort
        for name in added & new_primaries
        for slot in split_ranks(head_results[name], below_minimum)[1].values()
        if isinstance(slot.rank, int)
    }
    reranked: list[list[str]] = []
    for name in sorted(set(base_results) & set(head_results)):
        old, old_slots = split_ranks(base_results[name], below_minimum)
        new, new_slots = split_ranks(head_results[name], below_minimum)
        if old != new or set(old_slots) != set(new_slots):
            errors.append(f"{COMPLIANCE_PATH}: {name} changes more than rank and total")
            continue
        if not all(may_replace(old_slots[key], new_slots[key], joined_cohorts) for key in old_slots):
            errors.append(f"{COMPLIANCE_PATH}: {name} gains or loses a rank")
        if old_slots != new_slots:
            reranked.append([name, digest_of(base_results[name]), digest_of(head_results[name])])
    return {"results_reranked": len(reranked), "results_reranked_sha256": digest_of(reranked)}


def check_ledger(
    git: Git,
    base: str,
    head: str,
    accepted_ref: str,
    accepted_sha: str,
    errors: list[str],
) -> dict[str, Any]:
    base_ledger = json_object(git.blob(base, LEDGER_PATH), f"base {LEDGER_PATH}")
    head_ledger = json_object(git.blob(head, LEDGER_PATH), f"head {LEDGER_PATH}")
    base_source = str(base_ledger.get("source"))
    source = str(head_ledger.get("source"))
    if not (COMMIT_RE.fullmatch(base_source) and COMMIT_RE.fullmatch(source)):
        raise Refusal(f"{LEDGER_PATH}: base and head ledgers must record immutable source commits")
    if git.commit(source) != source or not git.is_ancestor(source, accepted_sha):
        raise Refusal(f"{LEDGER_PATH}: head source {source} is not reachable from {accepted_ref}")
    if not git.is_ancestor(base_source, source):
        raise Refusal(f"{LEDGER_PATH}: head source {source} is older than base source {base_source}")
    ledger_module = load_ledger_module()
    try:
        expected = ledger_module.build_seed(source, repo_root=git.repo, main_ref=head, expect_source=source)
    except (ledger_module.LedgerSeedError, subprocess.CalledProcessError, OSError) as exc:
        raise Refusal(f"{LEDGER_PATH}: regeneration failed: {exc}") from exc
    expected["source_ref"] = expected["source_resolved_from"] = accepted_ref
    expected["main_source"] = LEDGER_MAIN_SOURCE
    for field in LEDGER_FREE_FIELDS:
        try:
            if datetime.fromisoformat(head_ledger.pop(field, None)).tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f"{LEDGER_PATH}: {field} is not an ISO timestamp")
        expected.pop(field)
    if digest_of(head_ledger) != digest_of(expected):
        errors.append(f"{LEDGER_PATH}: differs from the regenerated candidate ledger")
    return {"source": source, "source_advanced": source != base_source, "count": expected["count"]}


def check_regenerated_metadata(
    git: Git, head: str, inventory: dict[str, Any], compliance_bytes: bytes, errors: list[str]
) -> None:
    inventory_module = load_repo_module("scripts/generate_corpus_inventory.py")
    compliance_module = load_compliance_module()
    corpus_module = load_repo_module("results-data/validate_corpus.py")
    with tempfile.TemporaryDirectory(prefix="seed-intake-") as directory:
        bundles = Path(directory)
        git.project_bundle_data(head, bundles)
        computed_inventory = inventory_module.generate_inventory(bundles)
        inventory.pop("generated_at")
        computed_inventory.pop("generated_at")
        if digest_of(inventory) != digest_of(computed_inventory):
            errors.append(f"{INVENTORY_PATH}: differs from the regenerated candidate inventory")
        snapshot, medians = compliance_module._compute(bundles)
        if compliance_bytes != compliance_module.render(snapshot, medians).encode("utf-8"):
            errors.append(f"{COMPLIANCE_PATH}: differs from the regenerated candidate compliance snapshot")
        if unreferenced := compliance_module.unreferenced_ranked_cohorts(snapshot):
            errors.append(f"{COMPLIANCE_PATH}: ranked cohorts have no row-count reference: {unreferenced}")
        if not errors and corpus_module.main(bundles) != 0:
            errors.append("candidate bundle data fails corpus validation")


def verify(args: argparse.Namespace, report: dict[str, Any], errors: list[str]) -> None:
    git = Git(Path(args.repo).resolve())
    if git.run("replace", "-l").stdout:
        raise Refusal("replace refs are not allowed in the verifier repository")
    for label, value in (("base", args.base), ("head", args.head)):
        if not COMMIT_RE.fullmatch(value) or git.commit(value) != value:
            raise Refusal(f"--{label} must be a full lowercase 40-hex commit SHA")
    if not git.is_ancestor(args.base, args.head):
        raise Refusal("base is not an ancestor of head")
    accepted_sha = git.commit(args.accepted_ref)
    if args.expect_accepted_source and accepted_sha != args.expect_accepted_source:
        raise Refusal(f"accepted ref resolves to {accepted_sha}, expected {args.expect_accepted_source}")
    report["accepted"] = {"ref": args.accepted_ref, "sha": accepted_sha}

    cells = scan_cells(Path(args.artifacts), archives=args.archives)
    new_files = collect_new_files(cells, errors, git, args.base, producer_fingerprint_version(git, args.base))
    if not new_files:
        errors.append("no new seed files: refusing a vacuous pass")
    report["cells"] = {cell.label: cell.reason for cell in sorted(cells, key=lambda item: item.label)}
    report["new_files"] = {path: sha256_hex(data) for path, data in sorted(new_files.items())}
    report["derived"], roles = check_diff(git, args.base, args.head, new_files, errors)
    new_primaries = {
        path[len(BUNDLES_PREFIX) :] for path in new_files if file_role(path.rpartition("/")[2]) == "primary"
    }
    inventory = json_object(git.blob(args.head, INVENTORY_PATH), f"head {INVENTORY_PATH}")
    compliance_bytes = git.blob(args.head, COMPLIANCE_PATH)
    check_inventory(
        json_object(git.blob(args.base, INVENTORY_PATH), f"base {INVENTORY_PATH}"),
        inventory,
        new_primaries,
        errors,
    )
    report["compliance"] = check_compliance(
        json_object(git.blob(args.base, COMPLIANCE_PATH), f"base {COMPLIANCE_PATH}"),
        json_object(compliance_bytes, f"head {COMPLIANCE_PATH}"),
        new_primaries,
        errors,
    )
    report["ledger"] = check_ledger(git, args.base, args.head, args.accepted_ref, accepted_sha, errors)
    if not errors:
        check_regenerated_metadata(git, args.head, inventory, compliance_bytes, errors)
    if not errors:
        report["roles"] = roles


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify a scheduled seed-corpus candidate against trusted artifacts.")
    parser.add_argument("--base", required=True, help="Trusted base commit SHA")
    parser.add_argument("--head", required=True, help="Candidate head commit SHA")
    parser.add_argument("--artifacts", required=True, help="Directory of seed-bundle and seed-status artifacts")
    parser.add_argument(
        "--archives", action="store_true", help="Read the downloaded ZIP archives without extracting them"
    )
    parser.add_argument("--report", required=True, help="Path of the machine-readable JSON report")
    parser.add_argument("--repo", default=".", help="Trusted checkout holding both commits (default: .)")
    parser.add_argument("--accepted-ref", default="origin/develop", help="Trusted accepted-results ref")
    parser.add_argument(
        "--expect-accepted-source", default=None, help="Fail unless the accepted ref resolves to this SHA"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    errors: list[str] = []
    report: dict[str, Any] = {"report_version": REPORT_VERSION, "base": args.base, "head": args.head}
    try:
        verify(args, report, errors)
    except (Refusal, BadZipFile, OSError, KeyError, TypeError, AttributeError, ValueError, RecursionError) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    report["errors"] = sorted(set(errors))
    report["status"] = "fail" if errors else "pass"
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for error in report["errors"]:
        print(f"ERROR {error}", file=sys.stderr)
    print(f"seed intake verification: {report['status']} ({len(report['errors'])} errors) -> {report_path}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
