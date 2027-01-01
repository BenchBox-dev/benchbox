import click
import pytest
from click.testing import CliRunner

from benchbox.cli.commands import LazyCommand
from benchbox.cli.main import cli
from tests.utilities.cli_help import listed_options

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


def _command_paths(group, prefix=()):
    for name, command in group.commands.items():
        yield [*prefix, name]
        if isinstance(command, LazyCommand):
            command = command._load()
        if isinstance(command, click.Group):
            yield from _command_paths(command, [*prefix, name])


class TestCLIDocumentation:
    def setup_method(self):

        self.runner = CliRunner()

    def test_setup_command_help_available(self):

        result = self.runner.invoke(cli, ["setup", "--help"])
        assert result.exit_code == 0
        assert "setup" in result.output.lower() or "credential" in result.output.lower()

    def test_all_commands_have_help(self):

        command_paths = list(_command_paths(cli))
        assert command_paths

        for command_path in command_paths:
            result = self.runner.invoke(cli, [*command_path, "--help"])
            assert result.exit_code == 0, f"Help failed for command: {command_path}"
            assert "Usage:" in result.output, f"No usage info for command: {command_path}"

    @pytest.mark.parametrize(
        "command,options",
        [
            (["run"], {"--platform", "--benchmark", "--scale", "--help-topic"}),
            (["profile"], {"--help"}),
            (["benchmarks", "list"], {"--help"}),
            (["validate"], {"--config"}),
            (["export"], {"--format", "--output-dir", "--last", "--benchmark", "--platform", "--force"}),
            (["check-deps"], {"--platform", "--verbose", "--matrix"}),
            (["results"], {"--limit", "--submitted", "--paths"}),
        ],
    )
    def test_command_help_content_quality(self, command, options):

        result = self.runner.invoke(cli, command + ["--help"])
        assert result.exit_code == 0

        assert options <= listed_options(result.output)

    def test_version_callback_works(self):

        result = self.runner.invoke(cli, ["--version"])
        assert result.exit_code == 0

        output = result.output.lower()
        assert "benchbox" in output or "version" in output
