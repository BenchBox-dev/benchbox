from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from benchbox.core.data_fetch.locking import interprocess_lock
from benchbox.utils.host_lock import lock_exclusive, try_lock
from tests.uat import docker_assets

MOCKER_CLI = "mocker"
BUILD_CONTEXT_ROOT = Path.home() / ".benchbox" / "build-contexts"
MOCKER_LAUNCH_PLATFORMS = frozenset({"doris", "lakesail", "pg-duckdb", "pg-mooncake", "singlestore", "velox"})
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"

_VAR_RE = re.compile(r"\$\{(?P<var>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:?-)(?P<default>[^}]*))?\}")
_ESCAPED_DOLLAR = "\x00"
_HEALTH_POLL_INTERVAL_S = 5.0
_HEALTH_PROBE_TIMEOUT_S = 60


@dataclass(frozen=True)
class MockerService:
    service: str
    container_name: str
    image: str
    platform: str | None = None
    memory: str | None = None
    cpus: str | None = None
    user: str | None = None
    shm_size: str | None = None
    entrypoint: tuple[str, ...] = ()
    command: tuple[str, ...] = ()
    ports: tuple[str, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()
    volumes: tuple[str, ...] = ()
    tmpfs: tuple[str, ...] = ()
    build: tuple[str, ...] = ()
    named_volumes: tuple[str, ...] = ()
    privileged: bool = False
    restart: str | None = None
    healthcheck: tuple[str, ...] = ()
    health_interval_s: float = _HEALTH_POLL_INTERVAL_S
    unsupported: tuple[str, ...] = field(default_factory=tuple)


def applies(spec: docker_assets.DockerPlatformSpec) -> bool:
    return spec.platform in MOCKER_LAUNCH_PLATFORMS and docker_assets.resolve_container_cli() == MOCKER_CLI


def container_name(project_name: str, service: str) -> str:
    return f"{project_name}-{service}-1"


def _expand(raw: object, env: Mapping[str, str]) -> str:
    text = str(raw).replace("$$", _ESCAPED_DOLLAR)

    def replace(match: re.Match[str]) -> str:
        var = match.group("var")
        value = env.get(var)
        op = match.group("op")
        if op == ":-":
            return value if value else match.group("default")
        if op == "-":
            return value if value is not None else match.group("default")
        if value is None:
            raise docker_assets.DockerAssetError(f"compose variable {var!r} is not set")
        return value

    return _VAR_RE.sub(replace, text).replace(_ESCAPED_DOLLAR, "$")


def _words(raw: object, env: Mapping[str, str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, list):
        return tuple(_expand(part, env) for part in raw)
    return tuple(shlex.split(_expand(raw, env)))


def _environment(raw: object, env: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    if isinstance(raw, dict):
        return tuple((str(key), _expand(value, env)) for key, value in raw.items())
    if isinstance(raw, list):
        pairs: list[tuple[str, str]] = []
        for item in raw:
            key, _, value = _expand(item, env).partition("=")
            pairs.append((key, value))
        return tuple(pairs)
    return ()


def _truthy(raw: object, env: Mapping[str, str]) -> bool:
    return _expand(raw, env).strip().lower() in {"1", "true", "yes", "on"}


def _healthcheck(raw: object, env: Mapping[str, str]) -> tuple[tuple[str, ...], float]:
    if not isinstance(raw, dict) or "test" not in raw:
        return (), _HEALTH_POLL_INTERVAL_S
    test = raw["test"]
    if isinstance(test, list):
        parts = [_expand(part, env) for part in test]
        if parts and parts[0] == "CMD-SHELL":
            argv = ("sh", "-c", " ".join(parts[1:]))
        elif parts and parts[0] == "CMD":
            argv = tuple(parts[1:])
        else:
            argv = ()
    else:
        argv = ("sh", "-c", _expand(test, env))
    interval = _HEALTH_POLL_INTERVAL_S
    raw_interval = str(raw.get("interval", "")).strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)s", raw_interval)
    if match:
        interval = min(float(match.group(1)), 15.0)
    return argv, interval


def _memory(service: dict, env: Mapping[str, str]) -> str | None:
    raw = service.get("mem_limit")
    if not raw:
        deploy = service.get("deploy")
        resources = deploy.get("resources") if isinstance(deploy, dict) else None
        limits = resources.get("limits") if isinstance(resources, dict) else None
        raw = limits.get("memory") if isinstance(limits, dict) else None
    return _expand(raw, env).strip() if raw else None


def _cpus(service: dict, env: Mapping[str, str]) -> str | None:
    raw = service.get("cpus")
    if not raw:
        deploy = service.get("deploy")
        resources = deploy.get("resources") if isinstance(deploy, dict) else None
        limits = resources.get("limits") if isinstance(resources, dict) else None
        raw = limits.get("cpus") if isinstance(limits, dict) else None
    return _expand(raw, env).strip() if raw else None


_SUPPORTED_KEYS = frozenset(
    {
        "image",
        "platform",
        "mem_limit",
        "cpus",
        "user",
        "shm_size",
        "deploy",
        "entrypoint",
        "command",
        "ports",
        "environment",
        "volumes",
        "tmpfs",
        "build",
        "privileged",
        "restart",
        "healthcheck",
    }
)


def _build_arguments(raw: object, env: Mapping[str, str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    supported = {"context", "dockerfile", "target", "args"}
    if not isinstance(raw, dict) or set(raw) - supported or raw.get("context") != "../..":
        raise docker_assets.DockerAssetError(f"mocker launch cannot translate compose build settings: {raw!r}")
    stage = ("--target", _expand(raw["target"], env)) if "target" in raw else ()
    arguments = [item for pair in _environment(raw.get("args"), env) for item in ("--build-arg", "=".join(pair))]
    return ("-f", _expand(raw["dockerfile"], env), *stage, *arguments)


_REMOTE_SOURCE = ("http://", "https://", "git@")


def copied_sources(dockerfile: str, stage: str | None = None) -> list[str]:
    stages: list[tuple[list[str], list[str]]] = []
    names: dict[str, int] = {}
    for line in dockerfile.replace("\\\n", " ").splitlines():
        instruction, *words = line.split() or [""]
        operands = [word for word in words if not word.startswith("--")]
        if instruction.upper() == "FROM":
            base, *alias = (word.lower() for word in operands)
            position = len(stages)
            stages.append(([str(names[base])] if base in names else [], []))
            names[str(position)] = position
            if alias:
                names[alias[-1]] = position
        elif instruction.upper() in {"ADD", "COPY"}:
            origins = [word.removeprefix("--from=").lower() for word in words if word.startswith("--from=")]
            stages[-1][0].extend(origins)
            if not origins:
                if operands[0].startswith("["):
                    operands = json.loads(" ".join(operands))
                local = (source for source in operands[:-1] if not source.startswith(_REMOTE_SOURCE))
                stages[-1][1].extend(source.lstrip("/") or "." for source in local)
    sources: list[str] = []
    needed = [len(stages) - 1 if stage is None else names[stage.lower()]]
    seen: set[int] = set()
    while needed:
        position = needed.pop()
        if position not in seen:
            seen.add(position)
            origins, copied = stages[position]
            needed += [names[origin] for origin in origins if origin in names]
            sources += copied
    return sources


def stage_build_context(target: Path, dockerfile: str, stage: str | None = None) -> None:
    try:
        copied = copied_sources((docker_assets.REPO_ROOT / dockerfile).read_text(encoding="utf-8"), stage)
        listed = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--"]
        listed += [dockerfile, ".dockerignore", *copied]
        names = subprocess.run(listed, cwd=docker_assets.REPO_ROOT, check=True, capture_output=True, text=True).stdout
        for name in filter(None, names.split("\0")):
            source = docker_assets.REPO_ROOT / name
            if source.is_file():
                (target / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target / name)
    except (OSError, subprocess.SubprocessError) as exc:
        reason = getattr(exc, "stderr", None) or exc
        raise docker_assets.DockerAssetError(f"cannot stage the image build context: {reason}") from exc


def _remove_abandoned_contexts() -> None:
    for context in BUILD_CONTEXT_ROOT.glob("build-*"):
        try:
            owner = os.open(context, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            if try_lock(owner):
                shutil.rmtree(context, ignore_errors=True)
        finally:
            os.close(owner)


@contextmanager
def _staged_checkout(dockerfile: str, stage: str | None = None) -> Iterator[Path]:
    BUILD_CONTEXT_ROOT.mkdir(parents=True, exist_ok=True)
    with interprocess_lock(BUILD_CONTEXT_ROOT):
        _remove_abandoned_contexts()
        staged = Path(tempfile.mkdtemp(prefix="build-", dir=BUILD_CONTEXT_ROOT))
        owner = os.open(staged, os.O_RDONLY)
        lock_exclusive(owner)
    try:
        stage_build_context(staged, dockerfile, stage)
        yield staged
    finally:
        shutil.rmtree(staged, ignore_errors=True)
        os.close(owner)


def build_images(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    *,
    env: Mapping[str, str] | None = None,
    runner: docker_assets.DockerRunner = docker_assets.run_docker_command,
    timeout_s: int = 300,
    dry_run: bool = False,
) -> docker_assets.DockerCommandResult | None:
    services = [service for service in build_services(spec, project_name, env=env) if service.build]
    if not services:
        return None
    result = None
    for service in services:
        platform = ("--platform", service.platform) if service.platform else ()
        argv = [MOCKER_CLI, "build", *platform, *service.build, "-t", service.image, "."]
        options = dict(zip(service.build[::2], service.build[1::2], strict=True))
        checkout = _staged_checkout(options["-f"], options.get("--target"))
        with nullcontext(docker_assets.REPO_ROOT) if dry_run else checkout as context:
            result = runner(argv, dry_run=dry_run, timeout_s=timeout_s, cwd=context, env=dict(env) if env else None)
        if not result.succeeded:
            return _failure(result, f"mocker build of {service.image} failed")
    return result


def _volume_arg(
    project_name: str, raw: object, declared_volumes: frozenset[str], env: Mapping[str, str]
) -> tuple[str, str | None]:
    text = _expand(raw, env)
    source, _, rest = text.partition(":")
    if source in declared_volumes:
        name = f"{project_name}-{source}"
        return f"{name}:{rest}", name
    return text, None


def build_services(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[MockerService, ...]:
    environment = {**os.environ, **(env or {})}
    services: list[MockerService] = []
    for compose_file in spec.compose_files:
        try:
            document = yaml.safe_load(Path(compose_file).read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise docker_assets.DockerAssetError(f"cannot read compose file {compose_file}: {exc}") from exc
        raw_services = document.get("services") if isinstance(document, dict) else None
        if not isinstance(raw_services, dict):
            continue
        declared_volumes = frozenset(
            str(key) for key in (document.get("volumes") or {}) if isinstance(document.get("volumes"), dict)
        )
        for name, service in raw_services.items():
            if not isinstance(service, dict) or (spec.services and name not in spec.services):
                continue
            image = service.get("image")
            if not image:
                raise docker_assets.DockerAssetError(f"service {name!r} in {compose_file} has no image to run")
            volumes: list[str] = []
            named: list[str] = []
            for raw_volume in service.get("volumes") or ():
                arg, volume_name = _volume_arg(project_name, raw_volume, declared_volumes, environment)
                volumes.append(arg)
                if volume_name:
                    named.append(volume_name)
            healthcheck, interval = _healthcheck(service.get("healthcheck"), environment)
            platform = service.get("platform")
            restart = service.get("restart")
            user = service.get("user")
            shm_size = service.get("shm_size")
            services.append(
                MockerService(
                    service=str(name),
                    container_name=container_name(project_name, str(name)),
                    image=_expand(image, environment),
                    platform=_expand(platform, environment) if platform else None,
                    memory=_memory(service, environment),
                    cpus=_cpus(service, environment),
                    user=_expand(user, environment) if user is not None else None,
                    shm_size=_expand(shm_size, environment) if shm_size else None,
                    entrypoint=_words(service.get("entrypoint"), environment),
                    command=_words(service.get("command"), environment),
                    ports=tuple(_expand(port, environment) for port in service.get("ports") or ()),
                    environment=_environment(service.get("environment"), environment),
                    volumes=tuple(volumes),
                    tmpfs=tuple(_expand(path, environment) for path in service.get("tmpfs") or ()),
                    build=_build_arguments(service.get("build"), environment),
                    named_volumes=tuple(named),
                    privileged=_truthy(service.get("privileged"), environment) if "privileged" in service else False,
                    restart=_expand(restart, environment) if restart else None,
                    healthcheck=healthcheck,
                    health_interval_s=interval,
                    unsupported=tuple(sorted(set(service) - _SUPPORTED_KEYS)),
                )
            )
    if not services:
        raise docker_assets.DockerAssetError(f"no compose service found for platform {spec.platform!r}")
    unsupported = [f"{svc.service}: {', '.join(svc.unsupported)}" for svc in services if svc.unsupported]
    if unsupported:
        raise docker_assets.DockerAssetError(
            "mocker launch cannot translate compose setting(s) that mocker run has no flag for: "
            + "; ".join(unsupported)
        )
    return tuple(services)


def run_command(service: MockerService, project_name: str) -> list[str]:
    argv = [
        MOCKER_CLI,
        "run",
        "-d",
        "--name",
        service.container_name,
        "--label",
        f"{COMPOSE_PROJECT_LABEL}={project_name}",
        "--label",
        f"{COMPOSE_SERVICE_LABEL}={service.service}",
    ]
    if service.platform:
        argv.extend(["--platform", service.platform])
    if service.memory:
        argv.extend(["-m", service.memory])
    if service.cpus:
        argv.extend(["--cpus", service.cpus])
    if service.user:
        argv.extend(["--user", service.user])
    if service.shm_size:
        argv.extend(["--shm-size", service.shm_size])
    if service.privileged:
        argv.append("--privileged")
    if service.restart:
        argv.extend(["--restart", service.restart])
    for port in service.ports:
        argv.extend(["-p", port])
    for key, value in service.environment:
        argv.extend(["-e", f"{key}={value}"])
    for volume in service.volumes:
        argv.extend(["-v", volume])
    for path in service.tmpfs:
        argv.extend(["--tmpfs", path])
    if service.entrypoint:
        argv.extend(["--entrypoint", service.entrypoint[0]])
    argv.append(service.image)
    argv.extend(service.entrypoint[1:])
    argv.extend(service.command)
    return argv


def exec_command(project_name: str, service: str, inner: Sequence[str]) -> list[str]:
    return [MOCKER_CLI, "exec", container_name(project_name, service), *inner]


def container_ids_command(project_name: str) -> list[str]:
    return [MOCKER_CLI, "ps", "-a", "-q", "--filter", f"label={COMPOSE_PROJECT_LABEL}={project_name}"]


def logs_command(spec: docker_assets.DockerPlatformSpec, project_name: str, *, tail: int = 500) -> list[str]:
    return [MOCKER_CLI, "logs", "--tail", str(tail), container_name(project_name, spec.services[0])]


def _summary(argv: Sequence[str], limit: int = 160) -> str:
    text = shlex.join(argv)
    return text if len(text) <= limit else f"{text[:limit]}..."


def _failure(result: docker_assets.DockerCommandResult, label: str) -> docker_assets.DockerCommandResult:
    return replace(result, returncode=result.returncode or 1, stderr=f"{label}: {result.detail}")


def _first_unhealthy(
    healthchecks: Mapping[str, tuple[tuple[str, ...], float]],
    project_name: str,
    call: Callable[[list[str], int], docker_assets.DockerCommandResult],
    *,
    timeout_s: int,
    deadline: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> docker_assets.DockerCommandResult | None:
    for service, (healthcheck, interval_s) in healthchecks.items():
        if not healthcheck:
            continue
        command = exec_command(project_name, service, healthcheck)
        detail = "no time was left to run its healthcheck"
        while (remaining_s := deadline - monotonic()) > 0:
            probe = call(command, min(_HEALTH_PROBE_TIMEOUT_S, math.ceil(remaining_s)))
            if probe.succeeded:
                break
            detail = probe.detail
            sleep(min(interval_s, max(0.0, deadline - monotonic())))
        else:
            return docker_assets.DockerCommandResult(
                argv=tuple(command),
                returncode=1,
                stdout="",
                stderr=f"service {service} did not become healthy within {timeout_s}s: {detail}",
            )
    return None


def _compose_healthchecks(
    compose_files: Sequence[Path], services: Sequence[str], env: Mapping[str, str] | None
) -> dict[str, tuple[tuple[str, ...], float]]:
    environment = {**os.environ, **(env or {})}
    healthchecks = {}
    for compose_file in compose_files:
        document = yaml.safe_load(Path(compose_file).read_text(encoding="utf-8"))
        for name, service in document["services"].items():
            if (not services or name in services) and "healthcheck" in service:
                healthchecks[name] = _healthcheck(service["healthcheck"], environment)
    return healthchecks


def start_compose_stack(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    *,
    env: Mapping[str, str] | None = None,
    runner: docker_assets.DockerRunner = docker_assets.run_docker_command,
    timeout_s: int = 300,
    dry_run: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> docker_assets.DockerCommandResult:
    run_env = dict(env) if env else None

    def call(argv: list[str], step_timeout_s: int) -> docker_assets.DockerCommandResult:
        return runner(argv, dry_run=dry_run, timeout_s=step_timeout_s, cwd=docker_assets.REPO_ROOT, env=run_env)

    deadline = monotonic() + timeout_s
    started = call(docker_assets.compose_up_command(spec, project_name, start_timeout_s=timeout_s), timeout_s)
    if not started.succeeded or dry_run or docker_assets.resolve_container_cli() != MOCKER_CLI:
        return started
    unhealthy = _first_unhealthy(
        _compose_healthchecks(spec.compose_files, spec.services, env),
        project_name,
        call,
        timeout_s=timeout_s,
        deadline=deadline,
        sleep=sleep,
        monotonic=monotonic,
    )
    return unhealthy or started


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wait until a mocker compose project passes its healthchecks")
    parser.add_argument("project")
    parser.add_argument("compose_file", type=Path)
    parser.add_argument("--timeout-s", type=int, default=300)
    args = parser.parse_args(argv)
    unhealthy = _first_unhealthy(
        _compose_healthchecks((args.compose_file,), (), None),
        args.project,
        lambda command, limit_s: docker_assets.run_docker_command(
            command, timeout_s=limit_s, cwd=docker_assets.REPO_ROOT
        ),
        timeout_s=args.timeout_s,
        deadline=time.monotonic() + args.timeout_s,
        sleep=time.sleep,
        monotonic=time.monotonic,
    )
    if unhealthy is not None:
        print(unhealthy.detail, file=sys.stderr)
        return 1
    return 0


def launch_stack(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    *,
    env: Mapping[str, str] | None = None,
    runner: docker_assets.DockerRunner = docker_assets.run_docker_command,
    timeout_s: int = 300,
    cwd: Path | str | None = None,
    dry_run: bool = False,
    sleep=time.sleep,
    monotonic=time.monotonic,
) -> docker_assets.DockerCommandResult:
    services = build_services(spec, project_name, env=env)
    run_env = dict(env) if env else None
    work_dir = cwd or docker_assets.REPO_ROOT
    commands: list[list[str]] = []

    def call(argv: list[str], *, step_timeout: int | float) -> docker_assets.DockerCommandResult:
        commands.append(argv)
        return runner(argv, dry_run=dry_run, timeout_s=int(step_timeout), cwd=work_dir, env=run_env)

    built = build_images(spec, project_name, env=env, runner=runner, timeout_s=timeout_s, dry_run=dry_run)
    if built is not None:
        if not built.succeeded:
            return built
        commands.append(list(built.argv))

    for service in services:
        call([MOCKER_CLI, "rm", "-f", service.container_name], step_timeout=60)
        for volume in service.named_volumes:
            created = call([MOCKER_CLI, "volume", "create", volume], step_timeout=60)
            if not created.succeeded and "already exists" not in f"{created.stderr} {created.stdout}".lower():
                return _failure(created, f"mocker volume create {volume} failed")
        started = call(run_command(service, project_name), step_timeout=timeout_s)
        if not started.succeeded:
            return _failure(started, f"mocker run for service {service.service} failed")

    if not dry_run:
        unhealthy = _first_unhealthy(
            {service.service: (service.healthcheck, service.health_interval_s) for service in services},
            project_name,
            lambda argv, limit_s: call(argv, step_timeout=limit_s),
            timeout_s=timeout_s,
            deadline=monotonic() + timeout_s,
            sleep=sleep,
            monotonic=monotonic,
        )
        if unhealthy is not None:
            return unhealthy

    return docker_assets.DockerCommandResult(
        argv=tuple(commands[-1]) if commands else (),
        returncode=0,
        stdout="\n".join(_summary(argv) for argv in commands),
        stderr="",
        dry_run=dry_run,
    )


def down_commands(spec: docker_assets.DockerPlatformSpec, project_name: str, cleanup_mode: str) -> list[list[str]]:
    if cleanup_mode == "off":
        raise docker_assets.DockerAssetError("cleanup_mode='off' does not have a Docker teardown command")
    if cleanup_mode not in {"containers", "volumes", "images"}:
        raise docker_assets.DockerAssetError(
            f"Unknown Docker cleanup mode {cleanup_mode!r}; valid: containers, volumes, images"
        )
    return [[MOCKER_CLI, "rm", "-f", container_name(project_name, service)] for service in spec.services]


def teardown_stack(
    spec: docker_assets.DockerPlatformSpec,
    project_name: str,
    cleanup_mode: str,
    *,
    runner: docker_assets.DockerRunner = docker_assets.run_docker_command,
    timeout_s: int = 120,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    dry_run: bool = False,
) -> docker_assets.DockerCommandResult:
    commands = down_commands(spec, project_name, cleanup_mode)
    run_env = dict(env) if env else None
    work_dir = cwd or docker_assets.REPO_ROOT
    for argv in commands:
        result = runner(argv, dry_run=dry_run, timeout_s=timeout_s, cwd=work_dir, env=run_env)
        absent = "not found" in f"{result.stderr} {result.stdout}".lower() or "no such" in f"{result.stderr}".lower()
        if not result.succeeded and not absent:
            return result
    return docker_assets.DockerCommandResult(
        argv=tuple(commands[-1]),
        returncode=0,
        stdout="\n".join(_summary(argv) for argv in commands),
        stderr="",
        dry_run=dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
