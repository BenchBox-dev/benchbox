import json
from pathlib import Path

import pytest

from benchbox.core.query_plans.parsers.presto_trino import PrestoTrinoQueryPlanParser
from benchbox.core.query_plans.parsers.registry import get_parser_for_platform
from benchbox.core.results.query_plan_models import LogicalOperator, LogicalOperatorType

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "query_plans"


def _load(name: str) -> str:
    return (_FIXTURES / name).read_text()


def _collect_types(op: LogicalOperator) -> list[LogicalOperatorType]:
    types = [op.operator_type]
    for child in op.children:
        types.extend(_collect_types(child))
    return types


def _collect(op: LogicalOperator) -> list[LogicalOperator]:
    nodes = [op]
    for child in op.children:
        nodes.extend(_collect(child))
    return nodes


@pytest.fixture()
def parser():
    return PrestoTrinoQueryPlanParser()


class TestPrestoTrinoParserBasics:
    @pytest.mark.parametrize(
        "fixture", ["trino_explain_sample.json", "presto_explain_sample.json", "athena_explain_sample.json"]
    )
    def test_parses_fixture_to_valid_dag(self, parser, fixture):
        dag = parser.parse_explain_output("q1", _load(fixture))
        assert dag is not None, f"{fixture} should parse to a DAG"
        assert dag.logical_root is not None
        assert dag.plan_fingerprint is not None
        assert dag.platform == "presto_trino"

    def test_trino_tree_has_join_over_two_scans(self, parser):
        dag = parser.parse_explain_output("q_trino", _load("trino_explain_sample.json"))
        nodes = _collect(dag.logical_root)
        types = [n.operator_type for n in nodes]
        assert LogicalOperatorType.JOIN in types
        assert types.count(LogicalOperatorType.SCAN) == 2
        assert LogicalOperatorType.AGGREGATE in types
        assert LogicalOperatorType.FILTER in types
        tables = {n.table_name for n in nodes if n.table_name}
        assert tables == {"nation", "region"}

    def test_presto_tree_has_join_over_two_scans(self, parser):
        dag = parser.parse_explain_output("q_presto", _load("presto_explain_sample.json"))
        nodes = _collect(dag.logical_root)
        types = [n.operator_type for n in nodes]
        assert LogicalOperatorType.JOIN in types
        assert types.count(LogicalOperatorType.SCAN) == 2
        tables = {n.table_name for n in nodes if n.table_name}
        assert any("nation" in t for t in tables) and any("region" in t for t in tables)
        join = next(n for n in nodes if n.operator_type == LogicalOperatorType.JOIN)
        assert join.join_conditions and "regionkey" in join.join_conditions[0]
        assert "PARTITIONED" not in (join.join_conditions[0] if join.join_conditions else "")

    def test_distributed_fragments_are_stitched(self, parser):
        dag = parser.parse_explain_output("q_dist", _load("trino_distributed_explain_sample.json"))
        nodes = _collect(dag.logical_root)
        types = [n.operator_type for n in nodes]
        assert dag.logical_root.operator_type == LogicalOperatorType.PROJECT
        assert LogicalOperatorType.JOIN in types
        assert types.count(LogicalOperatorType.SCAN) == 2, "both fragments' scans must be present after stitching"
        tables = {n.table_name for n in nodes if n.table_name}
        assert any("nation" in t for t in tables) and any("region" in t for t in tables)

    def test_distributed_root_is_fragment_zero_regardless_of_order(self, parser):
        frag = json.loads(_load("trino_distributed_explain_sample.json"))
        reordered = json.dumps({"2": frag["2"], "1": frag["1"], "0": frag["0"]})
        dag = parser.parse_explain_output("q_reordered", reordered)
        assert dag.logical_root.operator_type == LogicalOperatorType.PROJECT

    def test_cross_dialect_shares_core_operator_shape(self, parser):
        trino = set(_collect_types(parser.parse_explain_output("t", _load("trino_explain_sample.json")).logical_root))
        presto = set(_collect_types(parser.parse_explain_output("p", _load("presto_explain_sample.json")).logical_root))
        core = {
            LogicalOperatorType.SCAN,
            LogicalOperatorType.JOIN,
            LogicalOperatorType.AGGREGATE,
            LogicalOperatorType.PROJECT,
        }
        assert core <= trino
        assert core <= presto

    def test_athena_scanfilterproject_maps_to_scan(self, parser):
        dag = parser.parse_explain_output("q_athena", _load("athena_explain_sample.json"))
        types = _collect_types(dag.logical_root)
        assert LogicalOperatorType.SCAN in types


