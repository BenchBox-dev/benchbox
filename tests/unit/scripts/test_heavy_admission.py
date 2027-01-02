from __future__ import annotations

import dataclasses
import json
import stat
import sys
import types
from pathlib import Path

import pytest

from benchbox.utils import heavy_status, host_lock as hl, resource_limits as rl
from tests.utilities.lock_holder import held_lock

pytestmark = [pytest.mark.unit, pytest.mark.medium]

POLICY = rl.AdmissionPolicy(need_gib=2.0, min_level=35.0, min_free_disk_gib=50.0, hold_seconds=0.0)
HELD = dataclasses.replace(POLICY, hold_seconds=30.0)
DISK_OK = (rl.DiskReading("boot volume", "/", 200.0), rl.DiskReading("output root", "out", 200.0))


def healthy(**overrides: object) -> rl.HostPressure:
    base = rl.HostPressure(
        total_gib=16.0,
        available_gib=6.0,
        swap_used_percent=80.0,
        pressure_level=1,
        memorystatus_level=55,
        disks=DISK_OK,
        vms=(),
    )
    return dataclasses.replace(base, **overrides)


@pytest.mark.parametrize(
    ("overrides", "refused"),
    [
        ({}, False),
        ({"pressure_level": 1}, False),
        ({"pressure_level": 2}, True),
        ({"pressure_level": 4}, True),
        ({"memorystatus_level": 34}, True),
        ({"memorystatus_level": 35}, False),
        ({"available_gib": 1.99}, True),
        ({"available_gib": 2.0}, False),
        ({"disks": (rl.DiskReading("boot volume", "/", 49.9), DISK_OK[1])}, True),
        ({"disks": (DISK_OK[0], rl.DiskReading("output root", "out", 49.9))}, True),
        ({"disks": (rl.DiskReading("boot volume", "/", 50.0), rl.DiskReading("output root", "out", 50.0))}, False),
        ({"swap_used_percent": 99.0}, False),
    ],
)
def test_each_signal_admits_or_refuses_at_its_threshold(overrides: dict[str, object], refused: bool) -> None:
    assert bool(rl.evaluate_admission(healthy(**overrides), POLICY)) is refused


@pytest.mark.parametrize(
    ("load", "cpus", "ratio", "refused"),
    [
        (20.0, 10, 2.0, False),
        (20.1, 10, 2.0, True),
        (80.0, 10, 0.0, False),
        (80.0, None, 2.0, False),
        (None, 10, 2.0, False),
    ],
)
def test_load_average_refuses_only_above_the_ratio(
    load: float | None, cpus: int | None, ratio: float, refused: bool
) -> None:
    policy = dataclasses.replace(POLICY, max_load_ratio=ratio)
    pressure = healthy(load_average_5m=load, cpu_count=cpus)
    refusals = rl.evaluate_admission(pressure, policy)
    assert any("load average" in text for text in refusals) is refused


def test_the_load_ratio_is_read_from_the_environment() -> None:
    assert rl.admission_policy_from_env({rl.MAX_LOAD_RATIO_ENV: "3.5"}).max_load_ratio == 3.5
    assert rl.admission_policy_from_env({}).max_load_ratio == rl.DEFAULT_MAX_LOAD_RATIO


@pytest.mark.parametrize("env", [{"CI": "true"}, {"CI": "true", "GITHUB_ACTIONS": "true"}])
def test_no_runner_marker_switches_the_load_check_off(env: dict[str, str]) -> None:
    assert rl.admission_policy_from_env(env).max_load_ratio == rl.DEFAULT_MAX_LOAD_RATIO
    assert rl.admission_policy_from_env({**env, rl.MAX_LOAD_RATIO_ENV: "0"}).max_load_ratio == 0.0


def test_unmeasured_signals_never_refuse() -> None:
    blind = healthy(
        total_gib=None,
        available_gib=None,
        swap_used_percent=None,
        pressure_level=None,
        memorystatus_level=None,
        disks=(rl.DiskReading("boot volume", "/", None),),
        vms=None,
    )
    assert rl.evaluate_admission(blind, POLICY) == ()
    assert "unmeasured" in rl.format_admission_report(rl.AdmissionResult(True, (), blind), POLICY)


