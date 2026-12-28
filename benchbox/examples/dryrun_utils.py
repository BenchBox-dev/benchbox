from __future__ import annotations

from pathlib import Path

from benchbox.core.dryrun import DryRunExecutor
from benchbox.core.results.display import print_dry_run_summary
from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig, DryRunResult
from benchbox.core.system import SystemProfiler


def ensure_output_directory(path: Path) -> Path:

    resolved = Path(path).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(f"Dry run output path must be a directory: {resolved}")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def execute_example_dry_run(
    *,
    benchmark_config: BenchmarkConfig,
    database_config: DatabaseConfig | None,
    output_dir: Path,
    filename_prefix: str,
) -> tuple[DryRunResult, dict[str, Path]]:

    destination = ensure_output_directory(output_dir)

    executor = DryRunExecutor(destination)
    system_profile = SystemProfiler().get_system_profile()

    result = executor.execute_dry_run(
        benchmark_config=benchmark_config,
        system_profile=system_profile,
        database_config=database_config,
    )

    if result.warnings:
        target_name = benchmark_config.name.lower()
        filtered_warnings = []
        for warning in result.warnings:
            extracted = None
            marker = "benchmark '"
            if marker in warning:
                start = warning.find(marker) + len(marker)
                end = warning.find("'", start)
                if end != -1:
                    extracted = warning[start:end].lower()
            if extracted and extracted != target_name:
                continue
            filtered_warnings.append(warning)
        result.warnings = filtered_warnings

    saved_files = executor.save_dry_run_results(result, filename_prefix)
    print_dry_run_summary(result, destination, saved_files=saved_files)

    return result, saved_files


__all__ = [
    "ensure_output_directory",
    "execute_example_dry_run",
]
