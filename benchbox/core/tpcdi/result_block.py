from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from benchbox.core.results.corpus_rule import TPCDI_RESULT_LABEL
from benchbox.core.results.tpcdi_audit import TPCDI_AUDIT_ROLE_SUT
from benchbox.core.tpcdi.audit import OK_RESULT, AuditOutcome
from benchbox.core.tpcdi.etl.render import SOURCE_DIALECT
from benchbox.core.tpcdi.etl.staging import ETL_DIR
from benchbox.core.tpcdi.metric import compute_metric
from benchbox.core.tpcdi.phases import PhaseRecord
from benchbox.core.tpcdi.platform_profile import EXECUTION_DATAFRAME, TPCDIPlatformProfile
from benchbox.core.tpcdi.sources.staging import NATIVE_DOWNSAMPLED_PROVIDER, NATIVE_PROVIDER, REPORT_NAME
from benchbox.core.tpcdi.validity import Validity
from benchbox.utils.clock import elapsed_seconds

DATAFRAME_DIR = Path(__file__).resolve().parent / "dataframe"
SCHEMA_SPECS_FILE = Path(__file__).resolve().parent / "schema_specs.yaml"
WINDOW_SPEC_FILE = Path(__file__).resolve().parents[2] / "core/dataframe/window_spec.py"
EXPRESSION_FAMILY_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/expression_family.py"
UNIFIED_FRAME_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/unified_frame.py"
DATAFUSION_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/datafusion_df.py"
DATAFUSION_IDENTIFIERS_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/datafusion_identifiers.py"
POLARS_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/polars_df.py"
PANDAS_FILES = tuple(
    Path(__file__).resolve().parents[2] / f"platforms/dataframe/{name}.py"
    for name in ("pandas_df", "pandas_family_etl", "pandas_family_expr")
)
DASK_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/dask_df.py"
PYSPARK_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/pyspark_df.py"
PYSPARK_SESSION_FILE = Path(__file__).resolve().parents[2] / "platforms/pyspark/session.py"
SPARK_HELPERS_FILE = Path(__file__).resolve().parents[2] / "platforms/_spark_helpers.py"
LAKESAIL_FILE = Path(__file__).resolve().parents[2] / "platforms/dataframe/lakesail_df.py"
EXPRESSION_LAYER = (WINDOW_SPEC_FILE, EXPRESSION_FAMILY_FILE, UNIFIED_FRAME_FILE)
ENGINE_LAYER = {
    "lakesail": (*EXPRESSION_LAYER, PYSPARK_FILE, LAKESAIL_FILE, SPARK_HELPERS_FILE),
    "datafusion": (*EXPRESSION_LAYER, DATAFUSION_FILE, DATAFUSION_IDENTIFIERS_FILE),
    "dask": (WINDOW_SPEC_FILE, DASK_FILE, *PANDAS_FILES[1:]),
    "pandas": (WINDOW_SPEC_FILE, *PANDAS_FILES),
    "polars": (*EXPRESSION_LAYER, POLARS_FILE),
    "pyspark": (*EXPRESSION_LAYER, PYSPARK_FILE, PYSPARK_SESSION_FILE, SPARK_HELPERS_FILE),
}
_ELAPSED_KEYS = ("eh", "ei1", "ei2")
_COMPLETION_KEYS = ("ct0", "ct1", "ct2", "ct3")


class _ETLInputs:
    def __init__(self) -> None:
        provenance = json.loads((ETL_DIR / "PROVENANCE.json").read_bytes())["base"]
        departures = yaml.safe_load((ETL_DIR / "DEPARTURES.yaml").read_bytes())["departures"]
        self.base = f"{provenance['project'].rsplit('/', 1)[-1]}@{provenance['commit'][:7]}"
        self.kept = [row["id"] for row in departures if row["kind"] == "kept"]
        self.sql = hashlib.sha256()
        for path in sorted(ETL_DIR.rglob("*.sql"), key=lambda entry: entry.parts):
            self.sql.update(path.relative_to(ETL_DIR).as_posix().encode())
            self.sql.update(b"\0")
            self.sql.update(path.read_bytes())
            self.sql.update(b"\0")
        self.sql.update(SCHEMA_SPECS_FILE.name.encode())
        self.sql.update(b"\0")
        self.sql.update(SCHEMA_SPECS_FILE.read_bytes().replace(b"\r\n", b"\n"))
        self.sql.update(b"\0")
        self.dataframe: Any = None

    def digest(self, profile: TPCDIPlatformProfile) -> str:
        if profile.execution_mode != EXECUTION_DATAFRAME:
            return self.sql.hexdigest()
        if self.dataframe is None:
            self.dataframe = self.sql.copy()
            files = DATAFRAME_DIR.rglob("*.py")
            for path in sorted(files, key=lambda entry: entry.relative_to(DATAFRAME_DIR).as_posix()):
                self.dataframe.update(f"dataframe/{path.relative_to(DATAFRAME_DIR).as_posix()}".encode())
                self.dataframe.update(b"\0")
                self.dataframe.update(path.read_bytes().replace(b"\r\n", b"\n"))
                self.dataframe.update(b"\0")
        digest = self.dataframe.copy()
        for path in ENGINE_LAYER[profile.platform]:
            digest.update("/".join(path.parts[-3:]).encode())
            digest.update(b"\0")
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
            digest.update(b"\0")
        return digest.hexdigest()


