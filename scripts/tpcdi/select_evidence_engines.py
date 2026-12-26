#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from benchbox.core.results.corpus_rule import tpcdi_evidence_key
from benchbox.core.tpcdi.ci_cells import admitted_ci_cells
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME
from scripts.publication.check_tpcdi_digest_acceptance import CHECKOUT_ROOT, DATA_PATH, current_digests
from scripts.tpcdi.compare_cross_engine import compared_engines

EVERY_ENGINE = None
EXPRESSION = ("datafusion-df", "polars-df", "pyspark-df")
PANDAS = ("dask-df", "pandas-df")
SPARK = ("pyspark", "pyspark-df")
CLICKHOUSE = ("clickhouse-local", "clickhouse-server")
POSTGRES = ("cedardb", "ducklake", "postgresql")
MYSQL_WIRE = ("databend", "doris", "starrocks")

RULES: tuple[tuple[str, tuple[str, ...] | None], ...] = (
    ("benchbox/core/tpcdi/sources/downsample.py", ()),
    ("benchbox/core/tpcdi/**", EVERY_ENGINE),
    ("benchbox/core/dataframe/window_spec.py", EXPRESSION),
    ("benchbox/platforms/dataframe/expression_family.py", EXPRESSION),
    ("benchbox/platforms/dataframe/unified_frame.py", EXPRESSION),
    ("benchbox/platforms/dataframe/datafusion_identifiers.py", EXPRESSION),
    ("benchbox/platforms/dataframe/polars_df.py", EXPRESSION),
    ("benchbox/platforms/dataframe/datafusion_df*.py", ("datafusion-df",)),
    ("benchbox/platforms/dataframe/polars_tpcdi.py", ("polars-df",)),
    ("benchbox/platforms/dataframe/pandas_df_tpcdi.py", ("pandas-df",)),
    ("benchbox/platforms/dataframe/pandas_df.py", PANDAS),
    ("benchbox/platforms/dataframe/pandas_family*.py", PANDAS),
    ("benchbox/platforms/dataframe/unified_pandas_frame.py", PANDAS),
    ("benchbox/platforms/dataframe/dask_df*.py", ("dask-df",)),
    ("benchbox/platforms/dataframe/pyspark_df*.py", ("pyspark-df",)),
    ("benchbox/platforms/dataframe/*_tpcdi.py", EVERY_ENGINE),
    ("benchbox/platforms/pyspark/**", SPARK),
    ("benchbox/platforms/_spark_helpers.py", SPARK),
    ("benchbox/platforms/spark.py", SPARK),
    ("benchbox/platforms/pyspark_tpcdi.py", ("pyspark",)),
    ("benchbox/platforms/spark_sql_tpcdi.py", ("pyspark",)),
    ("benchbox/platforms/shadow_publication_tpcdi.py", ("pyspark", "trino")),
    ("benchbox/platforms/trino*.py", ("trino",)),
    ("benchbox/platforms/presto_trino_*.py", ("trino",)),
    ("benchbox/platforms/clickhouse_server*.py", ("clickhouse-server",)),
    ("benchbox/platforms/clickhouse_local*.py", CLICKHOUSE),
    ("benchbox/platforms/clickhouse/**", CLICKHOUSE),
    ("benchbox/platforms/cedardb.py", ("cedardb",)),
    ("benchbox/platforms/postgresql_tpcdi.py", ("cedardb", "postgresql")),
    ("benchbox/platforms/postgresql*.py", POSTGRES),
    ("benchbox/platforms/ducklake*.py", ("ducklake",)),
    ("benchbox/platforms/hardcharger*.py", ("hardcharger",)),
    ("benchbox/platforms/gizmosql*.py", ("gizmosql",)),
    ("benchbox/platforms/datafusion.py", ("datafusion",)),
    ("benchbox/platforms/datafusion_tpcdi.py", ("datafusion",)),
    ("benchbox/platforms/base/mysql_wire.py", ("databend", "datafusion", "doris", "starrocks")),
    ("benchbox/platforms/mysql_wire_tpcdi.py", MYSQL_WIRE),
    ("benchbox/platforms/starrocks/**", ("clickhouse-server", "doris", "starrocks")),
    ("benchbox/platforms/starrocks_tpcdi.py", ("starrocks",)),
    ("benchbox/platforms/stream_load_labels.py", ("doris", "starrocks")),
    ("benchbox/platforms/doris*.py", ("doris",)),
    ("benchbox/platforms/databend*.py", ("databend",)),
    ("benchbox/platforms/databend/**", ("databend",)),
    ("benchbox/platforms/duckdb*.py", EVERY_ENGINE),
    ("benchbox/platforms/base/connection_*.py", EVERY_ENGINE),
    ("benchbox/platforms/*_tpcdi.py", EVERY_ENGINE),
    ("benchbox/sql_compat/rules/query_adapter/cedardb_tpcdi_rewrites.py", ("cedardb",)),
    ("benchbox/sql_compat/rules/query_adapter/clickhouse_local_tpcdi_rewrites.py", CLICKHOUSE),
    ("benchbox/sql_compat/rules/query_adapter/clickhouse_server_tpcdi_rewrites.py", ("clickhouse-server",)),
    ("benchbox/sql_compat/rules/query_adapter/dask_df_tpcdi_rewrites.py", ("dask-df",)),
    ("benchbox/sql_compat/rules/query_adapter/databend_tpcdi_rewrites.py", ("databend",)),
    ("benchbox/sql_compat/rules/query_adapter/datafusion_df_tpcdi_rewrites.py", ("datafusion-df",)),
    ("benchbox/sql_compat/rules/query_adapter/datafusion_tpcdi_rewrites.py", ("datafusion",)),
    ("benchbox/sql_compat/rules/query_adapter/doris_tpcdi_rewrites.py", ("doris",)),
    ("benchbox/sql_compat/rules/query_adapter/ducklake_tpcdi_rewrites.py", ("ducklake",)),
    ("benchbox/sql_compat/rules/query_adapter/gizmosql_tpcdi_rewrites.py", ("gizmosql",)),
    ("benchbox/sql_compat/rules/query_adapter/hardcharger_tpcdi_rewrites.py", ("hardcharger",)),
    ("benchbox/sql_compat/rules/query_adapter/pandas_df_tpcdi_rewrites.py", ("pandas-df",)),
    ("benchbox/sql_compat/rules/query_adapter/postgresql_tpcdi_rewrites.py", ("postgresql",)),
    ("benchbox/sql_compat/rules/query_adapter/pyspark_df_tpcdi_rewrites.py", ("pyspark-df",)),
    ("benchbox/sql_compat/rules/query_adapter/pyspark_tpcdi_rewrites.py", ("pyspark",)),
    ("benchbox/sql_compat/rules/query_adapter/starrocks_tpcdi_rewrites.py", ("starrocks",)),
    ("benchbox/sql_compat/rules/query_adapter/trino_tpcdi_rewrites.py", ("trino",)),
    ("benchbox/sql_compat/rules/query_adapter/polars_tpcdi_rewrites.py", ("polars-df",)),
    ("benchbox/sql_compat/rules/query_adapter/*_tpcdi_rewrites.py", EVERY_ENGINE),
    ("docker/clickhouse/**", ("clickhouse-server",)),
    ("docker/cedardb/**", ("cedardb",)),
    ("docker/databend/**", ("databend",)),
    ("docker/doris/**", ("doris",)),
    ("docker/postgresql/**", ("postgresql",)),
    ("docker/starrocks/**", ("starrocks",)),
    ("docker/trino/**", ("trino",)),
    ("_sources/tpc-di/*.sql", EVERY_ENGINE),
    ("benchbox/sql_compat/rules/schema_emit/tpcdi_ddl.py", EVERY_ENGINE),
    ("benchbox/_vendor/**", EVERY_ENGINE),
    ("benchbox/utils/dialect_utils.py", EVERY_ENGINE),
    ("scripts/generate_corpus_rule_data.py", EVERY_ENGINE),
    ("scripts/tpcdi/check_sf3_evidence.py", EVERY_ENGINE),
    ("scripts/tpcdi/check_subscale_result.py", EVERY_ENGINE),
    ("scripts/tpcdi/compare_cross_engine.py", EVERY_ENGINE),
    ("scripts/tpcdi/compare_warehouses.py", EVERY_ENGINE),
    ("scripts/tpcdi/local_server.py", EVERY_ENGINE),
    ("scripts/tpcdi/select_evidence_engines.py", EVERY_ENGINE),
    (".github/actions/tpcdi-engine/**", EVERY_ENGINE),
    (".github/workflows/tpcdi-sf3-evidence.yml", EVERY_ENGINE),
)
BEHAVIOR_ROOTS = (".github/", "_sources/", "benchbox/", "docker/", "scripts/", "pyproject.toml", "uv.lock")


