from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.dryrun import (
    DryRunExecutor,
    DryRunQueryExtractionError,
    _build_table_ddl_entry,
    _extract_df_write_tuning,
)
from benchbox.core.tuning.ddl_generator import TuningClauses

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestExtractDfWriteTuning:
    def _make_write_config(self, **overrides):
        cfg = MagicMock()
        cfg.sort_by = overrides.get("sort_by")
        cfg.partition_by = overrides.get("partition_by")
        cfg.row_group_size = overrides.get("row_group_size")
        cfg.repartition_count = overrides.get("repartition_count")
        cfg.compression = overrides.get("compression", "zstd")
        cfg.compression_level = overrides.get("compression_level")
        cfg.dictionary_columns = overrides.get("dictionary_columns")
        return cfg

    def test_empty_config_returns_empty_dict(self):
        cfg = self._make_write_config()
        result = _extract_df_write_tuning(cfg)
        assert result == {}

    def test_sort_by_extracted(self):
        col = MagicMock()
        col.name = "ts"
        col.order = "asc"
        cfg = self._make_write_config(sort_by=[col])
        result = _extract_df_write_tuning(cfg)
        assert result["sort_by"] == [{"name": "ts", "order": "asc"}]

    def test_partition_by_extracted(self):
        col = MagicMock()
        col.name = "region"
        col.strategy = MagicMock(value="hash")
        cfg = self._make_write_config(partition_by=[col])
        result = _extract_df_write_tuning(cfg)
        assert result["partition_by"] == [{"name": "region", "strategy": "hash"}]

    def test_row_group_size_extracted(self):
        cfg = self._make_write_config(row_group_size=65536)
        result = _extract_df_write_tuning(cfg)
        assert result["row_group_size"] == 65536

    def test_repartition_count_extracted(self):
        cfg = self._make_write_config(repartition_count=8)
        result = _extract_df_write_tuning(cfg)
        assert result["repartition_count"] == 8

    def test_non_default_compression_extracted(self):
        cfg = self._make_write_config(compression="gzip")
        result = _extract_df_write_tuning(cfg)
        assert result["compression"] == "gzip"

    def test_default_compression_not_in_output(self):
        cfg = self._make_write_config(compression="zstd")
        result = _extract_df_write_tuning(cfg)
        assert "compression" not in result

    def test_compression_level_extracted(self):
        cfg = self._make_write_config(compression_level=6)
        result = _extract_df_write_tuning(cfg)
        assert result["compression_level"] == 6

    def test_dictionary_columns_extracted(self):
        cfg = self._make_write_config(dictionary_columns=["status", "priority"])
        result = _extract_df_write_tuning(cfg)
        assert result["dictionary_columns"] == ["status", "priority"]


class TestBuildTableDdlEntry:
    def test_empty_clauses(self):
        tc = TuningClauses()
        result = _build_table_ddl_entry(tc)
        assert result["ddl_clauses"] is None
        assert result["tuning_summary"] == {}

    def test_sort_by_clause(self):
        tc = TuningClauses(sort_by="ORDER BY l_shipdate")
        result = _build_table_ddl_entry(tc)
        assert result["ddl_clauses"] == "ORDER BY l_shipdate"
        assert result["tuning_summary"]["sort_by"] == "ORDER BY l_shipdate"

    def test_partition_by_clause(self):
        tc = TuningClauses(partition_by="PARTITION BY (region)")
        result = _build_table_ddl_entry(tc)
        assert result["ddl_clauses"] == "PARTITION BY (region)"
        assert result["tuning_summary"]["partition_by"] == "PARTITION BY (region)"

    def test_cluster_by_clause(self):
        tc = TuningClauses(cluster_by="CLUSTER BY (customer_id)")
        result = _build_table_ddl_entry(tc)
        assert result["ddl_clauses"] == "CLUSTER BY (customer_id)"
        assert result["tuning_summary"]["cluster_by"] == "CLUSTER BY (customer_id)"

    def test_distribute_by_clause(self):
        tc = TuningClauses(distribute_by="DISTSTYLE KEY\nDISTKEY (order_id)")
        result = _build_table_ddl_entry(tc)
        assert "DISTSTYLE KEY" in result["ddl_clauses"]
        assert "DISTKEY (order_id)" in result["ddl_clauses"]
        assert result["tuning_summary"]["distribute_by"] == "DISTSTYLE KEY\nDISTKEY (order_id)"

    def test_order_by_clause(self):
        tc = TuningClauses(order_by="ORDER BY (ts)")
        result = _build_table_ddl_entry(tc)
        assert result["ddl_clauses"] == "ORDER BY (ts)"
        assert result["tuning_summary"]["order_by"] == "ORDER BY (ts)"

    def test_multiple_clauses_joined(self):
        tc = TuningClauses(sort_by="ORDER BY ts", partition_by="PARTITION BY (region)")
        result = _build_table_ddl_entry(tc)
        assert "ORDER BY ts" in result["ddl_clauses"]
        assert "PARTITION BY (region)" in result["ddl_clauses"]