def _etl_evidence(profile: TPCDIPlatformProfile, inputs: _ETLInputs | None = None) -> dict[str, Any]:
    inputs = inputs or _ETLInputs()
    return {
        "base": inputs.base,
        "canonical_dialect": SOURCE_DIALECT,
        "sql_sha256": inputs.digest(profile),
        "platform": profile.platform,
        "strategies": profile.strategy_labels(),
        "departures_kept": inputs.kept,
    }


def _source_evidence(manifest: Mapping[str, Any], staging_unchanged: bool) -> dict[str, Any]:
    source = manifest["source"]
    if source["provider"] not in (NATIVE_PROVIDER, NATIVE_DOWNSAMPLED_PROVIDER):
        raise ValueError(f"TPC-DI source provider {source['provider']!r} is retired and has no result evidence.")
    if source["provider"] == NATIVE_DOWNSAMPLED_PROVIDER:
        return {
            "provider": source["provider"],
            "downsampler_version": source["downsampler_version"],
            "seed": source["seed"],
            "target_scale": source["target_scale"],
            "source_scale_factor": source["source_scale_factor"],
            "source_data_sha256": source["source_data_sha256"],
            "source_library_version": source["source_library_version"],
            "manifest_hash": manifest["manifest_hash"],
            "staging_unchanged": staging_unchanged,
        }
    (report,) = manifest["tables"][REPORT_NAME.removesuffix(".txt")]["formats"]["txt"]
    return {
        "provider": source["provider"],
        "library_version": source["library_version"],
        "report_sha256": report["checksum"],
        "staging_unchanged": staging_unchanged,
    }


def build_tpcdi_evidence(
    manifest: Mapping[str, Any],
    records: tuple[PhaseRecord, PhaseRecord, PhaseRecord, PhaseRecord],
    outcome: AuditOutcome,
    validity: Validity,
    profile: TPCDIPlatformProfile,
    *,
    staging_unchanged: bool,
    audit_engine: str = TPCDI_AUDIT_ROLE_SUT,
    input_layout: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, float | int] | None]:
    counts = manifest["source"]["row_counts"]
    rows = (counts["historical"], counts["incremental_1"], counts["incremental_2"])
    elapsed = tuple(elapsed_seconds(a.completed_mono, b.completed_mono) for a, b in zip(records, records[1:]))
    metric = compute_metric(rows, elapsed[0], elapsed[1], elapsed[2])
    tests_ok = sum(test.evaluable and test.result == OK_RESULT for test in outcome.results)
    validity_block = validity.as_block()
    visibility = validity_block.pop("visibility")
    block = {
        "label": TPCDI_RESULT_LABEL,
        "source": _source_evidence(manifest, staging_unchanged),
        "row_counts": dict(zip(("rh", "ri1", "ri2"), rows, strict=True)),
        "timing": {
            "monotonic_seconds": dict(zip(_ELAPSED_KEYS, elapsed, strict=True)),
            "reported_seconds": dict(zip(_ELAPSED_KEYS, metric.reported, strict=True)),
            "completion_records": dict(
                zip(_COMPLETION_KEYS, (r.completed_at.isoformat() for r in records), strict=True)
            ),
            "below_1800_seconds": any(update.below_1800_seconds for update in validity.updates),
        },
        "answer_key": {
            "defects": list(outcome.corrections),
            "corrections": [{**change, "applied": True} for change in outcome.corrections],
        },
        "etl": _etl_evidence(profile),
        "audit": {
            "engine": audit_engine,
            "sql_sha256": outcome.appendix_sha256,
            "executed_sql_sha256": outcome.executed_sql_sha256,
            "substitutions": list(outcome.pre_steps),
            "approved_modifications": list(outcome.modifications),
            "status": OK_RESULT if tests_ok == len(outcome.results) and tests_ok else outcome.status,
            "tests_total": len(outcome.results),
            "tests_ok": tests_ok,
            "failed": [test.test for test in outcome.failures],
            "excluded": list(outcome.excluded_tests),
            "dvalues_not_stored": list(outcome.dvalues_not_stored),
            "tests": outcome.as_block()["tests"],
        },
        "visibility": visibility,
        "validity": validity_block,
    }
    if input_layout is not None:
        block["source"]["input_layout"] = input_layout
        return block, None
    if block["audit"]["status"] != OK_RESULT or not validity.valid:
        return block, None
    return block, {"th": metric.th, "ti1": metric.ti1, "ti2": metric.ti2, "tpc_di_rps": metric.tpc_di_rps}
