from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

PACKAGE = "benchbox-datagen"
INDEX = "https://pypi.org/simple"
SOURCE = "https://github.com/BenchBox-dev/benchbox-datagen.git"
HISTORIC_RELEASES = {
    "0.1.0": (
        "12f681bec0aa4b248001804d84bf0b1ad908eda3",
        "bd2dc129491d86f9388916462cc9765674ad38cfe1467bb33d8c5fb37feb9ff8",
    ),
    "0.3.0": (
        "9299dc33874c1986b4db19ca329942337e087b3d",
        "056c02bf52e1fbf691d2480857778e7cd33e3449c6232da4b46830e14f67ac54",
    ),
    "0.4.3": (
        "78393b5a12a9f5f578832ac09b3ddade28ede5a7",
        "6596e8b5ea9317ad99216b6f9d8ac78a86392e4aefc89fabcb42591212359580",
    ),
}


def wheel_filename(version: str) -> str:
    return f"benchbox_datagen-{version}-cp311-abi3-manylinux_2_28_x86_64.whl"


def select_release(root: Path, requested: str) -> tuple[str, str, str, str]:
    with (root / "pyproject.toml").open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]
    pins = [
        match[1]
        for dependency in dependencies
        if (match := re.fullmatch(r"benchbox-datagen==([0-9]+\.[0-9]+\.[0-9]+)(?:\s*;.*)?", dependency))
    ]
    if len(pins) != 1:
        raise ValueError(f"expected one exact {PACKAGE} project pin")
    pinned = pins[0]
    version = pinned if requested in {"", "project"} else requested
    commit, historic_digest = HISTORIC_RELEASES.get(version, ("", ""))
    if version != pinned:
        if not historic_digest:
            raise ValueError(f"no historical wheel pin for {version}")
        return version, historic_digest, commit, "historical pin"

    with (root / "uv.lock").open("rb") as stream:
        packages = tomllib.load(stream)["package"]
    locked = [entry for entry in packages if entry["name"] == PACKAGE]
    if len(locked) != 1 or locked[0]["version"] != pinned or locked[0]["source"] != {"registry": INDEX}:
        raise ValueError(f"{PACKAGE} {pinned} does not match the PyPI lock entry")
    filename = wheel_filename(pinned)
    wheels = [wheel for wheel in locked[0].get("wheels", []) if Path(urlsplit(wheel["url"]).path).name == filename]
    if len(wheels) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheels[0]["hash"]):
        raise ValueError(f"expected one hash-pinned {wheel_filename(pinned)} in uv.lock")
    digest = wheels[0]["hash"].removeprefix("sha256:")
    if historic_digest and digest != historic_digest:
        raise ValueError(f"lock digest conflicts with the recorded release digest for {version}")
    return version, digest, commit, "uv.lock"


def resolve_tag_commit(version: str) -> str:
    tag = f"refs/tags/v{version}"
    refs = subprocess.check_output(["git", "ls-remote", "--exit-code", SOURCE, tag, f"{tag}^{{}}"], encoding="utf-8")
    commits = {ref: sha for sha, ref in (line.split() for line in refs.splitlines())}
    commit = commits.get(f"{tag}^{{}}", commits.get(tag, ""))
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"unable to resolve release tag v{version}")
    return commit


def verify_pypi_wheel(version: str, digest: str) -> str:
    with urlopen(f"https://pypi.org/pypi/{PACKAGE}/{version}/json", timeout=15) as response:
        files = json.load(response)["urls"]
    wheels = [entry for entry in files if entry["filename"] == wheel_filename(version) and not entry["yanked"]]
    if len(wheels) != 1 or wheels[0]["digests"]["sha256"] != digest:
        raise ValueError(f"published {wheel_filename(version)} is missing or conflicts with its pinned digest")
    url = urlsplit(wheels[0]["url"])
    if (
        url.scheme != "https"
        or url.netloc != "files.pythonhosted.org"
        or Path(url.path).name != wheel_filename(version)
    ):
        raise ValueError(f"invalid PyPI wheel URL for {version}")
    return url.geturl()


def main() -> None:
    version, digest, commit, digest_source = select_release(Path.cwd(), sys.argv[1])
    outputs = {
        "version": version,
        "wheel_sha256": digest,
        "wheel_url": verify_pypi_wheel(version, digest),
        "digest_source": digest_source,
        "tag_commit": commit or resolve_tag_commit(version),
    }
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.writelines(f"{key}={value}\n" for key, value in outputs.items())


if __name__ == "__main__":
    main()
