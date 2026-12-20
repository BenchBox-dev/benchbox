from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from benchbox.core.results.query_status import documented_exclusions_cover_failures
from benchbox.core.results.status import normalize_validation_status
from benchbox.core.results.submit_classification import (
    SubmitTerminalState,
    classify_result_path,
    classify_result_with_payload,
)
from benchbox.utils.run_deadline import STOP_DIAGNOSTICS_ENV, TIMED_OUT_QUERY_STATUS, TIMED_OUT_VALIDATION_STATUS
from tests.uat.artifact_hygiene import (
    assert_no_local_growth,
    configured_external_root,
    snapshot_local_runs,
)
from tests.uat.matrix import benchbox_run_argv, benchbox_run_official_argv
from tests.uat.throughput import resolve_official_result_path, validate_throughput_result
from tests.uat.timeouts import EXIT_TIMEOUT, TimeoutResult, run_with_timeout

__all__ = [
    "CellResult",
    "LOAD_FAILURE_MARKER",
    "SubmitTerminalState",
    "classify_for_submit",
    "submit_state_is_cell_failure",
]

LOAD_FAILURE_MARKER = "BENCHBOX_LOAD_FAILURE_JSON="


@dataclass(frozen=True)
class CellResult:
    platform: str
    benchmark: str
    scale: float
    status: str
    exit_code: int
    elapsed_s: float
    log_path: Path
    result_path: Path | None
    submit_terminal_state: str = SubmitTerminalState.submittable.value
    throughput_check: str | None = None
    load_failure_path: Path | None = None
    attempt: int = 1
    retry_signature: str | None = None
    retry_outcome: str | None = None
    first_attempt_status: str | None = None
    first_attempt_log_path: Path | None = None
    first_attempt_elapsed_s: float | None = None
    release_coverage: str | None = None


def last_nonempty_output_line(log_text: str) -> str | None:
    for line in reversed(log_text.splitlines()):
        stripped = line.strip()
        if stripped and not stripped.startswith("# ") and not stripped.startswith(LOAD_FAILURE_MARKER):
            return stripped
    return None


def classify_for_submit(result_json: Path | str | None) -> SubmitTerminalState:
    return classify_result_path(result_json)


def _failures_are_documented_exclusions(result_path: Path | None) -> bool:
    if result_path is None:
        return False
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not documented_exclusions_cover_failures(data):
        return False
    return all(_row_is_documented_exclusion_compatible(row) for row in data.get("queries", []) if isinstance(row, dict))


def _row_is_documented_exclusion_compatible(row: dict) -> bool:
    validation = row.get("row_count_validation")
    if isinstance(validation, dict) and str(validation.get("status")).strip().upper() == "FAILED":
        return False
    status = str(row.get("status")).strip().upper()
    if str(row.get("run_type") or "measurement").strip().lower() != "measurement":
        return True
    return status in {"SUCCESS", "SKIPPED", "FAILED"}


def submit_state_is_cell_failure(state: SubmitTerminalState | str) -> bool:
    normalized = state.value if isinstance(state, SubmitTerminalState) else str(state)
    return normalized in {
        SubmitTerminalState.query_failure.value,
        SubmitTerminalState.schema_violation.value,
        SubmitTerminalState.bundle_load_error.value,
        SubmitTerminalState.missing_manifest.value,
    }


def _default_log_path(log_dir: Path, platform: str, benchmark: str, scale: float, now: _dt.datetime) -> Path:
    timestamp = now.strftime("%Y%m%d_%H%M%S")
    stem = f"{platform}_{benchmark}_{scale}_{timestamp}"
    candidate = log_dir / f"{stem}.log"
    attempt = 1
    while candidate.exists():
        attempt += 1
        candidate = log_dir / f"{stem}_{attempt}.log"
    return candidate


OUTSIDE_KILL_MARGIN_S = 60
STATUS_TIMED_OUT = "timed-out"
STATUS_HUNG = "hung"


