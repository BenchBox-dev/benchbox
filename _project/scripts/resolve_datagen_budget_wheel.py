from __future__ import annotations

import json
import os
import re
import subprocess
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
LIBRARY_REPOSITORY = "https://github.com/BenchBox-dev/benchbox-datagen.git"


def wheel_filename(version: str) -> str:
    return f"benchbox_datagen-{version}-cp311-abi3-manylinux_2_28_x86_64.whl"


def select_release(root: Path) -> tuple[str, str]:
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

    requirements = [
        req
        for req in map(Requirement, dependencies)
        if canonicalize_name(req.name) == PACKAGE and (req.marker is None or applies(req.marker))
    ]
    if len(requirements) != 1:
        raise ValueError(f"expected one {PACKAGE} project requirement for the Linux runner")

    with (root / "uv.lock").open("rb") as stream:
        packages = tomllib.load(stream)["package"]
    locked = [
        entry
        for entry in packages
        if canonicalize_name(entry["name"]) == PACKAGE
        and ("resolution-markers" not in entry or any(applies(Marker(m)) for m in entry["resolution-markers"]))
    ]
    if len(locked) != 1 or locked[0]["source"] != {"registry": INDEX}:
        raise ValueError(f"expected one PyPI lock entry for {PACKAGE}")
    pinned = locked[0]["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pinned) or not requirements[0].specifier.contains(pinned):
        raise ValueError(f"{PACKAGE} {pinned} does not satisfy the project requirement")
    filename = wheel_filename(pinned)
    wheels = [wheel for wheel in locked[0].get("wheels", []) if Path(urlsplit(wheel["url"]).path).name == filename]
    if len(wheels) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheels[0]["hash"]):
        raise ValueError(f"expected one hash-pinned {wheel_filename(pinned)} in uv.lock")
    return pinned, wheels[0]["hash"].removeprefix("sha256:")


def tag_commit(version: str, refs: str) -> str:
    tag = f"refs/tags/v{version}"
    commits = {ref: sha for sha, ref in (line.split() for line in refs.splitlines() if line.strip())}
    commit = commits.get(f"{tag}^{{}}") or commits.get(tag)
    if commit is None or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"{LIBRARY_REPOSITORY} has no v{version} tag")
    return commit


def remote_tag_commit(version: str) -> str:
    tag = f"refs/tags/v{version}"
    listing = subprocess.run(
        ["git", "ls-remote", LIBRARY_REPOSITORY, tag, f"{tag}^{{}}"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return tag_commit(version, listing.stdout)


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
    version, digest = select_release(Path.cwd())
    with urlopen(f"https://pypi.org/pypi/{PACKAGE}/{version}/json", timeout=15) as response:
        files = json.load(response)["urls"]
    outputs = {
        "version": version,
        "wheel_sha256": digest,
        "wheel_url": verify_pypi_wheel(version, digest, files),
        "digest_source": "uv.lock",
        "tag_commit": remote_tag_commit(version),
    }
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.writelines(f"{key}={value}\n" for key, value in outputs.items())


if __name__ == "__main__":
    main()
