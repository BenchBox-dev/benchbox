from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.runner import qualification
from benchbox.core.runner.runner import _attach_qualification, _mark_unvalidated_queries
from benchbox.utils.database_naming import QUALIFICATION_DATABASE_SUFFIX
from tests.fixtures.qualification_receipts import LOAD_STARTED_AT, RUN_TIMESTAMP, make_receipt
from tests.fixtures.result_dict_fixtures import make_benchmark_results

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _result(**overrides):
    return make_benchmark_results(
        benchmark_id="tpch",
        benchmark_name="TPC-H",
        execution_id="run-1",
        platform="PlatformA (DataFrame)",
        scale_factor=1.0,
        timestamp=RUN_TIMESTAMP,
        validation_status="PASSED",
        **overrides,
    )


def test_only_tpc_h_and_tpc_ds_can_be_qualified():
    assert qualification.qualification_benchmark_id("TPC-H") == "tpch"
    assert qualification.qualification_benchmark_id("tpcds") == "tpcds"
    with pytest.raises(ValueError, match="TPC-H and TPC-DS only"):
        qualification.qualification_benchmark_id("ssb")


def test_platform_config_points_every_database_identity_at_a_suffixed_copy():
    config = qualification.qualification_platform_config(
        {"database_path": "/data/run.store", "keep": 1, "schema": "s"}, "tpch"
    )

    assert config["database_path"] == f"/data/run{QUALIFICATION_DATABASE_SUFFIX}.store"
    assert config["schema"] == f"s{QUALIFICATION_DATABASE_SUFFIX}"
    assert config["keep"] == 1
    assert config["scale_factor"] == 1.0
    assert config["force"] is True
    assert config["benchmark"] == f"tpch{QUALIFICATION_DATABASE_SUFFIX}"


def test_database_identity_skips_in_memory_and_empty_values():
    assert qualification.database_identity(SimpleNamespace(database_path=":memory:", database="x.db")) == "x.db"
    assert qualification.database_identity(SimpleNamespace(database_path="")) is None
    assert qualification.database_name("/data/run_qualification.store") == "run_qualification"


def test_sql_qualification_refuses_the_runs_own_database():
    adapter = SimpleNamespace(database_path="/data/run_qualification.store")

    with pytest.raises(RuntimeError, match="must differ"):
        qualification.qualify_sql(
            benchmark_id="tpch",
            adapter=adapter,
            benchmark=None,
            main_identity="/data/run_qualification.store",
            connection_config={},
        )


def test_sql_qualification_refuses_a_database_with_the_runs_own_name_elsewhere():
    adapter = SimpleNamespace(database_path="/scratch/run_qualification.store")

    with pytest.raises(RuntimeError, match="must differ"):
        qualification.qualify_sql(
            benchmark_id="tpch",
            adapter=adapter,
            benchmark=None,
            main_identity="/data/run_qualification.store",
            connection_config={},
        )


def test_sql_qualification_refuses_a_database_name_without_the_qualification_token():
    adapter = SimpleNamespace(database_path="/scratch/run.store")

    with pytest.raises(RuntimeError, match="<name>_qualification"):
        qualification.qualify_sql(
            benchmark_id="tpch", adapter=adapter, benchmark=None, main_identity=None, connection_config={}
        )


def test_sql_qualification_closes_the_connection_and_discards_the_scratch_file(tmp_path, monkeypatch):
    scratch = tmp_path / "run_qualification.store"

    def open_scratch(benchmark, **config):
        scratch.write_text("x", encoding="utf-8")
        return "connection"

    closed = []
    adapter = SimpleNamespace(
        database_path=str(scratch),
        get_database_path=lambda **config: str(scratch),
        check_database_exists=lambda **config: scratch.exists(),
        open_loaded_database=open_scratch,
        close_connection=closed.append,
        get_target_dialect=lambda: "dialect-a",
    )
    monkeypatch.setattr(qualification, "cursor_executor", lambda connection: connection)
    monkeypatch.setattr(qualification, "_qualify", lambda *args: {"args": args})

    receipt = qualification.qualify_sql(
        benchmark_id="tpch",
        adapter=adapter,
        benchmark=SimpleNamespace(output_dir=tmp_path),
        main_identity=None,
        connection_config={},
    )

    assert closed == ["connection"]
    assert not scratch.exists()
    assert receipt["args"][2:] == (
        "dialect-a",
        {"name": "run_qualification", "scale_factor": 1.0},
        {"execution": "sql"},
        ("legacy", None),
    )


@pytest.mark.parametrize("status", ["passed", "failed"])
def test_server_qualification_closes_then_drops_the_scratch_database(monkeypatch, tmp_path, status):
    calls = []

    def open_database(benchmark, **config):
        calls.append("open")
        return "connection"

    adapter = SimpleNamespace(
        database="run_qualification",
        get_database_path=lambda **config: None,
        check_database_exists=lambda **config: bool(calls),
        open_loaded_database=open_database,
        close_connection=lambda connection: calls.append("close"),
        drop_database=lambda **config: calls.append("drop"),
        get_target_dialect=lambda: "dialect-a",
    )
    monkeypatch.setattr(qualification, "_qualify", lambda *args: {"status": status})
    receipt = qualification.qualify_sql(
        benchmark_id="tpch",
        adapter=adapter,
        benchmark=SimpleNamespace(output_dir=tmp_path),
        main_identity="run",
        connection_config={},
    )
    assert receipt["status"] == status
    assert calls == ["open", "close", "drop"]


