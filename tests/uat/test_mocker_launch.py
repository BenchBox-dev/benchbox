from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from benchbox.utils import host_lock
from tests.uat import docker_assets, managed_runtime, matrix, mocker_launch

pytestmark = pytest.mark.medium

PROJECT = "benchbox-uat-doris"
HEALTHY_PROBE = (
    "cgroup_memory=6442450944\n"
    "mem_total_kb=6291456\n"
    "ulimit_n_soft=1048576\n"
    "ulimit_n_hard=1048576\n"
    "arch=x86_64\n"
    "cpus=4\n"
    "entrypoint_marker=present\n"
)


@pytest.fixture
def mocker_cli(monkeypatch, tmp_path):
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, "mocker")
    monkeypatch.setattr(mocker_launch, "stage_build_context", lambda target, dockerfile, stage: None)
    monkeypatch.setattr(mocker_launch, "BUILD_CONTEXT_ROOT", tmp_path / "build-contexts")
    docker_assets.resolve_container_cli.cache_clear()
    yield
    docker_assets.resolve_container_cli.cache_clear()


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index, token in enumerate(argv) if token == flag]


def _runner(script=None):
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if script:
            result = script(list(argv))
            if result is not None:
                return result
        return docker_assets.DockerCommandResult(tuple(argv), 0, "", "")

    run.calls = calls
    return run


def test_applies_only_to_mocker_launch_platforms(mocker_cli, monkeypatch):
    assert mocker_launch.applies(docker_assets.docker_platform_spec("doris"))
    assert mocker_launch.applies(docker_assets.docker_platform_spec("singlestore"))
    assert mocker_launch.applies(docker_assets.docker_platform_spec("lakesail"))
    assert not mocker_launch.applies(docker_assets.docker_platform_spec("postgresql"))
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, "docker")
    docker_assets.resolve_container_cli.cache_clear()
    assert not mocker_launch.applies(docker_assets.docker_platform_spec("doris"))


def test_velox_runs_on_the_platform_its_compose_file_declares(mocker_cli, monkeypatch):
    monkeypatch.delenv("VELOX_DOCKER_PLATFORM", raising=False)
    spec = docker_assets.docker_platform_spec("velox")
    assert mocker_launch.applies(spec)
    run = _runner()
    result = mocker_launch.launch_stack(
        spec, PROJECT, env={"BENCHBOX_DATA_DIR": "/runs"}, runner=run, sleep=lambda s: None
    )
    assert result.succeeded
    (argv,) = [call for call in run.calls if call[:3] == ["mocker", "run", "-d"]]
    assert _flag_values(argv, "--platform") == ["linux/amd64"]
    assert run.calls[0] == [
        "mocker",
        "build",
        "--platform",
        "linux/amd64",
        "-f",
        "docker/velox/Dockerfile",
        "--target",
        "server",
        "--build-arg",
        "GLUTEN_VERSION=1.8.0",
        "-t",
        "benchbox-velox:dev",
        ".",
    ]
    assert argv[-2:] == ["benchbox-velox:dev", "connect"]


def _build_velox(runner) -> None:
    spec = docker_assets.docker_platform_spec("velox")
    mocker_launch.build_images(spec, PROJECT, env={"BENCHBOX_DATA_DIR": "/runs"}, runner=runner)


def test_the_build_runs_from_a_staged_copy_that_is_removed_afterwards(mocker_cli):
    root = mocker_launch.BUILD_CONTEXT_ROOT
    built_from = []

    def run(argv, **kwargs):
        assert kwargs["cwd"].is_dir()
        built_from.append(kwargs["cwd"])
        return docker_assets.DockerCommandResult(tuple(argv), 0, "", "")

    _build_velox(run)
    assert [context.parent for context in built_from] == [root]
    assert list(root.iterdir()) == []


_HELD_BUILD = """
import sys, time
from pathlib import Path
from tests.uat import mocker_launch
mocker_launch.BUILD_CONTEXT_ROOT = Path(sys.argv[1])
mocker_launch.stage_build_context = lambda target, dockerfile, stage: None
with mocker_launch._staged_checkout("Dockerfile") as context:
    print(context, flush=True)
    time.sleep(60)
"""


