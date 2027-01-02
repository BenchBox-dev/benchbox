from __future__ import annotations

import io
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from benchbox.utils.binary_manifest import DEFAULT_ROOT, MANIFEST_NAME, build_binary_manifest
from scripts.verify_distribution_binaries import main, verify_distribution_binaries

pytestmark = [pytest.mark.unit, pytest.mark.fast]

ROOT = Path(__file__).resolve().parents[3]
APPENDIX_SQL = (
    "tpcdi_audit.sql",
    "tpcdi_validation.sql",
    "tpcdi_visibility_1.sql",
    "tpcdi_visibility_2.sql",
)


@pytest.fixture
def source_root(tmp_path: Path) -> Path:
    root = tmp_path / "_binaries"
    (root / "tpc-di").mkdir(parents=True)
    for filename in APPENDIX_SQL:
        (root / "tpc-di" / filename).write_bytes(f"select '{filename}';\n".encode())
    (root / "tpc-h").mkdir()
    (root / "tpc-h" / "dists.dss").write_bytes(b"distributions\n")
    (root / MANIFEST_NAME).write_bytes(build_binary_manifest(root))
    return root


def _wheel(tmp_path: Path, source_root: Path, *, omit: str | None = None) -> Path:
    wheel = tmp_path / "benchbox-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path in sorted(source_root.rglob("*")):
            name = path.relative_to(source_root).as_posix()
            if path.is_file() and name != omit:
                archive.writestr(f"benchbox/_binaries/{name}", path.read_bytes())
    return wheel


def _sdist(tmp_path: Path, source_root: Path, *, omit: str | None = None) -> Path:
    sdist = tmp_path / "benchbox-1.0.0.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        for path in sorted(source_root.rglob("*")):
            name = path.relative_to(source_root).as_posix()
            if path.is_file() and name != omit:
                payload = path.read_bytes()
                entry = tarfile.TarInfo(f"benchbox-1.0.0/benchbox/_binaries/{name}")
                entry.size = len(payload)
                entry.mode = 0o644
                archive.addfile(entry, io.BytesIO(payload))
    return sdist


@pytest.mark.parametrize("packaged", [True, False])
def test_wheel_must_hold_every_tracked_package_file(
    tmp_path: Path, source_root: Path, capsys: pytest.CaptureFixture[str], packaged: bool
) -> None:
    name = "benchbox/platforms/pyspark/log4j2-quiet.properties"
    checkout = tmp_path / "checkout"
    (checkout / name).parent.mkdir(parents=True)
    (checkout / name).write_bytes(b"rootLogger.level = ERROR\n")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", name], check=True)
    wheel = _wheel(tmp_path, source_root)
    if packaged:
        with zipfile.ZipFile(wheel, "a") as archive:
            archive.write(checkout / name, name)
    argv = [str(wheel), "--source-root", str(source_root), "--tracked-root", str(checkout)]

    if packaged:
        assert main(argv) == 0
    else:
        with pytest.raises(SystemExit) as failure:
            main(argv)
        assert failure.value.code == 1
        assert name in capsys.readouterr().err


def test_source_checkout_ships_the_appendix_sql() -> None:
    for filename in APPENDIX_SQL:
        assert (DEFAULT_ROOT / "tpc-di" / filename).is_file()
        assert (ROOT / "_sources" / "tpc-di" / filename).is_file()
        assert (DEFAULT_ROOT / "tpc-di" / filename).read_bytes() == (
            ROOT / "_sources" / "tpc-di" / filename
        ).read_bytes()


@pytest.mark.parametrize("build", [_wheel, _sdist])
def test_distribution_with_the_appendix_sql_verifies(tmp_path: Path, source_root: Path, build) -> None:
    verify_distribution_binaries(build(tmp_path, source_root), source_root)


@pytest.mark.parametrize("build", [_wheel, _sdist])
@pytest.mark.parametrize("filename", APPENDIX_SQL)
def test_distribution_missing_an_appendix_file_is_rejected(
    tmp_path: Path, source_root: Path, build, filename: str
) -> None:
    distribution = build(tmp_path, source_root, omit=f"tpc-di/{filename}")
    with pytest.raises(ValueError, match=f"tpc-di/{filename}"):
        verify_distribution_binaries(distribution, source_root)
