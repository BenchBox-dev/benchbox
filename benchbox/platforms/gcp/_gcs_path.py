# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root.

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.base.cloud_spark.result_writer import RESULT_RECEIPT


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
    bucket, _, path = gcs_staging_dir.removeprefix("gs://").partition("/")
    prefix = posixpath.normpath(f"/{path.lstrip('/')}").strip("/")
    uri = f"gs://{bucket}/{prefix}" if prefix else f"gs://{bucket}"
    return GcsStagingPath(bucket=bucket, prefix=prefix, uri=uri)


def dataproc_result_uri(staging_uri: str, execution_id: str) -> str:
    return f"{staging_uri}/results/{execution_id}"


def _split_gcs_object(uri: str) -> tuple[str, str]:
    bucket, key = uri.removeprefix("gs://").split("/", 1)
    return bucket, key


def upload_gcs_text(client: Any, gcs_path: str, content: str) -> None:
    bucket_name, blob_name = _split_gcs_object(gcs_path)

    bucket = client.bucket(bucket_name)
    blob = bucket.blob(blob_name)
    blob.upload_from_string(content)


def read_dataproc_results(client: Any, uri: str) -> list[dict[str, Any]]:
    bucket_name, prefix = _split_gcs_object(uri)
    bucket = client.bucket(bucket_name)
    parts = json.loads(bucket.blob(f"{prefix}/{RESULT_RECEIPT}").download_as_string())
    if not isinstance(parts, dict):
        raise ValueError(f"Invalid Dataproc result receipt at {uri}")

    results = []
    for name, size in sorted(parts.items()):
        if not name.endswith(".json") or "/" in name or type(size) is not int or size < 0:
            raise ValueError(f"Invalid Dataproc result part in receipt at {uri}: {name}")
        content = bucket.blob(f"{prefix}/{name}").download_as_string()
        if len(content) != size:
            raise ValueError(f"Incomplete Dataproc result part at {uri}/{name}")
        for line in content.decode("utf-8").split("\n"):
            if line.strip():
                row = json.loads(line, parse_float=Decimal)
                if not isinstance(row, dict):
                    raise ValueError(f"Invalid Dataproc result row at {uri}/{name}")
                results.append(row)

    return results
