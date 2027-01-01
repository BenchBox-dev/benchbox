from __future__ import annotations

import argparse
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import yaml

from tests.uat import _cli, docker_assets, managed_runtime, mocker_launch
from tests.uat.config import UATConfig, load_config
from tests.uat.phases.enumerate import resolved_platforms
from tests.uat.phases.execute import default_benchmark_runs_dir

CONFIGS_DIR = Path(__file__).resolve().parent / "configs"
GATE_CONFIGS = tuple(sorted(CONFIGS_DIR.glob("release-gate-0*.yaml")))
DATAFRAME_CONFIG = CONFIGS_DIR / "release-gate-01-native-dataframe.yaml"
HEAVY_DATAFRAME_BENCHMARKS = ("tpcds", "tpchavoc", "read_primitives", "tpcds_obt")
IMAGE_BUILD_TIMEOUT_S = 2400


def _builds(spec: docker_assets.DockerPlatformSpec) -> Iterator[tuple[Path, dict]]:
    for compose_file in spec.compose_files:
        services = yaml.safe_load(compose_file.read_text(encoding="utf-8"))["services"]
        for name in spec.services or services:
            if name in services and "build" in services[name]:
                yield compose_file, services[name]["build"]


def gate_images() -> list[tuple[UATConfig, docker_assets.DockerPlatformSpec]]:
    specs = docker_assets.docker_platform_specs()
    images = []
    for path in GATE_CONFIGS:
        config = load_config(path)
        for platform in resolved_platforms(config):
            spec = specs.get(platform)
            if spec is not None and any(_builds(spec)):
                images.append((config, spec))
    return images


def missing_copy_sources(compose_file: Path, build: dict) -> list[str]:
    context = (compose_file.parent / build.get("context", ".")).resolve()
    dockerfile = (context / build.get("dockerfile", "Dockerfile")).read_text(encoding="utf-8")
    return [
        source
        for source in mocker_launch.copied_sources(dockerfile, build.get("target"))
        if source != "." and "$" not in source and next(context.glob(source), None) is None
    ]


def build_images(
    images: list[tuple[UATConfig, docker_assets.DockerPlatformSpec]],
    *,
    runner: docker_assets.DockerRunner = docker_assets.run_docker_command,
) -> int:
    for _, spec in images:
        for compose_file, build in _builds(spec):
            if missing := missing_copy_sources(compose_file, build):
                print(
                    f"[images] {spec.platform}: the Dockerfile copies paths that are not in the build context: "
                    f"{', '.join(missing)}",
                    file=sys.stderr,
                )
                return 1
    for config, spec in images:
        print(f"[images] building {spec.platform}", flush=True)
        result = runner(
            docker_assets.compose_build_command(spec, f"benchbox-uat-images-{spec.platform}"),
            timeout_s=IMAGE_BUILD_TIMEOUT_S,
            env=managed_runtime.compose_environment(config, spec, default_benchmark_runs_dir(config)),
        )
        if not result.succeeded:
            print(result.stdout, result.stderr, sep="\n", file=sys.stderr)
            print(f"[images] {spec.platform}: {result.detail}", file=sys.stderr)
            return 1
    return 0


def heavy_dataframe_config(platform: str) -> dict:
    payload = yaml.safe_load(DATAFRAME_CONFIG.read_text(encoding="utf-8"))
    payload["name"] = f"early-dataframe-{platform}"
    payload["platforms"] = {"include": [platform]}
    payload["benchmarks"] = {"include": list(HEAVY_DATAFRAME_BENCHMARKS)}
    payload["report"]["cross_scale_coverage_min_pairs"] = None
    return payload


def run_dataframes(platform: str) -> int:
    with tempfile.TemporaryDirectory() as directory:
        config_path = Path(directory) / "early-dataframe.yaml"
        config_path.write_text(yaml.safe_dump(heavy_dataframe_config(platform)), encoding="utf-8")
        return _cli.main(["sweep", "--config", str(config_path)])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the checks that precede a full release UAT run.")
    checks = parser.add_subparsers(dest="check", required=True)
    checks.add_parser("images", help="Build every image the release gate builds from a Dockerfile")
    dataframes = checks.add_parser("dataframes", help="Run the heaviest cells of one DataFrame platform")
    dataframes.add_argument("--platform", required=True)
    args = parser.parse_args(argv)
    if args.check == "images":
        return build_images(gate_images())
    return run_dataframes(args.platform)


if __name__ == "__main__":
    sys.exit(main())
