# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

import inspect
from typing import Any
from unittest.mock import Mock

import pytest

import benchbox

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


class TestConnectionInterfaceConsistency:
    def test_tpc_benchmarks_use_connection_objects(self):

        tpch = benchbox.TPCH()

        if hasattr(tpch, "run_power_test"):
            power_test_sig = inspect.signature(tpch.run_power_test)
            params = list(power_test_sig.parameters.values())
            assert params[0].name in ["connection_factory", "connection"]

        if hasattr(tpch, "run_maintenance_test"):
            maintenance_test_sig = inspect.signature(tpch.run_maintenance_test)
            params = list(maintenance_test_sig.parameters.values())
            assert params[0].name in ["connection_factory", "connection"]

        tpcds = benchbox.TPCDS()

        if hasattr(tpcds, "run_power_test"):
            power_test_sig = inspect.signature(tpcds.run_power_test)
            params = list(power_test_sig.parameters.values())
            assert params[0].name == "connection"
            assert params[0].annotation == Any

        if hasattr(tpcds, "run_throughput_test"):
            throughput_test_sig = inspect.signature(tpcds.run_throughput_test)
            params = list(throughput_test_sig.parameters.values())
            assert params[0].name == "connection"
            assert params[0].annotation == Any

        if hasattr(tpcds, "run_maintenance_test"):
            maintenance_test_sig = inspect.signature(tpcds.run_maintenance_test)
            params = list(maintenance_test_sig.parameters.values())
            assert params[0].name == "connection"
            assert params[0].annotation == Any

    def test_no_connection_string_parameters_in_tpc_benchmarks(self):

        tpch = benchbox.TPCH()

        for method_name in ["run_power_test", "run_maintenance_test"]:
            params = list(inspect.signature(getattr(tpch, method_name)).parameters.values())

            assert params[0].name == "connection_factory", f"Unexpected first parameter in {method_name}"
            assert "connection_string" not in [param.name for param in params], (
                f"Found connection_string parameter in {method_name}"
            )
            assert params[0].annotation != str, f"Connection parameter should not be str in {method_name}"

    def test_tpc_benchmarks_accept_connection_objects_functionally(self, tmp_path):

        from benchbox.platforms.duckdb import DuckDBAdapter

        tpch = benchbox.TPCH(scale_factor=0.01, output_dir=tmp_path)
        tpch.generate_data()
        adapter = DuckDBAdapter(database_path=":memory:")
        connection = adapter.create_connection()
        try:
            adapter.create_schema(tpch, connection)
            adapter.load_data(tpch, connection, tmp_path)

            result = tpch.run_power_test(connection)
        finally:
            connection.close()

        assert result.success, result.errors
        assert result.queries_successful == 22

    def test_non_tpc_benchmarks_consistent_interface(self):

        primitives = benchbox.ReadPrimitives()
        if hasattr(primitives, "run"):
            sig = inspect.signature(primitives.run)
            params = list(sig.parameters.values())
            if len(params) > 0 and "connection" in params[0].name.lower():
                assert params[0].annotation != str, "Connection parameter should not be str type"

    def test_platform_adapter_delegation_compatibility(self):

        from benchbox.platforms.base import PlatformAdapter

        adapter_methods = [
            "run_power_test",
            "run_throughput_test",
            "run_maintenance_test",
        ]

        for method_name in adapter_methods:
            if hasattr(PlatformAdapter, method_name):
                method = getattr(PlatformAdapter, method_name)
                sig = inspect.signature(method)
                params = list(sig.parameters.values())

                assert len(params) >= 3, f"{method_name} should have at least self, benchmark, and **kwargs"
                assert params[0].name == "self"
                assert params[1].name == "benchmark"

                has_kwargs = any(param.kind == param.VAR_KEYWORD for param in params)
                assert has_kwargs, f"{method_name} should accept **kwargs for connection delegation"

    def test_database_connection_wrapper_consistency(self):

        from benchbox.core.connection import DatabaseConnection

        sig = inspect.signature(DatabaseConnection.__init__)
        params = list(sig.parameters.values())

        connection_param = params[1]
        assert connection_param.name == "connection"
        assert connection_param.annotation != str


@pytest.mark.unit
class TestConnectionInterfaceRegression:
    def test_no_connection_string_creation_in_tpc_benchmarks(self):

        import inspect

        import benchbox.core.tpcds.benchmark as tpcds_module
        import benchbox.core.tpch.benchmark as tpch_module

        tpcds_source = inspect.getsource(tpcds_module)

        assert "_DatabaseConnection(connection_string)" not in tpcds_source
        assert "DatabaseConnection(connection_string)" not in tpcds_source

        tpch_source = inspect.getsource(tpch_module)

        assert "_DatabaseConnection(connection_string)" not in tpch_source
        assert "DatabaseConnection(connection_string)" not in tpch_source

    def test_tpc_modules_import_without_connection_string_usage(self):

        from benchbox.core.tpch.maintenance_test import TPCHMaintenanceTest
        from benchbox.core.tpch.power_test import TPCHPowerTest
        from benchbox.core.tpch.throughput_test import TPCHThroughputTest

        for test_class, connection_name in [
            (TPCHPowerTest, "connection"),
            (TPCHThroughputTest, "connection_factory"),
            (TPCHMaintenanceTest, "connection_factory"),
        ]:
            params = inspect.signature(test_class.__init__).parameters

            assert "connection_string" not in params
            assert params[connection_name].annotation != str

    def test_cli_orchestrator_uses_connection_objects(self):

        try:
            from benchbox.cli.orchestrator import BenchmarkOrchestrator

            BenchmarkOrchestrator()

            import inspect

            orchestrator_source = inspect.getsource(BenchmarkOrchestrator)

            problematic_patterns = [
                "connection_string=",
                "connection=connection_string",
                "_DatabaseConnection(connection_string)",
            ]

            for pattern in problematic_patterns:
                assert pattern not in orchestrator_source, f"Found problematic pattern: {pattern}"

        except ImportError:
            pass


if __name__ == "__main__":
    pytest.main(["-v", __file__])
