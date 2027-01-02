from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from scripts import gh_transient
from scripts.sql_execution_gate import translation_report
from scripts.sql_execution_gate.engines import ENGINE_CLASSES
from scripts.sql_execution_gate.gate import DEFAULT_BENCHMARKS, load_expected

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path(".github/sqlglot-delivery.json")
PIN = "benchbox/_vendor/sqlglot.json"
BASELINE = "scripts/sqlglot_runtime_baseline.json"
LICENSE_NOTICE = "benchbox/_vendor/SQLGLOT_LICENSE.txt"
CORPUS_DIR = "tests/unit/sql_compat/golden_corpus/recorded"
CORPUS_MODULE = "tests.unit.sql_compat.golden_corpus"
MAX_LISTED_CASES = 20
MAX_DIFF_CHARS = 1500
MAX_INDEX_CHARS = 12000
MAX_TRANSLATION_SECTION_CHARS = 25000
DIFF_CONTEXT_TOKENS = 8
TRANSLATION_HEADING = "## Translated query changes"
TRANSLATION_FILE = "translation-changes.json"
MAX_OUTPUT_CHARS = 600
MAX_SECTION_CHARS = 30000
MAX_NAME_CHARS = 200
KILL_SWITCH = "SQLGLOT_DELIVERY_ENABLED"
HOLD_LABEL = "no-auto-merge"
EVIDENCE_HEADING = "## Execution evidence required"
EVIDENCE_REFUSAL = f"the body does not record that CI executes every changed translation; the {HOLD_LABEL} hold applies"
EXECUTED_PLATFORMS = {
    {"postgres": "postgresql"}.get(engine.name, engine.name): engine.name for engine in ENGINE_CLASSES
}
MAX_CHECKLIST_CHARS = 18000
BOT_NAME = "benchbox-bot"
BOT_EMAIL = "bot@benchbox.dev"
PLAN_FILE = "plan.json"
PULL_REQUEST_FILE = "pull-request.json"
BUNDLE_FILE = "adoption.bundle"
RECORD_FILE = "delivery.json"
SUMS_FILE = "SHA256SUMS"
EXIT_EXCEPTION = 3
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
RECEIPT_RE = re.compile(r"^delivered benchbox-sqlglot (\d+\.\d+\.\d+\.\d+) sha256:([0-9a-f]{64})$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ARCHIVE_RE = re.compile(r"^benchbox/_vendor/benchbox_sqlglot-\d+\.\d+\.\d+\.\d+-py3-none-any\.whl\.zip$")
CORPUS_FILE_RE = re.compile(re.escape(CORPUS_DIR) + r"/[A-Za-z0-9_]+\.json")
MARKER_RE = re.compile(r"<!-- sqlglot-delivery: (\{[^\n]*?\}) -->")
UNEXECUTED_KEY = "unexecuted"
MARKER_KEYS = ("baseSha", "forkSha", "headSha", "runAttempt", "runId", "sha256", "upstreamSha", "version")
GREEN_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
Runner = Callable[[Sequence[str], Path | None, Mapping[str, str] | None], "subprocess.CompletedProcess[str]"]


class DeliveryError(Exception):
    pass


class RateLimited(DeliveryError):
    pass


class ProducerException(DeliveryError):
    pass


def request_failure(message: str, detail: str) -> DeliveryError:
    transient = gh_transient.classify(detail)
    limited = transient is not None and transient.kind == gh_transient.RATE_LIMIT
    return (RateLimited if limited else DeliveryError)(message)


class Api(Protocol):
    def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any: ...

    def download(self, path: str) -> bytes: ...


def default_budget() -> gh_transient.Budget:
    return gh_transient.Budget(gh_transient.DEFAULT_BUDGET_SECONDS)


def run_gh_bytes(command: list[str], payload: str | None = None) -> tuple[int, bytes, str]:
    data = None if payload is None else payload.encode()
    result = subprocess.run(command, input=data, capture_output=True, check=False)
    return result.returncode, result.stdout, result.stderr.decode(errors="replace")


class GhApi:
    def __init__(
        self,
        new_budget: Callable[[], gh_transient.Budget] = default_budget,
        run_once: Callable[[list[str], str | None], tuple[int, bytes, str]] = run_gh_bytes,
    ) -> None:
        self.new_budget = new_budget
        self.run_once = run_once

    def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        command = ["gh", "api", "--method", method, path]
        for key, value in (params or {}).items():
            command += ["-f", f"{key}={value}"]
        payload = None
        if body is not None:
            command += ["--input", "-"]
            payload = json.dumps(body)
        read = method == "GET" or (path == "graphql" and str((body or {}).get("query", "")).startswith("query"))
        captured: list[str] = []

        def run(cmd: list[str]) -> tuple[int, str]:
            code, stdout, detail = self.run_once(cmd, payload)
            out = stdout.decode("utf-8", "replace")
            captured[:] = [out]
            return code, (detail.strip() or out.strip()) if code else out

        retrying = gh_transient.RetryingRunner(
            run,
            self.new_budget(),
            kinds=frozenset({gh_transient.SERVER_ERROR}),
            retryable=lambda _: read,
        )
        code, detail = retrying(command)
        if code:
            raise request_failure(f"{method} {path} failed: {detail.strip()[-400:]}", detail)
        return json.loads(captured[0]) if captured[0].strip() else None

    def download(self, path: str) -> bytes:
        captured: list[bytes] = []

        def run(command: list[str]) -> tuple[int, str]:
            code, stdout, detail = self.run_once(command, None)
            captured[:] = [stdout]
            return code, detail if code else stdout.decode("utf-8", "replace")

        code, detail = gh_transient.RetryingRunner(run, self.new_budget())(["gh", "api", path])
        if code:
            raise request_failure(f"GET {path} failed: {detail.strip()[:400]}", detail)
        return captured[0]


@dataclass(frozen=True)
class Suppression:
    version: str
    sha256: str
    fork_sha: str | None


@dataclass(frozen=True)
class Config:
    producer: str
    workflow_path: str
    branch: str
    events: tuple[str, ...]
    artifact_prefix: str
    record_schema: int
    record_kind: str
    consumer: str
    base: str
    branch_prefix: str
    disarm_actors: tuple[str, ...]
    suppressed: tuple[Suppression, ...]

    def suppression(self, version: str, digest: str) -> Suppression | None:
        return next((item for item in self.suppressed if (item.version, item.sha256) == (version, digest)), None)

    @property
    def workflow_file(self) -> str:
        return PurePosixPath(self.workflow_path).name


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        producer, consumer, record = raw["producer"], raw["consumer"], raw["producer"]["record"]
        suppressed = []
        for entry in raw["suppressed"]:
            version, digest, fork_sha = entry["version"], entry["sha256"], entry.get("forkSha")
            if (
                not isinstance(version, str)
                or not VERSION_RE.fullmatch(version)
                or not isinstance(digest, str)
                or not SHA256_RE.fullmatch(digest)
                or not (fork_sha is None or (isinstance(fork_sha, str) and SHA1_RE.fullmatch(fork_sha)))
                or not str(entry["reason"]).strip()
            ):
                raise ValueError("a suppressed entry needs version, sha256 and a reason (forkSha is optional)")
            suppressed.append(Suppression(version, digest, fork_sha))
        config = Config(
            producer=producer["repository"],
            workflow_path=producer["workflowPath"],
            branch=producer["branch"],
            events=tuple(producer["events"]),
            artifact_prefix=producer["artifactPrefix"],
            record_schema=record["schema"],
            record_kind=record["kind"],
            consumer=consumer["repository"],
            base=consumer["base"],
            branch_prefix=consumer["branchPrefix"],
            disarm_actors=tuple(consumer["trunkRedDisarmActors"]),
            suppressed=tuple(suppressed),
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise DeliveryError(f"unreadable delivery trust root {path}: {error}") from error
    if raw.get("schema") != 1 or not config.events or not config.artifact_prefix:
        raise DeliveryError(f"unsupported delivery trust root {path}")
    return config


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    return (os.environ if environ is None else environ).get(KILL_SWITCH, "") == "true"


def version_key(version: str) -> tuple[int, ...]:
    if not VERSION_RE.fullmatch(version):
        raise DeliveryError(f"not a four-part runtime version: {version!r}")
    return tuple(int(part) for part in version.split("."))


def require(condition: bool, message: str) -> None:
    if not condition:
        raise DeliveryError(message)


def paged(api: Api, path: str, key: str | None = None, params: Mapping[str, Any] | None = None) -> list[Any]:
    items: list[Any] = []
    total: int | None = None
    page = 1
    while True:
        data = api.request("GET", path, {**(params or {}), "per_page": 100, "page": page})
        if key is None:
            batch = data
        else:
            batch = data[key]
            total = data.get("total_count", total)
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    if total is not None and total != len(items):
        raise DeliveryError(f"{path} listed {len(items)} items but reports total_count {total}; refusing partial data")
    return items


def same_repository(left: object, right: str) -> bool:
    return isinstance(left, str) and left.casefold() == right.casefold()


def trusted_run(run: Mapping[str, Any], config: Config) -> bool:
    paths = {config.workflow_path, f"{config.workflow_path}@refs/heads/{config.branch}"}
    return (
        run.get("path") in paths
        and run.get("head_branch") == config.branch
        and run.get("event") in config.events
        and same_repository((run.get("repository") or {}).get("full_name"), config.producer)
        and same_repository((run.get("head_repository") or {}).get("full_name"), config.producer)
    )


@dataclass(frozen=True)
class Receipt:
    version: str
    sha256: str
    run: Mapping[str, Any]
    attempt: int
    job_name: str

    @property
    def order(self) -> tuple[int, int]:
        return (int(self.run["id"]), self.attempt)


RUN_CHECKS_QUERY = (
    "query($ids:[ID!]!){nodes(ids:$ids){... on CheckSuite"
    "{checkRuns(first:100,filterBy:{checkType:ALL}){pageInfo{hasNextPage} nodes{name}}}}}"
)


def runs_to_read(api: Api, runs: Sequence[Mapping[str, Any]]) -> set[int]:
    wanted: set[int] = set()
    for start in range(0, len(runs), 100):
        batch = runs[start : start + 100]
        variables = {"ids": [run["check_suite_node_id"] for run in batch]}
        response = api.request("POST", "graphql", body={"query": RUN_CHECKS_QUERY, "variables": variables})
        nodes = (response.get("data") or {}).get("nodes") or []
        require(not response.get("errors") and len(nodes) == len(batch), "producer check runs are unreadable")
        for run, node in zip(batch, nodes):
            checks = (node or {}).get("checkRuns")
            require(checks is not None, f"producer run {run['id']} check runs are unreadable")
            if (
                int(run["run_attempt"]) > 1
                or checks["pageInfo"]["hasNextPage"]
                or any(RECEIPT_RE.fullmatch(str(check["name"])) for check in checks["nodes"])
            ):
                wanted.add(int(run["id"]))
    return wanted


def collect_receipts(api: Api, config: Config) -> tuple[list[Receipt], int]:
    runs = paged(api, f"repos/{config.producer}/actions/workflows/{config.workflow_file}/runs", "workflow_runs")
    trusted = [run for run in runs if trusted_run(run, config)]
    wanted = runs_to_read(api, trusted)
    receipts: list[Receipt] = []
    for run in trusted:
        if int(run["id"]) not in wanted:
            continue
        for attempt in range(1, int(run["run_attempt"]) + 1):
            jobs = paged(api, f"repos/{config.producer}/actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs")
            for job in jobs:
                match = RECEIPT_RE.fullmatch(str(job.get("name")))
                if match and job.get("status") == "completed" and job.get("conclusion") == "success":
                    receipts.append(Receipt(match.group(1), match.group(2), run, attempt, job["name"]))
    return receipts, len(runs) - len(trusted)


def sums_table(text: str) -> dict[str, str]:
    table: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split(None, 1)
        require(len(fields) == 2 and SHA256_RE.fullmatch(fields[0]) is not None, "SHA256SUMS has a malformed line")
        name = fields[1].strip().removeprefix("*")
        require(name not in table, f"SHA256SUMS lists {name} twice")
        table[name] = fields[0]
    return table


def verify_delivery(
    archive: bytes, receipt: Receipt, artifact_name: str, config: Config
) -> tuple[dict[str, Any], bytes, str]:
    run = receipt.run
    try:
        bundle = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as error:
        raise DeliveryError(f"delivery artifact {artifact_name} is not a zip archive") from error
    with bundle:
        names = bundle.namelist()
        require(len(names) == len(set(names)), "delivery artifact has duplicate members")
        for name in names:
            parts = PurePosixPath(name).parts
            require(len(parts) == 1 and name not in {"", ".", ".."} and "\\" not in name, f"unsafe member {name!r}")
        require(RECORD_FILE in names and SUMS_FILE in names, "delivery artifact lacks its record or SHA256SUMS")
        try:
            record = json.loads(bundle.read(RECORD_FILE))
        except ValueError as error:
            raise DeliveryError("delivery.json is not valid JSON") from error
        require(isinstance(record, dict), "delivery.json is not an object")
        require(record.get("schema") == config.record_schema, "delivery record schema is not trusted")
        require(record.get("kind") == config.record_kind, "delivery record kind is not trusted")
        require(record.get("version") == receipt.version, "delivery record version differs from the receipt")
        wheel = record.get("wheel")
        require(isinstance(wheel, dict), "delivery record has no wheel")
        filename = f"benchbox_sqlglot-{receipt.version}-py3-none-any.whl"
        require(wheel.get("filename") == filename, "delivery record wheel filename is unexpected")
        require(wheel.get("sha256") == receipt.sha256, "delivery record wheel hash differs from the receipt")
        for key in ("forkSha", "upstreamSha"):
            require(
                isinstance(record.get(key), str) and SHA1_RE.fullmatch(record[key]) is not None,
                f"delivery record {key} is not a commit",
            )
        source, delivery = record.get("source"), record.get("delivery")
        require(isinstance(source, dict) and isinstance(delivery, dict), "delivery record lacks source or delivery")
        require(same_repository(source.get("repository"), config.producer), "delivery record source repository")
        require(same_repository(delivery.get("repository"), config.producer), "delivery record repository")
        require(delivery.get("workflowPath") == config.workflow_path, "delivery record workflow path")
        require(delivery.get("runId") == run["id"], "delivery record run id differs from the trusted run")
        require(delivery.get("runAttempt") == receipt.attempt, "delivery record attempt differs from the receipt")
        require(
            delivery.get("ref") in {config.branch, f"refs/heads/{config.branch}"}, "delivery record ref is not trusted"
        )
        require(
            delivery.get("event") == run.get("event") and delivery.get("event") in config.events,
            "delivery record event is not trusted",
        )
        require(delivery.get("commit") == run.get("head_sha"), "delivery record commit differs from the run")
        require(delivery.get("jobName") == receipt.job_name, "delivery record job differs from the receipt")
        require(delivery.get("artifactName") == artifact_name, "delivery record artifact name differs")
        sums = sums_table(bundle.read(SUMS_FILE).decode("utf-8"))
        sdist = record.get("sdist")
        expected_members = {RECORD_FILE, SUMS_FILE, filename}
        if sdist is not None:
            require(isinstance(sdist, dict) and sdist.get("filename") in sums, "delivery sdist is not in SHA256SUMS")
            expected_members.add(sdist["filename"])
            require(sums[sdist["filename"]] == sdist.get("sha256"), "delivery sdist hash differs from SHA256SUMS")
        require(set(names) == expected_members, "delivery artifact members differ from the record")
        require(set(sums) == expected_members - {RECORD_FILE, SUMS_FILE}, "SHA256SUMS differs from the record")
        for name, digest in sums.items():
            require(hashlib.sha256(bundle.read(name)).hexdigest() == digest, f"{name} does not match SHA256SUMS")
        wheel_bytes = bundle.read(filename)
    require(sums[filename] == receipt.sha256, "SHA256SUMS wheel hash differs from the receipt")
    require(hashlib.sha256(wheel_bytes).hexdigest() == receipt.sha256, "wheel bytes do not match the receipt hash")
    require(wheel.get("size") == len(wheel_bytes), "delivery record wheel size differs from the wheel")
    return record, wheel_bytes, filename


def locate_and_verify(api: Api, config: Config, candidates: Sequence[Receipt]) -> dict[str, Any]:
    for receipt in sorted(candidates, key=lambda item: item.order, reverse=True):
        run_id = int(receipt.run["id"])
        name = f"{config.artifact_prefix}{receipt.attempt}"
        artifacts = paged(api, f"repos/{config.producer}/actions/runs/{run_id}/artifacts", "artifacts")
        found = [
            item
            for item in artifacts
            if item.get("name") == name
            and not item.get("expired")
            and (item.get("workflow_run") or {}).get("id") == run_id
        ]
        if not found:
            continue
        artifact = max(found, key=lambda item: int(item["id"]))
        archive = api.download(f"repos/{config.producer}/actions/artifacts/{artifact['id']}/zip")
        require(len(archive) <= MAX_ARTIFACT_BYTES, f"delivery artifact {name} is implausibly large")
        digest = artifact.get("digest")
        if digest is not None:
            require(digest == f"sha256:{hashlib.sha256(archive).hexdigest()}", f"artifact {name} digest mismatch")
        record, wheel, filename = verify_delivery(archive, receipt, name, config)
        return {
            "receipt": receipt,
            "record": record,
            "wheel": wheel,
            "filename": filename,
            "artifact": artifact,
            "archive": archive,
        }
    raise DeliveryError(
        f"no unexpired {config.artifact_prefix}<attempt> artifact exists for benchbox-sqlglot {candidates[0].version} "
        f"sha256:{candidates[0].sha256} in {config.producer}; rerun the producer delivery so core can verify it"
    )


def exception_message(config: Config, subject: str, detail: str) -> str:
    return (
        f"Producer exception: {subject}. {detail}. The producer guarantees one wheel hash per version; core refuses "
        f"to adopt or skip it. Resolve it in https://github.com/{config.producer} (publish a corrected newer "
        "version); core opens no issue for it."
    )


def build_plan(api: Api, config: Config, pin: Mapping[str, Any], out_dir: Path | None = None) -> dict[str, Any]:
    receipts, untrusted = collect_receipts(api, config)
    by_version: dict[str, dict[str, list[Receipt]]] = {}
    for receipt in receipts:
        by_version.setdefault(receipt.version, {}).setdefault(receipt.sha256, []).append(receipt)
    pinned = {"version": pin["version"], "sha256": pin["sha256"]}
    base = {"pin": pinned, "untrustedRuns": untrusted}

    def collision(version: str) -> dict[str, Any] | None:
        hashes = by_version.get(version, {})
        if len(hashes) < 2:
            return None
        listing = "; ".join(
            f"sha256:{digest} in run {max(items, key=lambda item: item.order).run['id']}"
            for digest, items in sorted(hashes.items())
        )
        message = exception_message(config, f"benchbox-sqlglot {version} has two wheel hashes", listing)
        return {**base, "state": "exception", "message": message}

    pinned_collision = collision(pin["version"])
    if pinned_collision is not None:
        return pinned_collision
    same = by_version.get(pin["version"])
    if same is not None and pin["sha256"] not in same:
        subject = (
            f"core pins benchbox-sqlglot {pin['version']} as sha256:{pin['sha256']} but the producer delivered "
            f"sha256:{next(iter(same))}"
        )
        detail = "The pinned wheel is not the delivered one."
        return {**base, "state": "exception", "message": exception_message(config, subject, detail)}
    skipped: list[dict[str, str]] = []
    for version in sorted(
        (v for v in by_version if version_key(v) > version_key(pin["version"])), key=version_key, reverse=True
    ):
        candidate_collision = collision(version)
        if candidate_collision is not None:
            return candidate_collision
        digest, candidates = next(iter(by_version[version].items()))
        suppression = config.suppression(version, digest)
        if suppression is not None:
            entry = {"version": version, "sha256": digest}
            if suppression.fork_sha:
                entry["forkSha"] = suppression.fork_sha
            skipped.append(entry)
            continue
        found = locate_and_verify(api, config, candidates)
        record = found["record"]
        receipt = found["receipt"]
        result = {
            **base,
            "state": "adopt",
            "skippedSuppressed": skipped,
            "expected": {
                "version": version,
                "forkSha": record["forkSha"],
                "upstreamSha": record["upstreamSha"],
                "sha256": digest,
                "wheel": found["filename"],
            },
            "producer": {
                "repository": config.producer,
                "runId": receipt.run["id"],
                "runAttempt": receipt.attempt,
                "jobName": receipt.job_name,
                "artifactId": found["artifact"]["id"],
                "artifactName": f"{config.artifact_prefix}{receipt.attempt}",
                "runUrl": f"https://github.com/{config.producer}/actions/runs/{receipt.run['id']}",
            },
        }
        if out_dir is not None:
            (out_dir / found["filename"]).write_bytes(found["wheel"])
            (out_dir / RECORD_FILE).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        return result
    return {**base, "state": "current", "skippedSuppressed": skipped}


def write_output(name: str, value: str) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def run_plan(api: Api, config: Config, root: Path, out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    pin = json.loads((root / PIN).read_text(encoding="utf-8"))
    try:
        plan = build_plan(api, config, pin, out_dir)
    except RateLimited as error:
        write_output("state", "deferred")
        print(f"::warning::SQLGlot delivery: nothing was checked or proposed; try again later. {error}")
        return 0
    (out_dir / PLAN_FILE).write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    write_output("plan_digest", plan_digest(out_dir, git(root, "rev-parse", "HEAD")))
    write_output("state", plan["state"])
    write_output("version", plan.get("expected", {}).get("version", ""))
    print(json.dumps(plan, indent=2))
    if plan["state"] == "exception":
        print(f"::error::{plan['message']}", file=sys.stderr)
        return EXIT_EXCEPTION
    return 0


def run(
    args: Sequence[str], cwd: Path | None = None, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, **env} if env else None
    return subprocess.run(list(args), cwd=cwd, env=environment, capture_output=True, text=True, check=False)


def git(clone: Path, *args: str, env: Mapping[str, str] | None = None, strip: bool = True) -> str:
    result = run(["git", *args], clone, env)
    if result.returncode:
        raise DeliveryError(f"git {' '.join(args[:2])} failed: {result.stderr.strip()[-400:]}")
    return result.stdout.strip() if strip else result.stdout


def authorization(token: str) -> dict[str, str]:
    if not token:
        return {}
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {encoded}",
    }


def branch_for(config: Config, version: str, retry: int = 0) -> str:
    return f"{config.branch_prefix}{version}" + (f"-retry{retry}" if retry else "")


def title_for(version: str) -> str:
    return f"chore(deps): adopt benchbox-sqlglot {version}"


def render_marker(values: Mapping[str, Any]) -> str:
    return (
        "<!-- sqlglot-delivery: "
        + json.dumps(
            {key: values[key] for key in (*MARKER_KEYS, UNEXECUTED_KEY) if key in values}, separators=(",", ":")
        )
        + " -->"
    )


def parse_marker(body: str | None) -> dict[str, Any] | None:
    match = MARKER_RE.search(body or "")
    if match is None:
        return None
    try:
        marker = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(marker, dict) or sorted(set(marker) - {UNEXECUTED_KEY}) != list(MARKER_KEYS):
        return None
    patterns = (
        ("version", VERSION_RE),
        ("forkSha", SHA1_RE),
        ("upstreamSha", SHA1_RE),
        ("sha256", SHA256_RE),
        ("headSha", SHA1_RE),
        ("baseSha", SHA1_RE),
    )
    if any(not isinstance(marker[key], str) or pattern.fullmatch(marker[key]) is None for key, pattern in patterns):
        return None
    if any(isinstance(marker[key], bool) or not isinstance(marker[key], int) for key in ("runId", "runAttempt")):
        return None
    return marker


def marker_for(plan: Mapping[str, Any], head: str, base: str) -> dict[str, Any]:
    expected, producer = plan["expected"], plan["producer"]
    return {
        "version": expected["version"],
        "forkSha": expected["forkSha"],
        "upstreamSha": expected["upstreamSha"],
        "sha256": expected["sha256"],
        "runId": producer["runId"],
        "runAttempt": producer["runAttempt"],
        "headSha": head,
        "baseSha": base,
    }


CorpusChange = dict[str, Any]
TranslationChange = translation_report.TranslationChange
TranslationReporter = Callable[[Path, str, str], list[TranslationChange]]


def fence(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    mark = "`" * max(3, longest + 1)
    return f"{mark}\n{text}\n{mark}"


def clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else f"{text[:limit]}... ({len(text)} characters in all)"


def render_corpus_changes(changes: Sequence[CorpusChange]) -> str:
    if not changes:
        return ""
    per_area: dict[str, int] = {}
    for change in changes:
        per_area[change["area"]] = per_area.get(change["area"], 0) + 1
    counts = ", ".join(f"{area}: {count}" for area, count in sorted(per_area.items()))
    head = (
        "## Golden corpus changes\n\n"
        f"The delivered runtime changes {len(changes)} recorded case(s) of the fork-versus-legacy golden corpus "
        f"({counts}). The automation re-recorded them in the adoption commit; review each before merging."
    )
    blocks: list[str] = []
    for change in changes[:MAX_LISTED_CASES]:
        before, after = change["before"], change["after"]
        kind = "added" if before is None else "removed" if after is None else "changed"
        area, case = clip(change["area"], MAX_NAME_CHARS), clip(change["case"], MAX_NAME_CHARS)
        lines = [f"\n### `{area}` / `{case}` ({kind})"]
        for field in sorted(set(before or {}) | set(after or {})):
            old, new = (before or {}).get(field), (after or {}).get(field)
            if old == new:
                continue
            lines.append(f"\n{field}, before:\n{fence(clip(old)) if old is not None else '_absent_'}")
            lines.append(f"\n{field}, after:\n{fence(clip(new)) if new is not None else '_absent_'}")
        blocks.append("\n".join(lines))
    listed = 0
    size = len(head)
    for block in blocks:
        if size + len(block) > MAX_SECTION_CHARS:
            break
        size += len(block)
        listed += 1
    note = ""
    if listed < len(changes):
        note = f"\n\nThere are too many to list: the first {listed} follow, and the rest are in the diff."
    return head + note + "".join(blocks[:listed]) + "\n\n"


def translation_diff(change: TranslationChange) -> str:
    before, after = change["before"], change["after"]
    if before is None or after is None:
        added = before is None
        return f"{'added' if added else 'removed'}:\n{fence(clip(after if added else before or '', MAX_DIFF_CHARS))}"
    old, new = before.split(), after.split()
    hunks: list[str] = []
    for tag, old_start, old_end, new_start, new_end in difflib.SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        lead = " ".join(old[max(0, old_start - DIFF_CONTEXT_TOKENS) : old_start])
        trail = " ".join(old[old_end : old_end + DIFF_CONTEXT_TOKENS])
        removed, added = " ".join(old[old_start:old_end]), " ".join(new[new_start:new_end])
        hunks.append(
            f"- {' '.join(filter(None, (lead, removed, trail)))}\n+ {' '.join(filter(None, (lead, added, trail)))}"
        )
    return fence(clip("\n@@\n".join(hunks), MAX_DIFF_CHARS))


def render_translation_changes(changes: Sequence[TranslationChange], limit: int = MAX_TRANSLATION_SECTION_CHARS) -> str:
    if not changes:
        return f"{TRANSLATION_HEADING}\n\nThe delivered runtime changes no translated query on any platform.\n\n"
    per_platform: dict[str, int] = {}
    for change in changes:
        per_platform[change["platform"]] = per_platform.get(change["platform"], 0) + 1
    counts = ", ".join(f"{platform}: {count}" for platform, count in sorted(per_platform.items()))
    head = (
        f"{TRANSLATION_HEADING}\n\n"
        f"The delivered runtime changes the translated SQL of {len(changes)} (platform, benchmark, query) "
        f"entr{'y' if len(changes) == 1 else 'ies'} ({counts}), computed through each platform adapter's production "
        "query path without running any engine. This report is informational and acknowledges nothing."
    )
    index: list[str] = []
    size = len(head)
    for change in changes:
        line = f"\n- `{clip(change['platform'], MAX_NAME_CHARS)}` / `{change['benchmark']}` / `{change['query']}`"
        if size + len(line) > MAX_INDEX_CHARS:
            break
        size += len(line)
        index.append(line)
    note = ""
    if len(index) < len(changes):
        note = (
            f"\n\nThere are too many to list: the first {len(index)} follow, and all of them are in "
            f"`{TRANSLATION_FILE}` of the delivery artifact."
        )
    blocks: list[str] = []
    for change in changes[:MAX_LISTED_CASES]:
        block = (
            f"\n### `{clip(change['platform'], MAX_NAME_CHARS)}` / `{change['benchmark']}` / `{change['query']}`"
            f"\n\n{translation_diff(change)}"
        )
        if size + len(block) > limit:
            break
        size += len(block)
        blocks.append(block)
    return head + note + "\n" + "".join(index) + "\n" + "".join(blocks) + "\n\n"


def read_corpus(root: Path) -> dict[str, dict[str, Any]]:
    directory = root / CORPUS_DIR
    if not directory.is_dir():
        return {}
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("*.json"))}


def corpus_text_problem(path: str, text: str) -> str | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        return f"{path} is not valid JSON"
    if not isinstance(parsed, dict) or not all(
        isinstance(case, str)
        and isinstance(pair, dict)
        and {"fork", "legacy"} <= set(pair)
        and all(isinstance(key, str) and isinstance(value, str) for key, value in pair.items())
        for case, pair in parsed.items()
    ):
        return f"{path} is not a recorded corpus (case id to outputs)"
    if text != json.dumps(parsed, indent=2, sort_keys=True, ensure_ascii=False) + "\n":
        return f"{path} is not in the recorder's canonical format"
    return None


def corpus_at(clone: Path, rev: str) -> dict[str, dict[str, Any]]:
    names = [n for n in git(clone, "ls-tree", "-r", "--name-only", "-z", rev, "--", CORPUS_DIR).split("\0") if n]
    found: dict[str, dict[str, Any]] = {}
    for name in names:
        if CORPUS_FILE_RE.fullmatch(name):
            found[PurePosixPath(name).stem] = json.loads(git(clone, "show", f"{rev}:{name}"))
    return found


def corpus_changes(
    before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]]
) -> list[CorpusChange]:
    changes: list[CorpusChange] = []
    for area in sorted(set(before) | set(after)):
        old, new = before.get(area, {}), after.get(area, {})
        for case in sorted(set(old) | set(new)):
            if old.get(case) != new.get(case):
                changes.append({"area": area, "case": case, "before": old.get(case), "after": new.get(case)})
    return changes


