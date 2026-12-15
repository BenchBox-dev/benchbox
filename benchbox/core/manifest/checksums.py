from benchbox.core.manifest.models import ConvertedFileEntry
from benchbox.utils.checksums import verify_source_sha256


def verify_recorded_sha256(entry: ConvertedFileEntry, digest: str) -> bool:
    return verify_source_sha256(entry.path, digest, entry.metadata.get("sha256"), entry.checksum)
