import hashlib
import re
from pathlib import Path

_SHA256_HEX = re.compile(r"[0-9a-fA-F]{64}")


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_source_sha256(path: str, digest: str, metadata_sha256: object, checksum: object) -> bool:
    if metadata_sha256 is not None and (
        not isinstance(metadata_sha256, str) or not _SHA256_HEX.fullmatch(metadata_sha256)
    ):
        raise ValueError(f"Invalid manifest SHA-256 for source {path}; regenerate the source data")
    if checksum not in (None, "") and (not isinstance(checksum, str) or not _SHA256_HEX.fullmatch(checksum)):
        raise ValueError(f"Unsupported manifest checksum for source {path}; regenerate the source data")
    digest = digest.lower()
    for expected in (metadata_sha256, checksum):
        if isinstance(expected, str) and expected and expected.lower() != digest:
            raise ValueError(f"Manifest source content differs at {path}; regenerate the source data")
    return bool(metadata_sha256 or checksum)