def unexecuted_changes(changes: Sequence[TranslationChange]) -> list[TranslationChange]:
    failing = {
        (entry["benchmark"], entry["query"], entry["engine"]) for entry in load_expected() if entry["check"] == "error"
    }
    return [
        change
        for change in changes
        if change["query"] == "*"
        or change["after"] is None
        or change["benchmark"] not in DEFAULT_BENCHMARKS
        or not any(
            platform in EXECUTED_PLATFORMS
            and (change["benchmark"], change["query"], EXECUTED_PLATFORMS[platform]) not in failing
            for platform in change["platform"].split(",")
        )
    ]


def render_unexecuted_changes(unexecuted: Sequence[TranslationChange]) -> str:
    if not unexecuted:
        return ""
    queries: dict[tuple[str, str], list[str]] = {}
    for change in unexecuted:
        queries.setdefault((change["benchmark"], change["platform"]), []).append(change["query"])
    platforms: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for (benchmark, platform), names in queries.items():
        platforms.setdefault((benchmark, tuple(names)), []).append(platform)
    listed = "".join(
        f"\n- `{benchmark}` on {', '.join(f'`{clip(name, MAX_NAME_CHARS)}`' for name in on)}: "
        f"{', '.join(f'`{query}`' for query in names)}"
        for (benchmark, names), on in platforms.items()
    )
    require(
        len(listed) <= MAX_CHECKLIST_CHARS,
        f"{len(unexecuted)} changed translations that CI does not execute are too many to list in the pull request; "
        "adopt this version by hand",
    )
    return (
        f"{EVIDENCE_HEADING}\n\n"
        f"CI executes translated SQL on this pull request only for {', '.join(DEFAULT_BENCHMARKS)} on "
        f"{', '.join(sorted(EXECUTED_PLATFORMS))}. It does not execute these changed translations, or expects them to "
        f"fail, so the automation applies the `{HOLD_LABEL}` hold instead of arming. "
        "The owner clears it: comment here with the evidence for these queries, saying whether it is a dry run "
        "(the SQL is accepted) or a live result (the rows were checked), then remove the label and run "
        "`make pr-arm PR=<number>`. Do not edit this description."
        f"\n{listed}\n\n"
    )