def outside_limit_s(timeout_s: int) -> int:
    return timeout_s + OUTSIDE_KILL_MARGIN_S if timeout_s else 0


def _redact_log_in_place(log_path: Path) -> None:
    from benchbox.mcp.errors import scrub_secret_material

    text = log_path.read_text(encoding="utf-8", errors="replace")
    scrubbed = scrub_secret_material(text)
    if scrubbed != text:
        log_path.write_text(scrubbed, encoding="utf-8")


def _extract_load_failure(log_text: str) -> dict[str, object] | None:

    for line in log_text.splitlines():
        if not line.startswith(LOAD_FAILURE_MARKER):
            continue
        raw_payload = line[len(LOAD_FAILURE_MARKER) :].strip()
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None
    return None


def _extract_load_failure_from_path(log_path: Path) -> dict[str, object] | None:

    try:
        with log_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.startswith(LOAD_FAILURE_MARKER):
                    continue
                raw_payload = line[len(LOAD_FAILURE_MARKER) :].strip()
                try:
                    payload = json.loads(raw_payload)
                except (TypeError, ValueError):
                    return None
                return payload if isinstance(payload, dict) else None
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _write_load_failure_sidecar(
    *,
    log_path: Path,
    platform: str,
    benchmark: str,
    scale: float,
    payload: dict[str, object],
) -> Path:

    sidecar = log_path.with_suffix(".load_failure.json")
    artifact = dict(payload)
    artifact.update(
        {
            "platform": platform,
            "benchmark": benchmark,
            "scale": scale,
            "log_path": str(log_path),
        }
    )
    temp_path = sidecar.with_name(sidecar.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as fh:
            json.dump(artifact, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, sidecar)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return sidecar


def _materialize_load_failure_sidecar(
    *,
    log_path: Path,
    platform: str,
    benchmark: str,
    scale: float,
    runs_dir: Path,
    result_path: Path | None,
) -> tuple[Path | None, Path | None]:

    payload = _extract_load_failure_from_path(log_path)
    if payload is None:
        return result_path, None

    marker_result = payload.get("result_json")
    if marker_result:
        candidate = _resolve_result_path(str(marker_result), runs_dir)
        if candidate.suffix.lower() == ".json" and candidate.exists():
            result_path = candidate
            payload["result_json"] = str(candidate)
        else:
            payload["result_json"] = None
    else:
        payload["result_json"] = str(result_path) if result_path is not None else None
    sidecar = _write_load_failure_sidecar(
        log_path=log_path,
        platform=platform,
        benchmark=benchmark,
        scale=scale,
        payload=payload,
    )
    return result_path, sidecar


def _resolve_cell_result_path(
    *,
    official: bool,
    stdout_text: str,
    runs_dir: Path,
) -> Path | None:
    if official:
        result_path = resolve_official_result_path(
            runs_dir / "results",
            emitted_path=last_nonempty_output_line(stdout_text),
        )
        if result_path is not None and (result_path.suffix.lower() != ".json" or not _path_exists(result_path)):
            return None
        return result_path

    result_path_str = last_nonempty_output_line(stdout_text)
    result_path = _resolve_result_path(result_path_str, runs_dir) if result_path_str else None
    if result_path is not None and (result_path.suffix.lower() != ".json" or not _path_exists(result_path)):
        return None
    return result_path


def _write_exit_markers(log_fh, timeout_result: TimeoutResult, timeout_s: int, memory_limit_gib: float) -> bool:
    if timeout_result.peak_rss_bytes is not None:
        log_fh.write(f"# UAT_PEAK_RSS_GIB={timeout_result.peak_rss_bytes / 1024**3:.2f}\n")
    if timeout_result.timed_out:
        log_fh.write(f"# UAT_HUNG outside_limit_s={outside_limit_s(timeout_s)} exit_code={timeout_result.exit_code}\n")
        return True
    if timeout_result.exit_code == EXIT_TIMEOUT:
        log_fh.write(f"# UAT_TIMEOUT timeout_s={timeout_s} exit_code={timeout_result.exit_code}\n")
        return True
    if timeout_result.memory_exceeded:
        log_fh.write(
            f"# UAT_MEMORY_LIMIT limit_gib={memory_limit_gib:g} "
            f"peak_gib={(timeout_result.peak_rss_bytes or 0) / 1024**3:.2f} exit_code={timeout_result.exit_code}\n"
        )
        return True
    return False


_HAVOC_SELECTION = (
    "219 variants, one warmup and three measurements each. "
    "Skipping 5_v1: DuckDB 2.0.1 exhausted about 83 GiB of temporary storage at SF1 (duckdb/duckdb#30056)."
)


def _select_havoc_release_queries(argv: list[str]) -> None:
    from benchbox.validation.bundle import DUCKDB_HAVOC_RELEASE_ITERATIONS, DUCKDB_HAVOC_RELEASE_VARIANTS

    variants = sorted(DUCKDB_HAVOC_RELEASE_VARIANTS, key=lambda q: tuple(map(int, q.split("_v"))))
    argv.extend(["--queries", ",".join(variants), "--iterations", str(DUCKDB_HAVOC_RELEASE_ITERATIONS)])


def _row_is_product_evidence(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    validation = row.get("row_count_validation")
    if isinstance(validation, dict) and str(validation.get("status")).strip().upper() == "FAILED":
        return True
    return str(row.get("status") or "").strip().upper() not in {"SUCCESS", "SKIPPED", TIMED_OUT_QUERY_STATUS}


def _timed_out_without_product_evidence(result_path: Path | None) -> bool:
    if result_path is None:
        return False
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    summary = data.get("summary")
    validation = summary.get("validation") if isinstance(summary, dict) else None
    if normalize_validation_status(validation) != TIMED_OUT_VALIDATION_STATUS.lower():
        return False
    return not any(_row_is_product_evidence(row) for row in data.get("queries") or [])


def _cell_submission_state(
    result_path: Path | None, scale: float, havoc_release: bool, log_path: Path
) -> tuple[SubmitTerminalState, str | None]:
    if _timed_out_without_product_evidence(result_path):
        with log_path.open("a", encoding="utf-8") as log:
            log.write("\n# The partial result of a timed-out run is not validation evidence.\n")
        return SubmitTerminalState.missing_manifest, (
            f"{_HAVOC_SELECTION} Coverage failed: timed out." if havoc_release else None
        )
    if not havoc_release:
        return classify_for_submit(result_path), None
    from benchbox.validation.bundle import complete_duckdb_havoc_release

    state, raw = classify_result_with_payload(result_path)
    if raw is None or submit_state_is_cell_failure(state):
        outcome = f"Coverage failed: {state.value}."
    elif not complete_duckdb_havoc_release(raw, scale=scale):
        state = SubmitTerminalState.schema_violation
        outcome = f"Coverage failed for SF{scale:g}."
    else:
        if state is SubmitTerminalState.submittable:
            state = SubmitTerminalState.unofficial
        outcome = "Coverage passed: 657 measurements."
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n# {outcome}\n")
    return state, f"{_HAVOC_SELECTION} {outcome}"


def _cell_exit(
    timeout_result: TimeoutResult, submit_state: SubmitTerminalState, result_path: Path | None, havoc_release: bool
) -> tuple[str, int]:
    status = _classify(timeout_result)
    if status == "passed" and submit_state_is_cell_failure(submit_state):
        return "failed", timeout_result.exit_code or 1
    if (
        status == "failed"
        and not havoc_release
        and submit_state is SubmitTerminalState.query_failure
        and _failures_are_documented_exclusions(result_path)
    ):
        return "passed", 0
    return status, timeout_result.exit_code


def run_cell(
    platform: str,
    benchmark: str,
    scale: float,
    *,
    timeout_s: int = 600,
    memory_limit_gib: float = 0.0,
    phases: str = "load,power",
    compression: str | None = None,
    log_dir: Path | str | None = None,
    benchmark_runs_dir: Path | str | None = None,
    extra_args=(),
    release_gate_runtime_envelopes: bool = False,
    local_managed_platform: bool = False,
    official: bool = False,
    streams: int | None = None,
    now: _dt.datetime | None = None,
) -> CellResult:
    if official and streams is None:
        raise ValueError("run_cell(official=True) requires `streams`")
    now = now or _dt.datetime.now()
    log_dir = Path(log_dir) if log_dir is not None else _default_log_dir(now)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = _default_log_path(log_dir, platform, benchmark, scale, now)
    runs_dir = _default_benchmark_runs_dir() if benchmark_runs_dir is None else Path(benchmark_runs_dir).expanduser()
    external_root = configured_external_root(output=runs_dir)
    local_snapshot = snapshot_local_runs() if external_root is not None else None
    if official:
        argv = benchbox_run_official_argv(
            platform,
            benchmark,
            scale,
            phases=phases,
            streams=streams,
            extra_args=("--output", str(runs_dir / "datagen"), *extra_args),
            local_managed_platform=local_managed_platform,
            timeout_s=timeout_s,
        )
    else:
        argv = benchbox_run_argv(
            platform,
            benchmark,
            scale,
            phases=phases,
            compression=compression,
            extra_args=("--output", str(runs_dir / "datagen"), *extra_args),
            local_managed_platform=local_managed_platform,
            timeout_s=timeout_s,
        )

    havoc_release = release_gate_runtime_envelopes and platform == "duckdb" and benchmark == "tpchavoc"
    with log_path.open("w", encoding="utf-8") as log_fh:
        if havoc_release:
            _select_havoc_release_queries(argv)
            log_fh.write(f"# {_HAVOC_SELECTION}\n")
        log_fh.write(f"# {' '.join(argv)}\n")
        env = os.environ.copy()
        env["BENCHBOX_OUTPUT_DIR"] = str(runs_dir)
        env["BENCHBOX_BTS_TIMING"] = "1"
        env[STOP_DIAGNOSTICS_ENV] = str(log_path.with_suffix(".stop-diagnostics.txt"))
        log_fh.write(f"# BENCHBOX_OUTPUT_DIR={runs_dir}\n")
        log_fh.flush()
        stderr_start_size = log_path.stat().st_size
        guard = {"memory_limit_bytes": int(memory_limit_gib * 1024**3)} if memory_limit_gib > 0 else {}
        timeout_result = run_with_timeout(
            argv,
            timeout_s=outside_limit_s(timeout_s),
            stdout=subprocess.PIPE,
            stderr=log_fh,
            env=env,
            **guard,
        )
        log_fh.flush()
        stderr_has_content = _log_region_has_nonempty_content(log_path, stderr_start_size)
        stdout_text = _decode_process_output(timeout_result.stdout)
        stderr_text = _decode_process_output(timeout_result.stderr)
        if stderr_text:
            log_fh.write(stderr_text)
            stderr_has_content = stderr_has_content or bool(stderr_text.strip())
        if stdout_text:
            log_fh.write(stdout_text)
        killed = _write_exit_markers(log_fh, timeout_result, timeout_s, memory_limit_gib)
        if not killed and timeout_result.exit_code != 0 and not stdout_text.strip() and not stderr_has_content:
            log_fh.write(f"# UAT_NO_OUTPUT exit_code={timeout_result.exit_code} (the first attempt printed nothing)\n")

    if timeout_result.exit_code != 0:
        _redact_log_in_place(log_path)

    if external_root is not None and local_snapshot is not None:
        assert_no_local_growth(local_snapshot, external_root)

    result_path = _resolve_cell_result_path(
        official=official,
        stdout_text=stdout_text,
        runs_dir=runs_dir,
    )

    result_path, load_failure_path = _materialize_load_failure_sidecar(
        log_path=log_path,
        platform=platform,
        benchmark=benchmark,
        scale=scale,
        runs_dir=runs_dir,
        result_path=result_path,
    )
    submit_state, release_coverage = _cell_submission_state(result_path, scale, havoc_release, log_path)
    status, exit_code = _cell_exit(timeout_result, submit_state, result_path, havoc_release)
    throughput_check: str | None = None
    if official and streams is not None:
        if result_path is not None and result_path.exists():
            try:
                result_json = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                throughput_check = f"could not read result JSON: {exc}"
                if status == "passed":
                    status = "failed"
                    exit_code = exit_code or 1
            else:
                ok, reason = validate_throughput_result(
                    result_json,
                    requested_streams=streams,
                    platform=platform,
                    benchmark=benchmark,
                    scale=scale,
                )
                throughput_check = reason
                if not ok and status == "passed":
                    status = "failed"
                    exit_code = exit_code or 1
        elif status in {STATUS_TIMED_OUT, STATUS_HUNG}:
            throughput_check = "not validated: cell timed out"
        else:
            throughput_check = "no result JSON resolved for throughput validation"
            if status == "passed":
                status = "failed"
                exit_code = exit_code or 1
    _keep_failed_result(status, result_path, log_path)
    return CellResult(
        platform=platform,
        benchmark=benchmark,
        scale=scale,
        status=status,
        exit_code=exit_code,
        elapsed_s=timeout_result.elapsed_s,
        log_path=log_path,
        result_path=result_path,
        submit_terminal_state=submit_state.value,
        throughput_check=throughput_check,
        release_coverage=release_coverage,
        load_failure_path=load_failure_path,
    )


def _keep_failed_result(status: str, result_path: Path | None, log_path: Path) -> None:
    if status == "passed" or result_path is None:
        return
    try:
        shutil.copyfile(result_path, failed_result_copy_path(log_path))
    except OSError:
        return


def failed_result_copy_path(log_path: Path) -> Path:
    return log_path.with_suffix(".result.json")


def _path_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _resolve_result_path(result_path_str: str, runs_dir: Path) -> Path:
    path = Path(result_path_str).expanduser()
    if path.is_absolute() or _path_exists(path):
        return path
    if len(path.parts) >= 2 and path.parts[0] == "benchmark_runs":
        return runs_dir.parent / path
    return runs_dir / path


def _decode_process_output(output: object) -> str:
    if output is None:
        return ""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return str(output)


def _log_region_has_nonempty_content(path: Path, start_offset: int, *, chunk_size: int = 65536) -> bool:
    with path.open("rb") as fh:
        fh.seek(start_offset)
        while chunk := fh.read(chunk_size):
            if chunk.strip():
                return True
    return False


def _classify(timeout_result: TimeoutResult) -> str:
    if timeout_result.timed_out:
        return STATUS_HUNG
    if timeout_result.exit_code == EXIT_TIMEOUT:
        return STATUS_TIMED_OUT
    if timeout_result.exit_code == 0:
        return "passed"
    return "failed"


def _default_log_dir(now: _dt.datetime) -> Path:
    runs_root = Path(
        os.environ.get(
            "BENCHBOX_OUTPUT_DIR",
            str(Path.home() / "Developer" / "benchmark_runs"),
        )
    )
    return runs_root / "logs" / f"uat_{now.strftime('%Y%m%d')}"


def _default_benchmark_runs_dir() -> Path:
    return Path(
        os.environ.get(
            "BENCHBOX_OUTPUT_DIR",
            str(Path.home() / "Developer" / "benchmark_runs"),
        )
    ).expanduser()
