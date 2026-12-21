# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.cli.commands.run import run
from benchbox.cli.config import ConfigManager

_run_module = sys.modules["benchbox.cli.commands.run"]

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _run_obj():
    return {"config": ConfigManager()}


@pytest.mark.parametrize("dry_run", [False, True])
def test_redshift_attachment_refuses_explicit_generation_at_cli_dispatch(dry_run, tmp_path):
    args = ["--platform", "redshift", "--benchmark", "tpch", "--table-mode", "external", "--phases", "generate"]
    if dry_run:
        args.extend(["--dry-run", str(tmp_path)])
    result = CliRunner().invoke(
        run,
        args,
        obj=_run_obj(),
    )

    assert result.exit_code == 2
    assert "Redshift external attachment is read-only" in result.output


def test_redshift_attachment_cli_dryrun_skips_local_datagen_setup(tmp_path):
    with (
        patch.object(_run_module, "resolve_datagen_backend", side_effect=AssertionError("datagen setup")),
        patch.object(_run_module, "_run_dry_run") as preview,
    ):
        result = CliRunner().invoke(
            run,
            [
                "--platform",
                "redshift",
                "--benchmark",
                "tpch",
                "--table-mode",
                "external",
                "--phases",
                "load",
                "--dry-run",
                str(tmp_path),
                "--non-interactive",
            ],
            obj=_run_obj(),
        )

    assert result.exit_code == 0, result.output
    state = preview.call_args.args[0]
    assert state.resolved_run_plan.phases == ("load",)
    assert not state.resolved_run_plan.compression_enabled


class TestQuietVerboseConflict:
    def test_quiet_and_verbose_together_exits_with_code_2(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--quiet", "--verbose", "--platform", "duckdb", "--benchmark", "tpch"],
            obj={},
        )

        assert result.exit_code == 2
        assert "cannot be used with" in result.output

    def test_quiet_and_double_verbose_together_exits_with_code_2(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--quiet", "-vv", "--platform", "duckdb", "--benchmark", "tpch"],
            obj={},
        )

        assert result.exit_code == 2
        assert "cannot be used with" in result.output


class TestInvalidPhaseValidation:
    def test_invalid_phase_name_rejected(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--platform", "duckdb", "--benchmark", "tpch", "--phases", "bogus_phase"],
            obj={},
        )

        assert result.exit_code == 1
        assert "Invalid phases" in result.output
        assert "bogus_phase" in result.output

    def test_mixed_valid_and_invalid_phases_rejected(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--platform", "duckdb", "--benchmark", "tpch", "--phases", "power,foobar"],
            obj={},
        )

        assert result.exit_code == 1
        assert "Invalid phases" in result.output
        assert "foobar" in result.output

    def test_valid_phases_shows_valid_list_on_error(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--platform", "duckdb", "--benchmark", "tpch", "--phases", "invalid"],
            obj={},
        )

        assert result.exit_code == 1
        assert "Valid phases" in result.output
        for phase in ("generate", "load", "warmup", "power", "throughput", "maintenance"):
            assert phase in result.output


