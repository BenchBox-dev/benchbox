from __future__ import annotations

import os
import socket

import pytest

ENDPOINT = ("localhost", 50051)


def require_lakesail_server() -> None:
    pytest.importorskip("pyspark")
    try:
        with socket.create_connection(ENDPOINT, timeout=2):
            return
    except OSError as error:
        if os.environ.get("BENCHBOX_REQUIRE_LAKESAIL"):
            raise
        pytest.skip(f"no lakesail server: {error}")