class TestResolveExecutionMode:
    def test_none_database_config_returns_sql(self):
        mode = DryRunExecutor._resolve_execution_mode(None)
        assert mode == "sql"

    def test_explicit_dataframe_mode(self):
        db_config = MagicMock()
        db_config.type = "polars-df"
        db_config.execution_mode = "dataframe"
        mode = DryRunExecutor._resolve_execution_mode(db_config)
        assert mode == "dataframe"

    def test_explicit_sql_mode(self):
        db_config = MagicMock()
        db_config.type = "duckdb"
        db_config.execution_mode = "sql"
        mode = DryRunExecutor._resolve_execution_mode(db_config)
        assert mode == "sql"


class TestExtractQueriesBranches:
    def setup_method(self):
        self.executor = DryRunExecutor()

    def test_load_only_returns_empty(self):
        bm = MagicMock()
        cfg = MagicMock()
        cfg.test_execution_type = "load_only"
        result = self.executor._extract_queries(bm, cfg)
        assert result == {}

    @pytest.mark.parametrize("phase", ["maintenance", "combined"])
    def test_dataframe_maintenance_is_a_failed_preview(self, phase):
        cfg = MagicMock(test_execution_type=phase)
        cfg.name = "tpcds"
        with pytest.raises(DryRunQueryExtractionError, match="Maintenance phase"):
            self.executor._extract_queries(MagicMock(), cfg, execution_mode="dataframe", platform_type="polars-df")

    def test_dataframe_combined_tpch_previews_its_queries(self):
        bm = MagicMock()
        cfg = MagicMock()
        cfg.name = "tpch"
        cfg.test_execution_type = "combined"
        with patch.object(self.executor, "_extract_dataframe_queries", return_value={"Q1": "plan"}) as extract:
            result = self.executor._extract_queries(
                bm, cfg, platform_adapter=None, execution_mode="dataframe", platform_type="polars-df"
            )

        assert result == {"Q1": "plan"}
        extract.assert_called_once()

    def test_dataframe_combined_tpch_with_maintenance_is_not_supported(self):
        bm = MagicMock()
        cfg = MagicMock()
        cfg.name = "tpch"
        cfg.test_execution_type = "combined"
        cfg.options = {"requested_phases": ["power", "maintenance"]}
        with pytest.raises(DryRunQueryExtractionError, match="Maintenance phase"):
            self.executor._extract_queries(bm, cfg, execution_mode="dataframe", platform_type="polars-df")


