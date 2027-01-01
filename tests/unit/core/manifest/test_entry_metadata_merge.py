from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats, write_manifest
from benchbox.core.manifest.file_headers import conflicting_settings, merge_entry_metadata
from benchbox.platforms.base.data_loading import CsvDialect, DataSourceResolver, resolve_csv_dialect

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _entry(name: str, **metadata) -> ConvertedFileEntry:
    return ConvertedFileEntry(path=name, size_bytes=4, row_count=1, metadata=metadata)


@pytest.mark.parametrize(
    ("entries", "merged", "conflicts"),
    [
        (
            [_entry("a"), _entry("b", csv_null_marker="NULL", csv_delimiter=";")],
            None,
            ["csv_delimiter", "csv_null_marker"],
        ),
        ([_entry("a"), _entry("b")], None, []),
        (
            [_entry("a", csv_delimiter="|"), _entry("b", csv_delimiter=",")],
            {"csv_delimiter": "|"},
            ["csv_delimiter"],
        ),
        ([_entry("a", csv_delimiter="|"), _entry("b", csv_delimiter="|")], {"csv_delimiter": "|"}, []),
    ],
    ids=["first-bare-conflict", "first-bare-agree", "conflict", "agree"],
)
def test_conflicting_settings_are_reported_without_changing_the_merged_metadata(entries, merged, conflicts):
    assert merge_entry_metadata(entries) == merged
    assert conflicting_settings(entries) == conflicts


def test_local_dialect_is_unchanged_when_only_later_entries_declare_settings(tmp_path):
    entries = [_entry("nation_0.csv"), _entry("nation_1.csv", csv_delimiter="|", csv_null_marker="NULL")]
    files = [tmp_path / entry.path for entry in entries]
    for file in files:
        file.write_text("1,2\n", encoding="utf-8")
    write_manifest(
        ManifestV2(benchmark="tpch", scale_factor=0.01, tables={"nation": TableFormats({"csv": entries})}),
        tmp_path / "_datagen_manifest.json",
    )
    benchmark = SimpleNamespace(tables={"nation": files}, csv_has_header=True)

    source = DataSourceResolver(platform_name="duckdb").resolve(benchmark, tmp_path)

    assert source.table_metadata == {}
    assert resolve_csv_dialect(source, "nation", files[0], benchmark) == CsvDialect(
        delimiter=",", has_header=True, null_marker=None, normalize_booleans=False, quote=None
    )
    assert source.conflicting_settings == {"nation": ["csv_delimiter", "csv_null_marker"]}