def test_a_copy_is_kept_while_its_build_runs_and_removed_once_that_build_is_killed(mocker_cli):
    root = mocker_launch.BUILD_CONTEXT_ROOT
    owner = subprocess.Popen(
        [sys.executable, "-c", _HELD_BUILD, str(root)],
        cwd=docker_assets.REPO_ROOT,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        held = Path(owner.stdout.readline().strip())
        assert held.parent == root
        _build_velox(_runner())
        assert held.is_dir()
    finally:
        owner.kill()
        owner.communicate()
    assert held.is_dir()
    _build_velox(_runner())
    assert not held.exists()


def test_build_contexts_live_where_the_macos_builder_can_read_them():
    assert mocker_launch.BUILD_CONTEXT_ROOT.is_relative_to(Path.home())


def test_a_dry_run_or_an_image_without_a_build_stages_nothing(mocker_cli):
    env = {"BENCHBOX_DATA_DIR": "/runs"}
    run = _runner()
    mocker_launch.build_images(docker_assets.docker_platform_spec("velox"), PROJECT, env=env, runner=run, dry_run=True)
    assert len(run.calls) == 1
    assert mocker_launch.build_images(docker_assets.docker_platform_spec("doris"), PROJECT, env=env, runner=run) is None
    assert len(run.calls) == 1 and not mocker_launch.BUILD_CONTEXT_ROOT.exists()


def test_staging_outside_a_git_checkout_names_the_reason(tmp_path, monkeypatch):
    (tmp_path / "Dockerfile").write_text("FROM x\n")
    monkeypatch.setattr(docker_assets, "REPO_ROOT", tmp_path)
    with pytest.raises(docker_assets.DockerAssetError, match="not a git repository"):
        mocker_launch.stage_build_context(tmp_path / "staged", "Dockerfile")


@pytest.mark.parametrize(
    ("cli", "platform", "expected"),
    [
        ("mocker", "velox", [("mocker", "build")]),
        ("mocker", "postgresql", [("mocker", "compose"), ("mocker", "compose")]),
        ("docker", "velox", [("docker", "compose"), ("docker", "compose")]),
    ],
)
def test_prepull_builds_directly_only_for_images_mocker_must_build(cli, platform, expected, mocker_cli, monkeypatch):
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, cli)
    docker_assets.resolve_container_cli.cache_clear()
    calls = []

    def run(argv, **kwargs):
        calls.append(tuple(argv[:2]))
        return docker_assets.DockerCommandResult(tuple(argv), 0, "", "")

    monkeypatch.setattr(docker_assets, "run_docker_command", run)
    module = _load_bring_up_module()
    assert module.main(["--platform", platform, "--prepull-only"]) == 0
    assert calls == expected


def test_the_staged_build_context_holds_only_what_the_dockerfile_copies(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    for directory in ("docker", "pkg/__pycache__", "tests"):
        (checkout / directory).mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
    for name, text in {
        ".gitignore": "__pycache__/\n",
        "docker/Dockerfile": "FROM x\nCOPY --from=tools /uv /bin/\nCOPY --chown=a:a README.md \\\n  pkg /opt/\n",
        "README.md": "",
        "pkg/gone.py": "",
        "pkg/kept.py": "",
        "pkg/new.py": "",
        "pkg/__pycache__/kept.pyc": "",
        "tests/test_pkg.py": "",
        "uv": "",
    }.items():
        (checkout / name).write_text(text)
    subprocess.run(["git", "add", "pkg/gone.py", "pkg/kept.py", "tests"], cwd=checkout, check=True)
    (checkout / "pkg" / "gone.py").unlink()
    monkeypatch.setattr(docker_assets, "REPO_ROOT", checkout)
    staged = tmp_path / "staged"
    mocker_launch.stage_build_context(staged, "docker/Dockerfile")
    assert sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()) == [
        "README.md",
        "docker/Dockerfile",
        "pkg/kept.py",
        "pkg/new.py",
    ]


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("server", ["conf"]),
        ("runner", ["pkg", "conf", "src"]),
        (None, ["pkg", "conf", "src"]),
        ("tools", ["src"]),
    ],
)
def test_copied_sources_follow_only_the_stages_a_build_needs(stage, expected):
    dockerfile = (
        "FROM golang AS tools\nCOPY src /src\n"
        "FROM --platform=linux/amd64 spark AS server\nCOPY conf /conf\n"
        "FROM server AS runner\nCOPY --from=tools /tool /bin/\nCOPY pkg /pkg\n"
    )
    assert sorted(mocker_launch.copied_sources(dockerfile, stage)) == sorted(expected)