class TestOfficialModeValidation:
    def test_official_mode_rejects_non_compliant_scale_factor(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--official", "--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01"],
            obj={},
        )

        assert result.exit_code == 1
        assert "not a TPC-specified scale factor" in result.output
        assert "0.01" in result.output

    @staticmethod
    def _enforce(**overrides):
        import types

        from benchbox.cli.commands.run import _enforce_full_spec

        plan = types.SimpleNamespace(
            platform_key="duckdb",
            benchmark="tpch",
            scale=1.0,
            phases=("load", "power", "throughput"),
            queries=None,
            seed=None,
            concurrency=2,
        )
        for key, value in overrides.items():
            setattr(plan, key, value)
        state = types.SimpleNamespace(
            official=True,
            resolved_run_plan=plan,
            parsed_benchmark_options={"tpch_refresh_functions": True},
            ctx=MagicMock(),
        )
        state.ctx.exit.side_effect = SystemExit
        _enforce_full_spec(state)
        return state

    def test_full_spec_run_passes(self):
        self._enforce()

    def test_non_official_run_is_unchecked(self):
        import types

        from benchbox.cli.commands.run import _enforce_full_spec

        _enforce_full_spec(types.SimpleNamespace(official=False))

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"seed": 7}, "--seed cannot be used"),
            ({"queries": ("1", "2")}, "query subsets are not allowed"),
            ({"phases": ("load", "power")}, "partial runs are not allowed"),
            ({"concurrency": 1}, "requires at least 2 throughput streams"),
            ({"scale": 100.0, "concurrency": 3}, "requires at least 5 throughput streams"),
            ({"concurrency": None}, "--streams is required"),
        ],
    )
    def test_official_mode_refusals(self, overrides, message, capsys):
        with pytest.raises(SystemExit):
            self._enforce(**overrides)

        assert message in capsys.readouterr().err.replace("\n", " ")

    def test_official_mode_refuses_without_refresh_functions(self, capsys):
        from benchbox.cli.commands.run import _enforce_full_spec

        state = self._enforce()
        state.parsed_benchmark_options = {}
        state.ctx.exit.side_effect = SystemExit
        with pytest.raises(SystemExit):
            _enforce_full_spec(state)

        assert "RF1/RF2" in capsys.readouterr().err.replace("\n", " ")

    def test_data_only_official_run_is_unchecked(self):
        self._enforce(phases=("generate",))

    @pytest.mark.parametrize("backend", ["native", "legacy"])
    def test_official_mode_does_not_gate_on_datagen_backend(self, backend):
        import types

        from benchbox.cli.commands.run import _enforce_full_spec

        state = self._enforce()
        state.resolved_datagen_backend = types.SimpleNamespace(backend=backend)
        state.datagen_backend = backend
        _enforce_full_spec(state)
        state.ctx.exit.assert_not_called()

    def test_official_mode_shows_derived_banner(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--official",
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--scale",
                "1",
                "--phases",
                "generate",
            ],
            obj={},
        )

        assert "TPC Official Mode" in result.output or "TPC-allowed" in result.output


class TestTableModeAndTuningIncompatibility:
    def test_external_table_mode_with_tuned_rejected(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--table-mode",
                "external",
                "--tuning",
                "tuned",
            ],
            obj={},
        )

        assert result.exit_code == 1
        assert "incompatible" in result.output.lower()

    def test_external_table_mode_with_notuning_allowed(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--table-mode",
                "external",
                "--tuning",
                "notuning",
                "--phases",
                "generate",
            ],
            obj={},
        )

        assert "incompatible" not in result.output.lower()


