from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.core.manifest import ConvertedFileEntry, ManifestV2, TableFormats, write_manifest
from benchbox.platforms.base.cloud_spark.external_tables import SparkExternalTableMixin
from benchbox.platforms.base.cloud_spark.staging import CloudProvider, LocalStaging, StagingConfig
from tests.unit.platforms.pyspark.conftest import PYSPARK_SQL_SKIP_REASON, PYSPARK_SQL_TESTS_SKIPPED

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
    pytest.mark.usefixtures("spark_runtime_environment"),
    pytest.mark.xdist_group("pyspark"),
    pytest.mark.skipif(PYSPARK_SQL_TESTS_SKIPPED, reason=PYSPARK_SQL_SKIP_REASON),
]

DATABASE = "benchbox_external_csv"
SCHEMA = {
    "nation": {
        "columns": [
            {"name": "N_NATIONKEY", "type": "INTEGER"},
            {"name": "N_NAME", "type": "CHAR(25)"},
            {"name": "N_RATE", "type": "DECIMAL(15,2)"},
            {"name": "N_SINCE", "type": "DATE"},
        ]
    }
}
ROWS = [
    (0, "ALGERIA", Decimal("1.50"), datetime.date(1996, 1, 2)),
    (1, "A|B, C", Decimal("2.25"), datetime.date(1997, 3, 4)),
]


class SparkExternalRegistrar(SparkExternalTableMixin):
    platform_name = "local-spark"
    database = DATABASE
    force_upload = False
    requested_table_format = "csv"

    def __init__(self, spark, root: Path):
        self.spark = spark
        self.s3_staging_dir = f"file://{root}"
        self._staging = LocalStaging(
            StagingConfig(uri=self.s3_staging_dir, provider=CloudProvider.LOCAL, bucket="", prefix=str(root))
        )

    def create_schema(self, benchmark, connection):
        self.spark.sql(f"CREATE DATABASE IF NOT EXISTS {DATABASE}")

    def _run_spark_ddl(self, statement):
        self.spark.sql(statement).collect()

    def execute_query(self, connection, query, query_id, **kwargs):
        try:
            return {"status": "SUCCESS", "results": [row.asDict() for row in self.spark.sql(query).collect()]}
        except Exception as e:
            return {"status": "FAILED", "error": str(e)}


def _benchmark(path: Path, **dialect) -> SimpleNamespace:
    return SimpleNamespace(
        name="tpch", scale_factor=0.01, tables={"nation": path}, get_schema=lambda: SCHEMA, **dialect
    )