def test_vm_reservations_are_itemized_and_do_not_change_the_decision() -> None:
    vms = (
        rl.VmReservation("machine", "benchbox-agent", "running", 8.0),
        rl.VmReservation("container", "pg", "running", 1.0),
        rl.VmReservation("container", "mystery", None, None),
    )
    plain = healthy()
    loaded = healthy(vms=vms)
    assert rl.evaluate_admission(loaded, POLICY) == rl.evaluate_admission(plain, POLICY) == ()
    report = rl.format_admission_report(rl.AdmissionResult(True, (), loaded), POLICY)
    for fragment in ("machine benchbox-agent [running]: 8.00 GiB", "container pg [running]: 1.00 GiB", "mystery"):
        assert fragment in report
    assert "not subtracted" in report
    refusing = healthy(vms=vms, available_gib=1.0)
    assert rl.evaluate_admission(refusing, POLICY) == rl.evaluate_admission(healthy(available_gib=1.0), POLICY)


CONTAINER_JSON = json.dumps(
    [
        {
            "id": "ss-dev",
            "configuration": {"id": "ss-dev", "resources": {"cpus": 4, "memoryInBytes": 6442450944}},
            "status": {"state": "running"},
        },
        {"id": "odd", "configuration": {"resources": {}}, "status": {}},
    ]
)
MACHINE_JSON = json.dumps([{"id": "benchbox-agent", "status": "running", "memory": 8589934592, "cpus": 4}])


def test_vm_inventory_reads_the_observed_container_and_machine_schemas() -> None:
    outputs = {"list": CONTAINER_JSON, "machine": MACHINE_JSON}

    def runner(argv, timeout):
        return outputs["machine" if "machine" in argv else "list"]

    found = rl.read_vm_reservations(runner, which=lambda name: "/usr/bin/container")
    assert found == (
        rl.VmReservation("container", "ss-dev", "running", 6.0),
        rl.VmReservation("container", "odd", None, None),
        rl.VmReservation("machine", "benchbox-agent", "running", 8.0),
    )


@pytest.mark.parametrize("bad", [None, "not json", "{}"])
def test_a_failed_or_malformed_vm_listing_is_unmeasured(bad: str | None) -> None:
    assert rl.read_vm_reservations(lambda argv, timeout: bad, which=lambda name: "/usr/bin/container") is None


def test_no_container_cli_means_no_vms() -> None:
    assert rl.read_vm_reservations(lambda argv, timeout: None, which=lambda name: None) == ()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell stub")
