from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

OUTPUTS_ENV = "BENCHBOX_TPCDI_STAGING_OUTPUTS"


def staging_outputs() -> dict[int, Path]:
    outputs = {}
    for item in filter(None, (part.strip() for part in os.environ.get(OUTPUTS_ENV, "").split(","))):
        scale, _, path = item.partition("=")
        outputs[int(scale)] = Path(path)
    return outputs


def customer_mgmt_digest(connection: Any) -> str:
    cursor = connection.execute("SELECT * FROM CustomerMgmtRaw")
    names = [column[0].lower() for column in cursor.description]
    rows = sorted(json.dumps(row, default=str) for row in cursor.fetchall())
    return hashlib.sha256("\n".join([json.dumps(names), *rows]).encode()).hexdigest()
