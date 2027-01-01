from __future__ import annotations

import pytest
from click.testing import CliRunner

from benchbox.cli.main import cli
from tests.integration._cli_e2e_utils import run_cli_command
from tests.utilities.cli_help import listed_commands, listed_options

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


@pytest.mark.integration
def test_platforms_command_help():

    result = run_cli_command(["platforms", "--help"])

    assert result.returncode == 0
    assert {"list", "status", "enable", "disable", "install", "check", "setup"} <= listed_commands(result.stdout)


@pytest.mark.integration
def test_platforms_list_command():

    result = run_cli_command(["platforms", "list"])

    assert result.returncode == 0

    assert "DuckDB" in result.stdout or "duckdb" in result.stdout.lower()

    assert "Platform" in result.stdout or "Status" in result.stdout or "✅" in result.stdout


@pytest.mark.integration
def test_platforms_status_all():

    result = run_cli_command(["platforms", "status"])

    assert result.returncode == 0

    assert "DuckDB" in result.stdout or "Platform" in result.stdout


@pytest.mark.integration
def test_platforms_status_specific():

    result = run_cli_command(["platforms", "status", "duckdb"])

    assert result.returncode == 0
    assert "DuckDB" in result.stdout

    assert "duckdb" in result.stdout.lower()


@pytest.mark.integration
def test_platforms_check_command():

    result = run_cli_command(["platforms", "check"])

    assert result.returncode in (0, 1)

    assert "Ready" in result.stdout or "Platform Check Results" in result.stdout


@pytest.mark.integration
def test_platforms_setup_help():

    result = run_cli_command(["platforms", "setup", "--help"])

    assert result.returncode == 0
    assert "--interactive" in result.stdout
    assert "--non-interactive" in result.stdout
    assert "--platform" in result.stdout

    assert "benchbox setup" in result.stdout


@pytest.mark.integration
@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("list", {"--all", "--format"}),
        ("status", set()),
        ("check", {"--enabled-only"}),
        ("enable", {"--force"}),
        ("disable", set()),
        ("install", {"--dry-run"}),
    ],
)
def test_platforms_subcommand_help_lists_options(command, options):

    result = CliRunner().invoke(cli, ["platforms", command, "--help"])

    assert result.exit_code == 0
    assert options <= listed_options(result.output)


@pytest.mark.integration
def test_root_help_lists_platforms():

    result = CliRunner().invoke(cli, ["--help"])

    assert result.exit_code == 0
    assert any(line.split()[:1] == ["platforms"] for line in result.output.splitlines())


@pytest.mark.integration
def test_platforms_install_specific():

    result = run_cli_command(["platforms", "install", "duckdb"])

    assert result.returncode == 0

    assert "duckdb" in result.stdout.lower() or "DuckDB" in result.stdout


@pytest.mark.integration
def test_platforms_check_specific_platform():

    result = run_cli_command(["platforms", "check", "duckdb"])

    assert result.returncode == 0
    assert "Ready" in result.stdout or "ready" in result.stdout.lower()


@pytest.mark.integration
def test_platforms_list_with_format_option():

    result_table = run_cli_command(["platforms", "list", "--format", "table"])
    assert result_table.returncode == 0

    result_simple = run_cli_command(["platforms", "list", "--format", "simple"])
    assert result_simple.returncode == 0

    assert "duckdb" in result_table.stdout.lower()
    assert "duckdb" in result_simple.stdout.lower()


@pytest.mark.integration
def test_platforms_list_with_all_flag():

    result = run_cli_command(["platforms", "list", "--all"])

    assert result.returncode == 0

    assert "Platform" in result.stdout or "duckdb" in result.stdout.lower()


@pytest.mark.integration
def test_platforms_check_enabled_only():

    result = run_cli_command(["platforms", "check", "--enabled-only"])

    assert result.returncode in (0, 1)

    assert len(result.stdout) > 0


@pytest.mark.integration
def test_platforms_status_unknown_platform():

    result = run_cli_command(["platforms", "status", "nonexistent-platform"])

    assert "Unknown platform" in result.stdout or "not found" in result.stdout.lower() or result.returncode != 0
