from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import urlopen

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

PACKAGE = "benchbox-datagen"
INDEX = "https://pypi.org/simple"
RELEASES = {
    "0.1.0": (
        "12f681bec0aa4b248001804d84bf0b1ad908eda3",
        "bd2dc129491d86f9388916462cc9765674ad38cfe1467bb33d8c5fb37feb9ff8",
    ),
    "0.3.0": (
        "9299dc33874c1986b4db19ca329942337e087b3d",
        "056c02bf52e1fbf691d2480857778e7cd33e3449c6232da4b46830e14f67ac54",
    ),
    "0.4.2": (
        "b6f997e17e3a3dabd7181ed08cf906ef39fd1e2b",
        "5b784bb1b6f468db47f741515393402eb34635d002e67ce68d6f4b7d648f9d74",
    ),
    "0.4.3": (
        "78393b5a12a9f5f578832ac09b3ddade28ede5a7",
        "6596e8b5ea9317ad99216b6f9d8ac78a86392e4aefc89fabcb42591212359580",
    ),
}


def wheel_filename(version: str) -> str:
    return f"benchbox_datagen-{version}-cp311-abi3-manylinux_2_28_x86_64.whl"


def select_release(root: Path, requested: str) -> tuple[str, str, str, str]:
    if requested not in {"", "project"}:
        if requested not in RELEASES:
            raise ValueError(f"no verified harness commit and wheel digest for {requested}")
        commit, digest = RELEASES[requested]
        return requested, digest, commit, "historical pin"

    with (root / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)
    sources = project.get("tool", {}).get("uv", {}).get("sources", {})
    if any(canonicalize_name(name) == PACKAGE for name in sources):
        raise ValueError(f"{PACKAGE} source override cannot establish a PyPI release")
    dependencies = project["project"]["dependencies"]
    runner = {
        "platform_python_implementation": "CPython",
        "implementation_name": "cpython",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "os_name": "posix",
        "python_version": "3.11",
    }

    def applies(marker: Marker) -> bool:
        if re.search(r"\bplatform_(release|version)\b", str(marker)):
            raise ValueError("kernel-dependent wheel selection cannot be shared across runners")
        return marker.evaluate(runner)

    pins = [
        str(req.specifier)
        for req in map(Requirement, dependencies)
        if canonicalize_name(req.name) == PACKAGE and (req.marker is None or applies(req.marker))
    ]
    if len(pins) != 1 or not re.fullmatch(r"==[0-9]+\.[0-9]+\.[0-9]+", pins[0]):
        raise ValueError(f"expected one exact {PACKAGE} project pin for the Linux runner")
    pinned = pins[0][2:]
    if pinned not in RELEASES:
        raise ValueError(f"no verified harness commit and wheel digest for {pinned}")
    commit, release_digest = RELEASES[pinned]

    with (root / "uv.lock").open("rb") as stream:
        packages = tomllib.load(stream)["package"]
    locked = [
        entry
        for entry in packages
        if canonicalize_name(entry["name"]) == PACKAGE
        and entry["version"] == pinned
        and ("resolution-markers" not in entry or any(applies(Marker(m)) for m in entry["resolution-markers"]))
    ]
    if len(locked) != 1 or locked[0]["source"] != {"registry": INDEX}:
        raise ValueError(f"{PACKAGE} {pinned} does not match the PyPI lock entry")
    filename = wheel_filename(pinned)
    wheels = [wheel for wheel in locked[0].get("wheels", []) if Path(urlsplit(wheel["url"]).path).name == filename]
    if len(wheels) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheels[0]["hash"]):
        raise ValueError(f"expected one hash-pinned {wheel_filename(pinned)} in uv.lock")
    digest = wheels[0]["hash"].removeprefix("sha256:")
    if digest != release_digest:
        raise ValueError(f"lock digest conflicts with the recorded release digest for {pinned}")
    return pinned, digest, commit, "uv.lock"


def verify_pypi_wheel(version: str, digest: str, files: list[dict[str, Any]]) -> str:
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
    with urlopen(f"https://pypi.org/pypi/{PACKAGE}/{version}/json", timeout=15) as response:
        files = json.load(response)["urls"]
    outputs = {
        "version": version,
        "wheel_sha256": digest,
        "wheel_url": verify_pypi_wheel(version, digest, files),
        "digest_source": digest_source,
        "tag_commit": commit,
    }
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.writelines(f"{key}={value}\n" for key, value in outputs.items())


if __name__ == "__main__":
    main()
