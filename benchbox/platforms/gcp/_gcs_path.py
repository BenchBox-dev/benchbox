# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root.

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from benchbox.core.exceptions import ConfigurationError


@dataclass(frozen=True)
class GcsStagingPath:
    bucket: str
    prefix: str
    uri: str


def parse_gcs_staging_dir(gcs_staging_dir: str | None) -> GcsStagingPath:
    if not gcs_staging_dir:
        raise ConfigurationError("gcs_staging_dir is required (e.g., gs://bucket/path)")
    if not gcs_staging_dir.startswith("gs://"):
        raise ConfigurationError(f"Invalid GCS path: {gcs_staging_dir}. Must start with gs://")
    parts = gcs_staging_dir[len("gs://") :].split("/", 1)
    bucket = parts[0]
    prefix = parts[1] if len(parts) > 1 else ""
    return GcsStagingPath(
        bucket=bucket,
        prefix=prefix,
        uri=gcs_staging_dir.rstrip("/"),
    )


def upload_gcs_text(client: Any, gcs_path: str, content: str) -> None:
    if gcs_path.startswith("gs://"):
        gcs_path = gcs_path[5:]
    bucket_name, blob_name = gcs_path.split("/", 1)

    bucket = client.bucket(bucket_name)
    blob = bucket.blob(blob_name)
    blob.upload_from_string(content)


def read_gcs_json_lines(client: Any, bucket_name: str, prefix: str) -> list[dict[str, Any]]:
    bucket = client.bucket(bucket_name)
    blobs = bucket.list_blobs(prefix=prefix)

    results = []
    for blob in blobs:
        if blob.name.endswith(".json"):
            content = blob.download_as_string()
            for line in content.decode().strip().split("\n"):
                if line:
                    results.append(json.loads(line, parse_float=Decimal))

    return results
