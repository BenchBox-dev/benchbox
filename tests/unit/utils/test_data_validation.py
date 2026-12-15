# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.

from datetime import datetime, timezone, tzinfo
from pathlib import Path

import pytest

import benchbox.utils.data_validation as data_validation
from benchbox.utils.data_validation import (
    BenchmarkDataValidator,
    DataValidationResult,
    TableExpectation,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

NOW = datetime(2026, 1, 15, 12, 0, 0)


@pytest.fixture(autouse=True)
def _validation_wallclock(monkeypatch: pytest.MonkeyPatch) -> None:

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return NOW if tz is None else NOW.replace(tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(data_validation, "datetime", FixedDatetime)


class TestDataValidationResult:
    def test_fields_are_stored(self):
        now = NOW
        result = DataValidationResult(
            valid=True,
            tables_validated={"orders": True, "lineitem": True},
            missing_tables=[],
            row_count_mismatches={},
            file_size_info={"orders.tbl": 1024},
            validation_timestamp=now,
            issues=[],
        )
        assert result.valid is True
        assert result.tables_validated == {"orders": True, "lineitem": True}
        assert result.missing_tables == []
        assert result.row_count_mismatches == {}
        assert result.file_size_info == {"orders.tbl": 1024}
        assert result.validation_timestamp is now
        assert result.issues == []

    def test_invalid_result_with_issues(self):
        result = DataValidationResult(
            valid=False,
            tables_validated={"orders": False},
            missing_tables=["lineitem"],
            row_count_mismatches={"orders": (1500000, 999)},
            file_size_info={},
            validation_timestamp=NOW,
            issues=["Missing data files for table lineitem"],
        )
        assert result.valid is False
        assert "lineitem" in result.missing_tables
        assert result.row_count_mismatches["orders"] == (1500000, 999)
        assert len(result.issues) == 1


class TestTableExpectation:
    def test_required_fields(self):
        texp = TableExpectation(name="customer", expected_rows=150000, expected_files=["customer.tbl"])
        assert texp.name == "customer"
        assert texp.expected_rows == 150000
        assert texp.expected_files == ["customer.tbl"]

    def test_default_optional_fields(self):
        texp = TableExpectation(name="t", expected_rows=0, expected_files=[])
        assert texp.min_file_size == 0
        assert texp.allow_zero_rows is False

    def test_allow_zero_rows_flag(self):
        texp = TableExpectation(name="empty_table", expected_rows=0, expected_files=[], allow_zero_rows=True)
        assert texp.allow_zero_rows is True


class TestValidatorInit:
    def test_tpch_benchmark_loads_expectations(self):
        v = BenchmarkDataValidator("tpch", scale_factor=1.0)
        assert v.benchmark_name == "tpch"
        assert v.scale_factor == 1.0
        assert "lineitem" in v.table_expectations
        assert "customer" in v.table_expectations

    def test_tpcds_benchmark_loads_expectations(self):
        v = BenchmarkDataValidator("tpcds", scale_factor=1.0)
        assert "catalog_sales" in v.table_expectations
        assert "store_sales" in v.table_expectations

    def test_case_insensitive_benchmark_name(self):
        v = BenchmarkDataValidator("TPCH", scale_factor=1.0)
        assert v.benchmark_name == "tpch"
        assert len(v.table_expectations) == 8

    def test_unknown_benchmark_has_empty_expectations(self):
        v = BenchmarkDataValidator("custom_bench", scale_factor=1.0)
        assert v.table_expectations == {}


class TestTableExpectationsConstants:
    def test_tpch_expectations_non_empty(self):
        exps = BenchmarkDataValidator.TPCH_TABLE_EXPECTATIONS
        assert len(exps) == 8
        for name, texp in exps.items():
            assert isinstance(texp, TableExpectation)
            assert texp.name == name
            assert texp.expected_rows > 0
            assert len(texp.expected_files) >= 1

    def test_tpcds_expectations_non_empty(self):
        exps = BenchmarkDataValidator.TPCDS_TABLE_EXPECTATIONS
        assert len(exps) == 24
        for name, texp in exps.items():
            assert isinstance(texp, TableExpectation)
            assert texp.name == name
            assert len(texp.expected_files) >= 1

    def test_tpch_nation_has_25_rows_at_sf1(self):
        assert BenchmarkDataValidator.TPCH_TABLE_EXPECTATIONS["nation"].expected_rows == 25

    def test_tpch_region_has_5_rows_at_sf1(self):
        assert BenchmarkDataValidator.TPCH_TABLE_EXPECTATIONS["region"].expected_rows == 5


class TestTpcdsScaleExpectations:
    @pytest.mark.parametrize(
        ("scale", "table", "rows"),
        [
            (10.0, "store", 102),
            (10.0, "promotion", 500),
            (10.0, "item", 102_000),
            (10.0, "customer_address", 250_000),
            (10.0, "reason", 75),
            (10.0, "web_site", 42),
            (100.0, "web_site", 24),
            (100.0, "customer", 2_000_000),
            (1.0, "reason", 75),
        ],
    )
    def test_spec_scales_use_generated_row_counts(self, scale, table, rows):
        assert BenchmarkDataValidator("tpcds", scale_factor=scale).table_expectations[table].expected_rows == rows

    def test_other_scales_check_only_linear_tables(self):
        expectations = BenchmarkDataValidator("tpcds", scale_factor=1000.0).table_expectations

        assert expectations["store_sales"].expected_rows == 2_880_404 * 1000
        assert expectations["customer"].expected_rows == 0
        assert expectations["store"].expected_rows == 0

    @pytest.mark.parametrize("scale", [1.0, 10.0, 100.0])
    def test_agrees_with_post_load_row_count_strategy(self, scale):
        from benchbox.platforms.base.validation import TPCDSRowCountStrategy

        strategy = TPCDSRowCountStrategy(scale_factor=scale)
        for table, expectation in BenchmarkDataValidator("tpcds", scale_factor=scale).table_expectations.items():
            expected = strategy.get_expected_range(table)
            assert expected is not None, table
            low, high = expected
            assert low <= expectation.expected_rows <= high, table


class TestScaleAdjustedExpectations:
    def test_sf001_scales_variable_tables(self):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        assert v.table_expectations["lineitem"].expected_rows == int(6001215 * 0.01)
        assert v.table_expectations["customer"].expected_rows == 1500

    def test_sf001_fixed_tables_unchanged(self):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        assert v.table_expectations["nation"].expected_rows == 25
        assert v.table_expectations["region"].expected_rows == 5

    def test_sf10_scales_up(self):
        v = BenchmarkDataValidator("tpch", scale_factor=10.0)
        assert v.table_expectations["customer"].expected_rows == 1500000
        assert v.table_expectations["nation"].expected_rows == 25

    @pytest.mark.parametrize(
        ("scale", "generated"),
        [
            (
                0.01,
                {
                    "call_center": 1,
                    "catalog_page": 11718,
                    "customer": 1000,
                    "customer_address": 500,
                    "customer_demographics": 19208,
                    "date_dim": 73049,
                    "household_demographics": 7200,
                    "income_band": 20,
                    "inventory": 23490,
                    "item": 180,
                    "promotion": 3,
                    "reason": 1,
                    "ship_mode": 20,
                    "store": 1,
                    "time_dim": 86400,
                    "warehouse": 1,
                    "web_page": 1,
                    "web_site": 1,
                },
            ),
            (
                0.05,
                {"customer_demographics": 96040, "inventory": 117450, "item": 900, "reason": 3, "web_page": 3},
            ),
            (
                0.1,
                {
                    "call_center": 1,
                    "catalog_page": 11718,
                    "customer": 10000,
                    "customer_address": 5000,
                    "customer_demographics": 192080,
                    "date_dim": 73049,
                    "household_demographics": 7200,
                    "income_band": 20,
                    "inventory": 234900,
                    "item": 1800,
                    "promotion": 30,
                    "reason": 7,
                    "ship_mode": 20,
                    "store": 1,
                    "time_dim": 86400,
                    "warehouse": 1,
                    "web_page": 6,
                    "web_site": 3,
                },
            ),
            (0.25, {"inventory": 587250, "reason": 18, "store": 3, "web_site": 7, "warehouse": 1}),
            (0.5, {"call_center": 3, "inventory": 2349000, "reason": 37, "store": 6, "warehouse": 2, "web_site": 15}),
        ],
    )
    def test_tpcds_below_sf1_expects_what_dsdgen_writes(self, scale, generated):
        expectations = BenchmarkDataValidator("tpcds", scale_factor=scale).table_expectations
        assert {table: expectations[table].expected_rows for table in generated} == generated

    def test_tpcds_below_sf1_scales_fact_tables_linearly(self):
        expectations = BenchmarkDataValidator("tpcds", scale_factor=0.5).table_expectations
        assert expectations["catalog_sales"].expected_rows == int(1441548 * 0.5)

    def test_tpcds_fixed_tables_at_official_scale(self):
        v = BenchmarkDataValidator("tpcds", scale_factor=1.0)
        assert v.table_expectations["call_center"].expected_rows == 6
        assert v.table_expectations["ship_mode"].expected_rows == 20
        assert v.table_expectations["warehouse"].expected_rows == 5
        assert v.table_expectations["time_dim"].expected_rows == 86400


class TestValidateDataDirectory:
    def test_nonexistent_directory_returns_invalid(self, tmp_path):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        result = v.validate_data_directory(tmp_path / "does_not_exist")
        assert result.valid is False
        assert any("does not exist" in issue for issue in result.issues)

    def test_empty_directory_reports_missing_tables(self, tmp_path):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        result = v.validate_data_directory(tmp_path)
        assert result.valid is False
        assert len(result.missing_tables) == 8
        assert "lineitem" in result.missing_tables
        assert "customer" in result.missing_tables

    def test_unknown_benchmark_empty_dir_reports_no_data(self, tmp_path):
        v = BenchmarkDataValidator("custom", scale_factor=1.0)
        result = v.validate_data_directory(tmp_path)
        assert result.valid is False
        assert any("No data files" in issue for issue in result.issues)

    def test_unknown_benchmark_with_files_is_valid(self, tmp_path):
        (tmp_path / "data.csv").write_text("a,b,c\n1,2,3\n")
        v = BenchmarkDataValidator("custom", scale_factor=1.0)
        result = v.validate_data_directory(tmp_path)
        assert result.valid is True
        assert "data.csv" in result.file_size_info
        assert result.file_size_info["data.csv"] > 0

    def test_unknown_benchmark_empty_file_flagged(self, tmp_path):
        (tmp_path / "empty.csv").write_text("")
        v = BenchmarkDataValidator("custom", scale_factor=1.0)
        result = v.validate_data_directory(tmp_path)
        assert any("Empty data file" in issue for issue in result.issues)


class TestTableExistenceValidation:
    def test_present_table_file_is_validated(self, tmp_path):
        lines = "\n".join([f"row{i}" for i in range(1500)]) + "\n"
        (tmp_path / "customer.tbl").write_text(lines)
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        result = v.validate_data_directory(tmp_path)
        assert "customer" not in result.missing_tables

    def test_missing_table_reported(self, tmp_path):
        (tmp_path / "customer.tbl").write_text("row\n")
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        result = v.validate_data_directory(tmp_path)
        assert "lineitem" in result.missing_tables

    def test_compressed_gz_variant_resolved(self, tmp_path):
        import gzip

        data = b"row1\nrow2\nrow3\n"
        with gzip.open(tmp_path / "customer.tbl.gz", "wb") as f:
            f.write(data)
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        result = v.validate_data_directory(tmp_path)
        assert "customer" not in result.missing_tables


class TestRowCountValidation:
    def test_unmeasured_compressed_numbered_shard_pushes_count_over_limit(self, tmp_path):
        import gzip

        validator = BenchmarkDataValidator("tpch")
        validator.table_expectations = {"lineitem": TableExpectation("lineitem", 100, ["lineitem.tbl"])}
        first = tmp_path / "lineitem.tbl.1"
        first.write_bytes(b"1|\n" * 105)
        second = tmp_path / "lineitem.tbl.2.gz"
        second.write_bytes(gzip.compress(b"2|\n"))
        entries = [
            {"path": first.name, "size_bytes": first.stat().st_size, "row_count": 105},
            {"path": second.name, "size_bytes": second.stat().st_size},
        ]
        result = validator._validate_with_manifest(tmp_path, {"tables": {"lineitem": entries}})
        assert not result.valid
        assert result.row_count_mismatches == {"lineitem": (100, 106)}

    @pytest.mark.parametrize(("table", "scale", "expected"), [("store_sales", 1, 2880404), ("call_center", 2, 0)])
    def test_measured_zero_in_compressed_scan_fails_required_table(self, tmp_path, table, scale, expected):
        import gzip

        (tmp_path / f"{table}.dat.gz").write_bytes(gzip.compress(b""))
        validator = BenchmarkDataValidator("tpcds", scale_factor=scale)
        validator.table_expectations = {table: validator.table_expectations[table]}

        result = validator.validate_data_directory(tmp_path)

        assert not result.valid
        assert result.row_count_mismatches == {table: (expected, 0)}
        assert not (tmp_path / "_datagen_manifest.json").exists()

    def test_zero_inventory_is_allowed_when_subscale_has_no_products(self, tmp_path):
        (tmp_path / "inventory.dat").touch()
        validator = BenchmarkDataValidator("tpcds", scale_factor=0.00001)
        validator.table_expectations = {"inventory": validator.table_expectations["inventory"]}

        result = validator.validate_data_directory(tmp_path)

        assert result.valid
        assert result.row_count_mismatches == {}

    @pytest.mark.parametrize(
        ("entry_counts", "source", "actual_counts", "expected", "mismatch"),
        [
            ([{"row_count": 0}], None, [0], 1, 0),
            ([{"row_count": 0}], "measured", [0], 0, 0),
            ([{"row_count": 0}], "estimated", [1], 1, None),
            ([{"row_count": 0, "metadata": {"row_counts_source": "unknown"}}], None, [None], 1, "incomplete"),
            ([{}], None, [None], 1, "incomplete"),
            ([{"row_count": None}], None, [None], 1, "incomplete"),
            ([{"row_count": 0}, {}], None, [0, 0], 1, 0),
            ([{"row_count": 0}, {}], None, [0, 1], 1, None),
            ([{"row_count": 106}, {}], None, [106, None], 100, 106),
            ([{}, {"row_count": 106}], None, [None, 106], 100, 106),
            ([{"row_count": 105}, {}], None, [105, 1], 100, 106),
            ([{"row_count": 100}, {}], None, [100, None], 100, "incomplete"),
            ([{}, {"row_count": 100}], None, [None, 100], 100, "incomplete"),
            ([{"row_count": 90}, {}], None, [90, None], 100, "incomplete"),
            ([{"row_count": 90}, {}], None, [90, 0], 100, 90),
        ],
    )
    def test_manifest_validates_counts_from_available_evidence(
        self, tmp_path, entry_counts, source, actual_counts, expected, mismatch
    ):
        import json

        import pyarrow as pa
        import pyarrow.parquet as pq

        from benchbox.utils.datagen_version import current_datagen_stamp

        validator = BenchmarkDataValidator("tpcds")
        validator.table_expectations = {"store_sales": TableExpectation("store_sales", expected, ["store_sales.dat"])}
        entries = []
        for index, (count, actual) in enumerate(zip(entry_counts, actual_counts, strict=True)):
            if actual is None:
                path = tmp_path / f"store_sales_{index}.opaque"
                path.write_bytes(b"opaque data")
            else:
                path = tmp_path / f"store_sales_{index}.parquet"
                pq.write_table(pa.table({"ss_item_sk": pa.array(range(actual), type=pa.int64())}), path)
            entries.append({"path": path.name, "size_bytes": path.stat().st_size, **count})
        manifest = {
            "benchmark": "tpcds",
            "scale_factor": 1.0,
            "tables": {"store_sales": entries},
            **current_datagen_stamp("tpcds"),
        }
        if source is not None:
            manifest["row_counts_source"] = source
        (tmp_path / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        result = validator.validate_data_directory(tmp_path)

        assert result.valid is (mismatch is None)
        if mismatch == "incomplete":
            assert any("Missing row-count evidence for store_sales" in issue for issue in result.issues)
            assert not result.row_count_mismatches
        else:
            assert result.row_count_mismatches == ({} if mismatch is None else {"store_sales": (expected, mismatch)})

    def test_matching_row_count_passes(self, tmp_path):
        lines = "\n".join([f"row{i}" for i in range(25)]) + "\n"
        (tmp_path / "nation.tbl").write_text(lines)
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        missing = []
        mismatches: dict[str, tuple[int, int]] = {}
        sizes: dict[str, int] = {}
        issues: list[str] = []
        expectation = v.table_expectations["nation"]
        valid = v._validate_single_table(
            [tmp_path / "nation.tbl"], "nation", expectation, missing, mismatches, sizes, issues, scanned_rows={}
        )
        assert valid is True
        assert "nation" not in mismatches

    def test_mismatching_row_count_detected(self, tmp_path):
        lines = "\n".join([f"row{i}" for i in range(100)]) + "\n"
        (tmp_path / "nation.tbl").write_text(lines)
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        missing = []
        mismatches: dict[str, tuple[int, int]] = {}
        sizes: dict[str, int] = {}
        issues: list[str] = []
        expectation = v.table_expectations["nation"]
        valid = v._validate_single_table(
            [tmp_path / "nation.tbl"], "nation", expectation, missing, mismatches, sizes, issues, scanned_rows={}
        )
        assert valid is False
        assert "nation" in mismatches
        expected_rows, actual_rows = mismatches["nation"]
        assert expected_rows == 25
        assert actual_rows == 100

    def test_empty_file_invalid_when_zero_rows_not_allowed(self, tmp_path):
        (tmp_path / "customer.tbl").write_text("")
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        missing = []
        mismatches: dict[str, tuple[int, int]] = {}
        sizes: dict[str, int] = {}
        issues: list[str] = []
        expectation = v.table_expectations["customer"]
        valid = v._validate_single_table(
            [tmp_path / "customer.tbl"], "customer", expectation, missing, mismatches, sizes, issues, scanned_rows={}
        )
        assert valid is False
        assert any("empty" in issue.lower() for issue in issues)


@pytest.mark.parametrize("backend", ["legacy", "benchbox-datagen"])
@pytest.mark.parametrize("benchmark_name", ["tpch", "tpcds"])
def test_organized_digest_rejects_same_size_replacement(tmp_path, backend, benchmark_name):
    import hashlib

    from benchbox.utils.data_validation import validate_tpc_artifacts

    path = tmp_path / "orders.parquet"
    path.write_bytes(b"original")
    entry = {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    manifest = {
        "benchmark": benchmark_name,
        "generator_backend": backend,
        "data_organization": {"format": "parquet", "tables": {"orders": {}}},
        "tables": {"orders": {"formats": {"parquet": [entry]}}},
    }
    assert validate_tpc_artifacts(tmp_path, manifest) is None
    path.write_bytes(b"modified")
    assert "digest mismatch" in validate_tpc_artifacts(tmp_path, manifest)


@pytest.mark.parametrize("link", [False, True])
def test_unmeasured_rows_cannot_come_from_outside_the_dataset(tmp_path, link):
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "customer.dat"
    outside.write_bytes(b"1|\n")
    if link:
        (root / outside.name).symlink_to(outside)
    entry = {"path": outside.name if link else "../customer.dat", "size_bytes": outside.stat().st_size}
    validator = BenchmarkDataValidator("tpcds")
    validator.table_expectations = {"customer": TableExpectation("customer", 1, ["customer.dat"])}
    result = validator._validate_with_manifest(root, {"tables": {"customer": [entry]}})
    assert not result.valid
    assert any("Invalid manifest path" in issue for issue in result.issues)


def test_organized_digest_rejects_external_paths_and_special_files(tmp_path):
    import os

    from benchbox.utils.data_validation import organized_artifact_sha256, validate_tpc_artifacts

    root = tmp_path / "data"
    root.mkdir()
    other = tmp_path / "external"
    other.write_bytes(b"outside")
    entry = {"path": "../external", "sha256": organized_artifact_sha256(other)}
    manifest = {
        "benchmark": "tpcds",
        "data_organization": {"format": "delta", "tables": {"store_sales": {}}},
        "tables": {"store_sales": {"formats": {"delta": [entry]}}},
    }
    assert "Invalid organized artifact path" in validate_tpc_artifacts(root, manifest)
    if os.name == "posix":
        lake = root / "lake"
        lake.mkdir()
        (lake / "linked").symlink_to(other)
        with pytest.raises(ValueError, match="Invalid artifact member"):
            organized_artifact_sha256(lake)
        fifo = root / "pipe"
        os.mkfifo(fifo)
        with pytest.raises(ValueError, match="Invalid artifact type"):
            organized_artifact_sha256(fifo)


class TestShouldRegenerateData:
    def test_force_regenerate_always_returns_true(self, tmp_path):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        should_regen, result = v.should_regenerate_data(tmp_path, force_regenerate=True)
        assert should_regen is True
        assert result.valid is False
        assert any("Force regeneration" in issue for issue in result.issues)

    def test_invalid_data_triggers_regeneration(self, tmp_path):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        should_regen, result = v.should_regenerate_data(tmp_path)
        assert should_regen is True
        assert result.valid is False


class TestValidationTimestamp:
    def test_timestamp_uses_consumer_clock(self, tmp_path):
        v = BenchmarkDataValidator("tpch", scale_factor=0.01)
        result = v.validate_data_directory(tmp_path)
        assert result.validation_timestamp == NOW


class TestFormatBytes:
    def test_zero_bytes(self):
        v = BenchmarkDataValidator("tpch")
        assert v._format_bytes(0) == "0 B"

    def test_kilobytes(self):
        v = BenchmarkDataValidator("tpch")
        formatted = v._format_bytes(1024)
        assert "KB" in formatted
        assert "1.0" in formatted

    def test_megabytes(self):
        v = BenchmarkDataValidator("tpch")
        formatted = v._format_bytes(1048576)
        assert "MB" in formatted

    def test_gigabytes(self):
        v = BenchmarkDataValidator("tpch")
        formatted = v._format_bytes(1073741824)
        assert "GB" in formatted


class TestEmptyManifestIsNotReusable:
    @staticmethod
    def _write_empty_manifest(data_dir: Path, benchmark: str) -> None:
        import json

        from benchbox.utils.datagen_version import current_datagen_stamp

        manifest = {
            "benchmark": benchmark,
            "scale_factor": 1.0,
            "tables": {},
            **current_datagen_stamp(benchmark),
        }
        (data_dir / "_datagen_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    @pytest.mark.parametrize("benchmark_name", ["tpch", "tpcds", "custom_bench"])
    def test_empty_manifest_with_data_files_is_invalid(self, tmp_path, benchmark_name):
        (tmp_path / "customer.tbl.zst").write_bytes(b"\x28\xb5\x2f\xfd" + b"x" * 64)
        self._write_empty_manifest(tmp_path, benchmark_name)

        result = BenchmarkDataValidator(benchmark_name, scale_factor=1.0).validate_data_directory(tmp_path)

        assert result.valid is False
        assert any("manifest" in issue.lower() for issue in result.issues), result.issues
