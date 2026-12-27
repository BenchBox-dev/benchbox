import pytest

from benchbox.core.results.execution_variant import read_requested_variant
from benchbox.platforms import velox_native_share as share
from benchbox.validation.bundle import ValidationResult, _validate_tpcdi_evidence

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def execution(identifier, *nodes, plan=""):
    return {"id": identifier, "planDescription": plan, "nodes": [{"nodeName": name} for name in nodes]}


def test_the_share_counts_operators_and_leaves_out_wrappers_and_delta_log_reads():
    executions = [
        execution(1, "^ ProjectExecTransformer (3)", "InputIteratorTransformer", "WholeStageCodegenTransformer"),
        execution(2, "Scan csv (1)", "AQEShuffleRead", "Scan parquet db.table"),
        execution(3, "Filter", plan="Location: /warehouse/t/_delta_log"),
    ]

    assert share.native_share(executions) == round(1 / 3, 4)
    assert share.native_share([execution(4, "AQEShuffleRead")]) is None
    assert share.native_share([execution(6, "VeloxColumnarToRow", "Project")]) == 0.0
    assert share.native_share([execution(8, "LocalTableScan", "FilterExecTransformer")]) == 0.5
    assert share.native_share(
        [execution(5, "GlobalLimit", "SortMergeJoin(skew=true)", "FilterExecTransformer")]
    ) == round(1 / 3, 4)


@pytest.mark.parametrize(
    ("options", "deployment"),
    [
        ({}, "local"),
        ({"endpoint": "sc://velox-server"}, "local"),
        ({"_explicit_platform_options": {"endpoint": 1}}, "remote"),
    ],
)
def test_only_a_server_the_user_names_makes_velox_remote(options, deployment):
    pytest.importorskip("pyspark")
    pytest.importorskip("grpc")
    from benchbox.platforms.velox import VeloxAdapter

    assert VeloxAdapter(**options).deployment == deployment


@pytest.mark.parametrize(("oldest", "complete"), [(5, True), (6, True), (7, False)])
def test_a_run_whose_executions_were_evicted_is_not_measured(oldest, complete):
    pages = {"": [{"id": "app"}], "0": [execution(number) for number in range(oldest, 10)]}

    def fetch(path):
        return pages[""] if not path else pages["0"] if path.endswith("offset=0") else []

    if complete:
        assert [e["id"] for e in share.executions_after(fetch, 5)] == list(range(max(oldest, 6), 10))
    else:
        with pytest.raises(ValueError, match="retains"):
            share.executions_after(fetch, 5)


def test_two_results_that_differ_only_in_the_native_share_are_the_same_configuration():
    def bundle(value):
        receipt = {
            "requested": "auto",
            "applied": None,
            "applied_class": None,
            "resolution": "platform_default",
            "observed": "mixed",
            "observed_source": "runtime_state",
            "observed_native_share": {"etl": value, "audit": value},
        }
        return {"platform": {"name": "Velox", "execution_engine": receipt}, "config": {"mode": "sql"}}

    assert read_requested_variant(bundle(0.77)) == read_requested_variant(bundle(0.97))


@pytest.mark.parametrize(("plan", "found"), [("Project [benchbox-mark]", 7), ("Project [other]", None)])
def test_a_spark_ui_that_does_not_show_this_run_is_not_measured(plan, found):
    def fetch(path):
        return [{"id": "app"}] if not path else [execution(7, plan=plan)] if path.endswith("offset=0") else []

    if found:
        assert share.execution_holding(fetch, "benchbox-mark") == found
    else:
        with pytest.raises(ValueError, match="another server"):
            share.execution_holding(fetch, "benchbox-mark")


@pytest.mark.parametrize(
    ("engine", "refused"),
    [
        ({"observed": "mixed", "observed_native_share": {"etl": 0.9, "audit": 0.9}}, False),
        ({"observed": "not_captured"}, True),
        ({"observed": "mixed", "observed_native_share": {"etl": 0.9, "audit": None}}, True),
        (
            {"observed": "mixed", "observed_source": "explain", "observed_native_share": {"etl": 0.9, "audit": 0.9}},
            True,
        ),
        ({"observed": "standard", "observed_native_share": {"etl": 0.0, "audit": 0.0}}, True),
    ],
)
def test_a_velox_tpcdi_result_is_published_only_with_a_measured_share(engine, refused):
    vr = ValidationResult("result.json")
    data = {
        "benchmark": {"id": "tpcdi", "tpcdi": {}},
        "platform": {"name": "Velox", "execution_engine": {"observed_source": "runtime_state", **engine}},
    }

    _validate_tpcdi_evidence(data, vr)

    assert any("share of operators" in error for error in vr.errors) is refused