def test_a_hung_container_cli_degrades_to_unmeasured_within_six_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = tmp_path / "container"
    stub.write_text("#!/bin/sh\nexec sleep 60\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    started = rl.mono_time()
    result = rl.admit_heavy_work(
        POLICY,
        reader=lambda: dataclasses.replace(
            rl.read_host_pressure(roots=[]),
            available_gib=8.0,
            pressure_level=1,
            memorystatus_level=60,
            load_average_5m=0.0,
        ),
    )
    assert rl.elapsed_seconds(started) < 6.0
    assert result.pressure.vms is None
    assert result.admitted and result.refusals == ()


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def mono_time(self) -> float:
        return self.now

    def elapsed_seconds(self, start: float, end: float | None = None) -> float:
        return (self.now if end is None else end) - start

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(rl, "mono_time", fake.mono_time)
    monkeypatch.setattr(rl, "elapsed_seconds", fake.elapsed_seconds)
    monkeypatch.setattr(rl, "_sleep", fake.sleep)
    return fake


def test_a_reading_that_recovers_inside_the_window_admits(clock: FakeClock) -> None:
    readings = iter([healthy(pressure_level=2), healthy(pressure_level=2), healthy()])
    result = rl.admit_heavy_work(POLICY, reader=lambda: next(readings))
    assert result.admitted
    assert result.samples == 3
    assert clock.sleeps == [5.0, 5.0]


def test_a_condition_that_stays_good_for_the_hold_window_admits_after_the_window(clock: FakeClock) -> None:
    result = rl.admit_heavy_work(HELD, reader=lambda: healthy())
    assert result.admitted
    assert result.samples == 7
    assert sum(clock.sleeps) == pytest.approx(30.0)


def test_a_condition_that_dips_inside_the_hold_window_restarts_the_hold(clock: FakeClock) -> None:
    readings = iter([healthy(), healthy(), healthy(pressure_level=2)] + [healthy()] * 20)
    result = rl.admit_heavy_work(HELD, reader=lambda: next(readings))
    assert result.admitted
    assert result.samples == 3 + 7
    assert sum(clock.sleeps) == pytest.approx(10.0 + 5.0 + 30.0)


def test_oscillating_foreign_pressure_is_never_admitted_and_names_the_unstable_hold(clock: FakeClock) -> None:
    flip = iter(([healthy()] * 4 + [healthy(pressure_level=2)]) * 30)
    result = rl.admit_heavy_work(HELD, reader=lambda: next(flip))
    assert not result.admitted
    assert any("did not hold for 30s" in refusal for refusal in result.refusals)
    assert sum(clock.sleeps) <= 60.0 + HELD.hold_seconds


def test_a_host_that_never_clears_is_refused_at_the_retry_window_without_the_hold(clock: FakeClock) -> None:
    result = rl.admit_heavy_work(HELD, reader=lambda: healthy(pressure_level=4))
    assert not result.admitted
    assert sum(clock.sleeps) == pytest.approx(30.0)


def test_force_skips_the_hold_window(clock: FakeClock) -> None:
    result = rl.admit_heavy_work(HELD, reader=lambda: healthy(pressure_level=4), force=True)
    assert result.admitted and result.forced
    assert clock.sleeps == []


def test_force_on_a_clean_host_admits_on_the_first_sample_without_waiting(clock: FakeClock) -> None:
    result = rl.admit_heavy_work(HELD, reader=lambda: healthy(), force=True)
    assert result.admitted and not result.forced and result.samples == 1
    assert clock.sleeps == []


def test_the_hold_window_is_configurable_from_the_environment() -> None:
    assert rl.admission_policy_from_env({rl.ADMIT_HOLD_SECONDS_ENV: "90"}).hold_seconds == 90.0
    assert rl.admission_policy_from_env({}).hold_seconds == rl.DEFAULT_ADMIT_HOLD_SECONDS
    assert (
        rl.admission_policy_from_env({rl.ADMIT_HOLD_SECONDS_ENV: "junk"}).hold_seconds == rl.DEFAULT_ADMIT_HOLD_SECONDS
    )


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "-1", "-0.5", " Infinity "])
def test_a_non_finite_or_negative_hold_is_refused_with_the_owner_chosen_message(raw: str) -> None:
    with pytest.raises(ValueError) as caught:
        rl.admission_policy_from_env({rl.ADMIT_HOLD_SECONDS_ENV: raw})
    assert str(caught.value) == (
        f"BENCHBOX_HEAVY_ADMIT_HOLD_SECONDS must be a finite number of seconds, 0 or more; got {raw!r}."
    )


@pytest.mark.parametrize(("raw", "expected"), [("0", 0.0), ("0.5", 0.5), ("3600", 3600.0), ("1e9", 1e9)])
def test_a_finite_hold_of_any_size_is_accepted(raw: str, expected: float) -> None:
    assert rl.admission_policy_from_env({rl.ADMIT_HOLD_SECONDS_ENV: raw}).hold_seconds == expected