@pytest.mark.parametrize(
    ("dockerfile", "expected"),
    [
        ("FROM spark\nADD pkg /pkg\n", ["pkg"]),
        ("FROM spark\nADD https://example.com/tool.tgz /tool\nCOPY conf /conf\n", ["conf"]),
        ("FROM golang\nCOPY src /src\nFROM spark\nCOPY --from=0 /tool /bin/\n", ["src"]),
        ("FROM spark\nCOPY one /one\nFROM spark\nCOPY two /two\nCOPY --from=0 /one /one\n", ["one", "two"]),
        ("FROM spark\nCOPY unused /unused\nFROM golang\nCOPY pkg /pkg\n", ["pkg"]),
        ("FROM spark\nCOPY unused /unused\nFROM spark\nCOPY pkg /pkg\n", ["pkg"]),
        ("FROM golang AS Build\nCOPY src /src\nFROM spark\nCOPY --from=build /tool /bin/\n", ["src"]),
        ("FROM spark AS spark\nCOPY --from=ghcr.io/tools/uv:1 /uv /bin/\nCOPY pkg /pkg\n", ["pkg"]),
        ('FROM spark\nADD ["pkg", "/pkg"]\nCOPY --chown=1:1 ["conf", "etc", "/conf/"]\n', ["conf", "etc", "pkg"]),
    ],
    ids=[
        "add",
        "remote-add",
        "numbered-stage",
        "two-unnamed-stages",
        "unneeded-stage",
        "unneeded-stage-with-the-same-image",
        "stage-name-in-another-case",
        "stage-named-like-its-image",
        "json-form",
    ],
)
def test_copied_sources_reads_added_files_and_numbered_stages(dockerfile, expected):
    assert sorted(mocker_launch.copied_sources(dockerfile)) == expected


def test_copied_sources_follows_a_stage_that_is_declared_later():
    dockerfile = "FROM spark AS final\nCOPY --from=builder /tool /bin/\nFROM golang AS builder\nCOPY src /src\n"
    assert mocker_launch.copied_sources(dockerfile, "final") == ["src"]


def test_uat_images_build_while_the_checkout_package_is_hidden():
    root = docker_assets.REPO_ROOT
    action = (root / ".github/actions/release-uat-env/action.yml").read_text(encoding="utf-8")
    hidden = set(re.findall(r'mv (\S+) "\$RUNNER_TEMP/', action))
    copied = {}
    for spec in docker_assets.docker_platform_specs().values():
        services = {}
        for compose_file in spec.compose_files:
            services |= yaml.safe_load(compose_file.read_text(encoding="utf-8"))["services"]
        for name in spec.services or services:
            if build := services[name].get("build"):
                dockerfile = (root / build["dockerfile"]).read_text(encoding="utf-8")
                copied[name] = mocker_launch.copied_sources(dockerfile, build.get("target"))

    assert hidden == {"benchbox"}
    assert "velox-connect" in copied
    assert {
        name: sources
        for name, sources in copied.items()
        if any(source == "." or source.split("/")[0] in hidden for source in sources)
    } == {}


def test_doris_translation_carries_memory_entrypoint_ports_and_labels(mocker_cli):
    spec = docker_assets.docker_platform_spec("doris")
    (service,) = mocker_launch.build_services(spec, PROJECT, env={})
    argv = mocker_launch.run_command(service, PROJECT)
    assert argv[:5] == ["mocker", "run", "-d", "--name", f"{PROJECT}-doris-1"]
    assert _flag_values(argv, "-m") == ["6g"]
    assert _flag_values(argv, "--entrypoint") == ["bash"]
    assert _flag_values(argv, "-p") == ["19031:9030", "18030:8030", "18040:8040"]
    assert "SKIP_CHECK_ULIMIT=true" in _flag_values(argv, "-e")
    assert f"com.docker.compose.project={PROJECT}" in _flag_values(argv, "--label")
    assert "com.docker.compose.service=doris" in _flag_values(argv, "--label")
    assert f"{PROJECT}-doris-fe-meta:/opt/apache-doris/fe/doris-meta" in _flag_values(argv, "-v")
    assert "--privileged" not in argv
    image_index = argv.index(
        "apache/doris:4.0.3-all-slim@sha256:3237bfb73471da7482c6575cecc1632c96dec09509cd2e60bcb798e2c5342823"
    )
    assert argv[image_index + 1] == "-c"
    script = argv[image_index + 2]
    assert managed_runtime.ENTRYPOINT_MARKER_PATH in script
    assert '"$1"' in script and "$$" not in script