class TestPrestoTrinoOperatorNormalization:
    def test_map_operator_type(self):
        cases = [
            ("TableScan", LogicalOperatorType.SCAN),
            ("ScanFilterProject", LogicalOperatorType.SCAN),
            ("ScanProject", LogicalOperatorType.SCAN),
            ("InnerJoin", LogicalOperatorType.JOIN),
            ("LeftJoin", LogicalOperatorType.JOIN),
            ("LookupJoin", LogicalOperatorType.JOIN),
            ("SemiJoin", LogicalOperatorType.JOIN),
            ("Aggregate(FINAL)", LogicalOperatorType.AGGREGATE),
            ("Aggregation", LogicalOperatorType.AGGREGATE),
            ("Filter", LogicalOperatorType.FILTER),
            ("TopN", LogicalOperatorType.SORT),
            ("Sort", LogicalOperatorType.SORT),
            ("Limit", LogicalOperatorType.LIMIT),
            ("DistinctLimit", LogicalOperatorType.LIMIT),
            ("Output", LogicalOperatorType.PROJECT),
            ("Project", LogicalOperatorType.PROJECT),
            ("Window", LogicalOperatorType.WINDOW),
            ("Union", LogicalOperatorType.UNION),
            ("RemoteExchange", LogicalOperatorType.OTHER),
            ("RemoteSource", LogicalOperatorType.OTHER),
            ("LocalExchange", LogicalOperatorType.OTHER),
        ]
        assert [(name, PrestoTrinoQueryPlanParser._map_operator_type(name)) for name, _ in cases] == cases


class TestPrestoTrinoErrorRecovery:
    def test_malformed_json_returns_none(self, parser):
        assert parser.parse_explain_output("q", "{not valid json") is None

    def test_empty_input_returns_none(self, parser):
        assert parser.parse_explain_output("q", "") is None

    def test_json_without_plan_node_returns_none(self, parser):
        assert parser.parse_explain_output("q", '{"unexpected": 1}') is None


class TestPrestoTrinoRegistration:
    @pytest.mark.parametrize("dialect", ["presto", "trino", "starburst", "athena"])
    def test_registered_for_dialect(self, dialect):
        parser = get_parser_for_platform(dialect)
        assert isinstance(parser, PrestoTrinoQueryPlanParser)


class TestPrestoTrinoConcretePlatform:
    def test_default_platform_is_family_name(self):
        assert PrestoTrinoQueryPlanParser().platform_name == "presto_trino"

    @pytest.mark.parametrize("platform", ["presto", "trino", "starburst", "athena"])
    def test_concrete_platform_threaded_into_dag(self, platform):
        parser = PrestoTrinoQueryPlanParser(platform_name=platform)
        assert parser.platform_name == platform
        dag = parser.parse_explain_output("q1", _load("trino_explain_sample.json"))
        assert dag is not None
        assert dag.platform == platform


def _fingerprint(text: str, platform: str = "trino") -> str:
    dag = get_parser_for_platform(platform).parse_explain_output("q", text)
    assert dag is not None
    return dag.plan_fingerprint


def _nodes(payload):
    if "name" not in payload:
        for fragment in payload.values():
            yield from _nodes(fragment)
        return
    yield payload
    for child in payload.get("children", []):
        yield from _nodes(child)


def _with_output(fixture: str, columns: list[tuple[str, str]]) -> str:
    payload = json.loads(_load(fixture))
    output = next(node for node in _nodes(payload) if node["name"] == "Output")
    names = "[" + ", ".join(name for name, _ in columns) + "]"
    details = [f"{name} := {symbol}" for name, symbol in columns if name != symbol]
    if "descriptor" in output:
        output["descriptor"]["columnNames"] = names
        output["outputs"] = [{"type": "bigint", "name": symbol} for _, symbol in columns]
        output["details"] = details
    else:
        output["identifier"] = names
        output["details"] = "".join(f"{line} (1:1)\n" for line in details)
    return json.dumps(payload)


def _plan(*children: dict, **node) -> dict:
    return {"children": list(children), **node}


def _scan(table: str, *assignments: str) -> dict:
    return _plan(name="TableScan", descriptor={"table": f"memory:default.{table}"}, details=list(assignments))


def _self_join(symbol: str) -> str:
    join = _plan(
        _scan("orders", "o_total := o_total:double"),
        _scan("orders", "o_total_0 := o_total:double"),
        name="InnerJoin",
        descriptor={"criteria": "(o_id = o_id_1)"},
    )
    return json.dumps(
        _plan(join, name="Output", descriptor={"columnNames": "[t]"}, details=[f"t := {symbol}"], outputs=[])
    )


def _aggregates(names: str) -> str:
    aggregate = _plan(
        _scan("orders", "o_total := o_total:double", "o_tax := o_tax:double"),
        name="Aggregate",
        details=["sum := sum(o_total)", "sum_0 := sum(o_tax)"],
    )
    outputs = [{"name": "sum"}, {"name": "sum_0"}]
    return json.dumps(_plan(aggregate, name="Output", descriptor={"columnNames": names}, outputs=outputs))


