from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest

from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats, write_manifest
from benchbox.core.native_dialects import native_entry_metadata
from benchbox.core.runner.conversion import FormatConversionOrchestrator
from benchbox.core.tpcdi.etl.ingest_spec import IngestSpec
from benchbox.platforms.base.cloud_spark.external_tables import SparkExternalTableMixin
from benchbox.platforms.base.data_loading import CsvDialect, DataSource, resolve_csv_dialect
from benchbox.platforms.postgresql import _postgres_copy_sql
from benchbox.platforms.presto_trino_utils import _iter_delimited_rows, default_dialect
from benchbox.platforms.pyspark_tpcdi import PySparkTPCDIHooks
from benchbox.utils.format_converters import ConversionOptions

pytestmark = [pytest.mark.unit, pytest.mark.fast]

SCHEMA = {"t": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "name", "type": "VARCHAR(40)"}]}}


def _dataset(root: Path, files: dict[str, tuple[bytes, dict]]) -> Path:
    entries = []
    for name, (content, metadata) in files.items():
        (root / name).write_bytes(content)
        entries.append(ConvertedFileEntry(path=name, size_bytes=len(content), row_count=1, metadata=metadata))
    manifest = ManifestV2(
        benchmark="custom",
        scale_factor=0.01,
        tables={"t": TableFormats(formats={"csv": entries})},
        format_preference=["csv"],
    )
    write_manifest(manifest, root / "_datagen_manifest.json")
    return root / "_datagen_manifest.json"


def _convert(root: Path, name: str, content: bytes, options: ConversionOptions | None = None, **metadata) -> list[str]:
    manifest_path = _dataset(root, {name: (content, metadata)})
    options = options or ConversionOptions()
    options.validate_row_count = False
    results = FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, root, "parquet", SCHEMA, options)
    return pq.read_table(results["t"].output_files[0]).column("name").to_pylist()


@pytest.mark.parametrize(
    ("name", "content", "metadata", "expected"),
    [
        ("t.tbl", b'1|"open\n2|say "hi"\n', {}, ['"open', 'say "hi"']),
        ("t.dat", b'1|"a"\n', {"csv_quote": None}, ['"a"']),
        ("t.csv", b'1,"a,b"\n', {}, ["a,b"]),
        ("t.csv", b'1,"a,b"\n', {"csv_quote": None}, ["a,b"]),
        ("t.csv", b'1,"open\n', {"csv_quote": ""}, ['"open']),
        ("t.csv", b"1,\n", {}, [""]),
        ("t.csv", b"1,\n", {"csv_null_marker": ""}, [None]),
        ("t.csv", b"1,\xc9t\xe9\n", {"csv_encoding": "latin-1"}, ["\u00c9t\u00e9"]),
        ("t.csv", b"1,\x93a\x94\n", {"csv_encoding": "cp1252"}, ["\u201ca\u201d"]),
        ("t.csv", b"id,name\n1,\xc9t\xe9\n", {"csv_encoding": "cp1252"}, ["\u00c9t\u00e9"]),
        ("t.tbl", b'1|"\xc9t\xe9|\n', {"csv_encoding": "latin-1"}, ['"\u00c9t\u00e9']),
    ],
)
def test_converter_reads_the_declared_quote_null_marker_and_encoding(tmp_path, name, content, metadata, expected):
    assert _convert(tmp_path, name, content, **metadata) == expected


@pytest.mark.parametrize(("key", "values"), [("csv_encoding", ("cp1252", "utf-8")), ("csv_quote", ('"', "'"))])
def test_converter_refuses_a_table_whose_files_declare_different_settings(tmp_path, key, values):
    manifest_path = _dataset(
        tmp_path, {f"t_{index}.csv": (b"1,a\n", {key: value}) for index, value in enumerate(values)}
    )

    with pytest.raises(RuntimeError, match=key):
        FormatConversionOrchestrator().convert_benchmark_tables(manifest_path, tmp_path, "parquet", SCHEMA)


def test_an_explicit_conversion_option_settles_a_conflicting_declaration(tmp_path):
    manifest_path = _dataset(
        tmp_path,
        {
            "t_1.csv": (b"1,\xc9t\xe9\n", {"csv_encoding": "cp1252"}),
            "t_2.csv": (b"2,\xc9t\xe9\n", {"csv_encoding": "latin-1"}),
        },
    )

    results = FormatConversionOrchestrator().convert_benchmark_tables(
        manifest_path, tmp_path, "parquet", SCHEMA, ConversionOptions(encoding="cp1252", validate_row_count=False)
    )

    assert pq.read_table(results["t"].output_files[0]).column("name").to_pylist() == ["\u00c9t\u00e9", "\u00c9t\u00e9"]


class _Registrar(SparkExternalTableMixin):
    platform_name = "local-spark"


