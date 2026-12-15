from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from benchbox import SemiStructured
from benchbox.core.results.schema import SchemaV2Validator, build_result_payload
from benchbox.core.semi_structured import engines
from benchbox.core.semi_structured.engines import engine_version, read_external
from benchbox.core.semi_structured.events import EventSpec
from benchbox.core.semi_structured.layouts import generate


@pytest.mark.unit
@pytest.mark.fast
@pytest.mark.parametrize("engine", ["datafusion", "spark"])
@pytest.mark.parametrize(("query_ids", "message"), [(["SS01", "SS20"], "SS20"), (["SS01", "SS01"], "Duplicate")])
def test_external_reader_rejects_invalid_queries_before_opening_files(
    engine: str, query_ids: list[str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        read_external(engine, [Path("missing.parquet")], query_ids, 1)


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.skipif(os.getenv("BENCHBOX_RUN_VARIANT_EXTERNAL") != "1", reason="requires external Variant engine")
@pytest.mark.parametrize("engine", ["datafusion", "spark"])
@pytest.mark.parametrize("layout", ["unshredded", "deep", "mixed"])
def test_external_reader_preserves_parquet(tmp_path: Path, engine: str, layout: str) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    pytest.importorskip("benchbox_datafusion_variant" if engine == "datafusion" else "pyspark")
    if layout == "mixed":
        workload = SemiStructured(output_dir=tmp_path, layout=layout, evolution=True)
        workload.generate_data()
        result = workload.read_external(engine)
        payload = json.loads(json.dumps(build_result_payload(result)))
        SchemaV2Validator().validate(payload)
        evidence = payload["semi_structured"]
        assert evidence["validated_queries"] == ["SS01", "SS02", "SS03"]
        assert evidence["fixed_mix_seconds"] is None
        assert payload["platform"]["version"] == engine_version(engine)
        assert all(item["status"] == "SUCCESS" and item["ms"] > 0 for item in payload["queries"])
        return
    receipt = generate(tmp_path, EventSpec(rows=100), layout)
    files = [tmp_path / name for name in receipt["files"]]
    query_ids = ["SS01", "SS02", "SS03"]
    timings: dict[str, float] = {}

    actual = read_external(engine, files, query_ids, 1, timings=timings)

    assert actual == {key: [tuple(row) for row in receipt["answers"][key]] for key in query_ids}
    assert [hashlib.sha256(path.read_bytes()).hexdigest() for path in files] == receipt["sha256"]
    assert set(timings) == set(query_ids)
    assert all(seconds >= 0 for seconds in timings.values())
    assert engine_version(engine)


@pytest.mark.unit
@pytest.mark.fast
def test_missing_or_unqualified_datafusion_binding_is_not_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(name: str) -> None:
        raise ModuleNotFoundError(name=name)

    monkeypatch.setattr(engines, "import_module", missing)
    with pytest.raises(RuntimeError, match="Install"):
        engine_version("datafusion")
    monkeypatch.setattr(engines, "import_module", lambda name: object())
    with pytest.raises(RuntimeError, match="Rebuild"):
        engine_version("datafusion")