def test_external_csv_tables_read_the_declared_columns_rows_and_values(tmp_path, pyspark_test_environment):
    from pyspark.sql import SparkSession

    layouts = {
        "pipe": (
            '0|ALGERIA|1.50|1996-01-02\n1|"A|B, C"|2.25|1997-03-04\n',
            {"csv_delimiter": "|", "csv_has_header": False},
        ),
        "comma_with_header": (
            'n_nationkey,n_name,n_rate,n_since\n0,ALGERIA,1.50,1996-01-02\n1,"A|B, C",2.25,1997-03-04\n',
            {"csv_delimiter": ",", "csv_has_header": True},
        ),
        "tab": (
            "0\tALGERIA\t1.50\t1996-01-02\n1\tA|B, C\t2.25\t1997-03-04\n",
            {"csv_delimiter": "\t", "csv_has_header": False},
        ),
    }
    spark = (
        SparkSession.builder.master("local[1]")
        .appName("benchbox-external-csv")
        .config("spark.sql.warehouse.dir", str(tmp_path / "warehouse"))
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    try:
        adapter = SparkExternalRegistrar(spark, tmp_path / "staging")
        for name, (content, dialect) in layouts.items():
            source = tmp_path / name
            source.mkdir()
            (source / "nation.csv").write_text(content, encoding="utf-8")

            stats, _, _ = adapter.create_external_tables(_benchmark(source / "nation.csv", **dialect), None, source)

            table = spark.table(f"{DATABASE}.nation")
            assert table.columns == ["n_nationkey", "n_name", "n_rate", "n_since"], name
            assert [tuple(row) for row in table.orderBy("n_nationkey").collect()] == ROWS, name
            assert stats == {"nation": 2}, name

        source = tmp_path / "empty_fields"
        source.mkdir()
        (source / "nation.csv").write_text("0,,,\n", encoding="utf-8")
        benchmark = _benchmark(source / "nation.csv", csv_delimiter=",", csv_has_header=False, csv_null_marker="")

        adapter.create_external_tables(benchmark, None, source)

        assert [tuple(row) for row in spark.table(f"{DATABASE}.nation").collect()] == [(0, None, None, None)]

        source = tmp_path / "single_quoted"
        source.mkdir()
        rows = "1,'A|B, C',2.25,1997-03-04\n0,ALGERIA,1.50,1996-01-02\n"
        (source / "nation.csv").write_text(rows, encoding="utf-8")
        metadata = {"csv_delimiter": ",", "csv_has_header": False, "csv_quote": "'"}
        entry = ConvertedFileEntry(path="nation.csv", size_bytes=len(rows), row_count=2, metadata=metadata)
        write_manifest(
            ManifestV2(benchmark="tpch", scale_factor=0.01, tables={"nation": TableFormats({"csv": [entry]})}),
            source / "_datagen_manifest.json",
        )

        adapter.create_external_tables(_benchmark(source / "nation.csv"), None, source)

        table = spark.table(f"{DATABASE}.nation")
        assert [tuple(row) for row in table.orderBy("n_nationkey").collect()] == ROWS

        good = "0|ALGERIA|1.50|1996-01-02\n"
        bad_rows = {
            "bad_number": "1|BRAZIL|abc|1997-03-04\n",
            "extra_field": "1|BRAZIL|2.25|1997-03-04|zzz\n",
            "missing_field": "1|BRAZIL|2.25\n",
        }
        for name, bad_row in bad_rows.items():
            source = tmp_path / name
            source.mkdir()
            (source / "nation.csv").write_text(good + bad_row, encoding="utf-8")
            benchmark = _benchmark(source / "nation.csv", csv_delimiter="|", csv_has_header=False)

            with pytest.raises(RuntimeError, match="row count failed for 'nation'"):
                adapter.create_external_tables(benchmark, None, source)
    finally:
        spark.sql(f"DROP DATABASE IF EXISTS {DATABASE} CASCADE")
        spark.stop()


def test_external_csv_with_a_trailing_delimiter_in_any_file_is_refused_before_upload(tmp_path):
    source = tmp_path / "source"
    (source / "nation").mkdir(parents=True)
    (source / "nation" / "part-0.csv").write_text("0|ALGERIA|1.50|1996-01-02\n", encoding="utf-8")
    (source / "nation" / "part-1.csv").write_text("1|BRAZIL|2.25|1997-03-04|\n", encoding="utf-8")
    adapter = SparkExternalRegistrar(None, tmp_path / "staging")
    adapter.create_schema = lambda benchmark, connection: None

    with pytest.raises(ConfigurationError, match="'nation'.*trailing delimiter.*Nothing was uploaded"):
        adapter.create_external_tables(
            _benchmark(source / "nation", csv_delimiter="|", csv_has_header=False), None, source
        )

    assert not (tmp_path / "staging").exists()


@pytest.mark.parametrize(
    "second_part",
    [{"csv_delimiter": "|", "csv_null_marker": "NULL"}, {"csv_delimiter": ",", "csv_null_marker": ""}],
    ids=["null-marker", "delimiter"],
)
def test_external_csv_parts_that_declare_different_settings_are_refused_before_upload(tmp_path, second_part):
    source = tmp_path / "source"
    source.mkdir()
    declared = [{"csv_delimiter": "|", "csv_null_marker": ""}, second_part]
    entries = []
    for index, metadata in enumerate(declared):
        part = source / f"nation_{index}.csv"
        row = f"{index}|ALGERIA|1.50|1996-01-02\n".replace("|", metadata["csv_delimiter"])
        part.write_text(row, encoding="utf-8")
        entries.append(
            ConvertedFileEntry(
                path=part.name,
                size_bytes=part.stat().st_size,
                row_count=1,
                metadata={**metadata, "csv_has_header": False},
            )
        )
    write_manifest(
        ManifestV2(benchmark="tpch", scale_factor=0.01, tables={"nation": TableFormats({"csv": entries})}),
        source / "_datagen_manifest.json",
    )
    benchmark = _benchmark([source / entry.path for entry in entries])
    adapter = SparkExternalRegistrar(None, tmp_path / "staging")
    adapter.create_schema = lambda benchmark, connection: None

    with pytest.raises(ConfigurationError, match="'nation'.*differ.*Nothing was uploaded"):
        adapter.create_external_tables(benchmark, None, source)

    assert not (tmp_path / "staging").exists()


def test_external_csv_without_a_known_header_setting_is_refused_before_upload(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "nation.csv").write_text("0,ALGERIA,1.50,1996-01-02\n", encoding="utf-8")
    adapter = SparkExternalRegistrar(None, tmp_path / "staging")
    adapter.create_schema = lambda benchmark, connection: None

    with pytest.raises(ConfigurationError, match="Nothing was uploaded"):
        adapter.create_external_tables(_benchmark(source / "nation.csv"), None, source)

    assert not (tmp_path / "staging").exists()
