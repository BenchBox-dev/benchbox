from __future__ import annotations

from types import SimpleNamespace

import pytest

from benchbox.core.results.comparison_modes import (
    CONFIG_CAPTURE_CURRENT,
    CONFIG_CAPTURE_MCP_BEFORE_PARITY,
    CONFIG_CAPTURE_VERSION,
    RUN_MODE_FIELDS,
    IncomparableModesError,
    bundle_config_capture,
    bundle_maintenance_method,
    bundle_mode_differences,
    bundle_timing_method,
    modes_comparable,
    require_comparable_modes,
    results_config_capture,
    results_maintenance_method,
    results_mode_differences,
    results_timing_method,
    stored_timing_method,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

NEW = "dsdgen_refresh_sets"
LEGACY = "synthetic_rows"


def _bundle(run_method: str | None = None, phase: dict | None = None) -> dict:
    bundle: dict = {"run": {}, "phases": {}}
    if run_method is not None:
        bundle["run"]["maintenance_method"] = run_method
    if phase is not None:
        bundle["phases"]["maintenance_test"] = phase
    return bundle


def _results(phase_method: str | None, with_phase: bool = True) -> SimpleNamespace:
    phase = SimpleNamespace(maintenance_method=phase_method) if with_phase else None
    return SimpleNamespace(execution_phases=SimpleNamespace(maintenance_test=phase))


def test_run_mode_fields_include_maintenance_method():
    assert any(field.read is bundle_maintenance_method for field in RUN_MODE_FIELDS)
    assert any(field.name == "maintenance method" for field in RUN_MODE_FIELDS)


def test_run_maintenance_method_wins_over_phase():
    bundle = _bundle(NEW, {"status": "COMPLETED", "maintenance_method": LEGACY})
    assert bundle_maintenance_method(bundle) == NEW


def test_phase_without_method_is_legacy():
    assert bundle_maintenance_method(_bundle(phase={"status": "COMPLETED"})) == LEGACY


def test_phase_method_is_used_without_run_method():
    assert bundle_maintenance_method(_bundle(phase={"status": "COMPLETED", "maintenance_method": NEW})) == NEW


def test_not_run_phase_has_no_method():
    assert bundle_maintenance_method(_bundle(phase={"status": "NOT_RUN"})) is None


def test_missing_phase_has_no_method():
    assert bundle_maintenance_method(_bundle()) is None
    assert bundle_maintenance_method({}) is None


def test_different_methods_differ():
    differences = bundle_mode_differences(_bundle(NEW), _bundle(LEGACY))
    assert len(differences) == 1
    assert "maintenance method differs" in differences[0]
    assert NEW in differences[0]
    assert LEGACY in differences[0]


def test_same_method_is_comparable():
    assert bundle_mode_differences(_bundle(NEW), _bundle(NEW)) == []
    assert modes_comparable(_bundle(NEW), _bundle(NEW))


def test_bundle_without_maintenance_compares_with_either_method():
    assert modes_comparable(_bundle(), _bundle(NEW))
    assert modes_comparable(_bundle(LEGACY), _bundle())


def test_legacy_phase_differs_from_new_method():
    legacy = _bundle(phase={"status": "COMPLETED"})
    assert not modes_comparable(legacy, _bundle(NEW))


def test_require_comparable_modes_raises_for_different_methods():
    with pytest.raises(IncomparableModesError, match="maintenance method differs") as raised:
        require_comparable_modes(_bundle(NEW), _bundle(LEGACY))
    assert raised.value.differences == bundle_mode_differences(_bundle(NEW), _bundle(LEGACY))
    assert str(raised.value).startswith("Runs were measured under different modes")


def test_require_comparable_modes_accepts_same_method():
    require_comparable_modes(_bundle(NEW), _bundle(NEW))


def test_three_results_with_two_methods_report_one_difference():
    differences = results_mode_differences([_results(NEW), _results(LEGACY), _results(None, with_phase=False)])
    assert len(differences) == 1
    assert "maintenance method differs" in differences[0]


def test_three_results_with_one_method_report_nothing():
    assert results_mode_differences([_results(NEW), _results(NEW), _results(None, with_phase=False)]) == []


def test_results_method_reads_execution_phase():
    assert results_maintenance_method(_results(NEW)) == NEW


def test_results_method_is_legacy_when_unrecorded():
    assert results_maintenance_method(_results(None)) == LEGACY


def test_results_method_is_none_without_phase():
    assert results_maintenance_method(_results(None, with_phase=False)) is None
    assert results_maintenance_method(SimpleNamespace(execution_phases=None)) is None


def _timed(method: int | None) -> dict:
    return {"run": {} if method is None else {"timing_method": method}, "phases": {}}


def test_run_mode_fields_include_timing_method():
    assert any(field.name == "timing method" for field in RUN_MODE_FIELDS)


def test_bundle_without_timing_method_is_legacy():
    assert bundle_timing_method(_timed(None)) == "1"
    assert bundle_timing_method(_timed(2)) == "2"


def test_unrecorded_timing_method_compares_with_method_one():
    assert modes_comparable(_timed(None), _timed(1))


def test_different_timing_methods_differ():
    for older in (_timed(1), _timed(None)):
        [difference] = bundle_mode_differences(older, _timed(2))
        assert difference.startswith("timing method differs (1 vs 2): ")
        assert "PySpark and LakeSail DataFrames" in difference


def test_require_comparable_modes_raises_for_different_timing_methods():
    with pytest.raises(IncomparableModesError, match="timing method differs"):
        require_comparable_modes(_timed(2), _timed(1))


def test_results_timing_method_defaults_to_legacy():
    assert results_timing_method(SimpleNamespace(timing_method=None)) == "1"
    assert results_timing_method(SimpleNamespace(timing_method=2)) == "2"
    assert results_timing_method(SimpleNamespace()) == "1"


def test_results_with_two_timing_methods_report_one_difference():
    differences = results_mode_differences(
        [SimpleNamespace(timing_method=2), SimpleNamespace(timing_method=1), SimpleNamespace(timing_method=2)]
    )
    assert len(differences) == 1
    assert "timing method differs" in differences[0]


def test_stored_timing_method_defaults_to_legacy():
    assert stored_timing_method({}) == 1
    assert stored_timing_method({"timing_method": 2}) == 2
    assert stored_timing_method({"timing_method": "2"}) == 1


def _entry_bundle(entry_point: str | None, **config: object) -> dict:
    bundle: dict = {"run": {}, "phases": {}, "config": dict(config)}
    if entry_point is not None:
        bundle["execution"] = {"entry_point": entry_point}
    return bundle


class TestConfigCapture:
    def test_mcp_bundle_without_recorded_compression_or_options_predates_the_parity_fix(self) -> None:
        assert bundle_config_capture(_entry_bundle("mcp")) == CONFIG_CAPTURE_MCP_BEFORE_PARITY

    @pytest.mark.parametrize(
        "config",
        [{"compression": {"type": "zstd"}}, {"platform_options": {"memory_limit": "8GB"}}],
    )
    def test_mcp_bundle_with_recorded_config_is_current(self, config: dict) -> None:
        assert bundle_config_capture(_entry_bundle("mcp", **config)) == CONFIG_CAPTURE_CURRENT

    @pytest.mark.parametrize("entry_point", ["cli", None])
    def test_other_entry_points_are_current(self, entry_point: str | None) -> None:
        assert bundle_config_capture(_entry_bundle(entry_point)) == CONFIG_CAPTURE_CURRENT

    def test_pre_fix_mcp_bundle_is_not_comparable_with_a_cli_bundle(self) -> None:
        differences = bundle_mode_differences(_entry_bundle("mcp"), _entry_bundle("cli", compression={"type": "zstd"}))

        assert differences == ["run configuration capture differs (mcp-before-config-parity vs current)"]

    def test_pre_fix_mcp_bundle_is_not_comparable_with_a_current_mcp_bundle(self) -> None:
        assert not modes_comparable(_entry_bundle("mcp"), _entry_bundle("mcp", platform_options={"a": 1}))

    def test_current_mcp_bundle_with_no_recorded_config_is_comparable_with_a_cli_bundle(self) -> None:
        current = _entry_bundle("mcp")
        current["execution"]["config_capture"] = CONFIG_CAPTURE_VERSION
        cli = _entry_bundle("cli")
        cli["execution"]["config_capture"] = CONFIG_CAPTURE_VERSION

        assert bundle_config_capture(current) == CONFIG_CAPTURE_CURRENT
        assert modes_comparable(cli, current)

    def test_pre_fix_mcp_bundle_is_still_refused_against_a_current_mcp_bundle_with_no_recorded_config(self) -> None:
        current = _entry_bundle("mcp")
        current["execution"]["config_capture"] = CONFIG_CAPTURE_VERSION

        assert bundle_mode_differences(_entry_bundle("mcp"), current) == [
            "run configuration capture differs (mcp-before-config-parity vs current)"
        ]

    def test_two_pre_fix_mcp_bundles_stay_comparable(self) -> None:
        assert modes_comparable(_entry_bundle("mcp"), _entry_bundle("mcp"))

    def test_live_results_are_current(self) -> None:
        assert results_config_capture(SimpleNamespace()) == CONFIG_CAPTURE_CURRENT


def _policy(policy: str | None) -> dict:
    return {"benchmark": {} if policy is None else {"power_stream_policy": policy}}


class TestPowerSequence:
    @pytest.mark.parametrize("warm", [None, "fixed-stream-0", "per-iteration-stream"])
    def test_a_spec_sequence_run_is_refused_against_a_warm_run(self, warm) -> None:
        assert bundle_mode_differences(_policy(warm), _policy("spec-sequence")) == [
            "power sequence differs (warm vs spec-sequence)"
        ]

    @pytest.mark.parametrize(
        ("baseline", "current"),
        [(None, "fixed-stream-0"), ("fixed-stream-0", "per-iteration-stream"), ("spec-sequence", "spec-sequence")],
    )
    def test_runs_in_the_same_power_sequence_stay_comparable(self, baseline, current) -> None:
        assert modes_comparable(_policy(baseline), _policy(current))

    def test_live_results_report_their_power_sequence(self) -> None:
        results = [SimpleNamespace(power_stream_policy="spec-sequence"), SimpleNamespace(power_stream_policy=None)]
        assert results_mode_differences(results) == ["power sequence differs (spec-sequence vs warm)"]