def test_sql_qualification_refuses_to_delete_an_existing_scratch_file(tmp_path):
    scratch = tmp_path / "run_qualification.store"
    scratch.write_text("existing data", encoding="utf-8")
    adapter = SimpleNamespace(
        database_path=str(scratch),
        get_database_path=lambda **config: str(scratch),
        check_database_exists=lambda **config: scratch.exists(),
    )
    with pytest.raises(RuntimeError, match="already exists"):
        qualification.qualify_sql(
            benchmark_id="tpch", adapter=adapter, benchmark=None, main_identity=None, connection_config={}
        )
    assert scratch.read_text(encoding="utf-8") == "existing data"


@pytest.mark.parametrize("status", ["passed", "failed"])
def test_dataframe_qualification_releases_its_tables(monkeypatch, tmp_path, status):
    tables = {"lineitem": object()}
    context = SimpleNamespace(clear_tables=tables.clear)
    adapter = SimpleNamespace(family="family-a", load_benchmark_into_context=lambda *args, **kwargs: context)
    monkeypatch.setattr(qualification, "dataframe_runners", lambda *args: {})
    monkeypatch.setattr(qualification, "_qualify", lambda *args: {"status": status})
    receipt = qualification.qualify_dataframe(
        benchmark_id="tpch", adapter=adapter, benchmark=None, data_directory=tmp_path
    )
    assert receipt["status"] == status
    assert not tables


def test_dataframe_qualification_is_refused_for_tpc_ds():
    with pytest.raises(ValueError, match="TPC-H only"):
        qualification.dataframe_runners("tpcds", object(), "family-a")


def test_attached_receipt_is_bound_to_the_run_and_platform():
    result = qualification.attach_qualification(_result(), make_receipt(), LOAD_STARTED_AT)

    bound = result.validation_details["qualification"]
    assert bound["run"]["id"] == "run-1"
    assert bound["run"]["timestamp"] == RUN_TIMESTAMP.isoformat()
    assert bound["run"]["load_started_at"] == LOAD_STARTED_AT.isoformat()
    assert bound["run"]["lead_seconds"] == 2.0
    assert bound["identity"]["platform"] == "PlatformA"


def test_a_missing_receipt_leaves_the_result_unchanged():
    result = _result()

    assert _attach_qualification(result, None, LOAD_STARTED_AT) is result
    assert result.validation_details in (None, {})


def test_a_failed_receipt_marks_the_run_validation_failed():
    result = _attach_qualification(_result(), make_receipt(verdicts={"3": "mismatch"}), LOAD_STARTED_AT)

    assert result.validation_status == "FAILED"


def test_a_passing_receipt_does_not_fail_the_run():
    result = _mark_unvalidated_queries(qualification.attach_qualification(_result(), make_receipt(), LOAD_STARTED_AT))

    assert result.validation_status != "FAILED"


def _manifest(directory, backend, version="1.0"):
    import json

    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

    payload = {"generator_backend_version": version}
    if backend is not None:
        payload["generator_backend"] = backend
    (directory / MANIFEST_FILENAME).write_text(json.dumps(payload), encoding="utf-8")


def _bound(backend, version):
    from benchbox.utils.datagen_backend import BoundDatagenBackend

    return SimpleNamespace(datagen_binding=BoundDatagenBackend(backend, version))


def test_run_generator_follows_the_benchmarks_bound_backend():
    assert qualification.run_generator(_bound("native", "1.0")) == ("native", "1.0")
    assert qualification.run_generator(_bound("legacy", None)) == ("legacy", None)
    assert qualification.run_generator(SimpleNamespace()) == ("legacy", None)


def test_qualification_data_must_come_from_the_runs_generator(tmp_path):
    _manifest(tmp_path, "benchbox-datagen")
    assert qualification.require_run_generator_data(_bound("native", "1.0"), tmp_path) == ("native", "1.0")
    with pytest.raises(RuntimeError, match="not the run's legacy generator"):
        qualification.require_run_generator_data(_bound("legacy", None), tmp_path)
    with pytest.raises(RuntimeError, match="not the run's native generator"):
        qualification.require_run_generator_data(_bound("native", "2.0"), tmp_path)


def test_legacy_manifest_without_a_recorded_backend_matches_a_legacy_run(tmp_path):
    _manifest(tmp_path, None)
    assert qualification.require_run_generator_data(_bound("legacy", None), tmp_path) == ("legacy", None)
    with pytest.raises(RuntimeError):
        qualification.require_run_generator_data(_bound("native", "1.0"), tmp_path)