def test_singlestore_translation_carries_platform_memory_cpus_port_and_env(mocker_cli):
    spec = docker_assets.docker_platform_spec("singlestore")
    (service,) = mocker_launch.build_services(spec, "benchbox-uat-singlestore", env={})
    argv = mocker_launch.run_command(service, "benchbox-uat-singlestore")
    assert _flag_values(argv, "--platform") == ["linux/amd64"]
    assert _flag_values(argv, "-m") == ["4g"]
    assert _flag_values(argv, "--cpus") == ["4"]
    assert _flag_values(argv, "-p") == ["13306:3306"]
    assert _flag_values(argv, "-e") == ["ROOT_PASSWORD=benchbox"]
    assert argv[-1] == (
        "ghcr.io/singlestore-labs/singlestoredb-dev:0.2.90"
        "@sha256:2f181587a74b63a83e7dbd46b02e9dce031b8cacf1f5651bff297b2d8c87df37"
    )
    assert "--entrypoint" not in argv


def test_lakesail_translation_carries_memory_tmpfs_data_mount_and_port(mocker_cli):
    spec = docker_assets.docker_platform_spec("lakesail")
    project = "benchbox-uat-lakesail"
    (service,) = mocker_launch.build_services(spec, project, env={"BENCHBOX_DATA_DIR": "/runs"})
    argv = mocker_launch.run_command(service, project)
    assert _flag_values(argv, "-m") == ["6g"]
    assert _flag_values(argv, "--tmpfs") == ["/tmp:size=2g"]
    assert _flag_values(argv, "-v") == ["/runs:/runs:ro"]
    assert _flag_values(argv, "-p") == ["50051:50051"]
    assert argv[argv.index("benchbox-lakesail:dev") + 1 :] == ["spark", "server", "--ip", "0.0.0.0", "--port", "50051"]
    assert service.build[:2] == ("-f", "docker/lakesail/Dockerfile")


@pytest.mark.parametrize(
    ("platform", "volume", "command"),
    [
        ("pg-duckdb", "pg-duckdb18-data", []),
        ("pg-mooncake", "pg-mooncake18-data", ["postgres", "-c", "wal_level=logical"]),
    ],
)
def test_postgres_extension_starts_as_root_to_own_its_new_volume(platform, volume, command, mocker_cli):
    spec = docker_assets.docker_platform_spec(platform)
    assert mocker_launch.applies(spec)
    (service,) = mocker_launch.build_services(spec, PROJECT, env={})
    argv = mocker_launch.run_command(service, PROJECT)
    assert _flag_values(argv, "--user") == ["root"]
    assert _flag_values(argv, "--shm-size") == ["256mb"]
    assert _flag_values(argv, "-v") == [f"{PROJECT}-{volume}:/var/lib/postgresql"]
    assert argv[argv.index(service.image) + 1 :][:3] == command
    assert "pg_isready -U postgres" in service.healthcheck[-1]


def test_lakesail_memory_limit_is_overridable(mocker_cli):
    spec = docker_assets.docker_platform_spec("lakesail")
    env = {"BENCHBOX_DATA_DIR": "/runs", "LAKESAIL_MEMORY_LIMIT": "8g"}
    (service,) = mocker_launch.build_services(spec, "p", env=env)
    assert _flag_values(mocker_launch.run_command(service, "p"), "-m") == ["8g"]


def test_launch_builds_a_buildable_service_before_running_it(mocker_cli):
    spec = docker_assets.docker_platform_spec("lakesail")
    run = _runner()
    result = mocker_launch.launch_stack(
        spec, "benchbox-uat-lakesail", env={"BENCHBOX_DATA_DIR": "/runs"}, runner=run, sleep=lambda s: None
    )
    assert result.succeeded
    assert run.calls[0][:2] == ["mocker", "build"] and run.calls[0][-2:] == ["benchbox-lakesail:dev", "."]
    assert [call[1] for call in run.calls].index("run") > 0


def test_launch_stops_when_the_build_fails(mocker_cli):
    spec = docker_assets.docker_platform_spec("lakesail")

    def script(argv):
        if "build" in argv:
            return docker_assets.DockerCommandResult(tuple(argv), 1, "", "boom")
        return None

    run = _runner(script)
    result = mocker_launch.launch_stack(
        spec, "benchbox-uat-lakesail", env={"BENCHBOX_DATA_DIR": "/runs"}, runner=run, sleep=lambda s: None
    )
    assert not result.succeeded and "boom" in result.stderr
    assert not [call for call in run.calls if call[1] == "run"]