class TestDryRunValidation:
    def test_dry_run_requires_platform_and_benchmark(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--dry-run", "/tmp/drytest"],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert "requires --platform and --benchmark" in result.output

    def test_dry_run_data_only_requires_benchmark(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--dry-run", "/tmp/drytest", "--phases", "generate"],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert "requires --benchmark" in result.output

    def test_dry_run_rejects_fractional_scale_above_one(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                "/tmp/drytest",
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--scale",
                "1.5",
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert "must be whole integers" in result.output
        assert "1.5" in result.output

    def test_dry_run_accepts_integer_scale_factor(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                "/tmp/drytest",
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--scale",
                "1",
                "--phases",
                "power",
            ],
            obj=_run_obj(),
        )

        assert "must be whole integers" not in result.output

    def test_dry_run_accepts_fractional_scale_below_one(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                "/tmp/drytest",
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--scale",
                "0.01",
                "--phases",
                "power",
            ],
            obj=_run_obj(),
        )

        assert "must be whole integers" not in result.output

    def test_load_only_preview_reports_no_query_output(self, tmp_path):
        result = CliRunner().invoke(
            run,
            [
                "--platform",
                "duckdb",
                "--benchmark",
                "vector_search",
                "--phases",
                "generate,load",
                "--dry-run",
                str(tmp_path),
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 0, result.output
        assert "and queries previewed" not in result.output
        assert "vector_search_duckdb_queries_" not in "".join(result.output.split())
        assert not list(tmp_path.glob("*_queries_*"))
        assert list(tmp_path.glob("*_schema_*.sql"))
        assert list(tmp_path.glob("*.json"))

    def test_vector_search_dry_run_saves_duckdb_queries_and_schema(self, tmp_path):
        result = CliRunner().invoke(
            run,
            [
                "--platform",
                "duckdb",
                "--benchmark",
                "vector_search",
                "--scale",
                "0.1",
                "--compression",
                "zstd:3",
                "--mode",
                "sql",
                "--force",
                "all",
                "--dry-run",
                str(tmp_path),
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 0, result.output
        assert "vector width" in result.output
        (summary,) = tmp_path.glob("vector_search_duckdb_*.json")
        preview = json.loads(summary.read_text(encoding="utf-8"))
        assert preview["warnings"] == []
        assert preview["benchmark_config"]["compression_type"] == "zstd"
        assert preview["benchmark_config"]["compression_level"] == 3
        assert set(preview["queries"]) == {f"Q{i}" for i in range(1, 7)}
        for query_id, sql in preview["queries"].items():
            (saved,) = tmp_path.glob(f"*_queries_*/query_{query_id}.sql")
            assert sql.strip() and saved.read_text(encoding="utf-8") == sql
        (schema,) = tmp_path.glob("*_schema_*.sql")
        ddl = schema.read_text(encoding="utf-8")
        assert "CREATE TABLE vectors" in ddl
        assert "CREATE TABLE vector_queries" in ddl

    @pytest.mark.parametrize(
        ("target", "message"),
        [
            ("get_benchmark_instance", "Cannot load benchmark"),
            ("get_platform_adapter", "Cannot initialize duckdb"),
            ("DryRunExecutor._generate_schema_sql", "Cannot generate sql schema"),
        ],
    )
    def test_required_preview_failure_stops_before_saving(self, target, message, tmp_path):
        with patch(f"benchbox.core.dryrun.{target}", side_effect=RuntimeError("unavailable")):
            result = CliRunner().invoke(
                run,
                ["--platform", "duckdb", "--benchmark", "tpch", "--scale", "0.01", "--dry-run", str(tmp_path)],
                obj=_run_obj(),
            )
        assert result.exit_code == 1, result.output
        assert message in result.output
        assert "Dry run completed" not in result.output
        assert not list(tmp_path.iterdir())

    def test_dry_run_rejects_invalid_query_subset_without_saving_preview(self, tmp_path):
        output_dir = tmp_path / "invalid-query-preview"
        result = CliRunner().invoke(
            run,
            [
                "--platform",
                "datafusion",
                "--benchmark",
                "tpchavoc",
                "--scale",
                "0.01",
                "--queries",
                "definitely-invalid",
                "--phases",
                "power",
                "--dry-run",
                str(output_dir),
                "--non-interactive",
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert "Dry-run query extraction failed" in result.output
        assert "Invalid query" in result.output
        assert "definitely-invalid" in result.output
        assert "Traceback" not in result.output
        assert list(output_dir.glob("**/*")) == []

    def test_dry_run_joinorder_omitted_scale_uses_benchmark_default(self, tmp_path):
        runner = CliRunner()

        with patch("benchbox.cli.dryrun.DryRunExecutor") as dry_run_executor:
            dry_run_executor.return_value.execute_dry_run.return_value = MagicMock()
            dry_run_executor.return_value.save_dry_run_results.return_value = {}

            result = runner.invoke(
                run,
                [
                    "--dry-run",
                    str(tmp_path / "drytest"),
                    "--platform",
                    "duckdb",
                    "--benchmark",
                    "joinorder",
                    "--phases",
                    "generate",
                    "--non-interactive",
                ],
                obj=_run_obj(),
            )

        assert result.exit_code == 0, result.output
        benchmark_config = dry_run_executor.return_value.execute_dry_run.call_args.args[0]
        assert benchmark_config.name == "joinorder"
        assert benchmark_config.scale_factor == 1.0

    def test_dry_run_joinorder_explicit_unsupported_scale_still_rejected(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                str(tmp_path / "drytest"),
                "--platform",
                "duckdb",
                "--benchmark",
                "joinorder",
                "--phases",
                "generate",
                "--scale",
                "0.01",
                "--non-interactive",
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert "joinorder accepts scale_factor in [1.0]; got 0.01" in result.output

    @pytest.mark.parametrize("benchmark_id", ["tpcds", "tpcds_obt"])
    @pytest.mark.parametrize("scale", ["0.01", "0.1", "1", "10", "3000", "3001", "10000", "100000"])
    def test_dry_run_tpcds_obt_accepts_tpcds_scale_range(self, tmp_path, benchmark_id, scale):
        runner = CliRunner()

        with patch("benchbox.cli.dryrun.DryRunExecutor") as dry_run_executor:
            dry_run_executor.return_value.execute_dry_run.return_value = MagicMock()
            dry_run_executor.return_value.save_dry_run_results.return_value = {}

            result = runner.invoke(
                run,
                [
                    "--dry-run",
                    str(tmp_path / "drytest"),
                    "--platform",
                    "duckdb",
                    "--benchmark",
                    benchmark_id,
                    "--phases",
                    "generate",
                    "--scale",
                    scale,
                    "--non-interactive",
                ],
                obj=_run_obj(),
            )

        assert result.exit_code == 0, result.output
        benchmark_config = dry_run_executor.return_value.execute_dry_run.call_args.args[0]
        assert benchmark_config.name == benchmark_id
        assert benchmark_config.scale_factor == float(scale)

    @pytest.mark.parametrize(
        ("scale", "message"),
        [
            ("100001", "to 100000"),
            ("2.5", "must be whole integers"),
        ],
    )
    def test_dry_run_tpcds_obt_rejects_scale_outside_tpcds_range(self, tmp_path, scale, message):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                str(tmp_path / "drytest"),
                "--platform",
                "duckdb",
                "--benchmark",
                "tpcds_obt",
                "--phases",
                "generate",
                "--scale",
                scale,
                "--non-interactive",
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert message in result.output

    def test_dry_run_tpcds_obt_rejects_scale_below_the_library_floor(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                str(tmp_path / "drytest"),
                "--platform",
                "duckdb",
                "--benchmark",
                "tpcds_obt",
                "--phases",
                "generate",
                "--scale",
                "0.0005",
                "--non-interactive",
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 2
        assert "requires scale_factor >= 0.009" in result.output

    def test_dry_run_unknown_benchmark_rejected(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                "/tmp/drytest",
                "--platform",
                "duckdb",
                "--benchmark",
                "nonexistent_bench",
                "--scale",
                "0.01",
            ],
            obj=_run_obj(),
        )

        assert result.exit_code == 1
        assert "Unknown benchmark" in result.output or "nonexistent_bench" in result.output


class TestHelpTopicRendering:
    def test_run_help_shows_core_options(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["run", "--help"])

        assert result.exit_code == 0
        assert "--platform" in result.output
        assert "--benchmark" in result.output
        assert "--scale" in result.output
        assert "--phases" in result.output
        assert "--dry-run" in result.output
        assert "--queries" in result.output
        assert "--tuning" in result.output

    def test_run_help_topic_all_shows_advanced_options(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["run", "--help-topic", "all"])

        assert result.exit_code == 0
        assert "--capture-plans" in result.output
        assert "--mode" in result.output
        assert "--seed" in result.output
        assert "--validation" in result.output
        assert "--strict-translation" in result.output
        assert "--presort" in result.output

    def test_run_help_topic_examples_shows_usage_examples(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["run", "--help-topic", "examples"])

        assert result.exit_code == 0
        assert "benchbox run" in result.output
        assert "duckdb" in result.output.lower() or "tpch" in result.output.lower()


class TestDryRunDataOnlyMode:
    def test_dry_run_data_only_skips_platform(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--dry-run",
                "/tmp/drytest",
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--phases",
                "generate",
                "--scale",
                "0.01",
            ],
            obj=_run_obj(),
        )

        assert "Note:" in result.output or "ignored" in result.output.lower()


class TestDuplicatePhaseDedup:
    def test_duplicate_phases_do_not_cause_error(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--platform",
                "duckdb",
                "--benchmark",
                "tpch",
                "--phases",
                "power,power",
            ],
            obj={},
        )

        assert "Invalid phases" not in result.output


class TestPlatformOptionsWithoutPlatform:
    def test_platform_option_without_platform_fails(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            [
                "--benchmark",
                "tpch",
                "--platform-option",
                "threads=4",
            ],
            obj={},
        )

        assert result.exit_code == 1
        assert "Platform options require a --platform selection" in result.output


class TestNonInteractiveModeValidation:
    def test_non_interactive_missing_benchmark_fails(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--non-interactive", "--platform", "duckdb", "--phases", "power"],
            obj={},
        )

        assert result.exit_code == 2
        assert "Non-interactive mode requires all parameters" in result.output
        assert "--benchmark" in result.output

    def test_non_interactive_missing_platform_for_query_phases(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--non-interactive", "--benchmark", "tpch", "--phases", "power"],
            obj={},
        )

        assert result.exit_code == 2
        assert "Non-interactive mode requires all parameters" in result.output
        assert "--platform" in result.output

    def test_non_interactive_data_only_does_not_require_platform(self):
        runner = CliRunner()
        result = runner.invoke(
            run,
            ["--non-interactive", "--benchmark", "tpch", "--phases", "generate"],
            obj={},
        )

        assert "Missing: --platform" not in result.output


class TestClientLinkLocalityOptions:
    def test_client_link_options_in_help(self):
        runner = CliRunner()
        result = runner.invoke(run, ["--help"])
        assert result.exit_code == 0
        assert "--client-region" in result.output
        assert "Attested client cloud region" in result.output
        assert "--client-cloud" in result.output
        assert "Attested client cloud provider" in result.output
        assert "--no-link-probe" in result.output
        assert "Disable post-benchmark statement overhead" in result.output

    def test_client_link_options_forwarded_to_benchmark_config(self):
        runner = CliRunner()
        captured_config = None

        def mock_execute(orchestrator, benchmark_config, *args, **kwargs):
            nonlocal captured_config
            captured_config = benchmark_config
            mock_result = MagicMock()
            mock_result.validation_status = "SUCCESS"
            return mock_result

        with (
            patch.object(_run_module, "_execute_orchestrated_run", side_effect=mock_execute),
            patch.object(_run_module, "_direct_handle_result"),
        ):
            result = runner.invoke(
                run,
                [
                    "--platform",
                    "duckdb",
                    "--benchmark",
                    "tpch",
                    "--scale",
                    "0.01",
                    "--phases",
                    "power",
                    "--non-interactive",
                    "--client-region",
                    "us-east-1",
                    "--client-cloud",
                    "aws",
                    "--no-link-probe",
                ],
                obj=_run_obj(),
            )

        assert result.exit_code == 0, result.output
        assert captured_config is not None
        assert captured_config.client_region == "us-east-1"
        assert captured_config.client_cloud == "aws"
        assert captured_config.link_probe is False
        assert captured_config.options.get("client_region") == "us-east-1"
        assert captured_config.options.get("client_cloud") == "aws"
        assert captured_config.options.get("link_probe") is False

    def test_client_link_options_default_probe_true(self):
        runner = CliRunner()
        captured_config = None

        def mock_execute(orchestrator, benchmark_config, *args, **kwargs):
            nonlocal captured_config
            captured_config = benchmark_config
            mock_result = MagicMock()
            mock_result.validation_status = "SUCCESS"
            return mock_result

        with (
            patch.object(_run_module, "_execute_orchestrated_run", side_effect=mock_execute),
            patch.object(_run_module, "_direct_handle_result"),
        ):
            result = runner.invoke(
                run,
                [
                    "--platform",
                    "duckdb",
                    "--benchmark",
                    "tpch",
                    "--scale",
                    "0.01",
                    "--phases",
                    "power",
                    "--non-interactive",
                ],
                obj=_run_obj(),
            )

        assert result.exit_code == 0, result.output
        assert captured_config is not None
        assert captured_config.client_region is None
        assert captured_config.client_cloud is None
        assert captured_config.link_probe is True
        assert captured_config.options.get("link_probe") is True