def pull_request_text(
    plan: Mapping[str, Any],
    previous: str,
    head: str,
    base: str,
    corpus: Sequence[CorpusChange] = (),
    translations: Sequence[TranslationChange] = (),
) -> tuple[str, str]:
    expected, producer = plan["expected"], plan["producer"]
    scope = (
        "the runtime pin, the bundled wheel archive, its license notice, the runtime baseline identity and the "
        "recorded golden corpus"
        if corpus
        else "the runtime pin, the bundled wheel archive, its license notice and the runtime baseline identity"
    )
    unexecuted = unexecuted_changes(translations)
    checklist = render_unexecuted_changes(unexecuted)
    body = (
        f"Adopts the verified benchbox-sqlglot {expected['version']} runtime wheel (the pin is {previous}).\n\n"
        f"- Wheel SHA-256: `{expected['sha256']}`\n"
        f"- Fork commit: `{expected['forkSha']}`\n"
        f"- Upstream SQLGlot commit: `{expected['upstreamSha']}`\n"
        f"- Producer delivery: {producer['runUrl']} (attempt {producer['runAttempt']})\n\n"
        f"The change touches only {scope}. The scheduled SQLGlot delivery workflow opened it and keeps at most one such pull "
        "request open. It is armed for merge only through the normal arming checks and never after a human "
        "disables auto-merge or applies the `no-auto-merge` hold. To roll the adoption back, revert it and add "
        "its version and wheel hash to `suppressed` in `.github/sqlglot-delivery.json`.\n\n"
        f"{render_corpus_changes(corpus)}"
        f"{checklist}"
        f"{render_translation_changes(translations, MAX_TRANSLATION_SECTION_CHARS - len(checklist))}"
        f"{render_marker({**marker_for(plan, head, base), UNEXECUTED_KEY: len(unexecuted)})}\n"
    )
    return title_for(expected["version"]), body


