#!/usr/bin/env python3

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchbox.utils import host_lock
from tests.uat import docker_assets, managed_runtime, matrix, mocker_launch

DOCUMENT_ONLY_PLATFORMS = frozenset()


def automated_platforms() -> tuple[str, ...]:
    return tuple(
        sorted(
            platform
            for platform, spec in docker_assets.docker_platform_specs().items()
            if spec.managed_start_allowed and not spec.fixed_container_names
        )
    )


def known_platforms() -> tuple[str, ...]:
    return tuple(sorted(set(automated_platforms()) | DOCUMENT_ONLY_PLATFORMS))


def _benchmark_runs_dir(value: str | None) -> Path:
    if value:
        return Path(value).expanduser()
    default = Path.home() / "Developer" / "benchmark_runs"
    return Path(os.environ.get("BENCHBOX_OUTPUT_DIR", str(default))).expanduser()


def _declared_need_gib(spec: docker_assets.DockerPlatformSpec, env: dict[str, str]) -> float | None:
    limits = docker_assets.compose_declared_memory_limits(spec, env=env)
    total = sum(docker_assets.parse_memory_bytes(limit) for limit in limits.values())
    return total / 1024**3 if total else None


def _admit_bring_up(platform: str, spec: docker_assets.DockerPlatformSpec, env: dict[str, str]) -> int:
    if os.environ.get(host_lock.OWNER_ENV):
        return 0
    try:
        report = host_lock.check_admission(need_gib=_declared_need_gib(spec, env))
    except docker_assets.DockerAssetError as exc:
        print(f"UAT bring-up failed for {platform}: {exc}", file=sys.stderr)
        return 2
    except host_lock.AdmissionRefused as exc:
        print(f"UAT bring-up refused for {platform}: host is not ready for heavy work\n{exc.report}", file=sys.stderr)
        return host_lock.EXIT_ADMISSION
    print(report, file=sys.stderr)
    return 0


def _bring_down(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    compose_env: dict[str, str],
    *,
    remove_volumes: bool,
    dry_run: bool,
) -> int:
    mode = "volumes" if remove_volumes else "containers"
    try:
        if mocker_launch.applies(spec):
            result = mocker_launch.teardown_stack(
                spec,
                project_name,
                mode,
                env=compose_env,
                runner=docker_assets.run_docker_command,
                dry_run=dry_run,
            )
        else:
            result = docker_assets.run_docker_command(
                docker_assets.compose_down_command(spec, project_name, mode),
                dry_run=dry_run,
                timeout_s=300,
                cwd=docker_assets.REPO_ROOT,
                env=compose_env,
            )
    except docker_assets.DockerAssetError as exc:
        print(f"UAT bring-down failed for {spec.platform}: {exc}", file=sys.stderr)
        return 2
    print(result.stdout if mocker_launch.applies(spec) and result.succeeded else result.command)
    if not result.succeeded:
        details = result.error or result.stderr or result.stdout or f"exit {result.returncode}"
        print(f"UAT bring-down failed for {spec.platform}: {details}", file=sys.stderr)
        return result.returncode or 1
    if remove_volumes:
        sweep = docker_assets.sweep_leaked_mocker_volumes(project_name, spec, dry_run=dry_run)
        for volume_name in sweep.removed:
            print(f"removed volume {volume_name}")
        if sweep.failures:
            print(
                f"UAT bring-down left volumes for {spec.platform}: {'; '.join(sweep.failures)}",
                file=sys.stderr,
            )
            return 1
    if not dry_run:
        matrix.invalidate_reachability_cache_after_lifecycle_change()
    print(f"UAT bring-down OK for {spec.platform} (project={project_name})")
    return 0


def _start_stack(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    compose_env: dict[str, str],
    *,
    timeout_s: int,
    dry_run: bool,
) -> docker_assets.DockerCommandResult:
    service_failure = docker_assets.ensure_container_service(
        docker_assets.run_docker_command, dry_run=dry_run, cwd=docker_assets.REPO_ROOT, env=compose_env
    )
    if service_failure is not None:
        return service_failure
    if mocker_launch.applies(spec):
        result = mocker_launch.launch_stack(
            spec,
            project_name,
            env=compose_env,
            runner=docker_assets.run_docker_command,
            timeout_s=timeout_s,
            dry_run=dry_run,
        )
        print(result.stdout if result.succeeded else result.command)
        return result
    result = docker_assets.run_docker_command(
        docker_assets.compose_up_command(spec, project_name, start_timeout_s=timeout_s),
        dry_run=dry_run,
        timeout_s=timeout_s,
        cwd=docker_assets.REPO_ROOT,
        env=compose_env,
    )
    print(result.command)
    return result


