from __future__ import annotations

import ast
from pathlib import Path

import pytest

import benchbox.core.tpcdi.dataframe

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.tpcdi]


def test_tpcdi_expression_transforms_do_not_import_native_engines():
    family = Path(benchbox.core.tpcdi.dataframe.__file__).parent / "family"
    engines = {"polars", "datafusion", "pyspark", "pysail", "lakesail", "duckdb", "pandas"}
    violations = []
    for path in family.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Import):
                imported = {alias.name.partition(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported = {(node.module or "").partition(".")[0]}
            else:
                continue
            if forbidden := imported & engines:
                violations.append((path.relative_to(family), node.lineno, sorted(forbidden)))

    assert not violations