class TestGenerateDataframeSchema:
    def setup_method(self):
        self.executor = DryRunExecutor()

    def test_generates_polars_schema(self):
        bm = MagicMock()
        bm.get_create_tables_sql.return_value = """
        CREATE TABLE orders (
            order_id INTEGER,
            amount DECIMAL(10,2)
        );
        """
        cfg = MagicMock()
        cfg.name = "tpch"
        cfg.options = {}
        result = self.executor._generate_dataframe_schema(bm, cfg)
        assert isinstance(result, str)
        assert "orders" in result
        assert '"amount": pl.Decimal(10,2)' in result

    def test_no_schema_returns_fallback(self):
        bm = MagicMock(spec=[])
        cfg = MagicMock()
        cfg.name = "tpch"
        cfg.options = {}
        result = self.executor._generate_dataframe_schema(bm, cfg)
        assert result is None


class TestSaveDryRunResultsExtended:
    def _make_result(self, queries=None, execution_mode="sql"):
        result = MagicMock()
        result.timestamp = datetime(2026, 3, 24, 10, 0, 0)
        result.model_dump.return_value = {
            "timestamp": datetime(2026, 3, 24, 10, 0, 0),
            "benchmark_config": {"name": "tpch"},
            "database_config": {"type": "duckdb"},
            "system_profile": {},
            "platform_config": {},
            "queries": queries or {},
            "execution_mode": execution_mode,
            "query_preview": {},
            "warnings": [],
            "schema_sql": None,
            "dataframe_schema": None,
            "ddl_preview": None,
            "post_load_statements": None,
            "tuning_config": None,
            "constraint_config": {},
            "estimated_resources": {},
        }
        result.queries = queries or {}
        result.execution_mode = execution_mode
        result.schema_sql = None
        result.dataframe_schema = None
        result.ddl_preview = None
        result.post_load_statements = None
        return result

    @pytest.mark.parametrize("mode", ["sql", "dataframe"])
    def test_save_with_empty_queries(self, tmp_path, mode):
        executor = DryRunExecutor(output_dir=tmp_path)
        result = self._make_result(execution_mode=mode)
        saved = executor.save_dry_run_results(result)
        assert set(tmp_path.iterdir()) == {saved["json"], saved["yaml"]}
        assert "queries_dir" not in saved

        previous = self._make_result(queries={"Q1": "previous"}, execution_mode=mode)
        directory = executor.save_dry_run_results(previous)["queries_dir"]
        result.queries = {"_error": "not a query"}
        assert "queries_dir" not in executor.save_dry_run_results(result)
        (original,) = directory.iterdir()
        assert original.read_text(encoding="utf-8") == "previous"

    def test_save_with_ddl_and_post_load_together(self, tmp_path):
        executor = DryRunExecutor(output_dir=tmp_path)
        result = self._make_result(queries={"1": "SELECT 1"})
        result.ddl_preview = {
            "lineitem": {
                "ddl_clauses": "ORDER BY (l_shipdate)",
                "tuning_summary": {"sort_by": "l_shipdate"},
            },
            "orders": {
                "ddl_clauses": None,
                "tuning_summary": {},
            },
        }
        result.post_load_statements = {
            "lineitem": [
                "CREATE INDEX idx_shipdate ON lineitem(l_shipdate)",
                "ANALYZE lineitem",
            ],
        }
        saved = executor.save_dry_run_results(result)
        assert "ddl" in saved
        assert "post_load" in saved

        ddl_content = saved["ddl"].read_text()
        assert "lineitem" in ddl_content

        post_load_content = saved["post_load"].read_text()
        assert "CREATE INDEX" in post_load_content
        assert "ANALYZE" in post_load_content


class TestEstimateDataSizeExtended:
    def setup_method(self):
        self.executor = DryRunExecutor()

    def _make_benchmark(self, sf=0.01):
        bm = MagicMock()
        bm.scale_factor = sf
        return bm

    def test_h2odb(self):
        bm = self._make_benchmark(1.0)
        result = self.executor._estimate_data_size(bm, "h2odb")

        assert result > 0

    def test_tpcdi(self):
        bm = self._make_benchmark(1.0)
        result = self.executor._estimate_data_size(bm, "tpcdi")
        assert result > 0

    def test_joinorder(self):
        bm = self._make_benchmark(0.1)
        result = self.executor._estimate_data_size(bm, "joinorder")
        assert result > 0