def test_env_overrides_drive_the_translation(mocker_cli):
    spec = docker_assets.docker_platform_spec("singlestore")
    env = {"SINGLESTORE_MEMORY_LIMIT": "6g", "SINGLESTORE_CPUS": "2", "SINGLESTORE_HOST_PORT": "23306"}
    (service,) = mocker_launch.build_services(spec, "p", env=env)
    argv = mocker_launch.run_command(service, "p")
    assert _flag_values(argv, "-m") == ["6g"]
    assert _flag_values(argv, "--cpus") == ["2"]
    assert _flag_values(argv, "-p") == ["23306:3306"]


def test_untranslatable_compose_setting_fails_loudly(mocker_cli, tmp_path: Path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  db:\n    image: x\n    ulimits:\n      nofile: 65536\n", encoding="utf-8")
    spec = docker_assets.DockerPlatformSpec(platform="doris", compose_files=(compose,), services=("db",))
    with pytest.raises(docker_assets.DockerAssetError, match="ulimits"):
        mocker_launch.build_services(spec, "p", env={})


def test_launch_runs_volumes_container_then_polls_the_healthcheck(mocker_cli):
    spec = docker_assets.docker_platform_spec("doris")
    health_attempts = []

    def script(argv):
        if argv[:2] == ["mocker", "exec"]:
            health_attempts.append(argv)
            code = 1 if len(health_attempts) < 3 else 0
            return docker_assets.DockerCommandResult(tuple(argv), code, "", "not ready")
        return None

    run = _runner(script)
    result = mocker_launch.launch_stack(spec, PROJECT, env={}, runner=run, timeout_s=300, sleep=lambda s: None)
    assert result.succeeded
    verbs = [call[1] for call in run.calls]
    assert verbs[0] == "rm" and run.calls[0][-1] == f"{PROJECT}-doris-1"
    assert verbs.count("volume") == 2
    assert verbs.count("run") == 1
    assert len(health_attempts) == 3
    assert health_attempts[0][2] == f"{PROJECT}-doris-1"


def _fails_health_checks(count: float):
    attempts: list[list[str]] = []

    def script(argv):
        if argv[1] != "exec":
            return None
        attempts.append(argv)
        failed = len(attempts) <= count
        return docker_assets.DockerCommandResult(tuple(argv), int(failed), "", "starting up" if failed else "")

    return script, attempts


@pytest.mark.parametrize("platform", ["presto", "trino", "clickhouse-server", "postgresql"])
def test_compose_start_waits_until_the_healthcheck_passes(platform, mocker_cli):
    spec = docker_assets.docker_platform_spec(platform)
    script, attempts = _fails_health_checks(2)
    run = _runner(script)
    waits: list[float] = []

    assert mocker_launch.start_compose_stack(spec, PROJECT, env={}, runner=run, sleep=waits.append).succeeded

    assert run.calls[0] == docker_assets.compose_up_command(spec, PROJECT)
    assert run.calls[1:] == attempts and len(attempts) == 3
    assert {attempt[2] for attempt in attempts} == {f"{PROJECT}-{spec.services[0]}-1"}
    assert len(waits) == 2


def test_compose_start_fails_when_the_start_timeout_ends_first(mocker_cli):
    spec = docker_assets.docker_platform_spec("trino")
    script, attempts = _fails_health_checks(float("inf"))
    clock = iter([0, 100, 110, 297, 298, 300])
    run = _runner(script)
    limits: list[int] = []
    pauses: list[float] = []

    def limited_run(argv, *, timeout_s, **kwargs):
        limits.append(timeout_s)
        return run(argv, **kwargs)

    result = mocker_launch.start_compose_stack(
        spec, "p", env={}, runner=limited_run, timeout_s=300, sleep=pauses.append, monotonic=lambda: next(clock)
    )

    assert not result.succeeded
    assert "service trino did not become healthy within 300s: starting up" in result.detail
    assert len(attempts) == 2
    assert limits == [300, 60, 3]
    assert pauses[-1] == 2


def test_compose_start_does_not_pass_a_healthcheck_after_the_start_timeout(mocker_cli):
    script, attempts = _fails_health_checks(0)
    clock = iter([0, 300])
    result = mocker_launch.start_compose_stack(
        docker_assets.docker_platform_spec("trino"),
        "p",
        env={},
        runner=_runner(script),
        timeout_s=300,
        monotonic=lambda: next(clock),
    )
    assert not result.succeeded and "no time was left to run its healthcheck" in result.detail
    assert attempts == []


def test_compose_start_returns_a_failed_compose_up_without_waiting(mocker_cli):
    run = _runner(lambda argv: docker_assets.DockerCommandResult(tuple(argv), 1, "", "no such image"))
    result = mocker_launch.start_compose_stack(docker_assets.docker_platform_spec("trino"), "p", env={}, runner=run)
    assert not result.succeeded and "no such image" in result.detail
    assert len(run.calls) == 1


@pytest.mark.parametrize(("cli", "dry_run"), [("docker", False), ("mocker", True)])
def test_compose_start_leaves_waiting_to_docker_and_skips_it_in_a_dry_run(cli, dry_run, mocker_cli, monkeypatch):
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, cli)
    docker_assets.resolve_container_cli.cache_clear()
    script, attempts = _fails_health_checks(float("inf"))
    spec = docker_assets.docker_platform_spec("trino")
    assert mocker_launch.start_compose_stack(spec, "p", env={}, runner=_runner(script), dry_run=dry_run).succeeded
    assert attempts == []


