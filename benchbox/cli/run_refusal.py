from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import NoReturn

import click

from benchbox.cli.exit_codes import ExitCode
from benchbox.core.results.subscale_policy import normalize_tpc_benchmark_id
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
    mode: str | None = None,
    table_mode: str | None = None,
) -> None:
    if platform and normalize_tpc_benchmark_id(benchmark) == "tpcdi":
        from benchbox.cli.platform import get_platform_alias_mode, normalize_platform_name
        from benchbox.platforms.clickhouse.deployment_mode import CLICKHOUSE_LEGACY_SELECTOR_MAP

        mode = mode or get_platform_alias_mode(platform)
        platform = normalize_platform_name(CLICKHOUSE_LEGACY_SELECTOR_MAP.get(platform.lower(), platform))
    try:
        refuse_unsupported_run(
            benchmark,
            platform=platform,
            phases=phases,
            iterations=iterations,
            official=official,
            mode=mode,
            table_mode=table_mode,
        )
    except RunRefusedError as exc:
        exit_run_refused(exc)
