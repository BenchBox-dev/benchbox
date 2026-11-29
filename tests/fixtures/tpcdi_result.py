from __future__ import annotations

from typing import Any


def digen_manifest() -> dict[str, Any]:
    return {
        "scale_factor": 3,
        "manifest_hash": "a" * 64,
        "source": {
            "provider": "digen",
            "data_generation_version": 1,
            "digen_version": "1.1.0",
            "pdgf_version": "2.5",
            "tools_sha256": "b" * 64,
            "java_major": 8,
            "licence_notice_shown": True,
            "licence_notice": "Read /Users/example/tools/licence.txt before using DIGen.",
            "row_counts": {"historical": 4_539_962, "incremental_1": 19_900, "incremental_2": 19_855},
        },
        "tables": {"digen_report": {"formats": {"txt": [{"checksum": "c" * 64}]}}},
    }