def test_launch_reports_an_unhealthy_stack_after_the_timeout(mocker_cli):
    spec = docker_assets.docker_platform_spec("singlestore")
    clock = iter(range(0, 1000, 100))

    def script(argv):
        if argv[:2] == ["mocker", "exec"]:
            return docker_assets.DockerCommandResult(tuple(argv), 1, "", "connection refused")
        return None

    result = mocker_launch.launch_stack(
        spec, "p", env={}, runner=_runner(script), timeout_s=300, sleep=lambda s: None, monotonic=lambda: next(clock)
    )
    assert not result.succeeded
    assert "did not become healthy" in result.stderr and "connection refused" in result.stderr


def test_launch_surfaces_a_failed_mocker_run(mocker_cli):
    spec = docker_assets.docker_platform_spec("singlestore")

    def script(argv):
        if argv[:2] == ["mocker", "run"]:
            return docker_assets.DockerCommandResult(tuple(argv), 1, "", "VM aborted")
        return None

    result = mocker_launch.launch_stack(spec, "p", env={}, runner=_runner(script), sleep=lambda s: None)
    assert not result.succeeded
    assert "mocker run for service singlestore failed" in result.stderr and "VM aborted" in result.stderr


def test_probe_and_diagnostic_commands_target_the_launched_container(mocker_cli):
    spec = docker_assets.docker_platform_spec("doris")
    probe = managed_runtime.probe_command(spec, PROJECT, "doris")
    assert probe[:3] == ["mocker", "exec", f"{PROJECT}-doris-1"]
    assert mocker_launch.container_ids_command(PROJECT)[-1] == f"label=com.docker.compose.project={PROJECT}"
    assert mocker_launch.logs_command(spec, PROJECT)[-1] == f"{PROJECT}-doris-1"


def test_probe_falls_back_to_compose_exec_under_docker(monkeypatch):
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, "docker")
    docker_assets.resolve_container_cli.cache_clear()
    spec = docker_assets.docker_platform_spec("doris")
    probe = managed_runtime.probe_command(spec, PROJECT, "doris")
    assert probe[1] == "compose" and "exec" in probe


def test_declared_settings_cover_the_mocker_launched_stacks(mocker_cli):
    doris = managed_runtime.compose_declared_settings(docker_assets.docker_platform_spec("doris"), env={})["doris"]
    assert doris.entrypoint and doris.memory_bytes == 6 * 1024**3
    singlestore = managed_runtime.compose_declared_settings(docker_assets.docker_platform_spec("singlestore"), env={})[
        "singlestore"
    ]
    assert singlestore.platform == "linux/amd64" and singlestore.cpus == 4
    assert singlestore.memory_bytes == 4 * 1024**3
    lakesail = managed_runtime.compose_declared_settings(
        docker_assets.docker_platform_spec("lakesail"), env={"BENCHBOX_DATA_DIR": "/runs"}
    )["lakesail-connect"]
    assert lakesail.memory_bytes == 6 * 1024**3


def test_cpu_shortfall_is_reported():
    declared = managed_runtime.DeclaredServiceSettings(service="s", cpus=4)
    assert managed_runtime.declared_settings_violations(declared, {"cpus": "4"}) == []
    assert (
        "cpus: declared 4, container sees 1" in managed_runtime.declared_settings_violations(declared, {"cpus": "1"})[0]
    )
    assert "did not report" in managed_runtime.declared_settings_violations(declared, {})[0]


def test_teardown_removes_the_container(mocker_cli):
    run = _runner()
    assert mocker_launch.teardown_stack(
        docker_assets.docker_platform_spec("doris"), PROJECT, "volumes", runner=run
    ).succeeded
    assert run.calls == [["mocker", "rm", "-f", f"{PROJECT}-doris-1"]]