def _prepull(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    compose_env: dict[str, str],
    *,
    timeout_s: int,
    dry_run: bool,
) -> int:
    built = None
    if mocker_launch.applies(spec):
        try:
            built = mocker_launch.build_images(
                spec,
                project_name,
                env=compose_env,
                runner=docker_assets.run_docker_command,
                timeout_s=timeout_s,
                dry_run=dry_run,
            )
        except docker_assets.DockerAssetError as exc:
            print(f"UAT prepull (build) failed for {spec.platform}: {exc}", file=sys.stderr)
            return 2
    if built is not None:
        print(built.command)
        if not built.succeeded:
            print(f"UAT prepull (build) failed for {spec.platform}: {built.stderr}", file=sys.stderr)
            return built.returncode
        print(f"UAT prepull OK for {spec.platform} (project={project_name})")
        return 0
    prepull_steps = (
        ("pull", docker_assets.compose_pull_command(spec, project_name)),
        ("build", docker_assets.compose_build_command(spec, project_name)),
    )
    for label, argv_cmd in prepull_steps:
        result = docker_assets.run_docker_command(
            argv_cmd,
            dry_run=dry_run,
            timeout_s=timeout_s,
            cwd=docker_assets.REPO_ROOT,
            env=compose_env,
        )
        print(result.command)
        if not result.succeeded:
            details = result.error or result.stderr or result.stdout or f"exit {result.returncode}"
            print(f"UAT prepull ({label}) failed for {spec.platform}: {details}", file=sys.stderr)
            return result.returncode or 1
    print(f"UAT prepull OK for {spec.platform} (project={project_name})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="uat-bring-up")
    parser.add_argument("--platform", required=True, help="Local UAT platform to start")
    parser.add_argument("--timeout-s", type=int, default=300, help="docker compose --wait timeout")
    parser.add_argument("--project-name", default=None, help="Optional docker compose project name override")
    parser.add_argument(
        "--benchmark-runs-dir",
        default=None,
        help=(
            "Benchmark run root to mount into platforms with host-path contracts "
            "(default: BENCHBOX_OUTPUT_DIR or ~/Developer/benchmark_runs)"
        ),
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print/run command construction without Docker execution"
    )
    parser.add_argument(
        "--down",
        action="store_true",
        help="Tear down the stack started by bring-up instead of starting it (make uat-bring-up DOWN=1)",
    )
    parser.add_argument(
        "--remove-volumes",
        action="store_true",
        help="With --down: also remove the stack's named volumes",
    )
    parser.add_argument(
        "--prepull-only",
        action="store_true",
        help=(
            "Run `compose pull --ignore-buildable` + `compose build` instead of `compose "
            "up` -- no health probe. Fetches images/builds ahead of a sweep so first-run "
            "downloads don't eat into cleanup.docker_start_timeout_s (make uat-prepull)."
        ),
    )
    parser.add_argument(
        "--prepull-timeout-s",
        type=int,
        default=900,
        help="Timeout for each prepull command (pull, then build); image pulls can be large (default: 900)",
    )
    args = parser.parse_args(argv)

    platform = args.platform.strip()
    if platform in DOCUMENT_ONLY_PLATFORMS:
        print(
            f"platform {platform!r} is document-only for UAT bring-up; see "
            f"https://benchbox.dev/docs/operations/uat-local-provisioning.html",
            file=sys.stderr,
        )
        return 2
    if platform not in automated_platforms():
        print(
            f"unknown platform {platform!r}; supported automated platforms: {', '.join(automated_platforms())}",
            file=sys.stderr,
        )
        return 2

    spec = docker_assets.docker_platform_spec(platform)
    try:
        docker_assets.validate_managed_start_allowed(spec)
        print(f"resolved container CLI: {docker_assets.resolve_container_cli()}")
    except docker_assets.DockerAssetError as exc:
        print(f"platform {platform!r} cannot be UAT-managed: {exc}", file=sys.stderr)
        return 2

    project_name = args.project_name or docker_assets.compose_project_name("manual", platform)
    benchmark_runs_dir = _benchmark_runs_dir(args.benchmark_runs_dir)
    try:
        compose_env = docker_assets.compose_environment(spec, benchmark_runs_dir=benchmark_runs_dir)
    except docker_assets.DockerAssetError as exc:
        print(f"UAT bring-up failed for {platform}: {exc}", file=sys.stderr)
        return 2

    try:
        docker_assets.validate_project_name_budget(spec, project_name)
    except docker_assets.DockerAssetError as exc:
        print(f"platform {platform!r} project name {project_name!r} is invalid: {exc}", file=sys.stderr)
        return 2

    if args.down:
        return _bring_down(spec, project_name, compose_env, remove_volumes=args.remove_volumes, dry_run=args.dry_run)

    if args.prepull_only:
        return _prepull(spec, project_name, compose_env, timeout_s=args.prepull_timeout_s, dry_run=args.dry_run)

    if not args.dry_run:
        admission = _admit_bring_up(platform, spec, compose_env)
        if admission:
            return admission

    try:
        result = _start_stack(spec, project_name, compose_env, timeout_s=args.timeout_s, dry_run=args.dry_run)
    except docker_assets.DockerAssetError as exc:
        print(f"UAT bring-up failed for {platform}: {exc}", file=sys.stderr)
        return 2
    if not result.succeeded:
        details = result.error or result.stderr or result.stdout or f"exit {result.returncode}"
        print(f"UAT bring-up failed for {platform}: {details}", file=sys.stderr)
        return result.returncode or 1

    matrix.invalidate_reachability_cache_after_lifecycle_change()
    if not args.dry_run:
        dropped = managed_runtime.verify_declared_settings(
            spec,
            project_name,
            env=compose_env,
            runner=docker_assets.run_docker_command,
        )
        if dropped:
            print(f"UAT bring-up failed for {platform}: {dropped}", file=sys.stderr)
            return 1
    if not args.dry_run and not matrix.platform_is_reachable(platform):
        endpoint = spec.tcp_probe_label or "configured endpoint"
        print(f"UAT bring-up failed for {platform}: {endpoint} is still unreachable", file=sys.stderr)
        return 1

    print(f"UAT bring-up OK for {platform} (project={project_name})")
    return 0


def _stop_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop_on_signal)
    raise SystemExit(main())
