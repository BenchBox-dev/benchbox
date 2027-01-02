from types import SimpleNamespace

import pytest

from benchbox.core.manifest import (
    FileEntry,
    ManifestV2,
    TableFormats,
    get_preferred_format as get_manifest_preferred_format,
)
from benchbox.core.runner.runner import _resolve_lifecycle_table_format
from benchbox.platforms.base.format_capabilities import (
    PLATFORM_FORMAT_PREFERENCES,
    get_preferred_format,
    get_supported_formats,
    normalize_platform_key,
)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestNormalizePlatformKey:
    def test_direct_match(self):

        assert normalize_platform_key("duckdb") == "duckdb"
        assert normalize_platform_key("datafusion") == "datafusion"
        assert normalize_platform_key("emr-serverless") == "emr-serverless"

    def test_case_insensitive(self):

        assert normalize_platform_key("DuckDB") == "duckdb"
        assert normalize_platform_key("Snowflake") == "snowflake"
        assert normalize_platform_key("BigQuery") == "bigquery"
        assert normalize_platform_key("Redshift") == "redshift"
        assert normalize_platform_key("Trino") == "trino"
        assert normalize_platform_key("Presto") == "presto"
        assert normalize_platform_key("Spark") == "spark"
        assert normalize_platform_key("LakeSail") == "lakesail"

    def test_clickhouse_display_names(self):

        assert normalize_platform_key("ClickHouse Cloud") == "clickhouse-cloud"
        assert normalize_platform_key("ClickHouse (Cloud)") == "clickhouse-cloud"
        assert normalize_platform_key("ClickHouse (Local)") == "clickhouse"

    def test_fabric_display_names(self):

        assert normalize_platform_key("Fabric Lakehouse") == "fabric-lakehouse"
        assert normalize_platform_key("Fabric Warehouse") == "fabric_dw"

    def test_class_name_normalization(self):

        assert normalize_platform_key("EMRServerlessAdapter") == "emr-serverless"
        assert normalize_platform_key("DataprocAdapter") == "dataproc"
        assert normalize_platform_key("DataprocServerlessAdapter") == "dataproc-serverless"
        assert normalize_platform_key("SynapseSparkAdapter") == "synapse-spark"
        assert normalize_platform_key("FabricSparkAdapter") == "fabric-spark"
        assert normalize_platform_key("FabricLakehouseAdapter") == "fabric-lakehouse"
        assert normalize_platform_key("AthenaSparkAdapter") == "athena-spark"

    def test_unknown_platform(self):

        assert normalize_platform_key("SomeNewPlatform") == "somenewplatform"

    def test_normalization_used_by_get_supported_formats(self):

        formats = get_supported_formats("ClickHouse Cloud")
        assert "parquet" in formats
        assert "iceberg" not in formats

    def test_pg_duckdb_spelling_variance(self):

        assert normalize_platform_key("pg-duckdb") == "pg_duckdb"
        assert normalize_platform_key("pg_duckdb") == "pg_duckdb"
        assert normalize_platform_key("fabric-dw") == "fabric_dw"
        assert get_supported_formats("pg-duckdb") == get_supported_formats("pg_duckdb")

    def test_no_folded_key_collisions(self):

        folded = [key.replace("-", "_") for key in PLATFORM_FORMAT_PREFERENCES]
        assert len(set(folded)) == len(folded)


class TestOpenFormatSupport:
    @pytest.mark.parametrize(
        ("platform", "formats"),
        [
            ("databricks", {"delta"}),
            ("fabric-spark", {"delta", "iceberg"}),
            ("synapse-spark", {"delta", "iceberg"}),
            ("spark", {"delta", "iceberg", "hudi"}),
            ("emr-serverless", {"delta", "iceberg", "hudi"}),
            ("dataproc", {"delta", "iceberg", "hudi"}),
            ("dataproc-serverless", {"delta", "iceberg", "hudi"}),
            ("quanton", {"delta", "hudi"}),
            ("trino", {"delta", "iceberg"}),
            ("presto", {"delta", "iceberg"}),
            ("datafusion", {"delta", "iceberg"}),
            ("lakesail", set()),
            ("snowflake", set()),
            ("clickhouse", set()),
            ("redshift", set()),
            ("bigquery", set()),
            ("fabric-lakehouse", set()),
        ],
    )
    def test_native_open_formats(self, platform, formats):
        assert {"delta", "iceberg", "hudi"}.intersection(get_supported_formats(platform)) == formats

    @pytest.mark.parametrize("platform", ["duckdb", "datafusion", "postgresql", "pg_duckdb", "trino", "fabric_dw"])
    def test_parquet_is_supported(self, platform):
        assert "parquet" in get_supported_formats(platform)