def test_teardown_tolerates_an_absent_container_but_not_other_failures(mocker_cli):
    spec = docker_assets.docker_platform_spec("doris")

    def absent(argv):
        return docker_assets.DockerCommandResult(tuple(argv), 1, "", "container not found")

    def broken(argv):
        return docker_assets.DockerCommandResult(tuple(argv), 1, "", "daemon unreachable")

    assert mocker_launch.teardown_stack(spec, PROJECT, "containers", runner=_runner(absent)).succeeded
    assert not mocker_launch.teardown_stack(spec, PROJECT, "containers", runner=_runner(broken)).succeeded
    with pytest.raises(docker_assets.DockerAssetError):
        mocker_launch.teardown_stack(spec, PROJECT, "off", runner=_runner())


def _load_bring_up_module():
    path = Path("scripts/uat-bring-up/uat_bring_up.py").resolve()
    spec = importlib.util.spec_from_file_location("uat_bring_up_mocker_launch", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bring_up(monkeypatch, probe_stdout: str, respond=None):
    module = _load_bring_up_module()
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        scripted = respond(list(argv)) if respond is not None else None
        if scripted is not None:
            return scripted
        stdout = probe_stdout if argv[:2] == ["mocker", "exec"] and "sh" in argv and len(argv) > 4 else ""
        return docker_assets.DockerCommandResult(tuple(argv), 0, stdout, "")

    monkeypatch.setenv(host_lock.OWNER_ENV, "1:1.0")
    monkeypatch.setattr(module.docker_assets, "run_docker_command", fake_run)
    monkeypatch.setattr(matrix, "platform_is_reachable", lambda platform: True)
    monkeypatch.setattr(module, "_admit_bring_up", lambda *args, **kwargs: 0)
    real_launch_stack = mocker_launch.launch_stack
    monkeypatch.setattr(
        mocker_launch, "launch_stack", lambda *args, **kwargs: real_launch_stack(*args, sleep=lambda s: None, **kwargs)
    )
    return module, calls


def test_bring_up_uses_mocker_run_and_verifies_declared_settings(mocker_cli, monkeypatch, capsys):
    module, calls = _bring_up(monkeypatch, HEALTHY_PROBE)
    assert module.main(["--platform", "doris"]) == 0
    assert any(call[:3] == ["mocker", "run", "-d"] for call in calls)
    assert not any(call[:2] == ["mocker", "compose"] for call in calls)
    assert "UAT bring-up OK for doris" in capsys.readouterr().out


def test_bring_up_still_fails_loudly_when_the_launched_container_lacks_a_setting(mocker_cli, monkeypatch, capsys):
    module, _ = _bring_up(monkeypatch, HEALTHY_PROBE.replace("6442450944", "1112000000").replace("6291456", "1086000"))
    assert module.main(["--platform", "doris"]) == 1
    err = capsys.readouterr().err
    assert "UAT bring-up failed for doris" in err and "memory: declared 6.00 GiB" in err


def test_bring_up_fails_when_a_compose_stack_never_becomes_healthy(mocker_cli, monkeypatch, capsys):
    script, _ = _fails_health_checks(float("inf"))
    module, _ = _bring_up(monkeypatch, "", respond=script)
    clock = iter(range(0, 10_000, 400))
    real_start = mocker_launch.start_compose_stack
    monkeypatch.setattr(
        mocker_launch,
        "start_compose_stack",
        lambda *args, **kwargs: real_start(*args, sleep=lambda s: None, monotonic=lambda: next(clock), **kwargs),
    )
    assert module.main(["--platform", "databend"]) == 1
    captured = capsys.readouterr()
    assert "UAT bring-up failed for databend" in captured.err and "did not become healthy" in captured.err
    assert "UAT bring-up OK" not in captured.out


def test_bring_down_removes_the_launched_container(mocker_cli, monkeypatch, capsys):
    module, calls = _bring_up(monkeypatch, "")
    assert module.main(["--platform", "doris", "--down"]) == 0
    assert any(call[:3] == ["mocker", "rm", "-f"] for call in calls)
    assert "UAT bring-down OK for doris" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("platform", "volume"), [("doris", "doris-fe-meta"), ("singlestore", None), ("postgresql", "postgresql18-data")]
)
@pytest.mark.parametrize("removal_works", [True, False])
def test_bring_down_with_volumes_removes_the_volume_or_fails(
    removal_works, platform, volume, mocker_cli, monkeypatch, capsys
):
    module = _load_bring_up_module()
    spec = docker_assets.docker_platform_spec(platform)
    name = f"p-{volume or docker_assets.compose_declared_volume_names(spec)[0]}"
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        stdout = "0.9.10\n" if argv == ["mocker", "--version"] else ""
        if argv[:3] == ["mocker", "volume", "ls"]:
            stdout = f"{name}\nother-{name}\n"
        failed = argv[:3] == ["mocker", "volume", "rm"] and not removal_works
        return docker_assets.DockerCommandResult(tuple(argv), int(failed), stdout, "in use" if failed else "")

    monkeypatch.setattr(module.docker_assets, "run_docker_command", fake_run)
    code = module.main(["--platform", platform, "--project-name", "p", "--down", "--remove-volumes"])

    assert [call for call in calls if call[1:3] == ["volume", "rm"]] == [["mocker", "volume", "rm", name]]
    captured = capsys.readouterr()
    if removal_works:
        assert code == 0
    else:
        assert code == 1
        assert name in captured.err
        assert "bring-down OK" not in captured.out


