from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.tpcdi.benchmark import TPCDIBenchmark
from benchbox.core.tpcdi.etl.staging import INGEST_STEPS, run_step, step_parameters
from benchbox.core.tpcdi.sources import input_layout
from benchbox.utils.native_datagen import supports_source_parts

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.tpcdi]


def test_native_historical_parts_load_the_same_rows_at_sf3(tmp_path: Path) -> None:
    native = pytest.importorskip("benchbox_datagen")
    if not supports_source_parts(native):
        pytest.skip("requires a parts-capable native generator")
    duckdb = pytest.importorskip("duckdb")
    plain = TPCDIBenchmark(scale_factor=3, output_dir=tmp_path / "plain")
    split = TPCDIBenchmark(
        scale_factor=3,
        output_dir=tmp_path / "split",
        data_organization=DataOrganizationConfig(output_format="text", parts=2),
    )
    baseline = plain.generate_source_data(timeout_seconds=300)
    partitioned = split.generate_source_data(timeout_seconds=300)
    layout = input_layout.prepare(partitioned.output_dir, tmp_path, input_layout.LayoutRequest({}, {}, 2))
    try:
        with duckdb.connect() as connection:
            steps = {Path(step.source).stem: step for step in INGEST_STEPS}
            native_batch = partitioned.output_dir / "Batch1"
            for stem in input_layout.SORTABLE:
                step = steps[stem]
                parts = [native_batch / f"{stem}_{index:02}.txt" for index in range(2)]
                assert not (native_batch / step.source).exists()
                parameters = step_parameters(layout.directory, step, 1)
                assert parameters[step.parameter] == [str(layout.directory / "Batch1" / part.name) for part in parts]
                split_digest = hashlib.sha256()
                for part in parts:
                    with part.open("rb") as handle:
                        while chunk := handle.read(1 << 20):
                            split_digest.update(chunk)
                with (baseline.output_dir / "Batch1" / step.source).open("rb") as handle:
                    assert split_digest.digest() == hashlib.file_digest(handle, "sha256").digest()
                plain_rows = run_step(
                    connection, step, None, step_parameters(baseline.output_dir, step, 1), table_exists=False
                ).rows
                connection.execute(f"ALTER TABLE {step.table} RENAME TO unsplit")
                assert run_step(connection, step, None, parameters, table_exists=False).rows == plain_rows > 0
                assert (
                    connection.execute("DESCRIBE unsplit").fetchall()
                    == connection.execute(f"DESCRIBE {step.table}").fetchall()
                )
                difference = f"FROM unsplit EXCEPT ALL FROM {step.table}"
                assert connection.execute(f"SELECT 1 FROM ({difference}) LIMIT 1").fetchone() is None, stem
                connection.execute("DROP TABLE unsplit")
                connection.execute(f"DROP TABLE {step.table}")
    finally:
        layout.remove()