def porcelain_paths(root: Path) -> list[str]:
    output = run(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"], root)
    if output.returncode:
        raise DeliveryError(f"git status failed: {output.stderr.strip()[-300:]}")
    paths: list[str] = []
    entries = output.stdout.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC":
            index += 1
    return sorted(paths)


def fragment_for(version: str) -> str:
    return f"changelog.d/sqlglot-fork-{version.replace('.', '-')}.json"


def check_adoption_paths(paths: Sequence[str], version: str) -> None:
    allowed = {PIN, BASELINE, LICENSE_NOTICE, fragment_for(version)}
    extra = sorted(
        path
        for path in paths
        if path not in allowed and not ARCHIVE_RE.fullmatch(path) and not CORPUS_FILE_RE.fullmatch(path)
    )
    require(not extra, f"adoption changed paths outside the allowed set: {', '.join(extra)}")
    archive = f"benchbox/_vendor/benchbox_sqlglot-{version}-py3-none-any.whl.zip"
    missing = sorted({PIN, BASELINE, fragment_for(version), archive} - set(paths))
    require(not missing, f"adoption did not change {', '.join(missing)}")


def default_checks(root: Path) -> None:
    from scripts import adopt_sqlglot_wheel

    adopt_sqlglot_wheel.run_checks(root)


def record_corpus(root: Path, archive: str) -> None:
    env = {"PYTHONPATH": os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH", "")]))}
    probe = run([sys.executable, "-c", "import benchbox._vendor as v; print(v.__path__[-1])"], root, env)
    require(
        probe.returncode == 0 and archive in probe.stdout,
        f"the corpus recorder would not load the delivered runtime {archive}",
    )
    result = run([sys.executable, "-m", CORPUS_MODULE], root, env)
    require(result.returncode == 0, f"recording the golden corpus failed: {result.stderr.strip()[-500:]}")


def adoption_fragment(previous: str, expected: Mapping[str, str]) -> str:
    entry = {
        "category": "changed",
        "breaking": False,
        "text": f"The bundled SQLGlot runtime moves from {previous} to {expected['version']} (fork commit "
        f"`{expected['forkSha'][:12]}`), a verified delivery of the benchbox-sqlglot fork.",
    }
    return json.dumps({"schema": 1, "entries": [entry]}, indent=2) + "\n"


def prepare(
    root: Path,
    plan_dir: Path,
    out_dir: Path,
    config: Config,
    checks: Callable[[Path], None] | None = default_checks,
    recorder: Callable[[Path, str], None] | None = record_corpus,
    reporter: TranslationReporter = translation_report.translation_changes,
) -> dict[str, Any]:
    plan = json.loads((plan_dir / PLAN_FILE).read_text(encoding="utf-8"))
    require(plan.get("state") == "adopt", f"nothing to prepare: the plan state is {plan.get('state')!r}")
    expected = plan["expected"]
    wheel = plan_dir / expected["wheel"]
    require(wheel.is_file(), f"the verified wheel {expected['wheel']} is missing from {plan_dir}")
    require(hashlib.sha256(wheel.read_bytes()).hexdigest() == expected["sha256"], "wheel does not match the plan hash")
    require(not porcelain_paths(root), "the checkout has uncommitted changes; prepare needs a clean trusted checkout")
    pinned = json.loads((root / PIN).read_text(encoding="utf-8"))
    outcomes_before = {
        k: v for k, v in json.loads((root / BASELINE).read_text(encoding="utf-8")).items() if k != "identity"
    }
    base = git(root, "rev-parse", "HEAD")
    from scripts import adopt_sqlglot_wheel

    try:
        adopt_sqlglot_wheel.adopt(
            wheel,
            expected["sha256"],
            root=root,
            checks=checks,
            version=expected["version"],
            fork_sha=expected["forkSha"],
            upstream_sha=expected["upstreamSha"],
        )
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        raise DeliveryError(f"adoption refused: {error}") from error
    fragment = root / fragment_for(expected["version"])
    fragment.parent.mkdir(exist_ok=True)
    fragment.write_text(adoption_fragment(pinned["version"], expected), encoding="utf-8")
    corpus: list[CorpusChange] = []
    if recorder is not None:
        corpus_before = read_corpus(root)
        recorder(root, f"benchbox_sqlglot-{expected['version']}-py3-none-any.whl.zip")
        corpus = corpus_changes(corpus_before, read_corpus(root))
    paths = porcelain_paths(root)
    check_adoption_paths(paths, expected["version"])
    outcomes_after = {
        k: v for k, v in json.loads((root / BASELINE).read_text(encoding="utf-8")).items() if k != "identity"
    }
    require(
        outcomes_after == outcomes_before,
        f"adoption changed expected outcomes in {BASELINE}, not only its identity; adopt this version by hand",
    )
    after = json.loads((root / PIN).read_text(encoding="utf-8"))
    require(after.get("sha256") == expected["sha256"], "the adopted pin hash differs from the expected hash")
    require(after.get("version") == expected["version"], "the adopted pin version differs from the expected version")
    branch = branch_for(config, expected["version"])
    stamp = f"{git(root, 'log', '-1', '--format=%ct', base)} +0000"
    identity = {
        "GIT_AUTHOR_NAME": BOT_NAME,
        "GIT_AUTHOR_EMAIL": BOT_EMAIL,
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_NAME": BOT_NAME,
        "GIT_COMMITTER_EMAIL": BOT_EMAIL,
        "GIT_COMMITTER_DATE": stamp,
    }
    title = title_for(expected["version"])
    git(root, "checkout", "-b", branch)
    for path in paths:
        git(root, "add", "--", path)
    git(root, "-c", "commit.gpgsign=false", "commit", "-m", title, env=identity)
    head = git(root, "rev-parse", "HEAD")
    try:
        translations = reporter(root, base, head)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        raise DeliveryError(f"the translation report failed: {error}") from error
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / TRANSLATION_FILE).write_text(json.dumps(translations, indent=1, sort_keys=True), encoding="utf-8")
    title, body = pull_request_text(plan, pinned["version"], head, base, corpus, translations)
    bundle = out_dir / BUNDLE_FILE
    bundle.unlink(missing_ok=True)
    git(root, "bundle", "create", str(bundle), branch, f"^{base}")
    prepared = {"title": title, "body": body, "branch": branch, "base": base, "head": head, "paths": paths}
    (out_dir / PULL_REQUEST_FILE).write_text(json.dumps(prepared, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(plan_dir / PLAN_FILE, out_dir / PLAN_FILE)
    print(json.dumps(prepared, indent=2))
    return prepared


def check_adoption_metadata(
    clone: Path, base: str, tip: str, expected: Mapping[str, str], pin: Mapping[str, Any], wheel: bytes
) -> None:
    from scripts.adopt_sqlglot_wheel import update_baseline
    from scripts.sync_sqlglot_runtime import PREFIX, inspect_wheel

    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        archive = root / "runtime.zip"
        archive.write_bytes(wheel)
        manifest = inspect_wheel(archive, expected["wheel"])
        require(pin == manifest, "the adoption pin differs from the wheel manifest")
        baseline = root / BASELINE
        baseline.parent.mkdir()
        baseline.write_text(git(clone, "show", f"{base}:{BASELINE}", strip=False), encoding="utf-8")
        update_baseline(root, manifest)
        require(
            git(clone, "show", f"{tip}:{BASELINE}", strip=False) == baseline.read_text(encoding="utf-8"),
            "the adoption baseline differs beyond the verified identity",
        )
        with zipfile.ZipFile(archive) as bundle:
            notice = subprocess.run(["git", "show", f"{tip}:{LICENSE_NOTICE}"], cwd=clone, capture_output=True)
            require(
                notice.returncode == 0 and notice.stdout == bundle.read(PREFIX + "LICENSE"),
                "the adoption notice differs from the wheel license",
            )
    previous = json.loads(git(clone, "show", f"{base}:{PIN}"))["version"]
    require(
        git(clone, "show", f"{tip}:{fragment_for(expected['version'])}", strip=False)
        == adoption_fragment(previous, expected),
        "the adoption changelog differs from the verified delivery",
    )


def commit_problem(
    clone: Path, tip: str, plan: Mapping[str, Any], config: Config, remote: str, base: str
) -> str | None:
    expected = plan["expected"]
    try:
        parents = git(clone, "rev-list", "--parents", "-n", "1", tip).split()[1:]
        if len(parents) != 1:
            return "the adoption commit does not have exactly one parent"
        parent = parents[0]
        if parent != base:
            return "the adoption commit is not based on the prepared base"
        if run(
            ["git", "merge-base", "--is-ancestor", parent, f"refs/remotes/{remote}/{config.base}"], clone
        ).returncode:
            return f"the adoption commit is not based on {config.base}"
        if git(clone, "rev-list", "--count", f"{parent}..{tip}") != "1":
            return "the adoption branch carries more than one commit"
        names = git(clone, "diff", "--name-only", "--no-renames", "-z", parent, tip).split("\0")
        check_adoption_paths([name for name in names if name], expected["version"])
        for name in names:
            if CORPUS_FILE_RE.fullmatch(name):
                problem = corpus_text_problem(name, git(clone, "show", f"{tip}:{name}", strip=False))
                if problem:
                    return problem
        pin = json.loads(git(clone, "show", f"{tip}:{PIN}"))
        for key, wanted in (
            ("version", expected["version"]),
            ("fork_sha", expected["forkSha"]),
            ("upstream_sha", expected["upstreamSha"]),
            ("sha256", expected["sha256"]),
            ("wheel", expected["wheel"]),
            ("archive", expected["wheel"] + ".zip"),
        ):
            if pin.get(key) != wanted:
                return f"the adoption pin {key} differs from the verified delivery"
        archive = f"benchbox/_vendor/{pin['archive']}"
        wheel = subprocess.run(["git", "show", f"{tip}:{archive}"], cwd=clone, capture_output=True, check=False)
        if wheel.returncode or hashlib.sha256(wheel.stdout).hexdigest() != expected["sha256"]:
            return "the bundled wheel differs from the verified delivery"
        check_adoption_metadata(clone, base, tip, expected, pin, wheel.stdout)
    except (DeliveryError, ValueError, KeyError, zipfile.BadZipFile) as error:
        return str(error)
    return None


def remote_head(clone: Path, remote: str, branch: str, env: Mapping[str, str]) -> str | None:
    out = git(clone, "ls-remote", "--heads", remote, f"refs/heads/{branch}", env=env)
    return out.split()[0] if out else None


@dataclass(frozen=True)
class OpenAdoption:
    pull: Mapping[str, Any]
    marker: Mapping[str, Any]

    @property
    def number(self) -> int:
        return int(self.pull["number"])

    @property
    def version(self) -> str:
        return str(self.marker["version"])


EDIT_HISTORY_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
    "{pullRequest(number:$number){userContentEdits(first:100){nodes{editor{login}} pageInfo{hasNextPage}}}}}"
)


def bot_login(login: object) -> str:
    return str(login or "").casefold().removesuffix("[bot]")


def body_editors(api: Api, repo: str, number: int) -> list[str]:
    owner, name = repo.split("/", 1)
    try:
        response = api.request(
            "POST",
            "graphql",
            body={"query": EDIT_HISTORY_QUERY, "variables": {"owner": owner, "name": name, "number": number}},
        )
        edits = response["data"]["repository"]["pullRequest"]["userContentEdits"]
        if edits["pageInfo"]["hasNextPage"]:
            raise DeliveryError("the edit list is longer than one page")
        return [bot_login((node.get("editor") or {}).get("login")) for node in edits["nodes"]]
    except (KeyError, TypeError, AttributeError) as error:
        raise DeliveryError(f"the body edit history of pull request #{number} cannot be read") from error


def pull_problem(api: Api, config: Config, repo: str, login: str, pull: Mapping[str, Any]) -> str | None:
    marker = parse_marker(pull.get("body"))
    if marker is None:
        return "no adoption marker"
    if not same_repository((pull.get("user") or {}).get("login"), login):
        return "not authored by the delivery automation"
    if not same_repository(((pull.get("head") or {}).get("repo") or {}).get("full_name"), repo):
        return "head branch is not in this repository"
    ref = pull["head"]["ref"]
    if not (
        ref == branch_for(config, marker["version"])
        or re.fullmatch(re.escape(branch_for(config, marker["version"])) + r"-retry\d+", ref)
    ):
        return "branch does not match its marker"
    if pull.get("title") != title_for(marker["version"]):
        return "title was edited"
    if pull["head"].get("sha") != marker["headSha"]:
        return "the branch no longer points at the commit the automation pushed"
    commits = paged(api, f"repos/{repo}/pulls/{pull['number']}/commits")
    if len(commits) != 1:
        return "the branch does not carry exactly the automation commit"
    only = commits[0]
    if only.get("sha") != marker["headSha"] or [parent.get("sha") for parent in only.get("parents") or []] != [
        marker["baseSha"]
    ]:
        return "the branch commit is not the one the automation recorded"
    if any(editor != bot_login(login) for editor in body_editors(api, repo, int(pull["number"]))):
        return "the pull request body was edited by someone other than the delivery automation"
    return None


def open_adoptions(
    api: Api, config: Config, repo: str, login: str
) -> tuple[list[OpenAdoption], list[Mapping[str, Any]]]:
    owned: list[OpenAdoption] = []
    foreign: list[Mapping[str, Any]] = []
    pulls = paged(api, f"repos/{repo}/pulls", params={"state": "open", "base": config.base})
    for pull in pulls:
        if not str(pull["head"]["ref"]).startswith(config.branch_prefix):
            continue
        if pull_problem(api, config, repo, login, pull) is None:
            owned.append(OpenAdoption(pull, parse_marker(pull["body"]) or {}))
        else:
            foreign.append(pull)
    return owned, foreign


def labels_of(pull: Mapping[str, Any]) -> set[str]:
    return {str(label["name"]) for label in pull.get("labels") or []}


def is_green(api: Api, repo: str, sha: str) -> bool:
    runs = paged(api, f"repos/{repo}/commits/{sha}/check-runs", "check_runs")
    return bool(runs) and all(
        item.get("status") == "completed" and item.get("conclusion") in GREEN_CONCLUSIONS for item in runs
    )


def version_history(api: Api, config: Config, repo: str, version: str) -> tuple[list[Mapping[str, Any]], int]:
    owner = repo.split("/", 1)[0]
    history: list[Mapping[str, Any]] = []
    index = 0
    while True:
        head = f"{owner}:{branch_for(config, version, index)}"
        pulls = paged(api, f"repos/{repo}/pulls", params={"state": "all", "head": head})
        if not pulls:
            return history, index
        history.extend(pulls)
        index += 1


def can_close(api: Api, repo: str, pull: Mapping[str, Any]) -> bool:
    return (
        not pull.get("auto_merge")
        and HOLD_LABEL not in labels_of(pull)
        and not is_green(api, repo, pull["head"]["sha"])
    )


def covers_delivery(pin: Mapping[str, Any], version: str, digest: str) -> bool:
    if pin["version"] == version:
        require(pin["sha256"] == digest, f"conflicting wheel hashes for benchbox-sqlglot {version}")
    return version_key(pin["version"]) >= version_key(version)


def live_pin(clone: Path, remote: str, base: str, auth: Mapping[str, str]) -> dict[str, Any]:
    ref = f"refs/remotes/{remote}/{base}"
    git(clone, "fetch", remote, f"+refs/heads/{base}:{ref}", env=auth)
    return json.loads(git(clone, "show", f"{ref}:{PIN}"))


TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def proposed_pin(api: Api, source: str, sha: str, number: int) -> dict[str, Any]:
    malformed = f"the {PIN} proposed by pull request #{number} is malformed"
    content = api.request("GET", f"repos/{source}/contents/{PIN}", params={"ref": sha})
    try:
        pin = json.loads(base64.b64decode(content["content"]))
        valid = VERSION_RE.fullmatch(pin["version"]) and SHA256_RE.fullmatch(pin["sha256"])
    except (KeyError, TypeError, ValueError) as error:
        raise DeliveryError(malformed) from error
    require(bool(valid), malformed)
    return pin


def publication_obstacle(
    api: Api, config: Config, repo: str, clone: Path, remote: str, auth: Mapping[str, str], version: str, digest: str
) -> str | None:
    occupied = False
    for pull in paged(api, f"repos/{repo}/pulls", params={"state": "open", "base": config.base}):
        head = pull["head"]
        source = (head.get("repo") or {}).get("full_name")
        if not same_repository(source, repo) and pull.get("author_association") not in TRUSTED_ASSOCIATIONS:
            continue
        files = paged(api, f"repos/{repo}/pulls/{pull['number']}/files")
        if not any(entry["filename"] == PIN and entry.get("status") != "removed" for entry in files):
            continue
        pin = proposed_pin(api, source, head["sha"], pull["number"])
        if config.suppression(pin["version"], pin["sha256"]):
            continue
        occupied = covers_delivery(pin, version, digest) or occupied
    current = covers_delivery(live_pin(clone, remote, config.base, auth), version, digest)
    if occupied:
        return "occupied"
    return "already-current" if current else None


def plan_digest(directory: Path, base: str) -> str:
    return hashlib.sha256(base.encode() + b"\0" + (directory / PLAN_FILE).read_bytes()).hexdigest()


def prepared_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for name in (PLAN_FILE, PULL_REQUEST_FILE, BUNDLE_FILE, TRANSLATION_FILE):
        with (directory / name).open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


PREPARED_REF = "refs/sqlglot-delivery/prepared"


def load_prepared(
    config: Config, prepared: Path, clone: Path, expected_plan: str, remote: str
) -> tuple[dict[str, Any], dict[str, Any], list[TranslationChange]]:
    plan = json.loads((prepared / PLAN_FILE).read_text(encoding="utf-8"))
    pull_request = json.loads((prepared / PULL_REQUEST_FILE).read_text(encoding="utf-8"))
    require(plan_digest(prepared, pull_request["base"]) == expected_plan, "the verified plan or base changed")
    require(plan.get("state") == "adopt", "the prepared plan is not an adoption")
    version = plan["expected"]["version"]
    require(pull_request["branch"] == branch_for(config, version), "the prepared branch differs")
    marker = parse_marker(pull_request["body"]) or {}
    require(
        {key: value for key, value in marker.items() if key != UNEXECUTED_KEY}
        == marker_for(plan, pull_request["head"], pull_request["base"]),
        "the prepared pull request marker differs",
    )
    require(pull_request["title"] == title_for(version), "the prepared pull request title is unexpected")
    git(clone, "fetch", str(prepared / BUNDLE_FILE), f"+refs/heads/{pull_request['branch']}:{PREPARED_REF}")
    head = git(clone, "rev-parse", PREPARED_REF)
    require(head == pull_request["head"], "the prepared bundle tip differs from the prepared pull request")
    problem = commit_problem(clone, head, plan, config, remote, pull_request["base"])
    require(problem is None, f"the prepared adoption is not publishable: {problem}")
    corpus = corpus_changes(corpus_at(clone, pull_request["base"]), corpus_at(clone, head))
    translations = json.loads((prepared / TRANSLATION_FILE).read_bytes())
    _, body = pull_request_text(plan, plan["pin"]["version"], head, pull_request["base"], corpus, translations)
    require(pull_request["body"] == body, "the prepared pull request body differs from the adoption report")
    return plan, pull_request, translations


def verify_prepared(
    config: Config,
    prepared: Path,
    clone: Path,
    expected_plan: str,
    reporter: TranslationReporter = translation_report.translation_changes,
) -> str:
    binding = prepared_digest(prepared)
    _, pull_request, translations = load_prepared(config, prepared, clone, expected_plan, "origin")
    try:
        recomputed = reporter(clone, pull_request["base"], pull_request["head"])
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        raise DeliveryError(f"the translation report could not be recomputed: {error}") from error
    require(translations == recomputed, "the prepared report does not list the translated query changes")
    return binding


@dataclass(frozen=True)
class PublicationTarget:
    clone: Path
    repo: str
    login: str
    remote: str = "origin"


def publish(
    api: Api,
    config: Config,
    prepared: Path,
    target: PublicationTarget,
    *,
    expected_plan: str,
    binding: str,
    token: str = "",
    retry: bool = False,
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if not enabled(environ):
        return {"outcome": "disabled", "actions": []}
    clone, repo, login, remote = target.clone, target.repo, target.login, target.remote
    require(bool(login), "the automation login is empty; pass the App's bot login")
    require(same_repository(repo, config.consumer), f"publishing is restricted to {config.consumer}")
    require(prepared_digest(prepared) == binding, "the independently verified adoption differs")
    auth = authorization(token)
    git(clone, "fetch", remote, f"+refs/heads/{config.base}:refs/remotes/{remote}/{config.base}", env=auth)
    plan, pull_request, _ = load_prepared(config, prepared, clone, expected_plan, remote)
    version, digest = plan["expected"]["version"], plan["expected"]["sha256"]
    head = pull_request["head"]
    owned, foreign = open_adoptions(api, config, repo, login)
    history, free_index = version_history(api, config, repo, version)
    result: dict[str, Any] = {"outcome": "", "actions": [], "version": version, "dryRun": dry_run}
    live_owned = [item for item in owned if not config.suppression(item.version, str(item.marker["sha256"]))]
    same = [item for item in live_owned if item.version == version and item.marker["sha256"] == digest]
    others = [item for item in live_owned if item not in same]
    occupied = [
        pull for pull in history if pull.get("state") == "open" and pull["number"] not in {item.number for item in same}
    ]
    superseded = [
        item for item in others if version_key(item.version) < version_key(version) and can_close(api, repo, item.pull)
    ]
    create = False
    if any(pull.get("merged_at") for pull in history):
        result["outcome"] = "already-merged"
    elif same:
        result.update(outcome="exists", pullRequest=same[0].number)
    elif occupied:
        result["outcome"] = "occupied"
    elif history and not retry:
        result["outcome"] = "closed-unmerged"
    elif len(superseded) != len(others):
        preserved = sorted(item.number for item in others if item not in superseded)
        result.update(outcome="waiting", preserved=preserved)
    else:
        create = True
        result["outcome"] = "created"
    branch = branch_for(config, version, free_index)
    actions: list[dict[str, Any]] = []
    if create:
        if obstacle := publication_obstacle(api, config, repo, clone, remote, auth, version, digest):
            result["outcome"] = obstacle
            return result
        existing = remote_head(clone, remote, branch, auth)
        if existing is None:
            actions.append({"do": "push", "branch": branch, "head": head})
        else:
            require(
                existing == head,
                f"branch {branch} exists with no pull request and is not a clean adoption of this delivery: "
                "its tip is not the prepared adoption commit; delete it or resolve it by hand",
            )
            actions.append({"do": "resume-branch", "branch": branch, "head": existing})
        actions.append({"do": "create-pull-request", "branch": branch})
    if create or same:
        for item in superseded:
            actions.append({"do": "close-pull-request", "number": item.number, "head": item.pull["head"]["sha"]})
    result["actions"] = actions
    if not dry_run:
        apply_actions(api, config, target, auth, pull_request, version, digest, result)
    return result


def apply_actions(
    api: Api,
    config: Config,
    target: PublicationTarget,
    auth: Mapping[str, str],
    pull_request: Mapping[str, Any],
    version: str,
    digest: str,
    result: dict[str, Any],
) -> None:
    clone, repo, remote = target.clone, target.repo, target.remote
    for action in result["actions"]:
        if action["do"] == "push":
            git(clone, "push", remote, f"{PREPARED_REF}:refs/heads/{action['branch']}", env=auth)
        elif action["do"] == "create-pull-request":
            if obstacle := publication_obstacle(api, config, repo, clone, remote, auth, version, digest):
                result["outcome"] = obstacle
                action["skipped"] = True
                return
            tip = remote_head(clone, remote, action["branch"], auth)
            require(tip == pull_request["head"], f"branch {action['branch']} moved before its pull request opened")
            created = api.request(
                "POST",
                f"repos/{repo}/pulls",
                body={
                    "title": pull_request["title"],
                    "body": pull_request["body"],
                    "head": action["branch"],
                    "base": config.base,
                },
            )
            result["pullRequest"] = created["number"]
            require(
                created["head"]["sha"] == pull_request["head"],
                f"pull request #{created['number']} opened on a moved branch; review it by hand",
            )
        elif action["do"] == "close-pull-request":
            message = (
                f"Superseded by #{result['pullRequest']}, which proposes benchbox-sqlglot {version}. "
                "The replacement still passes every merge gate before it lands."
            )
            if not close_superseded(api, config, repo, target.login, action, message):
                action["skipped"] = True


def close_superseded(
    api: Api,
    config: Config,
    repo: str,
    login: str,
    action: Mapping[str, Any],
    message: str,
    still_due: Callable[[], bool] | None = None,
) -> bool:
    number = action["number"]
    fresh, problem = live_check(api, config, repo, login, number)
    if problem or fresh["head"]["sha"] != action["head"]:
        return False
    if HOLD_LABEL in labels_of(fresh):
        return False
    if action["do"] == "close-pull-request" and not (still_due() if still_due else can_close(api, repo, fresh)):
        return False
    api.request("POST", f"repos/{repo}/issues/{number}/comments", body={"body": message})
    api.request("PATCH", f"repos/{repo}/pulls/{number}", body={"state": "closed"})
    return True


def reconcile(
    api: Api,
    config: Config,
    clone: Path,
    *,
    repo: str,
    login: str,
    token: str = "",
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    if not enabled(environ):
        return []
    require(bool(login) and same_repository(repo, config.consumer), "invalid adoption owner or repository")
    owned, _ = open_adoptions(api, config, repo, login)
    auth = authorization(token)
    actions: list[dict[str, Any]] = []
    for item in owned:
        digest = str(item.marker["sha256"])
        suppressed = config.suppression(item.version, digest)
        if HOLD_LABEL in labels_of(item.pull):
            continue
        if suppressed:
            message = "This version and wheel hash are suppressed in `.github/sqlglot-delivery.json` after a rollback."
        else:
            pin = live_pin(clone, "origin", config.base, auth)
            if not covers_delivery(pin, item.version, digest):
                continue
            commit = git(clone, "log", "-1", "--format=%H", f"origin/{config.base}", "--", PIN)
            message = f"Superseded by {commit}, which pins benchbox-sqlglot {pin['version']} on {config.base}."

        def still_due(version: str = item.version, digest: str = digest) -> bool:
            return covers_delivery(live_pin(clone, "origin", config.base, auth), version, digest)

        action = {
            "do": "close-suppressed" if suppressed else "close-pull-request",
            "number": item.number,
            "head": item.pull["head"]["sha"],
            "reason": message,
        }
        if dry_run or close_superseded(api, config, repo, login, action, message, still_due):
            actions.append(action)
    return actions


def arm_refusal(api: Api, config: Config, repo: str, item: OpenAdoption) -> str | None:
    pull = item.pull
    if config.suppression(item.version, str(item.marker.get("sha256"))):
        return "this version and wheel hash are suppressed after a rollback"
    if HOLD_LABEL in labels_of(pull):
        if pull.get("auto_merge") and item.marker.get(UNEXECUTED_KEY) != 0:
            return EVIDENCE_REFUSAL
        return f"the {HOLD_LABEL} hold is present"
    timeline = paged(api, f"repos/{repo}/issues/{item.number}/timeline")
    if any(
        event.get("event") in {"labeled", "unlabeled"} and (event.get("label") or {}).get("name") == HOLD_LABEL
        for event in timeline
    ):
        return "a hold was applied to this pull request; only a person lifts and re-arms it"
    if item.marker.get(UNEXECUTED_KEY) != 0:
        return EVIDENCE_REFUSAL
    if pull.get("draft"):
        return "the pull request is a draft"
    if pull.get("auto_merge"):
        return "auto-merge is already armed"
    for event in timeline:
        actor = (event.get("actor") or {}).get("login")
        if event.get("event") == "auto_merge_disabled" and actor not in config.disarm_actors:
            return f"auto-merge was disabled by {actor or 'an unknown actor'}; only the trunk-red disarm is re-armed"
    return None


def live_check(api: Api, config: Config, repo: str, login: str, number: int) -> tuple[Mapping[str, Any], str | None]:
    live = api.request("GET", f"repos/{repo}/pulls/{number}")
    if live.get("state") != "open":
        return live, "the pull request is no longer open"
    if live["base"]["ref"] != config.base:
        return live, "the pull request targets a different base"
    return live, pull_problem(api, config, repo, login, live)


def arm(
    api: Api,
    config: Config,
    clone: Path,
    *,
    repo: str,
    login: str,
    token: str = "",
    dry_run: bool = False,
    remote: str = "origin",
    runner: Runner = run,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    if not enabled(environ):
        return [{"outcome": "disabled"}]
    require(bool(login), "the automation login is empty; pass the App's bot login")
    require(same_repository(repo, config.consumer), f"arming is restricted to {config.consumer}")
    owned, _ = open_adoptions(api, config, repo, login)
    results: list[dict[str, Any]] = []
    auth = authorization(token)
    for listed in owned:
        live, problem = live_check(api, config, repo, login, listed.number)
        head = live["head"]["sha"]
        entry: dict[str, Any] = {"pullRequest": listed.number, "head": head}
        if problem is not None:
            results.append({**entry, "outcome": "not-armed", "reason": problem})
            continue
        item = OpenAdoption(live, parse_marker(live["body"]) or {})
        refusal = arm_refusal(api, config, repo, item)
        if refusal not in {None, EVIDENCE_REFUSAL}:
            results.append({**entry, "outcome": "not-armed", "reason": refusal})
            continue
        if covers_delivery(live_pin(clone, remote, config.base, auth), item.version, item.marker["sha256"]):
            results.append({**entry, "outcome": "not-armed", "reason": "the base already covers this delivery"})
            continue
        if refusal is not None:
            if not dry_run:
                hold(api, clone, repo, item, token, runner)
            results.append({**entry, "outcome": "not-armed", "reason": refusal})
            continue
        if dry_run:
            results.append({**entry, "outcome": "would-arm"})
            continue
        recheck = partial(live_check, api, config, repo, login, item.number)
        results.append({**entry, **arm_in_worktree(clone, item, config, repo, token, auth, remote, runner, recheck)})
    return results


def hold(api: Api, clone: Path, repo: str, item: OpenAdoption, token: str, runner: Runner) -> None:
    if HOLD_LABEL not in labels_of(item.pull):
        api.request("POST", f"repos/{repo}/issues/{item.number}/labels", body={"labels": [HOLD_LABEL]})
    if not item.pull.get("auto_merge"):
        return
    disarmed = runner(
        ["gh", "pr", "merge", "--repo", repo, "--disable-auto", str(item.number)],
        clone,
        {"GH_TOKEN": token} if token else None,
    )
    require(
        disarmed.returncode == 0,
        f"auto-merge could not be disabled on held pull request #{item.number}: {detail(disarmed)}",
    )


def arm_in_worktree(
    clone: Path,
    item: OpenAdoption,
    config: Config,
    repo: str,
    token: str,
    auth: Mapping[str, str],
    remote: str,
    runner: Runner,
    recheck: Callable[[], tuple[Mapping[str, Any], str | None]],
) -> dict[str, Any]:
    head = item.pull["head"]["sha"]
    branch = item.pull["head"]["ref"]
    tracking = f"refs/remotes/{remote}/{branch}"
    local = f"sqlglot-delivery-arm-{item.number}"
    git(clone, "fetch", remote, f"+refs/heads/{branch}:{tracking}", env=auth)
    if git(clone, "rev-parse", tracking) != head:
        return {"outcome": "not-armed", "reason": "the branch moved after it was read; the next run decides again"}
    scratch = Path(tempfile.mkdtemp(prefix="sqlglot-delivery-arm-"))
    checkout = scratch / "head"
    environment = {"GH_TOKEN": token} if token else None
    try:
        git(clone, "worktree", "add", "--track", "-b", local, str(checkout), tracking)
        gate = runner(
            [
                sys.executable,
                str(ROOT / "scripts/trunk_revert.py"),
                "arm-gate",
                "--pr",
                str(item.number),
                "--repo",
                repo,
            ],
            checkout,
            environment,
        )
        if gate.returncode:
            return {"outcome": "not-armed", "reason": "trunk is red or its state is unreadable", "detail": detail(gate)}
        live, problem = recheck()
        if problem is not None or live["head"]["sha"] != head:
            return {"outcome": "not-armed", "reason": problem or "the branch moved after it was read"}
        if covers_delivery(live_pin(clone, remote, config.base, auth), item.version, item.marker["sha256"]):
            return {"outcome": "not-armed", "reason": "the base already covers this delivery"}
        armed = runner(
            [
                sys.executable,
                str(ROOT / "scripts/pr_arm.py"),
                "--pr",
                str(item.number),
                "--head",
                head,
                "--repo",
                repo,
            ],
            checkout,
            environment,
        )
        if armed.returncode == 0:
            return {"outcome": "merged" if "outcome: merged:" in (armed.stdout or "") else "armed"}
        return {"outcome": "not-armed", "reason": "the arming checks refused or are waiting", "detail": detail(armed)}
    finally:
        run(["git", "worktree", "remove", "--force", str(checkout)], clone)
        run(["git", "branch", "-D", local], clone)
        shutil.rmtree(scratch, ignore_errors=True)


def detail(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stderr or result.stdout or "").strip()[-600:]


def main(argv: Sequence[str] | None = None, api: Api | None = None, runner: Runner = run) -> int:
    parser = argparse.ArgumentParser(description="Consume verified benchbox-sqlglot deliveries.")
    parser.add_argument("--config", type=Path, default=ROOT / CONFIG)
    commands = parser.add_subparsers(dest="action", required=True)
    plan_parser = commands.add_parser("plan")
    plan_parser.add_argument("--out-dir", type=Path, required=True)
    plan_parser.add_argument("--root", type=Path, default=ROOT)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--plan-dir", type=Path, required=True)
    prepare_parser.add_argument("--out-dir", type=Path, required=True)
    prepare_parser.add_argument("--root", type=Path, default=ROOT)
    verify_parser = commands.add_parser("verify")
    verify_parser.add_argument("--prepared", type=Path, required=True)
    verify_parser.add_argument("--plan-digest", required=True)
    for name in ("publish", "arm", "reconcile"):
        sub = commands.add_parser(name)
        sub.add_argument("--clone", type=Path, default=ROOT)
        sub.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
        sub.add_argument("--automation-login", required=True)
        sub.add_argument("--dry-run", action="store_true")
        if name == "publish":
            sub.add_argument("--prepared", type=Path, required=True)
            sub.add_argument("--plan-digest", required=True)
            sub.add_argument("--binding", required=True)
            sub.add_argument("--retry", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        client = api or GhApi()
        if args.action == "plan":
            return run_plan(client, config, args.root, args.out_dir)
        if args.action == "prepare":
            prepare(args.root, args.plan_dir, args.out_dir, config)
            return 0
        if args.action == "verify":
            write_output("binding", verify_prepared(config, args.prepared, ROOT, args.plan_digest))
            return 0
        token = os.environ.get("GH_TOKEN", "")
        if args.action == "publish":
            outcome: Any = publish(
                client,
                config,
                args.prepared,
                PublicationTarget(args.clone, args.repo, args.automation_login),
                token=token,
                retry=args.retry,
                expected_plan=args.plan_digest,
                binding=args.binding,
                dry_run=args.dry_run,
            )
        elif args.action == "reconcile":
            outcome = reconcile(
                client,
                config,
                args.clone,
                repo=args.repo,
                login=args.automation_login,
                token=token,
                dry_run=args.dry_run,
            )
        else:
            outcome = arm(
                client,
                config,
                args.clone,
                repo=args.repo,
                login=args.automation_login,
                token=token,
                dry_run=args.dry_run,
                runner=runner,
            )
        print(json.dumps(outcome, indent=2))
        return 0
    except DeliveryError as error:
        print(f"::error::SQLGlot delivery: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
