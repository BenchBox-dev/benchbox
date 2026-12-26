from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any

from benchbox.utils.dialect_utils import parse_sql_statements, sql_expressions

SOURCE_DIALECT = "duckdb"
TEXT_FUNCTION = "xml_extract_text"
ELEMENTS_FUNCTION = "xml_extract_elements"
SOURCE_PATH_METADATA = b"tpcdi.source_path"

_ACTION_PATH = re.compile(r"^(//|/\*/)\*\[local-name\(\)='(\w+)'\]$")
_ROOT_ATTRIBUTE_PATH = re.compile(r"^/\*/@(\w+)$")
_DESCENDANT_ATTRIBUTE_PATH = re.compile(r"^//(\w+)/@(\w+)$")
_DESCENDANT_CHILD_PATH = re.compile(r"^//(\w+)/(\w+)$")

Selector = Callable[[Any], str | None]


class XmlPathError(ValueError):
    pass


@dataclass(frozen=True)
class XmlFieldSpec:
    action: str
    fields: tuple[tuple[str, Selector], ...]
    root_children_only: bool = False

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.fields)


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _attribute(element: Any, name: str) -> str | None:
    for key, value in element.attrib.items():
        if _local(key) == name:
            return value
    return None


def _descendants(action: Any, name: str) -> Iterator[Any]:
    return (element for element in action.iter() if _local(element.tag) == name)


def compile_selector(path: str) -> Selector:
    if match := _ROOT_ATTRIBUTE_PATH.match(path):
        attribute = match.group(1)
        return lambda action: _attribute(action, attribute)
    if match := _DESCENDANT_ATTRIBUTE_PATH.match(path):
        name, attribute = match.groups()
        return lambda action: next(
            (value for element in _descendants(action, name) if (value := _attribute(element, attribute)) is not None),
            None,
        )
    if match := _DESCENDANT_CHILD_PATH.match(path):
        parent, child = match.groups()
        return lambda action: next(
            (
                "".join(node.itertext())
                for element in _descendants(action, parent)
                for node in element
                if _local(node.tag) == child
            ),
            None,
        )
    raise XmlPathError(f"unsupported XPath for client-side parsing: {path}")


def field_spec(sql: str) -> XmlFieldSpec:
    exp = sql_expressions()
    tree = parse_sql_statements(sql, SOURCE_DIALECT)[0]
    elements = [
        call
        for call in tree.find_all(exp.Anonymous)
        if call.name.lower() == ELEMENTS_FUNCTION and len(call.expressions) == 2
    ]
    matched = _ACTION_PATH.match(elements[0].expressions[1].name) if len(elements) == 1 else None
    if matched is None:
        raise XmlPathError("expected one xml_extract_elements call selecting elements by local-name()")
    action = matched
    fields = []
    for alias in tree.find_all(exp.Alias):
        bracket = alias.this
        if not isinstance(bracket, exp.Bracket) or not isinstance(bracket.this, exp.Anonymous):
            continue
        call = bracket.this
        if call.name.lower() == TEXT_FUNCTION and len(call.expressions) == 2:
            fields.append((alias.alias, compile_selector(call.expressions[1].name)))
    if not fields:
        raise XmlPathError("no xml_extract_text fields to parse")
    return XmlFieldSpec(action.group(2), tuple(fields), root_children_only=action.group(1) == "/*/")


def parse_rows(spec: XmlFieldSpec, path: str | Path) -> Iterator[tuple[str | None, ...]]:
    depth = 0
    with Path(path).open("rb") as handle:
        for event, element in ElementTree.iterparse(handle, events=("start", "end")):
            if event == "start":
                depth += 1
                continue
            depth -= 1
            if _local(element.tag) != spec.action or (spec.root_children_only and depth != 1):
                continue
            yield tuple(select(element) for _, select in spec.fields)
            element.clear()


def parse(sql: str, path: str | Path | list[str]) -> Any:
    import pyarrow as pa

    spec = field_spec(sql)
    paths = path if isinstance(path, list) else [path]
    rows = list(chain.from_iterable(parse_rows(spec, item) for item in paths))
    columns = list(zip(*rows, strict=True)) if rows else [()] * len(spec.fields)
    table = pa.table({name: pa.array(values, type=pa.string()) for name, values in zip(spec.columns, columns)})
    return table.replace_schema_metadata({SOURCE_PATH_METADATA: str(path)})
