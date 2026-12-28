import json
from decimal import Decimal
from typing import Any

from benchbox.platforms.base.cloud_spark.result_writer import RESULT_RECEIPT


def read_spark_results(client: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    token = None
    parts = {}
    complete = False
    while True:
        page = client.list_objects_v2(Bucket=bucket, Prefix=prefix, **({"ContinuationToken": token} if token else {}))
        for obj in page.get("Contents", []):
            name = obj["Key"].removeprefix(prefix)
            if name == RESULT_RECEIPT:
                complete = True
            elif name.endswith(".json"):
                parts[name] = obj["Size"]
        if not page.get("IsTruncated"):
            break
        token = page["NextContinuationToken"]

    if not complete:
        raise RuntimeError(f"Missing Spark result completion receipt at s3://{bucket}/{prefix}")
    expected_parts = json.loads(client.get_object(Bucket=bucket, Key=prefix + RESULT_RECEIPT)["Body"].read())
    if expected_parts != parts:
        raise RuntimeError(f"Incomplete Spark result files at s3://{bucket}/{prefix}")

    results: list[dict[str, Any]] = []
    for name, size in parts.items():
        body = client.get_object(Bucket=bucket, Key=prefix + name)["Body"].read()
        if len(body) != size:
            raise RuntimeError(f"Incomplete Spark result file at s3://{bucket}/{prefix}{name}")
        results.extend(json.loads(line, parse_float=Decimal) for line in body.splitlines() if line)
    return results
