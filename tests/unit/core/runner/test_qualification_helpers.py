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
    monkeypatch.setattr(qualification, "cursor_executor", lambda connection, prepare=None: connection)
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
        ("legacy", None, {"backend": "legacy", "version": None}),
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
        find_unrelated_objects=lambda **config: (),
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


def test_cedardb_qualification_never_divides_sales_before_summing(monkeypatch, tmp_path):
    from benchbox._vendor.sqlglot import exp, parse_one
    from benchbox.core.tpcds.qualification import library
    from benchbox.platforms.cedardb import CedarDBAdapter

    class ScratchCedarDB(SimpleNamespace):
        tpcds_query_target = CedarDBAdapter.tpcds_query_target
        get_target_dialect = CedarDBAdapter.get_target_dialect

    scratch = str(tmp_path / "run_qualification.store")
    adapter = ScratchCedarDB(
        database_path=scratch,
        get_database_path=lambda **config: scratch,
        check_database_exists=lambda **config: False,
        open_loaded_database=lambda *args, **config: object(),
        close_connection=lambda conn: None,
    )
    monkeypatch.setattr(library, "STATEMENTS", ("4", "66"))

    def render(_benchmark_id, _execute, target, *_args):
        return library.render_statements(library.qualification_parameters()["values"], target, "native")

    monkeypatch.setattr(qualification, "_qualify", render)
    statements, originals = qualification.qualify_sql(
        benchmark_id="tpcds",
        adapter=adapter,
        benchmark=SimpleNamespace(output_dir=tmp_path),
        main_identity=None,
        connection_config={},
    )

    def divided_sums(sql):
        tree = parse_one(sql, read="postgres")
        return [node for node in tree.find_all(exp.Div) if node.find_ancestor(exp.Sum)]

    for query in ("4", "66"):
        assert divided_sums(originals[query])
        assert not divided_sums(statements[query])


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


def _refused(*args, **config):
    raise RuntimeError("refusing to replace table(s)")


def _server_scratch(calls, *, marked, open_database, foreign=()):
    answers = iter([False])
    return SimpleNamespace(
        database="run_qualification",
        platform_name="Server",
        get_database_path=lambda **config: None,
        check_database_exists=lambda **config: next(answers, True),
        may_delete_database=marked,
        find_unrelated_objects=lambda **config: foreign,
        open_loaded_database=open_database,
        close_connection=lambda connection: calls.append("close"),
        drop_database=lambda **config: calls.append("drop"),
        get_target_dialect=lambda: "dialect-a",
    )