def _pattern(glob: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*|\*)", glob)
    return re.compile("".join({"**": ".*", "*": "[^/]*"}.get(part, re.escape(part)) for part in parts))


def engines_for_paths(changed: list[str]) -> list[str]:
    everything = compared_engines()
    selected: set[str] = set()
    recognized = False
    for path in changed:
        for glob, engines in RULES:
            if _pattern(glob).fullmatch(path):
                if engines is EVERY_ENGINE:
                    return everything
                selected.update(engines)
                recognized = True
                break
        else:
            if path.startswith(BEHAVIOR_ROOTS):
                return everything
    if not recognized:
        return everything
    return [engine for engine in everything if engine in selected]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, encoding="utf-8").stdout


def _split_digests(text: str) -> tuple[dict[str, list[str]], str]:
    try:
        data = json.loads(text)
        accepted = data["tpcdi_etl"].pop("accepted_sql_sha256")
        for key, digests in accepted.items():
            if not isinstance(digests, list) or not all(isinstance(digest, str) for digest in digests):
                raise ValueError(f"{DATA_PATH}: {key} is not a list of digests")
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"{DATA_PATH} is malformed: {error!r}") from error
    return accepted, json.dumps(data, sort_keys=True)


def digest_only_engines(before_text: str, after_text: str) -> list[str] | None:
    before, before_rest = _split_digests(before_text)
    after, after_rest = _split_digests(after_text)
    engines = {tpcdi_evidence_key(*cell.key): (cell.run_platform, cell.execution_mode) for cell in admitted_ci_cells()}
    changed = [key for key in after if after[key] != before.get(key)]
    unknown = sorted(set(changed) - set(engines))
    if unknown:
        raise ValueError(f"{DATA_PATH}: no admitted TPC-DI engine for {', '.join(unknown)}")
    if before_rest != after_rest or set(before) - set(after):
        return None
    current = current_digests()
    for key in changed:
        accepted = before.get(key)
        if (
            accepted is None
            or engines[key][1] != EXECUTION_DATAFRAME
            or after[key][: len(accepted)] != accepted
            or set(after[key][len(accepted) :]) != {current[key]}
        ):
            return None
    selected = [engines[key][0] for key in changed]
    if not selected:
        raise ValueError(f"{DATA_PATH} changed, but it adds no digest, so no engine is selected")
    return selected


def evidence_engines(root: Path, base: str | None) -> list[str]:
    if not base:
        return compared_engines()
    changed = _git(root, "diff", "--no-renames", "--name-only", "-z", base, "HEAD").split("\0")
    changed = [path for path in changed if path]
    if DATA_PATH not in changed:
        return engines_for_paths(changed)
    selected = digest_only_engines(
        _git(root, "show", f"{base}:{DATA_PATH}"), (root / DATA_PATH).read_text(encoding="utf-8")
    )
    return selected if selected is not None and changed == [DATA_PATH] else compared_engines()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List the engines that TPC-DI evidence runs against DuckDB.")
    parser.add_argument("--base", help="Commit the pull request was merged onto; without it every engine runs.")
    args = parser.parse_args(argv)
    try:
        selected = evidence_engines(CHECKOUT_ROOT, args.base)
    except ValueError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(json.dumps(selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