class TestPrestoTrinoOutputColumns:
    def test_constructed_output_column_changes_are_reported_on_every_route(self):
        columns = [("c_name", "c_name"), ("o_total", "o_total")]
        variants = [
            columns,
            [*columns, ("o_cust", "o_cust")],
            columns[:1],
            [("who", "c_name"), columns[1]],
            columns[::-1],
        ]
        for platform, fixture in [
            ("trino", "trino_captured_join.json"),
            ("presto", "presto_captured_join.json"),
            ("athena", "trino_captured_join.json"),
            ("athena", "presto_captured_join.json"),
        ]:
            prints = [_fingerprint(_with_output(fixture, variant), platform) for variant in variants]
            assert prints[0] == _fingerprint(_load(fixture), platform), (platform, fixture)
            assert len(set(prints)) == len(variants), (platform, fixture)

    def test_constructed_repeats_with_other_symbols_and_estimates_match(self):
        cases = {
            "trino_captured_aggregate.json": {"sum_0": "sum_17"},
            "trino_captured_union.json": {"o_id_0": "o_id_23"},
            "presto_captured_aggregate.json": {"sum_9": "sum_41", "$hashvalue_10": "$hashvalue_52"},
            "presto_captured_join.json": {"$hashvalue_10": "$hashvalue_77", "$hashvalue_12": "$hashvalue_90"},
            "presto_captured_union.json": {"o_id_4": "o_id_31"},
        }
        for fixture, renames in cases.items():
            repeat = _load(fixture).replace('"cpuCost"', '"otherCost"')
            for old, new in renames.items():
                assert old in repeat
                repeat = repeat.replace(old, new)
            payload = json.loads(repeat)
            for index, node in enumerate(_nodes(payload)):
                node["id"] = f"9{index}"
                node["estimates"] = [{"outputRowCount": 12345.0}]
            assert _fingerprint(json.dumps(payload)) == _fingerprint(_load(fixture)), fixture

    def test_constructed_swapped_aggregate_names_differ(self):
        assert _fingerprint(_aggregates("[a, b]")) != _fingerprint(_aggregates("[b, a]"))

    def test_constructed_column_from_other_copy_of_a_table_differs(self):
        assert _fingerprint(_self_join("o_total")) != _fingerprint(_self_join("o_total_0"))

    def test_constructed_unnest_arguments_are_compared(self):
        def trino(column: str) -> str:
            scan = _scan("orders", "tags := tags:array(varchar)", "codes := codes:array(varchar)")
            node = _plan(scan, name="CrossJoin Unnest", descriptor={"unnest": f"[{column}:array(varchar)]"})
            return json.dumps(node)

        def presto(column: str) -> str:
            return json.dumps(_plan(name="Unnest", identifier=f"[replicate=id:bigint, unnest={column}:array(bigint)]"))

        for build in (trino, presto):
            assert _fingerprint(build("tags")) != _fingerprint(build("codes"))

    def test_constructed_flags_that_change_the_result_are_compared(self):
        sample = _load("trino_explain_sample.json")
        ties = sample.replace('"withTies": ""', '"withTies": "+ties"')
        assert ties != sample
        assert _fingerprint(ties) != _fingerprint(sample)

        def step(name: str, **descriptor: str) -> str:
            return json.dumps(_plan(_scan("orders"), name=name, descriptor=descriptor))

        for name in ("Intersect", "Except"):
            assert _fingerprint(step(name, isDistinct="true")) != _fingerprint(step(name, isDistinct=""))
        assert _fingerprint(step("DistinctLimit", limit="5")) != _fingerprint(step("Limit", count="5"))

    def test_constructed_nested_projections_stay_small_and_distinct(self):
        def plan(leaf: str, prefix: str = "x") -> str:
            node = _scan("orders", "o_total := o_total:double", "o_tax := o_tax:double")
            previous = leaf
            for level in range(24):
                symbol = f"{prefix}_{level}"
                node = _plan(node, name="Project", details=[f"{symbol} := ({previous} + {previous})"])
                previous = symbol
            outputs = [{"name": previous}]
            return json.dumps(
                _plan(node, name="Output", descriptor={"columnNames": "[t]"}, details=[], outputs=outputs)
            )

        dag = get_parser_for_platform("trino").parse_explain_output("q", plan("o_total"))
        assert dag is not None
        assert len(dag.logical_root.projection_expressions[0]) < 1100
        assert dag.plan_fingerprint != _fingerprint(plan("o_tax"))
        assert _fingerprint(plan("o_total")) == dag.plan_fingerprint

    def test_constructed_real_columns_with_numeric_suffix_are_not_renumbered(self):
        handles = [
            "{}:double",
            "3:{}:double",
            "{}:double:REGULAR",
            "MemoryColumnHandle[{}]",
            "HiveColumnHandle{{name={}, hiveType=double}}",
            "DeltaColumnHandle{{id=1, physicalName=col-a, logicalName={}}}",
        ]

        def plan(handle: str, column: str) -> str:
            scan = _scan("orders", f"{column} := {handle.format(column)}")
            outputs = [{"name": column}]
            return json.dumps(_plan(scan, name="Output", descriptor={"columnNames": "[t]"}, outputs=outputs))

        for handle in handles:
            assert _fingerprint(plan(handle, "c_2")) != _fingerprint(plan(handle, "c_3")), handle
