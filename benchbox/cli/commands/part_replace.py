from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.markup import escape

from benchbox.cli.exit_codes import ExitCode
from benchbox.cli.shared import console
from benchbox.core.part_replace import recover_part_replace, replace_part_set as replace_set
from benchbox.utils.datagen_backend import DatagenBackendError


@click.command(
    "replace-part-set",
    help=(
        "Replace a verified datagen part set with another verified set while offline.\n"
        "\n"
        "Both directories must be siblings, hold a verified part set, and have no readers\n"
        "or staging in progress. The old set is renamed beside them as a backup and is\n"
        "never deleted. An interrupted replacement is journaled and must be finished or\n"
        "undone with --recover before anything else touches either set.\n"
        "\n"
        "A killed worker can leave a .part-attempt-* directory. Stop workers and retries on all hosts, "
        "then move only the confirmed abandoned directory outside the dataset. Verify both sets again.\n"
        "\n"
        "\b\n"
        "Examples:\n"
        "    benchbox replace-part-set ./data/tpch_100 --with ./data/tpch_100_new \\\n"
        "        --expect-manifest-sha256 <sha256 of the old manifest> --readers-stopped\n"
        "    benchbox replace-part-set ./data/tpch_100 --recover complete --readers-stopped"
    ),
)
@click.argument("current", type=click.Path(path_type=Path))
@click.option(
    "--with",
    "replacement",
    type=click.Path(path_type=Path),
    help="Verified sibling part set that becomes the dataset.",
)
@click.option(
    "--expect-manifest-sha256",
    "expected_sha256",
    help="SHA-256 of the current set's manifest file, as seen when you chose to replace it.",
)
@click.option(
    "--readers-stopped",
    is_flag=True,
    help="Confirm every process reading either set has stopped.",
)
@click.option(
    "--recover",
    type=click.Choice(["complete", "rollback"]),
    help="Finish or undo an interrupted replacement of CURRENT instead of starting one.",
)
def replace_part_set(
    current: Path,
    replacement: Path | None,
    expected_sha256: str | None,
    readers_stopped: bool,
    recover: str | None,
) -> None:
    if recover is not None and (replacement is not None or expected_sha256 is not None):
        raise click.UsageError("--recover takes only CURRENT and --readers-stopped.")
    if recover is None and (replacement is None or expected_sha256 is None):
        raise click.UsageError("Replacing a part set requires --with and --expect-manifest-sha256.")
    try:
        if recover is not None:
            result = recover_part_replace(current, recover, readers_stopped=readers_stopped)
        else:
            result = replace_set(
                current,
                replacement,
                expected_manifest_sha256=expected_sha256,
                readers_stopped=readers_stopped,
            )
    except (DatagenBackendError, OSError) as exc:
        console.print(f"[red]❌ {escape(str(exc))}[/red]")
        sys.exit(ExitCode.ERROR)
    if result.backup is None:
        console.print(f"Rolled back; {result.current} is the original part set")
    else:
        console.print(f"Replaced {result.current}; previous set kept at {result.backup}")


__all__ = ["replace_part_set"]
