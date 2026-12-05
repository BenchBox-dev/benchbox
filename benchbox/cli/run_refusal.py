from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import NoReturn

import click

from benchbox.cli.exit_codes import ExitCode
from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run


def exit_run_refused(exc: RunRefusedError) -> NoReturn:
    click.echo(str(exc), err=True)
    sys.exit(ExitCode.USAGE)


def exit_if_run_refused(
    benchmark: str | None,
    *,
    platform: str | None = None,
    phases: str | Iterable[str] | None = None,
    iterations: int | None = None,
    official: bool = False,
) -> None:
    try:
        refuse_unsupported_run(benchmark, platform=platform, phases=phases, iterations=iterations, official=official)
    except RunRefusedError as exc:
        exit_run_refused(exc)
