from __future__ import annotations

import sys
from pathlib import Path

import pytest

from benchbox.utils.format_converters.base import ConversionError
from benchbox.utils.format_converters.iceberg_converter import IcebergConverter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def test_conversion_without_the_catalog_names_the_package_to_install(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setitem(sys.modules, "pyiceberg.catalog.sql", None)

    with pytest.raises(ConversionError, match=r"uv add 'pyiceberg\[sql-sqlite\]'"):
        IcebergConverter().convert([tmp_path / "nation.tbl"], "nation", {"columns": []})