@pytest.mark.parametrize(
    ("name", "content", "metadata", "expected"),
    [
        ("t.tbl", b'1|"open\n', {"csv_delimiter": "|"}, ["quote ''", "escape ''"]),
        ("t.csv", b'1,"a,b"\n', {"csv_delimiter": ","}, ["quote '\"'", "escape '\"'"]),
        ("t.csv", b'1,"open\n', {"csv_delimiter": ",", "csv_quote": ""}, ["quote ''", "escape ''"]),
        (
            "t.csv",
            b"1,\xc9t\xe9\n",
            {"csv_delimiter": ",", "csv_encoding": "latin-1", "csv_null_marker": ""},
            ["encoding 'iso8859-1'", "nullValue ''"],
        ),
    ],
)
def test_spark_external_table_options_follow_the_same_dialect(tmp_path, name, content, metadata, expected):
    _dataset(tmp_path, {name: (content, {"csv_has_header": False, **metadata})})
    benchmark = SimpleNamespace(
        name="custom", scale_factor=0.01, tables={"t": tmp_path / name}, get_schema=lambda: SCHEMA
    )

    _, options = _Registrar()._prepare_csv_tables(benchmark, tmp_path, ["t"], None)["t"]

    for option in expected:
        assert option in options
    assert ("nullValue" in options) == ("csv_null_marker" in metadata or name.endswith(".tbl"))


@pytest.mark.parametrize("name", ["joinorder_synthetic", "nyctaxi", "flightdata"])
def test_postgresql_copies_the_parts_of_a_quoting_writer_as_csv(name):
    declared = native_entry_metadata(name, 2)
    dialect = CsvDialect(
        delimiter=declared["csv_delimiter"],
        has_header=False,
        null_marker=declared["csv_null_marker"],
        normalize_booleans=False,
        quote=declared["csv_quote"],
    )

    assert "FORMAT csv" in _postgres_copy_sql("t", dialect)


@pytest.mark.parametrize(
    ("name", "metadata", "attributes", "expected"),
    [
        ("t.csv", {"csv_delimiter": ","}, {}, '"'),
        ("t.csv", {"csv_quote": None}, {}, '"'),
        ("t.csv", {"csv_quote": ""}, {}, None),
        ("t.csv", None, {"csv_delimiter": ","}, '"'),
        ("t.csv", None, {}, '"'),
        ("t.tbl", {"csv_delimiter": "|"}, {}, None),
        ("t.dat", None, {"csv_delimiter": "|"}, None),
        ("t.tbl", None, {}, None),
    ],
)
def test_the_resolved_dialect_carries_the_quote_readers_use(tmp_path, name, metadata, attributes, expected):
    source = DataSource(source_type="test", tables={}, table_metadata={} if metadata is None else {"t": metadata})

    dialect = resolve_csv_dialect(source, "t", tmp_path / name, SimpleNamespace(**attributes))

    assert dialect.quote == expected
    assert default_dialect(tmp_path / name).quote == (None if name.endswith((".tbl", ".dat")) else '"')


def test_inserted_and_converted_rows_agree_for_a_manifest_without_a_declared_quote(tmp_path):
    content = b'1,"a,b"\n'
    (tmp_path / "raw.csv").write_bytes(content)
    source = DataSource(source_type="test", tables={}, table_metadata={"t": {"csv_delimiter": ","}})
    dialect = resolve_csv_dialect(source, "t", tmp_path / "raw.csv", SimpleNamespace())

    inserted = [row for batch in _iter_delimited_rows(tmp_path / "raw.csv", 2, dialect, ",") for row in batch]

    assert [row[1] for row in inserted] == _convert(tmp_path, "t.csv", content, csv_delimiter=",") == ["a,b"]


class _ReadStarted(Exception):
    pass


@pytest.mark.parametrize(
    ("quote", "escape", "expected"),
    [("", "", ("", "")), ('"', '"', ('"', '"')), ('"', "\\", ('"', "\\"))],
)
def test_pyspark_tpcdi_reader_options_follow_the_ingest_spec_quote(quote, escape, expected):
    pytest.importorskip("pyspark")
    options: dict = {}

    def read_csv(path, **kwargs):
        options.update(kwargs)
        raise _ReadStarted

    connection = SimpleNamespace(read=SimpleNamespace(csv=read_csv))
    spec = IngestSpec(
        parameter="path",
        delimiter="|",
        quote=quote,
        escape=escape,
        null_string=None,
        header=False,
        filename=False,
        columns=(("name", "VARCHAR"),),
    )

    with pytest.raises(_ReadStarted):
        PySparkTPCDIHooks(adapter=None).copy_files(connection, "t", spec, ["Trade.txt"])

    assert (options["quote"], options["escape"]) == expected
