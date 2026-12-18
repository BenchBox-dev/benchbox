from __future__ import annotations

import json
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import pytest

from benchbox import SemiStructured
from benchbox.core.benchmark_loader import get_benchmark_instance
from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.hooks.benchmark_hooks import BenchmarkHookRegistry
from benchbox.core.schemas import BenchmarkConfig
from benchbox.core.semi_structured.events import EventSpec, events
from benchbox.core.semi_structured.layouts import copy_options

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_public_options_resolve_to_distinct_profile_and_layout(tmp_path: Path) -> None:
    options = BenchmarkHookRegistry.parse_options(
        "semi_structured", [("profile", "ai"), ("layout", "json"), ("clustered", "true"), ("seed", "411")]
    )
    benchmark = get_benchmark_instance(
        BenchmarkConfig(
            name="semi_structured",
            display_name="Semi-Structured",
            scale_factor=0.01,
            options={"benchmark_options": options},
        ),
        output_dir=tmp_path,
    )
    assert benchmark.spec == EventSpec(10000, seed=411, profile="ai")
    assert benchmark.clustered and benchmark.get_schema()["events"]["columns"][1]["type"] == "VARCHAR"
    assert "usage.tokens" in benchmark.get_query("SS21")
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError):
        SemiStructured(scale_factor=0.001)


def test_dry_run_honors_layout_and_profile_without_generation(tmp_path: Path) -> None:
    executor = DryRunExecutor(output_dir=tmp_path)
    config = BenchmarkConfig(
        name="semi_structured",
        display_name="Semi-Structured",
        scale_factor=0.01,
        options={"benchmark_options": {"layout": "struct", "profile": "telemetry"}},
    )
    preview = executor._get_benchmark_instance(config, None)
    queries = executor._extract_queries(preview, config)
    assert "SS16" not in queries
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect() as connection:
        connection.execute(
            "CREATE TABLE events AS SELECT {'kind':'reading', 'payload':{'device':{'reading':{'value':17}}}} AS data"
        )
        assert connection.execute(queries["SS21"]).fetchall() == [("reading", 17)]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("selectivity", [0.0, 1.0])
def test_mirror_predicate_is_equally_selective(selectivity: float) -> None:
    rows = list(events(EventSpec(100, selectivity=selectivity)))
    assert sum(row["bucket"] == 0 for row in rows) == 100 * selectivity
    assert all(row["bucket"] == row["payload"]["mirror"] for row in rows)


def test_switching_layouts_reuses_verified_files_unless_forced(tmp_path: Path) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    first = SemiStructured(output_dir=tmp_path, layout="deep")
    files = first.generate_data()
    stamps = [path.stat().st_mtime_ns for path in files]
    SemiStructured(output_dir=tmp_path, layout="envelope").generate_data()
    again = SemiStructured(output_dir=tmp_path, layout="deep")
    again.force_regenerate = True
    assert again.generate_data() == files
    assert [path.stat().st_mtime_ns for path in files] == stamps
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert again.manifest_matches_datagen_identity(manifest)
    forced = SemiStructured(output_dir=tmp_path, layout="deep", force_regenerate=True)
    forced.generate_data()
    assert [path.stat().st_mtime_ns for path in files] != stamps


def test_external_reader_refuses_a_wrong_answer_before_the_final_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    from benchbox.core.semi_structured import engines

    workload = SemiStructured(output_dir=tmp_path, layout="envelope")
    workload.generate_data()
    requested: list[int] = []

    def wrong_first_round(engine, files, query_ids, threads, *, rounds: int, on_rows, **_: object) -> None:
        requested.append(rounds)
        on_rows(query_ids[0], 0, [])

    monkeypatch.setattr(engines, "read_external", wrong_first_round)
    with pytest.raises(ValueError, match="differs from the independent event oracle"):
        workload.read_external("spark")
    assert requested == [4]


def test_reuse_and_value_validation_fail_closed(tmp_path: Path) -> None:
    pytest.importorskip("duckdb", minversion="2.0.0")
    benchmark = SemiStructured(output_dir=tmp_path, layout="mixed")
    files = benchmark.generate_data()
    manifest = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert benchmark.manifest_matches_datagen_identity(manifest)
    assert not SemiStructured(
        output_dir=tmp_path, layout="mixed", events={"seed": 43}
    ).manifest_matches_datagen_identity(manifest)
    assert not SemiStructured(output_dir=tmp_path, layout="deep").manifest_matches_datagen_identity(manifest)
    with pytest.raises(ValueError, match="oracle"):
        benchmark.validate_query_result("SS19", [(10000, -1)])
    manifest["tables"]["events"]["formats"]["parquet"].reverse()
    assert not benchmark.manifest_matches_datagen_identity(manifest)
    files[0].write_bytes(files[1].read_bytes())
    with pytest.raises(ValueError):
        benchmark.read_external("spark")


def test_typed_parquet_values_are_not_json_strings(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb", minversion="2.0.0")
    with duckdb.connect() as connection:
        path = str(tmp_path / "typed.parquet")
        options = copy_options("unshredded", "zstd", 16384)
        connection.execute(
            "COPY (SELECT CAST(struct_pack(amount := 123.45::DECIMAL(7,2), day := DATE '2026-01-01', "
            "moment := TIMESTAMP '2026-01-01 12:30:00', bytes := unhex('00FF')) AS VARIANT) AS data) "
            f"TO ? ({options})",
            [path],
        )
        row = connection.execute("SELECT data FROM read_parquet(?)", [path]).fetchone()[0]
        assert row == {
            "amount": Decimal("123.45"),
            "day": date(2026, 1, 1),
            "moment": datetime.combine(date(2026, 1, 1), time(12, 30)),
            "bytes": b"\x00\xff",
        }
        assert isinstance(row["amount"], Decimal)
        assert connection.execute(
            "SELECT variant_type(NULL::VARIANT), variant_type(d, 'n'), variant_type(d, 'missing') "
            "FROM (SELECT '{\"n\":null}'::JSON::VARIANT AS d)"
        ).fetchone() == (None, "VARIANT_NULL", None)
