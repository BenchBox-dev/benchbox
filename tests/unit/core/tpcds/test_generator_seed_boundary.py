from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.tpc_spec import apply_load_end_seed, generator_seed, load_end_seed

pytestmark = [pytest.mark.unit, pytest.mark.fast]

DECEMBER_END = datetime(2026, 12, 7, 21, 30, 25, 400000)
DECEMBER_STAMP = 12072130254


def _in_range(seed: int) -> bool:
    return 0 <= seed <= 2**31 - 2


def test_the_recorded_official_seed_is_the_unfolded_load_end_stamp() -> None:
    options: dict = {}
    with patch("benchbox.core.tpc_spec.datetime") as clock:
        clock.now.return_value = DECEMBER_END
        assert apply_load_end_seed(options, "tpcds", official=True) is True

    assert load_end_seed("tpcds", DECEMBER_END) == DECEMBER_STAMP
    assert options["seed"] == DECEMBER_STAMP


def test_folding_keeps_in_range_seeds_and_brings_the_december_stamp_into_range() -> None:
    assert generator_seed(None) is None
    assert generator_seed(42) == 42
    assert generator_seed(2**31 - 2) == 2**31 - 2
    folded = generator_seed(DECEMBER_STAMP)
    assert _in_range(folded)
    assert folded == generator_seed(DECEMBER_STAMP)


def test_native_query_and_stream_generation_receive_an_in_range_seed() -> None:
    from benchbox.core.tpcds.native_dsqgen import NativeDSQGen

    generator = NativeDSQGen()
    library = MagicMock()
    library.generate_query.return_value = ("SELECT 1", [], False)
    library.generate_tpcds_streams.return_value = (None, [])
    generator._library = library

    generator.generate(1, seed=DECEMBER_STAMP + 1000, scale_factor=1.0)
    generator.generate_streams(2, scale_factor=1.0, seed=DECEMBER_STAMP, dialect="netezza")

    assert _in_range(library.generate_query.call_args.args[5])
    assert _in_range(library.generate_tpcds_streams.call_args.args[4])


def test_native_refresh_generation_receives_an_in_range_seed(tmp_path: Path) -> None:
    from benchbox.core.tpcds.refresh_data import generate_refresh_sets
    from benchbox.utils.datagen_backend import BoundDatagenBackend

    backend = MagicMock(spec=BoundDatagenBackend)
    backend.is_native = True
    library = MagicMock()
    with patch("benchbox.utils.native_datagen.load_benchbox_datagen", return_value=library):
        try:
            generate_refresh_sets(0.01, 1, 1, tmp_path / "out", DECEMBER_STAMP, backend=backend)
        except Exception:
            pass

    assert _in_range(library.write_refresh.call_args.kwargs["rng_seed"])


def test_legacy_dsqgen_commands_receive_an_in_range_seed() -> None:
    from benchbox.core.tpcds.c_tools import DSQGenBinary

    fake = MagicMock()
    fake.dsqgen_path = Path("dsqgen")
    fake._resolve_template_arg.return_value = "query1.tpl"

    cmd, option = DSQGenBinary._build_dsqgen_cmd(fake, 1, None, DECEMBER_STAMP, 1.0, "netezza", False)

    assert _in_range(int(cmd[cmd.index(f"{option}RNGSEED") + 1]))


def test_legacy_dsqgen_streams_and_dsdgen_refresh_receive_an_in_range_seed(tmp_path: Path) -> None:
    from benchbox.core.tpcds import streams
    from benchbox.core.tpcds.generator.runner import DsdgenRunnerMixin as TPCDSGeneratorRunner

    captured: list[list[str]] = []

    def record(cmd, *args, **kwargs):
        captured.append([str(part) for part in cmd])
        raise RuntimeError("stop after capture")

    templates = tmp_path / "templates"
    templates.mkdir()
    with (
        patch.object(streams, "_resolve_dsqgen_binary_and_templates", return_value=(tmp_path, templates)),
        patch.object(streams, "_stage_dsqgen_streams_workdir", return_value={}),
        patch.object(streams.subprocess, "run", side_effect=record),
        patch.object(Path, "exists", return_value=True),
    ):
        try:
            streams.generate_dsqgen_streams(2, 1.0, DECEMBER_STAMP)
        except Exception:
            pass
    command = next(cmd for cmd in captured if any(part.endswith("RNGSEED") for part in cmd))
    assert _in_range(int(command[[p.endswith("RNGSEED") for p in command].index(True) + 1]))

    runner = MagicMock()
    runner.dsdgen_exe = Path("dsdgen")
    TPCDSGeneratorRunner.generate_refresh_set(runner, 1, tmp_path / "refresh", DECEMBER_STAMP)
    args = runner._run_file_based_dsdgen.call_args.args[1]
    assert _in_range(int(args[[a.endswith("rngseed") or a.endswith("RNGSEED") for a in args].index(True) + 1]))
