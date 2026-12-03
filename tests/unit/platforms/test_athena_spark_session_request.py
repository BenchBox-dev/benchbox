from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.stub import Stubber

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms import get_platform_adapter
from benchbox.platforms.aws import athena_spark_adapter

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def athena_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, Stubber]]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    client = boto3.client("athena", region_name="us-east-1")
    monkeypatch.setattr(athena_spark_adapter.boto3, "client", lambda service, region_name=None: client)
    with Stubber(client) as stubber:
        yield client, stubber


def test_unrequested_runtime_version_is_not_recorded(athena_client) -> None:
    adapter = get_platform_adapter("athena-spark", compute_resource="spark-wg", s3_staging_dir="s3://bucket/benchbox")

    info = adapter.get_platform_info()

    assert info["runtime_version"] is None
    assert info["runtime_version_source"] is None


def test_rejected_session_request_is_a_configuration_error(athena_client) -> None:
    _, stubber = athena_client
    adapter = get_platform_adapter(
        "athena-spark",
        compute_resource="spark-wg",
        s3_staging_dir="s3://bucket/benchbox",
        coordinator_dpu_size="large",
    )
    stubber.add_response("start_session", {"SessionId": "s-1", "State": "CREATING"})

    with pytest.raises(ConfigurationError, match="Invalid Athena Spark session request for workgroup 'spark-wg'"):
        adapter.create_connection()

    assert adapter._session_id is None
