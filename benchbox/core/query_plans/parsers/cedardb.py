from __future__ import annotations

import json
import struct
from collections import Counter
from collections.abc import Iterator
from typing import Any

from benchbox.core.query_plans.parsers.base import QueryPlanParser
from benchbox.core.results.query_plan_models import (
    JoinType,
    LogicalOperator,
    LogicalOperatorType,
    QueryPlanDAG,
)

_UINT64 = 0xFFFFFFFFFFFFFFFF
_PLAIN_SORT_TYPES = frozenset({"sort", "simplelimit", "simpletopk", "sortdistinct"})
_ESTIMATE_KEYS = frozenset({"cardinality", "operatorId", "analyzePlanId", "analyzePlanCardinality", "ius"})


class CedarDBQueryPlanParser(QueryPlanParser):
    FIELDS_NOT_PRINTED: tuple[str, ...] = ()

    _OPERATOR_TYPES = {
        "planroot": LogicalOperatorType.PROJECT,
        "map": LogicalOperatorType.PROJECT,
        "tablescan": LogicalOperatorType.SCAN,
        "inlinetable": LogicalOperatorType.SCAN,
        "generateseries": LogicalOperatorType.SCAN,
        "select": LogicalOperatorType.FILTER,
        "join": LogicalOperatorType.JOIN,
        "groupjoin": LogicalOperatorType.JOIN,
        "groupby": LogicalOperatorType.AGGREGATE,
        "sort": LogicalOperatorType.SORT,
        "window": LogicalOperatorType.WINDOW,
        "temp": LogicalOperatorType.OTHER,
        "earlyprobe": LogicalOperatorType.OTHER,
        "pipelinebreakerscan": LogicalOperatorType.OTHER,
        "setoperation": LogicalOperatorType.OTHER,
    }
    _JOIN_TYPES = {
        "inner": JoinType.INNER,
        "leftouter": JoinType.LEFT,
        "rightouter": JoinType.RIGHT,
        "fullouter": JoinType.FULL,
        "leftsemi": JoinType.SEMI,
        "rightsemi": JoinType.SEMI,
        "leftanti": JoinType.ANTI,
        "rightanti": JoinType.ANTI,
        "leftmark": JoinType.MARK,
        "rightmark": JoinType.MARK,
        "leftsingle": JoinType.SINGLE,
        "rightsingle": JoinType.SINGLE,
    }
    _SET_OPERATIONS = {
        "unionall": LogicalOperatorType.UNION,
        "union": "UnionDistinct",
        "except": LogicalOperatorType.EXCEPT,
        "exceptall": "ExceptAll",
        "intersect": LogicalOperatorType.INTERSECT,
        "intersectall": "IntersectAll",
    }

    _ROW_COUNTS = (("cardinality", "plan_rows"), ("analyzePlanCardinality", "actual_rows"))

    def __init__(self):
        super().__init__("cedardb")
        self._columns: dict[str, str] = {}

    def _parse_impl(self, query_id: str, explain_output: str) -> QueryPlanDAG:
        if not explain_output or not explain_output.strip():
            raise ValueError("Empty EXPLAIN output")
        data = json.loads(explain_output)
        plan = data.get("plan") if isinstance(data, dict) else None
        if not isinstance(plan, dict) or "operator" not in plan:
            raise ValueError("No 'plan' operator tree in CedarDB EXPLAIN output")

        self._columns = self._column_names(plan)
        return QueryPlanDAG(
            query_id=query_id,
            platform=self.platform_name,
            logical_root=self._parse_operator(plan),
            estimated_rows=int(plan["cardinality"]) if "cardinality" in plan else None,
            raw_explain_output=explain_output,
        )

    def _parse_operator(self, node: dict[str, Any]) -> LogicalOperator:
        name = node["operator"]
        if name not in self._OPERATOR_TYPES:
            raise ValueError(f"Unknown CedarDB operator '{name}'")
        children = [self._parse_operator(child) for child in self._child_nodes(node)]
        fields = getattr(self, f"_extract_{name}")(node)

        operator = self._create_logical_operator(
            operator_type=self._OPERATOR_TYPES[name],
            children=children,
            physical_operator=self._create_physical_operator(node.get("physicalOperator", name)),
            properties={key: node[source] for source, key in self._ROW_COUNTS if source in node},
            **fields,
        )
        if name == "setoperation":
            operator.operator_type = self._SET_OPERATIONS.get(node["operation"], node["operation"])
        elif name == "sort" and not node.get("order"):
            operator.operator_type = LogicalOperatorType.LIMIT
        return operator

    def _child_nodes(self, value: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for item in value.values() if isinstance(value, dict) else value:
            if isinstance(item, dict) and "operator" in item:
                found.append(item)
            elif isinstance(item, (dict, list)):
                found.extend(self._child_nodes(item))
        return found

    def _nodes(self, node: dict[str, Any]) -> Iterator[dict[str, Any]]:
        yield node
        for child in self._child_nodes(node):
            yield from self._nodes(child)

    def _column_names(self, plan: dict[str, Any]) -> dict[str, str]:
        nodes = list(self._nodes(plan))
        names = self._scanned_columns([node for node in nodes if node["operator"] == "tablescan"])
        definitions = self._derived_columns(nodes)
        taken = set(names.values())

        def resolve(iu: str) -> str:
            if iu in names or iu not in definitions:
                return names.get(iu, iu)
            source, template, same_column = definitions[iu]
            name = template if source is None else template.format(resolve(source))
            if not same_column:
                base, copy = name, 1
                while name in taken:
                    copy += 1
                    name = f"{base}#{copy}"
                taken.add(name)
            names[iu] = name
            return name

        for iu in definitions:
            resolve(iu)
        return names

    @staticmethod
    def _scanned_columns(scans: list[dict[str, Any]]) -> dict[str, str]:
        columns = [
            [(attribute["iu"], attribute["name"]) for attribute in scan.get("attributes", [])]
            + [(scan[key], key) for key in ("tid", "tableoid", "rowstate") if key in scan]
            for scan in scans
        ]
        exposed = Counter(name for scanned in columns for _, name in scanned)
        occurrences: Counter[str] = Counter()
        names: dict[str, str] = {}
        for scan, scanned in zip(scans, columns):
            table = scan.get("tablename")
            occurrences[table] += 1
            label = table if occurrences[table] == 1 else f"{table}#{occurrences[table]}"
            for iu, name in scanned:
                names[iu] = f"{label}.{name}" if exposed[name] > 1 else name
        return names

    def _derived_columns(self, nodes: list[dict[str, Any]]) -> dict[str, tuple[str | None, str, bool]]:
        definitions: dict[str, tuple[str | None, str, bool]] = {}
        reads: Counter[int] = Counter()
        for node in nodes:
            if node["operator"] == "pipelinebreakerscan":
                reads[node["scannedOperator"]] += 1
                for column in node.get("output", []):
                    template = f"{{}}#read{reads[node['scannedOperator']]}"
                    definitions[column["iu"]] = (column["originalIU"], template, False)
            passed: set[str] = set()
            for iu, value in self._passed_columns(node):
                if value.get("expression") == "iuref" and value["iu"] != iu:
                    definitions[iu] = (value["iu"], "{}", value["iu"] not in passed)
                    passed.add(value["iu"])
            for iu, op, value in self._aggregate_columns(node):
                if value is None:
                    definitions[iu] = (None, f"{op}(*)", False)
                elif value.get("expression") == "iuref":
                    definitions[iu] = (value["iu"], f"{op}({{}})", False)
                else:
                    definitions[iu] = (None, f"{op}(expr)", False)
            for column in self._declared_columns(node):
                definitions.setdefault(column["iu"], (None, column.get("name", "expr"), False))
        return definitions

    def _passed_columns(self, node: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
        name = node["operator"]
        if name in ("groupby", "groupjoin"):
            for side in ("",) if name == "groupby" else ("Left", "Right"):
                for key in node.get(f"key{side}", []):
                    yield key["iu"], node[f"values{side}"][key["arg"]]
        elif name == "setoperation":
            for column, value in zip(node["columns"], node["arguments"][0]["columns"]):
                yield column["iu"], value

    def _aggregate_columns(self, node: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any] | None]]:
        name = node["operator"]
        if name in ("groupby", "groupjoin"):
            for side in ("",) if name == "groupby" else ("Left", "Right"):
                for aggregate in node.get(f"aggregates{side}", []):
                    value = node[f"values{side}"][aggregate["arg"]] if "arg" in aggregate else None
                    yield aggregate["iu"], aggregate["op"], value

    def _declared_columns(self, value: Any) -> Iterator[dict[str, Any]]:
        for item in value.values() if isinstance(value, dict) else value:
            if isinstance(item, dict) and "operator" in item:
                continue
            if isinstance(item, dict) and isinstance(item.get("iu"), str) and item.get("expression") != "iuref":
                yield item
            if isinstance(item, (dict, list)):
                yield from self._declared_columns(item)

    def _describe(self, node: dict[str, Any]) -> str:
        printed = {
            key: value
            for key, value in node.items()
            if key not in _ESTIMATE_KEYS
            and key not in ("operator", "physicalOperator", "output")
            and not (isinstance(value, dict) and "operator" in value)
        }
        return self._render(printed)

    def _render(self, value: Any) -> str:
        if isinstance(value, list):
            return "[" + ", ".join(self._render(item) for item in value) + "]"
        if not isinstance(value, dict):
            return json.dumps(value)
        kind = value.get("expression")
        if kind is None and "value" in value and isinstance(value.get("type"), dict):
            return self._render_constant(value)
        if kind == "iuref":
            return self._columns.get(value["iu"], value["iu"])
        if kind == "const":
            return self._render_constant(value["value"])
        if kind == "compare":
            comparison = f"{self._render(value['left'])} {value['direction']} {self._render(value['right'])}"
            return comparison + self._collation(value)
        if kind in ("and", "or"):
            return "(" + f" {kind} ".join(self._render(item) for item in value["input"]) + ")"
        body = ", ".join(
            f"{key}={self._columns.get(item, item) if key == 'iu' else self._render(item)}"
            for key, item in value.items()
            if key != "expression" and not (key == "collate" and not item)
        )
        return f"{kind}({body})" if kind else "{" + body + "}"

    @staticmethod
    def _collation(item: dict[str, Any]) -> str:
        return f" COLLATE {item['collate']}" if item.get("collate") else ""

    @staticmethod
    def _render_constant(constant: dict[str, Any]) -> str:
        data_type = constant.get("type", {})
        type_name = data_type.get("type", "?")
        sizes = [str(data_type[key]) for key in ("precision", "scale") if key in data_type]
        if sizes:
            type_name += f"({','.join(sizes)})"
        value = constant.get("value")
        if "value2" in constant:
            value = (constant["value2"] << 64) + (value & _UINT64)
        if constant.get("null"):
            value = None
        elif data_type.get("type") == "float64" and isinstance(value, int):
            value = struct.unpack(">d", (value & _UINT64).to_bytes(8, "big"))[0]
        literal = "'" + value.replace("'", "''") + "'" if isinstance(value, str) else json.dumps(value)
        return f"{literal}::{type_name}"

    def _conjuncts(self, expression: dict[str, Any]) -> list[str]:
        if expression.get("expression") == "and":
            return [part for item in expression["input"] for part in self._conjuncts(item)]
        return [self._render(expression)]

    def _scan_filters(self, node: dict[str, Any]) -> list[str]:
        filters = []
        for restriction in node.get("restrictions", []):
            attributes = node.get("attributes", [])
            index = restriction["attribute"]
            column = attributes[index]["name"] if index < len(attributes) else f"attribute {index}"
            parts = [column, restriction["mode"]]
            if "op" not in restriction:
                parts += [self._render(restriction[key]) for key in ("value", "upper") if key in restriction]
            filters.append(" ".join(parts) + self._collation(restriction))
        for residual in node.get("residuals", []):
            filters += self._conjuncts(residual)
        return filters

    def _extract_planroot(self, node: dict[str, Any]) -> dict[str, Any]:
        return {"projection_expressions": [self._output_column(column) for column in node.get("output", [])]}

    def _output_column(self, column: dict[str, Any]) -> str:
        source = self._render(column["value"])
        label = column.get("name")
        if label is None or source == label or source.endswith(f".{label}"):
            return source
        return f"{source} AS {label}"

    def _extract_map(self, node: dict[str, Any]) -> dict[str, Any]:
        return {
            "projection_expressions": [
                f"{self._columns.get(item['iu'], item['iu'])} = {self._render(item['exp'])}" for item in node["values"]
            ]
        }

    def _extract_tablescan(self, node: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {"table_name": node.get("tablename")}
        if filters := self._scan_filters(node):
            fields["filter_expressions"] = filters
        return fields

    def _extract_inlinetable(self, node: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "projection_expressions": [f"count {node.get('count')}", self._render(node.get("values", []))]
        }
        if filters := self._scan_filters(node):
            fields["filter_expressions"] = filters
        return fields

    def _extract_generateseries(self, node: dict[str, Any]) -> dict[str, Any]:
        return {"projection_expressions": [self._describe(node)]}

    def _extract_select(self, node: dict[str, Any]) -> dict[str, Any]:
        return {"filter_expressions": self._conjuncts(node["condition"])}

    def _extract_join(self, node: dict[str, Any]) -> dict[str, Any]:
        return {
            "join_type": self._JOIN_TYPES.get(node["type"], node["type"]),
            "join_conditions": self._conjuncts(node["condition"]),
        }

    def _aggregates(self, aggregates: list[dict[str, Any]], values: list[dict[str, Any]]) -> list[str]:
        rendered = []
        for aggregate in aggregates:
            argument = self._render(values[aggregate["arg"]]) if "arg" in aggregate else ""
            extras = {
                key: value
                for key, value in aggregate.items()
                if key not in ("op", "arg", "iu") and value not in ("", [], False)
            }
            suffix = f" {self._render(extras)}" if extras else ""
            rendered.append(f"{aggregate['op']}({argument}){suffix}")
        return rendered

    def _extract_groupby(self, node: dict[str, Any]) -> dict[str, Any]:
        values = node.get("values", [])
        fields: dict[str, Any] = {}
        keys = [self._render(values[key["arg"]]) + self._collation(key) for key in node.get("key", [])]
        if node.get("groupingsets"):
            keys.append(f"grouping sets {self._render(node['groupingsets'])}")
        if node.get("groupingmode", "regular") != "regular":
            keys.append(f"grouping mode {node['groupingmode']}")
        if keys:
            fields["group_by_keys"] = keys
        aggregates = self._aggregates(node.get("aggregates", []), values)
        if node.get("orders"):
            aggregates.append(f"ordered {self._render(node['orders'])}")
        if aggregates:
            fields["aggregation_functions"] = aggregates
        return fields

    def _extract_groupjoin(self, node: dict[str, Any]) -> dict[str, Any]:
        sides = ("Left", "Right")
        keys = {
            side: [self._render(node[f"values{side}"][key["arg"]]) + self._collation(key) for key in node[f"key{side}"]]
            for side in sides
        }
        aggregates = [
            text for side in sides for text in self._aggregates(node[f"aggregates{side}"], node[f"values{side}"])
        ]
        aggregates += [f"ordered {self._render(node[f'orders{side}'])}" for side in sides if node.get(f"orders{side}")]
        fields: dict[str, Any] = {
            "join_type": self._JOIN_TYPES.get(node["behavior"], node["behavior"]),
            "join_conditions": [f"{left} = {right}" for left, right in zip(keys["Left"], keys["Right"])],
            "group_by_keys": keys["Left"],
        }
        if aggregates:
            fields["aggregation_functions"] = aggregates
        return fields

    def _extract_sort(self, node: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        keys = []
        for item in node.get("order", []):
            descending = bool(item.get("descending"))
            expr = self._render(item["value"])
            expr += self._collation(item)
            if item.get("nullsAreInfimum"):
                expr += " NULLS LAST" if descending else " NULLS FIRST"
            keys.append({"expr": expr, "direction": "DESC" if descending else "ASC"})
        if keys:
            fields["sort_keys"] = keys
        for bound, field in (("limit", "limit_count"), ("offset", "offset_count")):
            if bound not in node:
                continue
            value = node[bound].get("value", {}).get("value")
            if node[bound].get("expression") != "const" or not isinstance(value, int):
                raise ValueError(f"CedarDB {bound} is not an integer constant")
            fields[field] = value
        details = [f"distinct {node['distinct']}"] if node.get("distinct") else []
        if node.get("type", "sort") not in _PLAIN_SORT_TYPES:
            details.append(f"type {node['type']}")
        if details:
            fields["projection_expressions"] = details
        return fields

    def _extract_window(self, node: dict[str, Any]) -> dict[str, Any]:
        values = node.get("values", [])

        def column(item: dict[str, Any]) -> str:
            extras = {key: value for key, value in item.items() if key not in ("value", "collate")}
            rendered = self._render(values[item["value"]]) + self._collation(item)
            return rendered + (f" {self._render(extras)}" if extras else "")

        functions = []
        for partition in node.get("partitions", []):
            by = ", ".join(column(item) for item in partition.get("key", []))
            for ordering in partition.get("orders", []):
                order = ", ".join(column(item) for item in ordering.get("order", []))
                for operation in ordering.get("operations", []):
                    call = operation["op"]
                    argument = self._render(values[call["arg"]]) if "arg" in call else ""
                    frame = self._render(operation.get("frame", {}))
                    functions.append(f"{call['op']}({argument}) partition by [{by}] order by [{order}] frame {frame}")
        return {"aggregation_functions": functions}

    def _extract_temp(self, node: dict[str, Any]) -> dict[str, Any]:
        return {}

    def _extract_setoperation(self, node: dict[str, Any]) -> dict[str, Any]:
        sides = [self._render(argument["columns"]) for argument in node["arguments"]]
        collated = [
            self._columns.get(column["iu"], column["iu"]) + self._collation(column)
            for column in node["columns"]
            if column.get("collate")
        ]
        return {"projection_expressions": sides + collated}

    def _extract_earlyprobe(self, node: dict[str, Any]) -> dict[str, Any]:
        return {}

    def _extract_pipelinebreakerscan(self, node: dict[str, Any]) -> dict[str, Any]:
        return {"projection_expressions": [f"shared operator {node['scannedOperator']}"]}


__all__ = ["CedarDBQueryPlanParser"]
