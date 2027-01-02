from __future__ import annotations

import json
import sys
from importlib.metadata import version
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from compare_warehouses import NATURAL_KEYS

from benchbox.core.tpcdi.audit import load_audit_table, run_audit
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.hooks import default_runtime
from benchbox.core.tpcdi.phases import run_historical_load, run_incremental_update, run_initialization
from benchbox.core.tpcdi.result_block import _etl_evidence
from benchbox.core.tpcdi.visibility import VISIBILITY_1, VISIBILITY_2, VisibilityRunner

TABLES = (*NATURAL_KEYS, "dimessages", "audit")


def snapshot(connection: duckdb.DuckDBPyConnection, staging: Path, target: Path) -> None:
    present = {name.lower(): name for (name,) in connection.execute("SHOW TABLES").fetchall()}
    connection.execute(f"ATTACH '{target}' AS snap")
    for table in TABLES:
        name = present[table]
        connection.execute(f'CREATE TABLE snap."{name}" AS SELECT * FROM main."{name}"')
    connection.execute("DETACH snap")
    copy = duckdb.connect(str(target))
    corrections, not_stored = load_audit_table(copy, staging)
    copy.close()
    print(target.name, "answer-key corrections", corrections, "dvalues not stored", len(not_stored), flush=True)


NUMBER_LIKE_REFERENCES = """
SELECT
  rectype,
  count(*) AS references,
  count(*) FILTER (WHERE regexp_full_match(reference, '[0-9]{1,18}')) AS digits_only,
  count(*) FILTER (
    WHERE TRY_CAST(reference AS BIGINT) IS NOT NULL AND NOT regexp_full_match(reference, '[0-9]{1,18}')
  ) AS matched_differently_before_5655
FROM (
  SELECT rectype, trim(substring(value, CASE rectype WHEN 'SEC' THEN 143 ELSE 169 END, 60)) AS reference
  FROM FinWire
  WHERE rectype IN ('SEC', 'FIN')
)
GROUP BY rectype
ORDER BY rectype
"""


def observe(visibility: VisibilityRunner, kind: str) -> None:
    execution = visibility._run(kind, "comparison")
    if not execution.ok:
        raise RuntimeError(execution.as_dict())


def main(run: Path, scale: int) -> None:
    result = TPCDIBenchmark(scale_factor=scale, output_dir=run / "generated").generate_source_data()
    staging = Path(result.output_dir)
    (run / "staging_path").write_text(str(staging), encoding="utf-8")
    info = {
        "scale": scale,
        "manifest_hash": result.manifest_hash,
        "provider": result.provider,
        "benchbox_datagen": version("benchbox-datagen"),
        "duckdb": duckdb.__version__,
        "etl": _etl_evidence(default_runtime().profile),
    }
    print(json.dumps(info, indent=2, default=str), flush=True)
    (run / "export" / "info.json").write_text(json.dumps(info, default=str), encoding="utf-8")

    connection = duckdb.connect(str(run / "benchbox.duckdb"))
    run_initialization(connection)
    run_historical_load(connection, staging, allow_third_party_extensions=True)
    print("company references", connection.execute(NUMBER_LIKE_REFERENCES).fetchall(), flush=True)
    visibility = VisibilityRunner(connection.cursor(), default_runtime())
    observe(visibility, VISIBILITY_1)
    snapshot(connection, staging, run / "export" / "benchbox_s1.duckdb")
    run_incremental_update(connection, staging, 2)
    observe(visibility, VISIBILITY_2)
    snapshot(connection, staging, run / "export" / "benchbox_s2.duckdb")
    run_incremental_update(connection, staging, 3)
    observe(visibility, VISIBILITY_1)
    visibility.close()
    snapshot(connection, staging, run / "export" / "benchbox_s3.duckdb")
    outcome = run_audit(connection, staging, latest_batch=3)
    results = [row.result for row in outcome.results]
    print("benchbox official audit:", results.count("OK"), "OK of", len(results), flush=True)
    connection.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]), int(sys.argv[2]))