@pytest.mark.parametrize("raw", ["inf", "nan", "-1"])
def test_admit_refuses_a_bad_hold_with_a_usage_exit_and_no_admission_sampling(
    raw: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(hl.ADMIT_ENV, raising=False)
    monkeypatch.setenv(rl.ADMIT_HOLD_SECONDS_ENV, raw)
    monkeypatch.setattr(rl, "read_host_pressure", lambda: pytest.fail("pressure must not be sampled"))
    assert hl.main(["admit"]) == hl.EXIT_USAGE
    captured = capsys.readouterr()
    assert f"got {raw!r}." in captured.err
    assert captured.out == ""


@pytest.mark.parametrize("raw", ["inf", "nan", "-1"])
def test_run_admit_refuses_a_bad_hold_before_taking_the_lock_or_running_the_command(
    raw: str, lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(rl.ADMIT_HOLD_SECONDS_ENV, raw)
    monkeypatch.setattr(rl, "read_host_pressure", lambda: pytest.fail("pressure must not be sampled"))
    marker = tmp_path / "ran"
    code = hl.main(["run", "--admit", "--", sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"])
    assert code == hl.EXIT_USAGE
    assert not marker.exists()
    assert not hl.lock_is_held(lock_file)
    assert "must be a finite number of seconds, 0 or more" in capsys.readouterr().err


def test_heavy_status_reports_a_bad_hold_instead_of_failing() -> None:
    from benchbox.utils import heavy_status

    reading = types.SimpleNamespace(pressure=healthy(), budget_gib=8.0)
    lines = heavy_status._render_pressure(reading, {rl.ADMIT_HOLD_SECONDS_ENV: "inf"})
    assert lines == ["BENCHBOX_HEAVY_ADMIT_HOLD_SECONDS must be a finite number of seconds, 0 or more; got 'inf'."]


def test_a_reading_that_stays_bad_refuses_after_the_retry_window(clock: FakeClock) -> None:
    result = rl.admit_heavy_work(POLICY, reader=lambda: healthy(available_gib=0.5))
    assert not result.admitted
    assert result.refusals
    assert sum(clock.sleeps) == pytest.approx(30.0)
    assert result.samples == 7


def test_force_admits_after_one_sample_without_waiting(clock: FakeClock) -> None:
    result = rl.admit_heavy_work(POLICY, reader=lambda: healthy(pressure_level=4), force=True)
    assert result.admitted and result.forced and result.refusals
    assert result.samples == 1
    assert clock.sleeps == []


@pytest.fixture
def lock_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(hl.LOCK_DIR_ENV, str(tmp_path / "lock"))
    monkeypatch.setenv(hl.WAIT_ENV, "0")
    monkeypatch.delenv(hl.OWNER_ENV, raising=False)
    monkeypatch.delenv(hl.ADMIT_ENV, raising=False)
    return tmp_path / "lock" / hl.LOCK_NAME


def test_a_refused_acquirer_exits_non_zero_and_frees_the_lock(
    lock_file: Path,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(pressure_level=2, available_gib=0.4))
    marker = tmp_path / "ran"
    code = hl.run_command([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"], admit=True, admit_need_gib=2.0)
    assert code == hl.EXIT_ADMISSION
    assert code not in (hl.EXIT_REFUSED, hl.EXIT_OWNERSHIP)
    assert not marker.exists()
    assert not hl.lock_is_held(lock_file)
    err = capsys.readouterr().err
    assert "memory pressure level 2" in err
    assert "available memory 0.40 GiB" in err


@pytest.mark.parametrize(
    ("free_disk", "memory", "load", "reasons"),
    [(10, 6, 0, "disk"), (200, 1, 0, "memory"), (200, 6, 100, "load"), (10, 1, 100, "memory,disk,load")],
)
def test_refused_run_records_causes_without_private_paths(
    lock_file: Path,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    free_disk: int,
    memory: int,
    load: int,
    reasons: str,
) -> None:
    from benchbox.utils import local_snapshots

    pressure = healthy(
        available_gib=memory,
        load_average_5m=load,
        cpu_count=4,
        disks=(rl.DiskReading("output", "/private-evidence", free_disk),),
    )
    monkeypatch.delenv(hl.RUNS_FILE_ENV, raising=False)
    monkeypatch.setattr(rl, "admission_policy_from_env", lambda env, *, need_gib: POLICY)
    monkeypatch.setattr(rl, "read_host_pressure", lambda: pressure)
    monkeypatch.setattr(local_snapshots, "describe_local_snapshots", lambda: None)
    with pytest.raises(hl.AdmissionRefused):
        hl.acquire(lock_file, phase="test", admit=True)
    lines = (lock_file.parent / hl.RUNS_FILE_NAME).read_text(encoding="utf-8").splitlines()
    row = next(event for event in map(json.loads, lines) if event["event"] == "admission_finished")
    assert row["details"]["reasons"] == reasons
    assert row["details"]["free_disk_gib"] == free_disk
    assert row["details"]["available_gib"] == memory
    assert row["details"]["load_average_5m"] == load
    assert "/private-evidence" not in str(row)


def test_acquire_raises_and_releases_when_admission_is_refused(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(memorystatus_level=10))
    with pytest.raises(hl.AdmissionRefused) as excinfo:
        hl.acquire(lock_file, phase="test", admit=True)
    assert "memorystatus_level 10" in excinfo.value.report
    assert not hl.lock_is_held(lock_file)


def test_a_refused_acquirer_never_takes_a_free_lock(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(pressure_level=2))
    monkeypatch.setattr(hl, "wait_for_lock", lambda *args, **kwargs: pytest.fail("the lock must not be taken"))
    with pytest.raises(hl.AdmissionRefused):
        hl.acquire(lock_file, phase="test", admit=True)


def test_an_unready_host_does_not_turn_away_a_job_that_arrives_while_the_lock_is_held(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: pytest.fail("pressure must not be sampled before the wait"))
    with held_lock(lock_file.parent), pytest.raises(hl.LockUnavailable):
        hl.acquire(lock_file, phase="test", admit=True)


def test_a_refusal_before_the_lock_still_names_a_runaway_process(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(pressure_level=2))
    monkeypatch.setattr(heavy_status, "active_spin_lines", lambda environ=None: ["ORPHAN SPIN pid 4242"])
    with pytest.raises(hl.AdmissionRefused):
        hl.acquire(lock_file, phase="test", admit=True)
    assert capsys.readouterr().err.count("ORPHAN SPIN pid 4242") == 1


def test_a_job_queues_when_another_takes_the_lock_during_its_first_check(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = iter([False, True])
    monkeypatch.setattr(hl, "lock_is_held", lambda path: next(held))
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(pressure_level=2))

    def queue(*args: object, **kwargs: object) -> int:
        raise hl.LockUnavailable("queued")

    monkeypatch.setattr(hl, "wait_for_lock", queue)
    with pytest.raises(hl.LockUnavailable, match="queued"):
        hl.acquire(lock_file, phase="test", admit=True)


def test_a_host_that_fails_after_the_first_check_is_still_refused_under_the_lock(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    held_when_sampled: list[bool] = []

    def pressure() -> rl.HostPressure:
        held_when_sampled.append(hl.lock_is_held(lock_file))
        return healthy(pressure_level=2 if held_when_sampled[-1] else 1)

    monkeypatch.delenv(hl.RUNS_FILE_ENV, raising=False)
    monkeypatch.setattr(rl, "read_host_pressure", pressure)
    with pytest.raises(hl.AdmissionRefused):
        hl.acquire(lock_file, phase="test", admit=True)
    assert held_when_sampled[0] is False
    assert all(held_when_sampled[1:]) and len(held_when_sampled) > 1
    assert not hl.lock_is_held(lock_file)
    lines = (lock_file.parent / hl.RUNS_FILE_NAME).read_text(encoding="utf-8").splitlines()
    finished = [event for event in map(json.loads, lines) if event["event"] == "admission_finished"]
    assert [event["details"]["reasons"] for event in finished] == ["memory"]


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, rl.RETRY_WINDOW_SECONDS),
        ({rl.TEST_RETRY_WINDOW_ENV: "0"}, rl.RETRY_WINDOW_SECONDS),
        ({rl.TEST_RETRY_WINDOW_ENV: "0", rl.PYTEST_CURRENT_TEST_ENV: "t (call)"}, 0.0),
        ({rl.TEST_RETRY_WINDOW_ENV: "900", rl.PYTEST_CURRENT_TEST_ENV: "t (call)"}, rl.RETRY_WINDOW_SECONDS),
    ],
    ids=["default", "ignored outside a test", "shorter in a test", "never longer"],
)
def test_the_refusal_window_is_shortened_only_inside_a_test(environ: dict[str, str], expected: float) -> None:
    assert rl.retry_window_from_env(environ) == expected


def test_an_admitted_acquirer_keeps_the_lock(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", healthy)
    handle = hl.acquire(lock_file, phase="test", admit=True)
    try:
        assert hl.lock_is_held(lock_file)
    finally:
        handle.release()
    assert not hl.lock_is_held(lock_file)


def test_force_admits_with_a_loud_warning(
    lock_file: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(pressure_level=4))
    monkeypatch.setenv(hl.ADMIT_ENV, "force")
    handle = hl.acquire(lock_file, phase="test", admit=True)
    handle.release()
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "BENCHBOX_HEAVY_ADMIT=force" in err
    assert "memory pressure level 4" in err


def test_admit_command_reports_on_stdout_when_admitted_and_on_stderr_when_refused(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(hl.ADMIT_ENV, raising=False)
    monkeypatch.setattr(rl, "read_host_pressure", healthy)
    assert hl.main(["admit", "--need-gib", "1"]) == 0
    captured = capsys.readouterr()
    assert "ADMITTED" in captured.out
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(available_gib=0.1))
    assert hl.main(["admit", "--need-gib", "1"]) == hl.EXIT_ADMISSION
    captured = capsys.readouterr()
    assert "REFUSED" in captured.err
    assert captured.out == ""


def test_run_admit_end_to_end_refuses_with_exit_76_and_reports_the_need(
    lock_file: Path,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(available_gib=1.0))
    marker = tmp_path / "ran"
    code = hl.main(
        ["run", "--admit", "--need-gib", "7.5", "--", sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
    )
    assert code == 76
    assert not marker.exists()
    assert not hl.lock_is_held(lock_file)
    assert "need 7.5 GiB" in capsys.readouterr().err


class AdmissionScript:
    def __init__(self, lock_file: Path, monkeypatch: pytest.MonkeyPatch, refusals: int | None) -> None:
        self.lock_file = lock_file
        self.refusals = refusals
        self.checks = 0
        self.now = 5000.0
        self.sleeps: list[float] = []
        self.lock_held_while_waiting: list[bool] = []
        monkeypatch.setattr(hl, "check_admission", self.check)
        monkeypatch.setattr(hl, "_now", lambda: self.now)
        monkeypatch.setattr(hl, "_sleep", self.sleep)

    def check(self, **_kwargs: object) -> str:
        self.checks += 1
        if self.refusals is None or self.checks <= self.refusals:
            raise hl.AdmissionRefused(f"report-{self.checks}")
        return "admitted"

    def sleep(self, seconds: float) -> None:
        self.lock_held_while_waiting.append(hl.lock_is_held(self.lock_file))
        self.sleeps.append(seconds)
        self.now += seconds


def _marker_command(marker: Path) -> list[str]:
    return [sys.executable, "-c", f"open({str(marker)!r}, 'a').write('x')"]


def test_an_admission_wait_runs_the_command_once_the_host_admits(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = AdmissionScript(lock_file, monkeypatch, refusals=2)
    marker = tmp_path / "ran"

    code = hl.run_command(_marker_command(marker), admit=True, admit_wait_seconds=600.0)

    assert code == 0
    assert marker.read_text(encoding="utf-8") == "x"
    assert script.checks == 4
    assert script.sleeps == [hl.ADMIT_RETRY_SECONDS, hl.ADMIT_RETRY_SECONDS]
    assert script.lock_held_while_waiting == [False, False]
    assert not hl.lock_is_held(lock_file)


def test_preflight_admission_retry_releases_the_lock_while_waiting(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = AdmissionScript(lock_file, monkeypatch, refusals=1)

    def wait(seconds: float) -> None:
        assert not hl.lock_is_held(lock_file)
        script.now += seconds + 0.25

    monkeypatch.setattr(hl, "_sleep", wait)
    marker = tmp_path / "ran"
    assert hl.run_command(_marker_command(marker), gate="pr-preflight", admit=True, admit_wait_seconds=120) == 0
    assert marker.read_text(encoding="utf-8") == "x"
    assert "[host-lock] admission retry wait: 60.250000s" in capsys.readouterr().err


def test_an_admission_wait_that_runs_out_exits_76_with_the_last_report(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = AdmissionScript(lock_file, monkeypatch, refusals=None)
    marker = tmp_path / "ran"

    code = hl.run_command(_marker_command(marker), admit=True, admit_wait_seconds=150.0)

    assert code == hl.EXIT_ADMISSION
    assert not marker.exists()
    assert script.sleeps == [60.0, 60.0, 30.0]
    assert script.checks == 4
    assert script.lock_held_while_waiting == [False, False, False]
    err = capsys.readouterr().err
    assert "REFUSED" in err
    assert err.rstrip().endswith("report-4")


def test_without_an_admission_wait_a_refusal_is_checked_once(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = AdmissionScript(lock_file, monkeypatch, refusals=None)

    assert hl.run_command(_marker_command(tmp_path / "ran"), admit=True) == hl.EXIT_ADMISSION
    assert script.checks == 1
    assert script.sleeps == []


def test_the_admission_wait_option_reaches_run_through_the_command_line(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = AdmissionScript(lock_file, monkeypatch, refusals=1)
    marker = tmp_path / "ran"

    code = hl.main(["run", "--admit", "--admit-wait-minutes", "2", "--", *_marker_command(marker)])

    assert code == 0
    assert marker.exists()
    assert script.sleeps == [60.0]


@pytest.mark.parametrize("value", ["0", "61", "1.5", "abc", "-3", "+5", ""])
def test_an_invalid_admission_wait_is_a_usage_error_before_any_check(
    lock_file: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    script = AdmissionScript(lock_file, monkeypatch, refusals=0)
    marker = tmp_path / "ran"

    with pytest.raises(SystemExit) as raised:
        hl.main(["run", "--admit", f"--admit-wait-minutes={value}", "--", *_marker_command(marker)])

    assert raised.value.code == hl.EXIT_USAGE
    assert "whole number of minutes from 1 to 60" in capsys.readouterr().err
    assert script.checks == 0
    assert not marker.exists()


def test_forced_admit_prints_the_report_once(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(hl.ADMIT_ENV, "force")
    monkeypatch.setattr(rl, "read_host_pressure", lambda: healthy(pressure_level=4))
    assert hl.main(["admit"]) == 0
    captured = capsys.readouterr()
    assert (captured.out + captured.err).count("heavy-work admission:") == 1
    assert "WARNING" in captured.err


def test_settings_default_and_override_from_the_environment() -> None:
    defaults = rl.admission_policy_from_env({})
    assert defaults == rl.AdmissionPolicy(rl.DEFAULT_ADMIT_MIN_GIB, 35.0, 50.0)
    tuned = rl.admission_policy_from_env(
        {rl.ADMIT_MIN_GIB_ENV: "3.5", rl.MIN_LEVEL_ENV: "40", rl.MIN_FREE_DISK_GIB_ENV: "10"}
    )
    assert tuned == rl.AdmissionPolicy(3.5, 40.0, 10.0)
    garbage = rl.admission_policy_from_env(
        {rl.ADMIT_MIN_GIB_ENV: "lots", rl.MIN_LEVEL_ENV: "-1", rl.MIN_FREE_DISK_GIB_ENV: "nan"}
    )
    assert garbage == defaults
    assert rl.admission_policy_from_env({rl.ADMIT_MIN_GIB_ENV: "3"}, need_gib=1.0).need_gib == 1.0


def test_memory_budget_resolver_honors_the_override_and_defaults_to_half_of_ram(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert rl.heavy_memory_budget_gib({rl.MEMORY_BUDGET_GIB_ENV: "7.5"}) == 7.5
    monkeypatch.setattr(rl, "get_system_memory_mb", lambda: 16 * 1024.0)
    assert rl.heavy_memory_budget_gib({}) == 8.0
    assert rl.heavy_memory_budget_gib({rl.MEMORY_BUDGET_GIB_ENV: "0"}) == 8.0
    monkeypatch.setattr(rl, "get_system_memory_mb", lambda: 0.0)
    assert rl.heavy_memory_budget_gib({}) is None


def test_non_macos_reads_no_memorystatus_signals() -> None:
    calls: list[list[str]] = []

    def runner(argv, timeout):
        calls.append(list(argv))
        return None

    pressure = rl.read_host_pressure(roots=[], runner=runner, which=lambda name: None, platform="linux")
    assert pressure.pressure_level is None and pressure.memorystatus_level is None
    assert calls == []


def test_macos_reads_pressure_level_and_memorystatus_level() -> None:
    values = {"kern.memorystatus_vm_pressure_level": "2\n", "kern.memorystatus_level": "41\n"}

    def runner(argv, timeout):
        return values.get(argv[-1])

    pressure = rl.read_host_pressure(roots=[], runner=runner, which=lambda name: None, platform="darwin")
    assert (pressure.pressure_level, pressure.memorystatus_level) == (2, 41)


def test_free_space_converts_bytes_to_gib_for_the_nearest_existing_ancestor(tmp_path: Path) -> None:
    seen: list[Path] = []

    def fake_usage(path: Path) -> types.SimpleNamespace:
        seen.append(path)
        return types.SimpleNamespace(free=3 * 2**30 + 2**29)

    assert rl.free_space_gib(tmp_path / "missing" / "deeper", disk_usage=fake_usage) == 3.5
    assert seen == [tmp_path]


def test_read_memory_snapshot_converts_psutil_readings(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.SimpleNamespace(
        virtual_memory=lambda: types.SimpleNamespace(available=5 * 2**30 + 2**29),
        swap_memory=lambda: types.SimpleNamespace(percent=42.5),
    )
    monkeypatch.setattr(rl, "psutil", fake)
    assert rl.read_memory_snapshot() == rl.MemorySnapshot(free_gib=5.5, swap_used_percent=42.5)


def test_read_memory_snapshot_degrades_safely_when_psutil_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rl, "psutil", None)
    assert rl.read_memory_snapshot() == rl.MemorySnapshot(free_gib=None, swap_used_percent=None)


def test_roots_on_one_filesystem_produce_a_single_refusal() -> None:
    shared = (rl.DiskReading("boot volume", "/", 10.0, device=7), rl.DiskReading("output root", "out", 10.0, device=7))
    refusals = rl.evaluate_admission(healthy(disks=shared), POLICY)
    assert len(refusals) == 1
    assert "boot volume" in refusals[0] and "output root" in refusals[0]
    separate = (
        rl.DiskReading("boot volume", "/", 10.0, device=7),
        rl.DiskReading("output root", "out", 10.0, device=8),
    )
    assert len(rl.evaluate_admission(healthy(disks=separate), POLICY)) == 2


def test_roots_in_the_same_directory_share_a_device(tmp_path: Path) -> None:
    first = rl._read_disk("a", str(tmp_path))
    second = rl._read_disk("b", str(tmp_path / "missing"))
    assert first.device is not None and first.device == second.device


def test_macos_reads_sysctl_by_absolute_path() -> None:
    seen: list[str] = []

    def runner(argv, timeout):
        seen.append(argv[0])
        return "1\n"

    rl.read_host_pressure(roots=[], runner=runner, which=lambda name: None, platform="darwin")
    assert seen == ["/usr/sbin/sysctl", "/usr/sbin/sysctl"]
