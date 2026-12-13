import re

from benchbox.core.manifest.models import ConvertedFileEntry

_SHA256_HEX = re.compile(r"[0-9a-fA-F]{64}")


def verify_recorded_sha256(entry: ConvertedFileEntry, digest: str) -> bool:
    metadata_sha256 = entry.metadata.get("sha256")
    checksum = entry.checksum
    if metadata_sha256 is not None and (
        not isinstance(metadata_sha256, str) or not _SHA256_HEX.fullmatch(metadata_sha256)
    ):
        raise ValueError(f"Invalid manifest SHA-256 for source {entry.path}; regenerate the source data")
    if checksum not in (None, "") and (not isinstance(checksum, str) or not _SHA256_HEX.fullmatch(checksum)):
        raise ValueError(f"Unsupported manifest checksum for source {entry.path}; regenerate the source data")
    digest = digest.lower()
    for expected in (metadata_sha256, checksum):
        if expected and expected.lower() != digest:
            raise ValueError(f"Manifest source content differs at {entry.path}; regenerate the source data")
    return bool(metadata_sha256 or checksum)
