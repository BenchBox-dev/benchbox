from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any

FLOATS = {"DOUBLE", "FLOAT"}
INTEGERS = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UBIGINT", "UINTEGER"}
NUMERIC = FLOATS | INTEGERS | {"DECIMAL"}
NOT_MONEY = re.compile(
    r"quantity|gmt_offset|tax_percentage|taxrate|tx_rate|latitude|longitude|trip_distance|duration_ms|"
    r"peratio|yield|fi_margin|^l_discount$|^l_tax$",
    re.IGNORECASE,
)
INTEGER_MONEY = re.compile(r"price|revenue|supplycost", re.IGNORECASE)
STATISTICS = re.compile(r"^(stddev|std$|var|corr|covar|regr|quantile|median|approx_quantile|mad|skew|kurt)")
PICKS_ONE_ROW = {"min", "max", "first", "last", "any_value", "arg_min", "arg_max", "min_by", "max_by"}
STEP_ORDER = ("computed", "quotient", "average", "cast")


@dataclass(frozen=True)
class Value:
    kind: str
    money: bool = False
    float_step: str = ""


def _kind(node: dict[str, Any] | None) -> str:
    return (node or {}).get("id") or ""


def _expressions(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if "expression_class" in node:
            yield node
            return
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from _expressions(child)


def _name(expression: dict[str, Any]) -> str:
    qualified = expression.get("qname") or {}
    return (qualified.get("name") or (qualified.get("path") or [""])[-1]).lower()


class MoneyPlan:
    def __init__(self) -> None:
        self.uses_float_early = False
        self._ctes: dict[int, list[Value]] = {}

    def _combine(self, kind: str, inputs: list[Value]) -> Value:
        if kind not in NUMERIC and kind != "LIST":
            return Value(kind)
        steps = {value.float_step for value in inputs if value.money}
        return Value(
            kind, any(value.money for value in inputs), next((step for step in STEP_ORDER if step in steps), "")
        )

    def _early(self, value: Value) -> Value:
        self.uses_float_early = True
        return replace(value, float_step="computed")

    def _compare(self, inputs: list[Value]) -> Value:
        if {value.float_step for value in inputs if value.money} & {"average", "cast"}:
            self.uses_float_early = True
        return Value("BOOLEAN")

    def _cast(self, kind: str, value: Value) -> Value:
        if kind not in NUMERIC or (kind in INTEGERS and value.float_step):
            return Value(kind)
        return Value(kind, value.money, value.float_step or ("cast" if value.money and kind in FLOATS else ""))

    def _arithmetic(self, operator: str, kind: str, inputs: list[Value]) -> Value:
        result = self._combine(kind, inputs)
        divides = operator in {"/", "//"}
        if divides and inputs[1].money and inputs[1].float_step in {"average", "quotient", "computed"}:
            return self._early(result)
        if not result.money or result.float_step == "computed":
            return result
        if divides:
            step = "computed" if result.float_step in {"average", "quotient"} else "quotient" if kind in FLOATS else ""
            return replace(result, float_step=step)
        if not result.float_step or (result.float_step == "quotient" and operator == "*"):
            return result
        return self._early(result)

    def _aggregate(self, name: str, kind: str, inputs: list[Value]) -> Value:
        if name.startswith("count") or name == "approx_count_distinct":
            return Value(kind)
        result = self._combine(kind, inputs[:1] if name in PICKS_ONE_ROW else inputs)
        if not result.money or name in PICKS_ONE_ROW:
            return result
        if result.float_step or (STATISTICS.match(name) and kind in FLOATS):
            return self._early(result)
        return replace(result, float_step="average") if name in {"avg", "mean"} and kind in FLOATS else result

    def _evaluate(self, expression: dict[str, Any], source: list[Value]) -> Value:
        kind, shape = _kind(expression.get("return_type")), expression["expression_class"]
        if shape == "BOUND_REF":
            value = source[expression["index"]]
            if value.kind != kind:
                raise ValueError(f"{expression.get('alias')} is {kind}, but its input column is {value.kind}")
            return value
        if shape == "BOUND_CONSTANT":
            return Value(_kind(expression["value"]["type"]))
        if expression["type"] == "OPERATOR_CAST":
            return self._cast(kind, self._evaluate(expression["children"][0], source))
        if expression["type"] == "CASE_EXPR":
            checks = expression["case_checks"]
            self._evaluate_all([check["when_expr"] for check in checks], source)
            return self._combine(
                kind,
                self._evaluate_all([expression["else_expr"], *(check["then_expr"] for check in checks)], source),
            )
        inputs, name = self._evaluate_all(expression.get("children"), source), _name(expression)
        if shape in {"BOUND_AGGREGATE", "BOUND_WINDOW"}:
            others = [child for key, child in expression.items() if key not in {"children", "return_type"}]
            self._evaluate_all(others, source)
            if shape == "BOUND_WINDOW" and expression["type"] != "WINDOW_AGGREGATE":
                name = "first" if inputs else "count"
            return self._aggregate(name, kind, inputs)
        if expression["type"].startswith("COMPARE"):
            return self._compare(inputs)
        if name in {"+", "-", "*", "/", "//", "%"} and len(inputs) == 2 and kind in NUMERIC:
            return self._arithmetic(name, kind, inputs)
        return self._combine(kind, inputs)

    def _evaluate_all(self, node: Any, source: list[Value]) -> list[Value]:
        return [self._evaluate(expression, source) for expression in _expressions(node)]

    def _table(self, node: dict[str, Any]) -> list[Value]:
        columns = []
        for entry in node.get("column_indexes") or node.get("column_ids") or []:
            index = entry.get("index", 0) if isinstance(entry, dict) else entry
            if index >= len(node["names"]):
                columns.append(Value("BIGINT"))
                continue
            name, kind = node["names"][index], _kind(node["returned_types"][index])
            integer_money = kind in INTEGERS and INTEGER_MONEY.search(name) is not None
            columns.append(Value(kind, integer_money or (kind == "DECIMAL" and not NOT_MONEY.search(name))))
        return [columns[index] for index in node.get("projection_ids") or []] or columns

    def _join(self, node: dict[str, Any]) -> list[Value]:
        left, right = (self.read(child) for child in node["children"])
        for condition in node.get("conditions") or []:
            if isinstance(condition, dict) and {"left", "right"} <= condition.keys():
                self._compare(
                    self._evaluate_all(condition["left"], left) + self._evaluate_all(condition["right"], right)
                )
            else:
                self._evaluate_all(condition, left + right)
        self._evaluate_all(node.get("condition"), left + right)
        left = [left[index] for index in node.get("left_projection_map") or []] or left
        right = [right[index] for index in node.get("right_projection_map") or []] or right
        kind = node.get("join_type")
        if kind in {"SEMI", "ANTI"}:
            return left
        if kind in {"RIGHT_SEMI", "RIGHT_ANTI"}:
            return right
        return [*left, Value("BOOLEAN")] if kind == "MARK" else left + right

    def read(self, node: dict[str, Any]) -> list[Value]:
        kind, children = node["type"].removeprefix("LOGICAL_"), node.get("children") or []
        if kind == "GET":
            source = self.read(children[0]) if children else []
            return self._table(node) + [source[index] for index in node.get("projected_input") or []]
        if kind == "DUMMY_SCAN":
            return [Value("INTEGER")]
        if kind == "EXPRESSION_GET":
            return self._evaluate_all(node["expressions"][0], [])
        if kind == "EMPTY_RESULT":
            return [Value(_kind(item)) for item in node.get("return_types") or []]
        if kind == "CTE_REF":
            return self._ctes[node["cte_index"]]
        if kind in {"MATERIALIZED_CTE", "RECURSIVE_CTE"}:
            self._ctes[node["table_index"]] = self.read(children[0])
            return self.read(children[1])
        if kind in {"UNION", "EXCEPT", "INTERSECT"}:
            branches = [self.read(child) for child in children]
            return [self._combine(group[0].kind, list(group)) for group in zip(*branches, strict=True)]
        if len(children) == 2:
            return self._join(node)
        source = self.read(children[0])
        if kind == "PROJECTION":
            return self._evaluate_all(node["expressions"], source)
        if kind == "AGGREGATE_AND_GROUP_BY":
            grouped = self._evaluate_all([node["groups"], node["expressions"]], source)
            return grouped + [Value("BIGINT") for _ in node.get("grouping_functions") or []]
        added = self._evaluate_all([node.get("expressions"), node.get("orders")], source)
        if kind in {"WINDOW", "UNNEST"}:
            return source + added
        mapping = node.get("projection_map") or node.get("projections") or []
        return [source[index] for index in mapping] or source


def uses_float_before_the_last_division(connection: Any, sql: str) -> bool:
    text = sql.strip().rstrip(";")
    plan = json.loads(connection.execute("SELECT json_serialize_plan(?::VARCHAR)", [text]).fetchone()[0])
    if plan.get("error"):
        raise ValueError(plan.get("error_message"))
    money = MoneyPlan()
    outputs = [value for item in plan["plans"] for value in money.read(item)]
    return money.uses_float_early or any(value.money and value.float_step == "cast" for value in outputs)