def _qualify_scratch(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr(qualification, "require_run_generator_data", lambda *args: None)
    return qualification.qualify_sql(
        benchmark_id="tpch",
        adapter=adapter,
        benchmark=SimpleNamespace(output_dir=tmp_path),
        main_identity=None,
        connection_config={},
    )


def _unreadable(**config):
    raise ConnectionError("permission denied")


@pytest.mark.parametrize("marked", [lambda **config: False, _unreadable], ids=["unmarked", "unreadable"])
def test_server_qualification_keeps_a_database_it_cannot_prove_it_made(monkeypatch, tmp_path, marked):
    calls = []
    adapter = _server_scratch(calls, marked=marked, open_database=_refused)
    with pytest.raises(RuntimeError, match=r"refusing to replace.*'run_qualification' was not dropped") as error:
        _qualify_scratch(adapter, tmp_path, monkeypatch)
    assert str(error.value.__cause__) == "refusing to replace table(s)"
    assert calls == []


def test_server_qualification_drops_its_marked_database_when_the_load_fails(monkeypatch, tmp_path):
    calls = []
    adapter = _server_scratch(calls, marked=lambda **config: True, open_database=_refused)
    with pytest.raises(RuntimeError, match=r"^refusing to replace table\(s\)$"):
        _qualify_scratch(adapter, tmp_path, monkeypatch)
    assert calls == ["drop"]


def test_server_qualification_drops_the_database_it_loaded_without_asking_for_a_marker(monkeypatch, tmp_path):
    calls = []
    adapter = _server_scratch(calls, marked=_unreadable, open_database=lambda benchmark, **config: object())
    monkeypatch.setattr(qualification, "cursor_executor", lambda *args: None)
    monkeypatch.setattr(qualification, "_qualify", lambda *args: {"status": "passed"})
    assert _qualify_scratch(adapter, tmp_path, monkeypatch) == {"status": "passed"}
    assert calls == ["close", "drop"]


def test_server_qualification_keeps_a_loaded_database_whose_objects_cannot_be_listed(monkeypatch, tmp_path):
    calls = []
    adapter = _server_scratch(calls, marked=_unreadable, open_database=lambda benchmark, **config: object())
    adapter.find_unrelated_objects = _unreadable
    monkeypatch.setattr(qualification, "cursor_executor", lambda *args: None)
    monkeypatch.setattr(qualification, "_qualify", lambda *args: {"status": "passed"})
    with pytest.raises(RuntimeError, match=r"was not dropped.*could not be listed.*permission denied"):
        _qualify_scratch(adapter, tmp_path, monkeypatch)
    assert calls == ["close"]


@pytest.mark.parametrize("loaded", [True, False])
def test_server_qualification_keeps_a_database_that_holds_unrelated_objects(monkeypatch, tmp_path, loaded):
    calls = []
    open_database = (lambda benchmark, **config: object()) if loaded else _refused
    adapter = _server_scratch(
        calls, marked=lambda **config: True, open_database=open_database, foreign=("customer_ledger",)
    )
    monkeypatch.setattr(qualification, "cursor_executor", lambda *args: None)
    monkeypatch.setattr(qualification, "_qualify", lambda *args: {"status": "passed"})
    with pytest.raises(RuntimeError, match=r"was not dropped.*customer_ledger"):
        _qualify_scratch(adapter, tmp_path, monkeypatch)
    assert "drop" not in calls


def _local_scratch(scratch, open_database):
    return SimpleNamespace(
        database_path=str(scratch),
        get_database_path=lambda **config: str(scratch),
        check_database_exists=lambda **config: False,
        open_loaded_database=open_database,
    )


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_local_qualification_keeps_a_path_that_existed_before_the_call(monkeypatch, tmp_path, kind):
    scratch = tmp_path / "run_qualification.store"
    if kind == "file":
        scratch.write_text("existing data", encoding="utf-8")
    else:
        scratch.mkdir()
    with pytest.raises(RuntimeError, match="already exists"):
        _qualify_scratch(_local_scratch(scratch, _refused), tmp_path, monkeypatch)
    assert scratch.exists()


def test_local_qualification_discards_its_partial_database_when_the_load_fails(monkeypatch, tmp_path):
    scratch = tmp_path / "run_qualification.store"

    def open_database(benchmark, **config):
        scratch.write_text("partial", encoding="utf-8")
        raise RuntimeError("load failed")

    with pytest.raises(RuntimeError, match="load failed"):
        _qualify_scratch(_local_scratch(scratch, open_database), tmp_path, monkeypatch)
    assert not scratch.exists()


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


def _manifest(directory, backend, version="1.0", *, stamped=True, scale=0.1):
    import json

    from benchbox.utils.datagen_contract import registry_output_stamp
    from benchbox.utils.datagen_manifest import MANIFEST_FILENAME

    payload = {"generator_backend_version": version, "scale_factor": scale}
    if backend is not None:
        payload["generator_backend"] = backend
    if backend == "benchbox-datagen" and stamped:
        payload.update(registry_output_stamp("tpch", 0.1, version))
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
    generator = qualification.require_run_generator_data(_bound("native", "1.0"), tmp_path, "tpch")
    assert generator == ("native", "1.0", {"backend": "benchbox-datagen", "version": "1.0"})
    equal_contract = qualification.require_run_generator_data(_bound("native", "2.0"), tmp_path, "tpch")
    assert equal_contract.data == {"backend": "benchbox-datagen", "version": "1.0"}
    _manifest(tmp_path, "benchbox-datagen", stamped=False)
    with pytest.raises(RuntimeError, match="not the run's native generator"):
        qualification.require_run_generator_data(_bound("native", "1.0"), tmp_path, "tpch")


@pytest.mark.parametrize("benchmark_id", ["tpch", "tpcds"])
def test_byte_identical_data_from_the_other_backend_is_accepted_and_attributed_to_its_writer(tmp_path, benchmark_id):
    _manifest(tmp_path, "legacy")
    manifest = tmp_path / "_datagen_manifest.json"
    import json

    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload.update({"benchmark": benchmark_id, "scale_factor": 0.1, "generator_binary_sha256": "ab"})
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    native_run = qualification.require_run_generator_data(_bound("native", "0.1.0"), tmp_path, benchmark_id)
    assert native_run.backend == "native"
    assert native_run.data["backend"] == "legacy"

    _manifest(tmp_path, "benchbox-datagen", "0.1.0", stamped=False)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload.update({"benchmark": benchmark_id, "scale_factor": 0.1})
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    legacy_run = qualification.require_run_generator_data(_bound("legacy", None), tmp_path, benchmark_id)
    assert legacy_run.backend == "legacy"
    assert legacy_run.data == {"backend": "benchbox-datagen", "version": "0.1.0"}


def test_legacy_manifest_without_a_recorded_backend_matches_a_legacy_run(tmp_path):
    _manifest(tmp_path, None, scale=100.0)
    generator = qualification.require_run_generator_data(_bound("legacy", None), tmp_path, "tpch")
    assert generator.data["backend"] == "legacy"
    with pytest.raises(RuntimeError):
        qualification.require_run_generator_data(_bound("native", "1.0"), tmp_path, "tpch")


def test_receipt_records_the_actual_data_writer_next_to_the_run_generator(monkeypatch):
    from benchbox.core.qualification.receipt import QualificationReceipt

    receipt = QualificationReceipt(
        benchmark="tpch",
        specification={},
        parameters={},
        answers={},
        generator={"backend": "legacy"},
        database={},
        identity={},
        expected_statements=(),
        statements=(),
        started_at="a",
        ended_at="b",
    )
    monkeypatch.setattr("benchbox.core.tpch.qualification.qualify_tpch", lambda *a, **k: receipt)
    generator = qualification.RunGenerator("legacy", None, {"backend": "benchbox-datagen", "version": "0.1.0"})
    result = qualification._qualify("tpch", None, "d", {}, {}, generator)
    assert result["generator"] == {"backend": "legacy", "data": {"backend": "benchbox-datagen", "version": "0.1.0"}}


def test_separate_qualification_benchmark_is_bound_to_the_runs_backend(monkeypatch, tmp_path):
    from benchbox.core.runner import runner
    from benchbox.utils.datagen_backend import BoundDatagenBackend, resolve_bound_backend

    main = SimpleNamespace(
        output_dir=tmp_path / "tpch_sf10" / "data", datagen_binding=BoundDatagenBackend("legacy", None)
    )
    created = SimpleNamespace(output_dir=tmp_path / "tpch_sf1", datagen_binding=BoundDatagenBackend("native", "0.1.0"))
    seen = {}

    def ensure(benchmark, config):
        seen["at_generation"] = resolve_bound_backend(benchmark).name

    def qualify(**kwargs):
        seen["qualified"] = qualification.run_generator(kwargs["benchmark"])
        return {"status": "passed"}

    config = SimpleNamespace(
        name="tpch", scale_factor=10.0, model_copy=lambda update: SimpleNamespace(name="tpch", **update)
    )
    monkeypatch.setattr(runner, "get_benchmark_instance", lambda *a, **k: created)
    monkeypatch.setattr(runner, "_ensure_data_generated", ensure)
    monkeypatch.setattr(qualification, "qualify_dataframe", qualify)
    runner._run_qualification_phase(
        benchmark=main,
        benchmark_config=config,
        database_config=None,
        system_profile=None,
        platform_config=None,
        adapter=None,
        is_dataframe_adapter=True,
        validation_opts=None,
        verbosity_settings=None,
        table_mode="",
    )
    assert seen == {"at_generation": "legacy", "qualified": ("legacy", None)}
