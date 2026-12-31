from __future__ import annotations

from tests.uat import docker_assets


def main() -> None:
    try:
        names = docker_assets.mocker_volume_names(docker_assets.run_docker_command)
    except docker_assets.DockerAssetError as exc:
        raise SystemExit(f"Cannot verify mocker volumes: {exc}") from exc
    for name in sorted(names):
        print(name)


if __name__ == "__main__":
    main()