class TestPlatformFormatPreferences:
    def test_trino_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["trino"]
        assert prefs.index("iceberg") < prefs.index("delta")
        assert prefs.index("delta") < prefs.index("parquet")

    def test_presto_preferences(self):

        assert PLATFORM_FORMAT_PREFERENCES["presto"] == PLATFORM_FORMAT_PREFERENCES["trino"]

    def test_spark_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["spark"]
        assert prefs[0] == "delta"
        assert "hudi" in prefs
        assert "iceberg" in prefs

    def test_emr_serverless_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["emr-serverless"]
        assert "delta" in prefs
        assert "iceberg" in prefs
        assert "hudi" in prefs

    def test_synapse_spark_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["synapse-spark"]
        assert prefs[0] == "delta"
        assert "iceberg" in prefs
        assert "parquet" in prefs

    def test_athena_spark_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["athena-spark"]
        assert prefs[0] == "delta"
        assert "iceberg" in prefs
        assert "parquet" in prefs

    def test_fabric_lakehouse_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["fabric-lakehouse"]
        assert prefs[0] == "parquet"
        assert "delta" not in prefs

    def test_fabric_warehouse_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["fabric_dw"]
        assert prefs[0] == "parquet"
        assert "delta" not in prefs
        assert "iceberg" not in prefs

    def test_quanton_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["quanton"]
        assert "hudi" in prefs
        assert "delta" in prefs

    def test_lakesail_preferences(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["lakesail"]
        assert prefs[0] == "parquet"
        assert "delta" not in prefs
        assert "iceberg" not in prefs
        assert "hudi" not in prefs

    def test_snowflake_native_preferences_exclude_delta_or_iceberg(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["snowflake"]
        assert "parquet" in prefs
        assert "delta" not in prefs
        assert "iceberg" not in prefs

    def test_bigquery_native_preferences_exclude_delta(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["bigquery"]
        assert prefs[0] == "parquet"
        assert prefs.index("tbl") < prefs.index("csv")
        assert "parquet" in prefs
        assert "delta" not in prefs

    def test_redshift_native_preferences_exclude_delta(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["redshift"]
        assert prefs.index("tbl") < prefs.index("parquet")
        assert "parquet" in prefs
        assert "delta" not in prefs

    def test_clickhouse_native_preferences_exclude_delta_or_iceberg(self):

        prefs = PLATFORM_FORMAT_PREFERENCES["clickhouse"]
        assert "parquet" in prefs
        assert "delta" not in prefs
        assert "iceberg" not in prefs


class TestGetSupportedFormats:
    def test_duckdb_supported_formats(self):

        formats = get_supported_formats("duckdb")
        assert "parquet" in formats
        assert "delta" in formats
        assert "tbl" in formats

        assert formats.index("tbl") < formats.index("parquet")

    def test_pg_duckdb_supported_formats(self):

        formats = get_supported_formats("pg_duckdb")
        assert formats == ["tbl", "parquet", "csv"]
        assert "delta" not in formats
        assert "iceberg" not in formats

    def test_datafusion_supported_formats(self):

        formats = get_supported_formats("datafusion")
        assert "parquet" in formats
        assert "delta" in formats
        assert "iceberg" in formats
        assert "tbl" in formats

    def test_databricks_supported_formats(self):

        formats = get_supported_formats("databricks")
        assert "delta" in formats
        assert "parquet" in formats

        assert formats.index("delta") < formats.index("parquet")

    def test_trino_supported_formats(self):

        formats = get_supported_formats("trino")
        assert "iceberg" in formats
        assert "delta" in formats
        assert "parquet" in formats

    def test_spark_supported_formats(self):

        formats = get_supported_formats("spark")
        assert "delta" in formats
        assert "iceberg" in formats
        assert "hudi" in formats
        assert "parquet" in formats

    def test_quanton_supported_formats(self):

        assert set(get_supported_formats("quanton")) == {"hudi", "delta"}

    @pytest.mark.parametrize(
        ("platform_name", "table_format"),
        [("DataFusion", "vortex"), *[("Quanton", name) for name in ("parquet", "tbl", "csv", "iceberg")]],
    )
    def test_run_refuses_a_format_the_loader_cannot_read(self, platform_name, table_format):
        with pytest.raises(RuntimeError, match=f"does not support table format '{table_format}'"):
            _resolve_lifecycle_table_format(
                SimpleNamespace(platform_name=platform_name), {"table_format": table_format}, "native"
            )

    def test_cedardb_run_accepts_parquet(self):
        adapter = SimpleNamespace(platform_name="CedarDB")
        assert _resolve_lifecycle_table_format(adapter, {"table_format": "parquet"}, "native") == "parquet"

    def test_snowflake_supported_formats(self):

        formats = get_supported_formats("snowflake")
        assert "parquet" in formats
        assert "delta" not in formats
        assert "iceberg" not in formats

    def test_snowflake_external_supported_formats(self):

        formats = get_supported_formats(
            "snowflake",
            table_mode="external",
            platform_config={
                "staging_root": "s3://bucket/prefix",
                "iceberg_external_volume": "BENCHBOX_VOL",
            },
        )
        assert formats[:3] == ["iceberg", "delta", "parquet"]

    def test_bigquery_external_supported_formats(self):

        formats = get_supported_formats(
            "bigquery",
            table_mode="external",
            platform_config={
                "staging_root": "gs://bucket/prefix",
                "biglake_connection": "project.us.conn",
            },
        )
        assert formats[:3] == ["delta", "iceberg", "parquet"]

    def test_bigquery_external_iceberg_requires_biglake_connection(self):

        formats = get_supported_formats(
            "bigquery",
            table_mode="external",
            platform_config={"staging_root": "gs://bucket/prefix"},
        )
        assert "iceberg" not in formats
        assert "delta" not in formats

    def test_redshift_external_supported_formats(self):

        formats = get_supported_formats(
            "redshift",
            table_mode="external",
            platform_config={
                "staging_root": "s3://bucket/prefix",
                "iam_role": "arn:aws:iam::123456789012:role/benchbox",
            },
        )
        assert formats[:3] == ["delta", "iceberg", "parquet"]

    def test_redshift_external_iceberg_requires_iam_role(self):

        config = {"staging_root": "s3://bucket/prefix", "external_table_action": "create"}
        formats = get_supported_formats("redshift", table_mode="external", platform_config=config)
        assert "iceberg" not in formats
        assert "delta" not in formats

    def test_redshift_attach_needs_no_staging_settings(self):
        formats = get_supported_formats("redshift", table_mode="external", platform_config={})
        assert formats[:3] == ["delta", "iceberg", "parquet"]

    def test_clickhouse_cloud_external_supported_formats(self):

        formats = get_supported_formats(
            "ClickHouse Cloud",
            table_mode="external",
            platform_config={"s3_staging_url": "s3://bucket/prefix/"},
        )
        assert formats[:2] == ["iceberg", "parquet"]
        assert "iceberg" not in get_supported_formats("ClickHouse (Local)", table_mode="external")

    def test_bigquery_external_without_biglake_connection_falls_back_to_parquet(self):

        formats = get_supported_formats(
            "bigquery",
            table_mode="external",
            platform_config={"staging_root": "gs://bucket/prefix"},
        )
        assert formats == ["parquet", "tbl", "csv"]

    def test_snowflake_external_without_iceberg_volume_falls_back_to_delta_then_parquet(self):

        formats = get_supported_formats(
            "snowflake",
            table_mode="external",
            platform_config={"staging_root": "s3://bucket/prefix"},
        )
        assert formats[:2] == ["delta", "parquet"]

    def test_athena_native_supported_formats_stay_text_only(self):

        assert get_supported_formats("Athena") == ["tbl", "csv"]

    def test_athena_external_supported_formats_require_parquet(self):

        assert get_supported_formats("Athena", table_mode="external") == ["parquet"]

    def test_unknown_platform(self):

        formats = get_supported_formats("unknown_platform")
        assert formats == []


class TestGetPreferredFormat:
    def test_duckdb_preferred_format(self):

        preferred = get_preferred_format("duckdb")
        assert preferred == "tbl"

    def test_duckdb_with_available_formats(self):

        preferred = get_preferred_format("duckdb", ["tbl", "csv"])
        assert preferred == "tbl"

        preferred = get_preferred_format("duckdb", ["tbl", "parquet"])
        assert preferred == "tbl"

    def test_pg_duckdb_preferred_format(self):

        assert get_preferred_format("pg_duckdb") == "tbl"
        assert get_preferred_format("pg_duckdb", ["parquet", "tbl"]) == "tbl"

    def test_databricks_preferred_format(self):

        preferred = get_preferred_format("databricks")
        assert preferred == "delta"

    def test_athena_native_preferred_format_avoids_parquet(self):

        preferred = get_preferred_format("Athena", ["parquet", "tbl"])
        assert preferred == "tbl"

    def test_athena_external_preferred_format_requires_parquet(self):

        preferred = get_preferred_format("Athena", ["tbl", "parquet"], table_mode="external")
        assert preferred == "parquet"

    def test_snowflake_external_preferred_format(self):

        preferred = get_preferred_format(
            "snowflake",
            table_mode="external",
            platform_config={
                "staging_root": "s3://bucket/prefix",
                "iceberg_external_volume": "BENCHBOX_VOL",
            },
        )
        assert preferred == "iceberg"

    def test_trino_preferred_format(self):

        preferred = get_preferred_format("trino")
        assert preferred == "iceberg"

    def test_fallback_to_tbl(self):

        preferred = get_preferred_format("duckdb", [])
        assert preferred == "tbl"

    def test_fallback_to_first_available(self):

        preferred = get_preferred_format("unknown_platform", ["custom_format"])
        assert preferred == "custom_format"


class TestHardchargerFormats:
    @pytest.mark.parametrize(argnames="table_mode", argvalues=["native", "external"])
    def test_table_formats_are_accepted_in_both_table_modes(self, table_mode):
        assert get_supported_formats("hardcharger", table_mode=table_mode) == [
            "tbl",
            "parquet",
            "csv",
            "ducklake",
            "delta",
            "iceberg",
        ]


@pytest.mark.parametrize(
    "platform",
    [
        "Firebolt (Core)",
        "Firebolt (Cloud)",
        "firebolt",
        "Azure Synapse",
        "Databend",
        "influxdb",
        "InfluxDB (Core)",
        "InfluxDB (Cloud)",
    ],
)
def test_delimited_only_platforms_do_not_claim_parquet_for_native_loads(platform):
    assert get_supported_formats(platform) == ["tbl", "csv"]
    assert get_preferred_format(platform, ["parquet", "tbl"]) == "tbl"


def test_questdb_needs_delimited_files_only_when_it_loads_line_by_line():
    assert get_supported_formats("questdb", platform_config={"loading_method": "ilp"}) == ["tbl", "csv"]
    assert "parquet" not in get_supported_formats("QuestDB", platform_config={"loading_method": "ilp"})
    assert get_supported_formats("questdb", platform_config={"loading_method": "rest"}) == ["tbl", "parquet", "csv"]


@pytest.mark.parametrize(
    "name, key",
    [
        ("Apache Doris", "doris"),
        ("doris", "doris"),
        ("StarRocks", "starrocks"),
        ("SingleStore", "singlestore"),
        ("QuestDB", "questdb"),
        ("GizmoSQL", "gizmosql"),
        ("MotherDuck", "motherduck"),
        ("TimescaleDB", "timescaledb"),
        ("paradedb", "paradedb"),
        ("citus", "citus"),
        ("Dask", "dask"),
        ("dask-df", "dask"),
        ("datafusion-df", "datafusion"),
        ("polars-df", "polars"),
        ("pandas-df", "pandas"),
        ("PySpark-df", "pyspark"),
    ],
)
def test_display_and_dataframe_names_resolve_to_their_platform_key(name, key):
    assert normalize_platform_key(name) == key


@pytest.mark.parametrize(
    "platform", ["Apache Doris", "starrocks", "SingleStore", "QuestDB", "GizmoSQL", "TimescaleDB", "citus", "dask-df"]
)
def test_proven_platforms_prefer_delimited_files_and_accept_parquet(platform):
    assert get_supported_formats(platform) == ["tbl", "parquet", "csv"]
    assert get_preferred_format(platform, ["parquet", "tbl"]) == "tbl"


def test_motherduck_takes_only_parquet():
    assert get_supported_formats("MotherDuck") == ["parquet"]


@pytest.mark.parametrize("platform", ["cudf-df", "polars-df", "Pandas"])
def test_platforms_without_proof_claim_no_table_format(platform):
    assert get_supported_formats(platform) == []


def test_synapse_external_mode_selects_parquet():
    assert get_supported_formats("Azure Synapse", table_mode="external") == ["parquet"]
    assert get_preferred_format("Azure Synapse", ["tbl", "parquet"], table_mode="external") == "parquet"


@pytest.mark.parametrize("table_mode", ["native", "external"])
def test_duckdb_iceberg_never_wins_a_default_choice(table_mode):
    manifest = ManifestV2(
        version=2,
        tables={
            "lineitem": TableFormats(
                formats={
                    "iceberg": [FileEntry(path="lineitem", size_bytes=1, row_count=1)],
                    "parquet": [FileEntry(path="lineitem.parquet", size_bytes=1, row_count=1)],
                }
            ),
            "orders": TableFormats(formats={"iceberg": [FileEntry(path="orders", size_bytes=1, row_count=1)]}),
        },
        format_preference=["iceberg", "parquet"],
    )

    def select(table_name):
        return get_manifest_preferred_format(
            manifest,
            table_name,
            "DuckDB",
            table_mode=table_mode,
            prefer_platform_defaults=table_mode == "native",
        )

    assert select("lineitem") == "parquet"
    assert select("orders") == "iceberg"


@pytest.mark.parametrize("table_mode", ["native", "external"])
def test_duckdb_accepts_requested_iceberg(table_mode):
    requested = {"requested_table_format": "iceberg"}
    assert "iceberg" in get_supported_formats("DuckDB", table_mode=table_mode, platform_config=requested)
    assert "iceberg" not in get_supported_formats("DuckDB", table_mode=table_mode)
