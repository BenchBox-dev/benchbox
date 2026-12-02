from __future__ import annotations

import subprocess
import sys

import pytest

from tests.unit.scripts.test_sync_sqlglot_runtime import ROOT

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_repository_runtime_loads_from_nested_archive_without_import_path_changes() -> None:
    probe = """
import importlib.resources, pickle, sys, zipimport
original = list(sys.path)
from benchbox._vendor import sqlglot
assert sys.path == original
assert isinstance(sqlglot.__loader__, zipimport.zipimporter)
assert '.whl.zip/benchbox/_vendor/sqlglot/' in sqlglot.__file__.replace(chr(92), '/')
assert importlib.resources.files(sqlglot).joinpath('LICENSE').read_text().startswith('MIT License')
expression = sqlglot.parse_one('SELECT 1')
assert pickle.loads(pickle.dumps(expression)) == expression
assert not any(name == 'sqlglot' or name.startswith('sqlglot.') for name in sys.modules)
"""
    subprocess.run([sys.executable, "-B", "-I", "-c", probe], cwd=ROOT, check=True)
