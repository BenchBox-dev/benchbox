#!/usr/bin/env python3
from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping
from fnmatch import fnmatchcase

from scripts.publication.check_tpcdi_digest_acceptance import DATA_PATH

CLICKHOUSE = ("clickhouse-local", "clickhouse-server")
EXPRESSION = ("datafusion-df", "lakesail-df", "polars-df", "pyspark-df")
BY_NAME: Mapping[str, tuple[str, ...]] = {
    "cedardb": ("cedardb",),
    "clickhouse": CLICKHOUSE,
    "dask": ("dask-df",),
    "databend": ("databend",),
    "datafusion": ("datafusion", "datafusion-df"),
    "doris": ("doris",),
    "ducklake": ("ducklake",),
    "gizmosql": ("gizmosql",),
    "hardcharger": ("hardcharger",),
    "lakesail": ("lakesail-df",),
    "mysql_wire": ("databend", "datafusion", "doris", "starrocks"),
    "pandas": ("dask-df", "pandas-df"),
    "polars": ("polars-df",),
    "postgresql": ("cedardb", "ducklake", "pg-duckdb", "postgresql"),
    "shadow_publication": ("pyspark", "trino", "velox"),
    "spark": ("lakesail-df", "pyspark", "pyspark-df"),
    "starrocks": ("clickhouse-server", "doris", "starrocks"),
    "trino": ("trino",),
    "velox": ("velox",),
}
RULES: tuple[tuple[str, tuple[str, ...] | None], ...] = (
    *((f"benchbox/platforms/**{name}**", engines) for name, engines in BY_NAME.items()),
    *((f"benchbox/sql_compat/**/{name}*_tpcdi*", engines) for name, engines in BY_NAME.items()),
    *((f"benchbox/sql_compat/rules/ddl_optimize/{name}*", engines) for name, engines in BY_NAME.items()),
    *((f"docker/{name}/**", BY_NAME[name]) for name in ("cedardb", "databend", "doris", "starrocks", "trino", "velox")),
    ("docker/clickhouse/**", ("clickhouse-server",)),
    ("benchbox/platforms/_spark_helpers.py", ("velox",)),
    ("benchbox/platforms/*spark*_tpcdi.py", ("velox",)),
    ("docker/postgresql/**", ("postgresql",)),
    ("docker/postgres-extensions/docker-compose.pg-duckdb.yaml", ("pg-duckdb",)),
    ("benchbox/core/dataframe/window_spec.py", (*EXPRESSION, *BY_NAME["pandas"])),
    ("benchbox/platforms/dataframe/datafusion_identifiers.py", EXPRESSION),
    ("benchbox/platforms/dataframe/expression_family.py", EXPRESSION),
    ("benchbox/platforms/dataframe/polars_df.py", EXPRESSION),
    ("benchbox/platforms/dataframe/unified_frame.py", EXPRESSION),
    ("benchbox/utils/polars_collection.py", EXPRESSION),
    ("benchbox/platforms/spark_effective_config.py", (*CLICKHOUSE, "velox")),
    ("scripts/tpcdi/local_server.py", ("gizmosql", "hardcharger", "lakesail-df")),
    ("benchbox/platforms/stream_load_labels.py", BY_NAME["starrocks"]),
    *(
        (glob, None)
        for glob in (
            ".github/actions/tested-base/**",
            ".github/actions/tpcdi-engine/**",
            ".github/workflows/tpcdi-sf3-evidence.yml",
            "benchbox/_binaries/tpc-di/**",
            "benchbox/_vendor/**",
            "benchbox/core/tpcdi/schema_specs.yaml",
            "benchbox/*duckdb*",
            "benchbox/base.py",
            "benchbox/core/config.py",
            "benchbox/core/data_organization/**",
            "benchbox/core/dataframe/query_resolution.py",
            "benchbox/core/deployment.py",
            "benchbox/core/execution_engine.py",
            "benchbox/core/execution_variant.py",
            "benchbox/core/native_organization.py",
            "benchbox/core/platform_manifest.py",
            "benchbox/core/platform_registry.py",
            "benchbox/core/run_service.py",
            "benchbox/core/results/corpus_rule.py",
            "benchbox/core/results/models.py",
            "benchbox/core/results/status.py",
            "benchbox/platforms/base/**",
            "benchbox/platforms/dataframe/*mixin.py",
            "benchbox/platforms/dataframe/shared_loading.py",
            "benchbox/sql_compat/rules/schema_emit/**",
            "benchbox/utils/*datagen*",
            "benchbox/utils/clock.py",
            "benchbox/utils/compression.py",
            "benchbox/utils/delta_export.py",
            "benchbox/utils/dialect_utils.py",
            "benchbox/utils/generation_marker.py",
            "benchbox/utils/path_utils.py",
            "benchbox/utils/run_deadline.py",
            "benchbox/utils/runtime_env.py",
            "scripts/generate_corpus_rule_data.py",
            "scripts/publication/check_tpcdi_digest_acceptance.py",
            "scripts/tpcdi/compare_*",
        )
    ),
)
TPCDI_CODE = ("_sources/tpc-di/**", "benchbox/*tpcdi*", "scripts/tpcdi/**")


def engines_of(path: str) -> set[str] | None:
    matched = [engines for glob, engines in RULES if fnmatchcase(path, glob)]
    if None in matched or (not matched and any(fnmatchcase(path, glob) for glob in TPCDI_CODE)):
        return None
    return set().union(*matched)


def engines_for_paths(changed: list[str], everything: list[str]) -> list[str]:
    selected: set[str] = set()
    for path in changed:
        engines = engines_of(path)
        if engines is None:
            return everything
        selected |= engines
    if selected.difference(everything):
        return everything
    return [engine for engine in everything if engine in selected]


def may_select(changed: list[str]) -> bool:
    return DATA_PATH in changed or any(engines_of(path) != set() for path in changed)


def changed_paths(base: str, root: str = ".") -> list[str]:
    listed = subprocess.run(
        ["git", "-C", root, "diff", "--no-renames", "--name-only", "-z", base, "HEAD"],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout
    return [path for path in listed.split("\0") if path]


if __name__ == "__main__":
    print(f"relevant={str(may_select(changed_paths(sys.argv[1]))).lower()}")