def test_launch_reuses_an_existing_named_volume(mocker_cli):
    spec = docker_assets.docker_platform_spec("singlestore")

    def script(argv):
        if argv[:3] == ["mocker", "volume", "create"]:
            return docker_assets.DockerCommandResult(tuple(argv), 1, "", "Error: Volume x already exists")
        return None

    run = _runner(script)
    assert mocker_launch.launch_stack(spec, "p", env={}, runner=run, sleep=lambda s: None).succeeded
    assert any(call[:3] == ["mocker", "run", "-d"] for call in run.calls)


def _service(running: bool, start_succeeds: bool = True):
    def respond(argv):
        if argv[:3] == ["container", "system", "status"]:
            return docker_assets.DockerCommandResult(tuple(argv), 0 if running else 1, "", "apiserver is not running")
        if argv[:3] == ["container", "system", "start"]:
            return docker_assets.DockerCommandResult(
                tuple(argv), 0 if start_succeeds else 1, "", "XPC connection error"
            )
        return None

    return respond


def test_a_running_container_service_is_left_alone(mocker_cli):
    run = _runner(_service(running=True))

    assert docker_assets.ensure_container_service(run) is None
    assert run.calls == [["container", "system", "status"]]


def test_a_stopped_container_service_is_started_without_a_kernel_prompt(mocker_cli):
    run = _runner(_service(running=False))

    assert docker_assets.ensure_container_service(run) is None
    assert run.calls[0] == ["container", "system", "status"]
    assert run.calls[1][:3] == ["container", "system", "start"]
    assert "--disable-kernel-install" in run.calls[1]


def test_a_failed_container_service_start_is_reported(mocker_cli):
    failure = docker_assets.ensure_container_service(_runner(_service(running=False, start_succeeds=False)))

    assert failure is not None and not failure.succeeded
    assert "container system start" in failure.stderr and "XPC connection error" in failure.stderr


def test_the_docker_cli_needs_no_container_service(monkeypatch):
    monkeypatch.setenv(docker_assets.CONTAINER_CLI_ENV_VAR, "docker")
    monkeypatch.setattr(docker_assets, "_which_container_cli", lambda name: f"/usr/bin/{name}")
    docker_assets.resolve_container_cli.cache_clear()
    run = _runner()
    try:
        assert docker_assets.ensure_container_service(run) is None
    finally:
        docker_assets.resolve_container_cli.cache_clear()
    assert run.calls == []


def test_bring_up_starts_a_stopped_container_service_before_launching(mocker_cli, monkeypatch, capsys):
    module, calls = _bring_up(monkeypatch, HEALTHY_PROBE, respond=_service(running=False))

    assert module.main(["--platform", "doris"]) == 0
    start = next(index for index, call in enumerate(calls) if call[:3] == ["container", "system", "start"])
    run = next(index for index, call in enumerate(calls) if call[:3] == ["mocker", "run", "-d"])
    assert start < run


def test_bring_up_stops_before_launching_when_the_container_service_cannot_start(mocker_cli, monkeypatch, capsys):
    module, calls = _bring_up(monkeypatch, HEALTHY_PROBE, respond=_service(running=False, start_succeeds=False))

    assert module.main(["--platform", "doris"]) != 0
    assert not any(call[0] == "mocker" for call in calls)
    err = capsys.readouterr().err
    assert "UAT bring-up failed for doris" in err and "container system start" in err
