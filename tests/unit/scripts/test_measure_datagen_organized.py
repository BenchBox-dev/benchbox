from __future__ import annotations

import argparse
import json
import os
import platform
import select
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
import yaml

from _project.scripts import measure_datagen_organized as harness, organized_datagen_cases as cases
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV

pytestmark = [pytest.mark.unit, pytest.mark.medium]

REPO = Path(__file__).resolve().parents[3]
posix_only = pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")


def _samples(**organized: Any) -> list[dict[str, Any]]:
    samples = []
    for repetition in range(3):
        for arm in harness.ARMS:
            sample = {"arm": arm, "repetition": repetition, "wall_s": 5.0, "peak_rss_mib": 100.0}
            if arm == "organized":
                sample |= {"validation": {}} | organized
            samples.append(sample)
    return samples


@pytest.mark.parametrize(
    ("samples", "budget", "verdict"),
    [
        (_samples(), (5.0, 100), "pass"),
        (_samples(wall_s=5.1), (5.0, 100), "wall"),
        (_samples(peak_rss_mib=101.0), (5.0, 100), "memory"),
        (_samples(), None, "missing budget"),
        (_samples(), (0.0, 100), "invalid budget"),
        (_samples(), (float("nan"), 100), "invalid budget"),
        (_samples(), (5.0,), "invalid budget"),
        (_samples(failure="timeout", detail="late"), (5.0, 100), "timeout"),
        (_samples(failure="crash", detail="died"), (5.0, 100), "crash"),
        (_samples(failure="missing sample", detail="stale"), (5.0, 100), "missing sample"),
        (_samples()[:-1], (5.0, 100), "missing sample"),
        (_samples(wall_s=None), (5.0, 100), "missing sample"),
        (_samples(wall_s=float("nan")), (5.0, 100), "missing sample"),
        (_samples(wall_s=0.0), (5.0, 100), "missing sample"),
        (_samples(wall_s=-1.0), (5.0, 100), "missing sample"),
        (_samples(peak_rss_mib=0.0), (5.0, 100), "missing sample"),
        (_samples(peak_rss_mib=float("nan")), (5.0, 100), "missing sample"),
        (_samples(validation={"content_mismatch": "x"}), (5.0, 100), "content mismatch"),
        (_samples(validation={"invalid_layout": "x"}), None, "invalid layout"),
    ],
)
def test_every_verdict(samples: list[dict[str, Any]], budget: tuple | None, verdict: str) -> None:
    assert harness.judge(samples, budget, 3)[0] == verdict


def test_one_sample_over_the_memory_limit_fails_the_cell() -> None:
    samples = _samples()
    samples[-1]["peak_rss_mib"] = 101.0
    assert harness.judge(samples, (5.0, 100), 3)[0] == "memory"


def test_an_unvalidated_organized_sample_cannot_pass() -> None:
    samples = _samples()
    del samples[-1]["validation"]
    assert harness.judge(samples, (5.0, 100), 3)[0] == "missing sample"


@pytest.mark.parametrize(
    ("defect", "verdict", "full_validations"),
    [
        (None, "pass", 1),
        ("changed", "content mismatch", 1),
        ("missing", "content mismatch", 1),
        ("extra", "content mismatch", 1),
        ("manifest", "content mismatch", 1),
        ("first_invalid", "invalid layout", 3),
        ("first_crashed", "crash", 1),
    ],
)
def test_one_sample_is_fully_validated_and_later_ones_must_repeat_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str | None, verdict: str, full_validations: int
) -> None:
    validations = []

    def sample(case, scale, root, arm, timeout, repetition, *args):
        data = root / "data"
        data.mkdir(parents=True)
        files = {"a.parquet": arm, "b.parquet": arm}
        manifest = {"created_at": str(repetition), "rows": 1}
        if arm == "organized" and repetition == 2:
            if defect == "changed":
                files["a.parquet"] = "other"
            elif defect == "missing":
                del files["b.parquet"]
            elif defect == "extra":
                files["c.parquet"] = arm
            elif defect == "manifest":
                manifest["rows"] = 2
        for name, content in files.items():
            (data / name).write_text(content)
        (data / harness.MANIFEST_FILENAME).write_text(json.dumps(manifest))
        result = {"arm": arm, "repetition": repetition, "data": "data", "wall_s": 1.0, "peak_rss_mib": 1.0}
        if defect == "first_crashed" and arm == "organized" and repetition == 0:
            result |= {"failure": "crash", "detail": "exit 1"}
        return result

    def validate(*args):
        validations.append(args)
        invalid = {"invalid_layout": "bad order"} if defect == "first_invalid" else {}
        return {"validation": {"method": "full"} | invalid}

    monkeypatch.setattr(harness, "_sample", sample)
    monkeypatch.setattr(harness, "_bounded_validation", validate)
    args = argparse.Namespace(runs=3, timeout=1, validation_timeout=1)
    samples: list[dict[str, Any]] = []
    harness._run_cell("ssb", 0.01, args, None, tmp_path, tmp_path, samples, lambda: None)

    assert harness.judge(samples, (5.0, 100), 3)[0] == verdict
    assert len(validations) == full_validations


def test_an_untimed_plain_sample_cannot_pass() -> None:
    samples = _samples()
    del samples[0]["wall_s"]
    assert harness.judge(samples, (5.0, 100), 3)[0] == "missing sample"


ADR_PLAIN_BUDGETS = """
tpch                 4 1536  40 2048   5 1536  40 2048
tpcds                4 1024  40 2048   5 1024  40 2048
ssb                  6  512  60 1024   6  512  60 1024
h2odb                6  512  60 1024   6  512  60 1024
tsbs_devops          6  512  60 1024   6  512  60 1024
clickbench           6  512  60 1024   6  512  60 1024
coffeeshop           6  512  60 1024   6  512  60 1024
vector_search        6  512  60 1024   8  512  80 1024
tpch_skew           10 1536 100 2048  10 1536 100 2048
amplab              10  512 100 1024  10  512 100 1024
joinorder_synthetic 10  512 100 1024  10  512 100 1024
"""


def test_organized_limits_are_twice_the_adr_plain_budgets() -> None:
    rows = [line.split() for line in ADR_PLAIN_BUDGETS.strip().splitlines()]
    assert sorted(row[0] for row in rows) == sorted(cases.CASES)
    for case, *values in rows:
        numbers = iter(int(value) for value in values)
        for host in ("macos-arm64", "linux-x86_64"):
            for scale in (1.0, 10.0):
                wall, rss = next(numbers), next(numbers)
                assert cases.organized_budget(case, scale, host) == (2 * wall, 2 * rss), (case, host, scale)
    assert cases.organized_budget("tpch", 0.01, "linux-x86_64") is None


def test_workflow_worst_case_fits_inside_the_step_limit() -> None:
    workflow = yaml.safe_load((REPO / ".github/workflows/organized-datagen-budgets.yml").read_text(encoding="utf-8"))
    (step,) = (step for step in workflow["jobs"]["compare"]["steps"] if "--validation-timeout" in step.get("run", ""))
    words = step["run"].split()
    runs, worker, validation = (
        int(words[words.index(option) + 1]) for option in ("--runs", "--timeout", "--validation-timeout")
    )
    warm_ups = len(harness.ARMS)
    worst = (warm_ups + len(harness.ARMS) * runs) * worker + runs * validation
    assert worst < step["timeout-minutes"] * 60 < workflow["jobs"]["compare"]["timeout-minutes"] * 60
    assert worker > max(cases.organized_budget(case, 10.0, "linux-x86_64")[0] for case in cases.CASES)


def test_layout_modes_cover_the_committed_spread() -> None:
    modes = [case.mode for case in cases.CASES.values()]
    assert {mode: modes.count(mode) for mode in set(modes)} == {"hive": 2, "z_order": 2, "hilbert": 2, "sort": 5}


@pytest.mark.parametrize("name", sorted(cases.CASES))
def test_footer_contract_matches_the_committed_case(name: str) -> None:
    case = cases.CASES[name]
    expected = {"version": 1}
    if name != "vector_search":
        expected["parquet"] = {"row_group_rows": cases.PARQUET_ROW_GROUP_ROWS}
    if case.partition:
        expected["partition_by"] = [{"column": column, "transform": "identity"} for column in case.partition]
        expected["hive_partitioning"] = True
        expected["drop_partition_columns"] = True
    if case.sort:
        expected["sort"] = [{"column": column, "direction": "asc", "nulls": "last"} for column in case.sort]
    if case.cluster:
        expected["clustering"] = {
            "method": {"z_order": "zorder", "hilbert": "hilbert"}[case.mode],
            "columns": list(case.cluster),
            "bits_per_column": 64,
        }
    assert case.layout_spec() == expected


def test_workflow_offers_exactly_the_committed_cases_and_scales() -> None:
    workflow = yaml.safe_load((REPO / ".github/workflows/organized-datagen-budgets.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]
    assert list(triggers) == ["workflow_dispatch"]
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert sorted(inputs["benchmark"]["options"]) == sorted(cases.CASES)
    assert [float(scale) for scale in inputs["scale"]["options"]] == list(cases.SCALES)


@posix_only
def test_real_command_line_smoke_validates_without_certifying(tmp_path: Path) -> None:
    report_path = tmp_path / "report.json"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "_project.scripts.measure_datagen_organized",
            "--case",
            "amplab",
            "--scales",
            "0.01",
            "--runs",
            "1",
            "--workdir",
            str(tmp_path / "work"),
            "--report",
            str(report_path),
        ],
        cwd=REPO,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 1, completed.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["complete"] and not report["warmup_failures"]
    (result,) = report["results"]
    assert result["verdict"] == "missing budget", result["detail"]
    organized = next(sample for sample in result["samples"] if sample["arm"] == "organized")
    assert organized["validation"]["table_rows"]["uservisits"] > 0
    assert report["settings"]["validation_memory_limit_mib"] > 0
    assert organized["validation"]["spill_directory"]


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory):
    pairs: dict[str, tuple[Path, Path, dict[str, list[str]]]] = {}

    def pair(name: str) -> tuple[Path, Path, dict[str, list[str]]]:
        if name not in pairs:
            root = tmp_path_factory.mktemp(name)
            samples = [
                harness._sample(name, 0.01, root / arm, arm, 120, 0, root / "pycache", warm=arm == harness.ARMS[0])
                for arm in harness.ARMS
            ]
            assert not any("failure" in sample for sample in samples), samples
            plain, organized = (root / sample["arm"] / sample["data"] for sample in samples)
            pairs[name] = (plain, organized, samples[1]["columns"])
        return pairs[name]

    return pair


def _rewrite(path: Path, change) -> None:
    table = pq.read_table(path, partitioning=None)
    stamps = {key: value for key, value in pq.read_metadata(path).metadata.items() if key != b"ARROW:schema"}
    pq.write_table(
        change(table).replace_schema_metadata(stamps),
        path,
        compression="zstd",
        row_group_size=harness.PARQUET_ROW_GROUP_ROWS,
    )


def _swap_ends(table: pa.Table) -> pa.Table:
    order = list(range(table.num_rows))
    order[0], order[-1] = order[-1], order[0]
    return table.take(order)


def _set_first(column: str, value: Any):
    def change(table: pa.Table) -> pa.Table:
        index = table.schema.get_field_index(column)
        values = table.column(index).to_pylist()
        values[0] = value(values[0])
        return table.set_column(index, table.schema.field(index), pa.array(values, table.schema.field(index).type))

    return change


def _damage(defect: str, files: list[Path]) -> None:
    if defect == "disorder":
        _rewrite(files[0], _swap_ends)
    elif defect == "wrong_directory":
        moved = pq.read_table(files[0], partitioning=None).slice(0, 1)
        _rewrite(files[0], lambda table: table.slice(1))
        _rewrite(files[1], lambda table: pa.concat_tables([table, moved.cast(table.schema)]))
    elif defect == "changed_row":
        _rewrite(files[0], _set_first("quantity", lambda value: value + 1))
    else:
        _rewrite(files[0], _set_first("order_time", lambda value: value.replace(second=(value.second + 1) % 60)))


@posix_only
@pytest.mark.parametrize(
    ("name", "defects", "key", "message"),
    [
        ("joinorder_synthetic", ["disorder"], "invalid_layout", "z_order order"),
        ("tsbs_devops", ["disorder"], "invalid_layout", "hilbert order"),
        ("coffeeshop", ["wrong_directory", "changed_row", "changed_time"], "content_mismatch", "order_lines"),
    ],
)
def test_real_output_validates_and_damaged_output_is_rejected(
    generated, tmp_path: Path, name: str, defects: list[str], key: str, message: str
) -> None:
    plain, organized, columns = generated(name)
    case = cases.CASES[name]
    intact = harness._validation(case, plain, organized, columns, tmp_path / "scratch")["validation"]
    assert intact["table_rows"][case.table] > 0
    assert not {"content_mismatch", "invalid_layout"} & intact.keys(), intact
    for defect in defects:
        damaged = tmp_path / defect
        shutil.copytree(organized, damaged)
        _damage(defect, sorted((damaged / case.table).rglob("*.parquet")) or [damaged / f"{case.table}.parquet"])
        result = harness._validation(case, plain, damaged, columns, tmp_path / "scratch")
        assert message in result["validation"][key], (defect, result)


def test_hive_order_holds_across_the_files_of_a_directory(tmp_path: Path) -> None:
    case = cases.Case("unused", "t", sort=("day",), partition=("region",))
    paths = []
    for name, day in (("region=West/part-0", 9), ("region=West/part-1", 1), ("region=East/part-0", 1)):
        paths.append(tmp_path / f"{name}.parquet")
        paths[-1].parent.mkdir(exist_ok=True)
        pq.write_table(pa.table({"day": [day]}), paths[-1])
    harness._check_order(case, [paths[0], paths[2]])
    harness._check_order(case, [paths[1], paths[0], paths[2]])
    with pytest.raises(harness.InvalidLayout):
        harness._check_order(case, paths)


@pytest.mark.parametrize("slice_bytes", [1 << 40, 256])
@pytest.mark.parametrize(
    ("change", "difference"),
    [
        (lambda rows: rows[::-1], None),
        (lambda rows: [{**rows[0], "name": "changed"}, *rows[1:]], "1 missing, 1 extra"),
        (lambda rows: rows[1:], "1 missing, 0 extra"),
        (lambda rows: [*rows, rows[0]], "0 missing, 1 extra"),
        (lambda rows: [rows[4], *rows[1:]], "1 missing, 1 extra"),
        (lambda rows: [{**rows[0], "vector": None}, *rows[1:]], "1 missing, 1 extra"),
    ],
)
def test_content_is_compared_exactly_in_any_number_of_slices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slice_bytes: int, change: Any, difference: str | None
) -> None:
    monkeypatch.setattr(harness, "VALIDATION_SLICE_BYTES", slice_bytes)
    rows = [
        {"id": number // 4, "name": None if number % 8 > 3 else "same", "vector": [0.5, float(number // 4)]}
        for number in range(200)
    ]
    schema = pa.schema([("id", pa.int64()), ("name", pa.string()), ("vector", pa.list_(pa.float32()))])
    arms = {}
    for arm, content in (("plain", rows), ("organized", change(rows))):
        path = tmp_path / f"{arm}.parquet"
        pq.write_table(pa.Table.from_pylist(content, schema=schema), path)
        arms[arm] = {"t": [path]}
    assert (harness._slices([*arms["plain"]["t"], *arms["organized"]["t"]]) > 1) == (slice_bytes == 256)

    if difference is None:
        assert harness._check_content(cases.Case("unused", "t"), arms["plain"], arms["organized"], tmp_path) == {
            "t": 200
        }
    else:
        with pytest.raises(harness.ContentMismatch, match=difference):
            harness._check_content(cases.Case("unused", "t"), arms["plain"], arms["organized"], tmp_path)


@pytest.mark.parametrize(
    ("plain_types", "organized_types", "accepted"),
    [
        ((pa.string(), pa.int64()), (pa.time32("ms"), pa.int64()), True),
        ((pa.time32("ms"), pa.int64()), (pa.string(), pa.int64()), False),
        ((pa.string(), pa.int64()), (pa.string(), pa.int64()), False),
        ((pa.string(), pa.int64()), (pa.time64("us"), pa.int64()), False),
        ((pa.string(), pa.int64()), (pa.time32("ms"), pa.int32()), False),
    ],
)
def test_only_the_declared_schema_difference_is_accepted(
    tmp_path: Path, plain_types: tuple, organized_types: tuple, accepted: bool
) -> None:
    case = cases.CASES["coffeeshop"]
    columns = {"order_lines": ["order_time", "quantity", "region"]}
    arms = {}
    for arm, types in (("plain", plain_types), ("organized", organized_types)):
        fields = list(zip(columns["order_lines"], (*types, pa.string()), strict=True))
        if arm == "organized":
            fields.pop()
        path = tmp_path / f"{arm}.parquet"
        pq.write_table(pa.schema(fields).empty_table(), path)
        arms[arm] = {"order_lines": [path]}
    if accepted:
        harness._check_schemas(case, arms["plain"], arms["organized"], columns)
    else:
        with pytest.raises(harness.ContentMismatch):
            harness._check_schemas(case, arms["plain"], arms["organized"], columns)


@pytest.mark.parametrize(
    ("times", "accepted"),
    [(["10:00:00", None], True), (["10:00:00", "not a time"], False), (["10:00:00", "10:00:01"], False)],
)
def test_declared_time_difference_compares_values_with_a_strict_cast(
    tmp_path: Path, times: list, accepted: bool
) -> None:
    case = cases.Case("unused", "order_lines", differences=cases.CASES["coffeeshop"].differences)
    typed = pa.array([36_000_000, None], pa.time32("ms"))
    paths = {}
    for arm, values in (("plain", pa.array(times, pa.string())), ("organized", typed)):
        paths[arm] = tmp_path / f"{arm}.parquet"
        pq.write_table(pa.table({"order_time": values}), paths[arm])
    arguments = (case, {"order_lines": [paths["plain"]]}, {"order_lines": [paths["organized"]]}, tmp_path / "scratch")
    if accepted:
        assert harness._check_content(*arguments) == {"order_lines": 2}
    else:
        with pytest.raises(harness.ContentMismatch):
            harness._check_content(*arguments)


@pytest.mark.parametrize("method", ["z_order", "hilbert"])
def test_clustering_keys_follow_the_curve(method: str) -> None:
    points = [(x, y) for x in range(4) for y in range(4)]
    batch = pa.table(
        {
            "x": pa.array([x << 62 for x, _ in points], pa.uint64()),
            "y": pa.array([y << 62 for _, y in points], pa.uint64()),
        }
    )
    keys = harness._clustering_keys(batch, ["x", "y"], method)
    path = [
        points[index]
        for index in pc.sort_indices(
            pa.table({str(word): keys[word] for word in range(len(keys))}),
            sort_keys=[(str(word), "ascending") for word in range(len(keys))],
        ).to_pylist()
    ]
    if method == "z_order":
        assert path[:4] == [(0, 0), (1, 0), (0, 1), (1, 1)]
    else:
        steps = [abs(a - c) + abs(b - d) for (a, b), (c, d) in zip(path, path[1:], strict=False)]
        assert steps == [1] * 15


def test_sort_order_is_checked_across_files_with_nulls_last(tmp_path: Path) -> None:
    paths = []
    for index, values in enumerate(([1, 3], [2, None])):
        paths.append(tmp_path / f"{index}.parquet")
        pq.write_table(pa.table({"key": pa.array(values, pa.int64())}), paths[-1])
    harness._check_sorted(paths[1:], ["key"])
    with pytest.raises(harness.InvalidLayout):
        harness._check_sorted(paths, ["key"])


def test_budget_host_requires_actual_maintainer_or_hosted_workflow_context() -> None:
    assert harness._budget_host("darwin", "arm64", {}, 2.99, True)
    assert not harness._budget_host("darwin", "arm64", {}, 3, True)
    assert not harness._budget_host("darwin", "arm64", {"BENCHBOX_TEST_SESSION_OWNER": "stale"}, 0, False)
    assert not harness._budget_host("darwin", "x86_64", {}, 0, True)
    hosted = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "BenchBox-dev/BenchBox",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_ARCH": "X64",
        "ImageOS": "ubuntu24",
        "ImageVersion": "20261201",
    }
    assert harness._budget_host("linux", "x86_64", hosted, 0, False)
    assert not harness._budget_host("linux", "x86_64", {}, 0, False)
    assert not harness._budget_host("linux", "x86_64", {**hosted, "RUNNER_ENVIRONMENT": "self-hosted"}, 0, False)
    assert not harness._budget_host("linux", "x86_64", {**hosted, "GITHUB_EVENT_NAME": "pull_request"}, 0, False)


@posix_only
def test_qualification_refuses_an_unapproved_host_before_sampling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ARROW_DEFAULT_MEMORY_POOL", raising=False)
    workdir = tmp_path / "uncreated"
    monkeypatch.setattr(harness, "_budget_host", lambda *args: False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "measure",
            "--workdir",
            str(workdir),
            "--report",
            str(tmp_path / "r.json"),
            "--released-wheel",
            "released.whl",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert "budget qualification requires quiet macOS arm64" in capsys.readouterr().err
    assert not workdir.exists()


@posix_only
@pytest.mark.parametrize(("options", "value"), [("--scales", "0.01"), ("--runs", "1")])
def test_a_smoke_configuration_cannot_be_certified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: str, value: str
) -> None:
    command = [
        "measure",
        "--workdir",
        str(tmp_path),
        "--report",
        "r.json",
        "--released-wheel",
        "released.whl",
        options,
        value,
    ]
    monkeypatch.setattr(sys, "argv", command)
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert "certification requires" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("system", "storage", "reference", "approved"),
    [
        ("linux", {"fstype": "ext4", "source": "/dev/sda1", "id": 5, "maj:min": "8:1"}, {"id": 5}, True),
        ("linux", {"fstype": "ext4", "source": "/dev/sda1", "id": 6, "maj:min": "8:1"}, {"id": 5}, False),
        ("linux", {"fstype": "tmpfs", "source": "tmpfs", "id": 5, "maj:min": "0:5"}, {"id": 5}, False),
        ("linux", {"fstype": "ext4", "source": "/dev/loop0", "id": 5, "maj:min": "7:0"}, {"id": 5}, False),
        ("darwin", {"fstype": "apfs", "system_data_volume": True}, {}, True),
        ("darwin", {"fstype": "apfs", "system_data_volume": False}, {}, False),
    ],
)
def test_scratch_qualification_uses_local_backing_filesystem(
    system: str, storage: dict[str, Any], reference: dict[str, Any], approved: bool
) -> None:
    assert harness._approved_scratch(storage, system, reference) is approved


def _qualified_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *selected: str) -> Path:
    wheel = {"archive": "w.whl", "sha256": "a" * 64, "version": "0.4.9", "module": "/released/__init__.py"}
    monkeypatch.delenv("ARROW_DEFAULT_MEMORY_POOL", raising=False)
    monkeypatch.setattr(harness, "_budget_host", lambda *args: True)
    monkeypatch.setattr(harness, "_require_qualified_checkout", lambda *args: None)
    monkeypatch.setattr(harness, "_verified_wheel", lambda *args: wheel)
    monkeypatch.setattr(harness, "_storage_provenance", lambda *args: {})
    monkeypatch.setattr(harness, "_approved_scratch", lambda *args: True)
    monkeypatch.setattr(harness, "_host_cpu_count", lambda: 4)
    monkeypatch.setattr(harness, "_host_key", lambda *args: "macos-arm64")
    monkeypatch.setattr(harness, "_affinity_reason", lambda samples: None)

    def sample(case, scale, root, arm, timeout, repetition, cache, wheel_root=None, *, warm=False):
        return {
            "arm": arm,
            "repetition": repetition,
            "wall_s": 1.0,
            "peak_rss_mib": 10.0,
            "data": "data",
            "columns": {},
            "backend_version": wheel["version"],
            "backend_module": wheel["module"],
            "cpu_scope": {"available_cpus": 4},
        }

    monkeypatch.setattr(harness, "_sample", sample)
    monkeypatch.setattr(harness, "_bounded_validation", lambda *args: {"validation": {}})
    report = tmp_path / "report.json"
    command = ["measure", "--workdir", str(tmp_path), "--report", str(report), "--released-wheel", "released.whl"]
    monkeypatch.setattr(sys, "argv", [*command, *(word for name in selected for word in ("--case", name))])
    return report


@posix_only
@pytest.mark.parametrize(("approved", "verdict"), [(True, "pass"), (False, "missing budget")])
def test_only_a_qualified_run_can_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approved: bool, verdict: str
) -> None:
    report = _qualified_run(tmp_path, monkeypatch, "ssb")
    monkeypatch.setattr(harness, "_approved_scratch", lambda *args: approved)
    assert harness.main() == (0 if approved else 1)
    saved = json.loads(report.read_text(encoding="utf-8"))
    result = saved["results"][0]
    assert result["verdict"] == verdict
    assert [sample["arm"] for sample in result["samples"]][:4] == ["plain", "organized", "organized", "plain"]
    expanded = saved["evidence"] | {"workers": result["samples"][0]["cpu_scope"]["available_cpus"]}
    assert expanded == {
        "wheel": {"archive": "w.whl", "sha256": "a" * 64, "version": "0.4.9"},
        "source_revision": harness._checkout_head(),
        "source_dirty": harness._checkout_dirty(),
        "hostname": platform.node(),
        "cpu_model": harness._cpu_model(),
        "workers": 4,
    }
    assert saved["settings"]["clock"] == "benchbox.utils.clock.mono_time"
    assert saved["settings"]["validation_memory_limit_mib"] == harness._validation_memory_mib()


@posix_only
def test_a_stopped_run_keeps_finished_cells_and_marks_the_rest_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _qualified_run(tmp_path, monkeypatch, "ssb", "amplab")
    measure = harness._sample

    def stop_in_second_cell(case, scale, root, arm, timeout, repetition, *args, **kwargs):
        if case == "amplab" and repetition == 1:
            raise SystemExit(143)
        return measure(case, scale, root, arm, timeout, repetition, *args, **kwargs)

    monkeypatch.setattr(harness, "_sample", stop_in_second_cell)
    with pytest.raises(SystemExit):
        harness.main()
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert not saved["complete"] and not saved["ok"]
    finished, stopped = saved["results"]
    assert finished["verdict"] == "pass"
    assert stopped["verdict"] == "missing sample"
    assert len(stopped["samples"]) == 2


@posix_only
def test_a_failed_checkout_check_blocks_every_pass_and_keeps_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _qualified_run(tmp_path, monkeypatch, "ssb", "amplab")
    checks = iter([None, None, ValueError("checkout changed")])

    def check(head: str) -> None:
        if failure := next(checks):
            raise failure

    monkeypatch.setattr(harness, "_require_qualified_checkout", check)
    assert harness.main() == 1
    saved = json.loads(report.read_text(encoding="utf-8"))
    assert "checkout changed" in saved["run_failures"][0]
    assert [result["verdict"] for result in saved["results"]] == ["missing budget"] * 2


@posix_only
@pytest.mark.parametrize(
    ("option", "path", "message"),
    [
        ("--report", "existing", "already exists"),
        ("--report", "checkout", "outside the checkout"),
        ("--workdir", "checkout", "outside the checkout"),
    ],
)
def test_unsafe_output_paths_are_refused_before_sampling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    option: str,
    path: str,
    message: str,
) -> None:
    existing = tmp_path / "old.json"
    existing.write_text('{"ok": true}', encoding="utf-8")
    options = {"--report": str(tmp_path / "new.json"), "--workdir": str(tmp_path / "work")}
    options[option] = str(existing if path == "existing" else REPO / "unsafe-output")
    monkeypatch.setattr(sys, "argv", ["measure", *(word for item in options.items() for word in item)])
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert existing.read_text(encoding="utf-8") == '{"ok": true}'


@posix_only
def test_validation_past_its_deadline_is_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = harness._managed_worker
    monkeypatch.setattr(
        harness,
        "_managed_worker",
        lambda cmd, **kw: launch([sys.executable, "-c", "import time; time.sleep(10)"], **kw),
    )
    result = harness._bounded_validation("ssb", tmp_path, tmp_path, {}, tmp_path / "validation", 0.05)
    assert result["failure"] == "timeout"


def test_parent_cpu_quota_disqualifies_the_hosted_runner(tmp_path: Path) -> None:
    leaf = tmp_path / "parent" / "worker"
    leaf.mkdir(parents=True)
    (leaf / "cgroup.procs").write_text(f"{os.getpid()}\n", encoding="ascii")
    (leaf / "cpu.max").write_text("max 100000", encoding="ascii")
    (leaf.parent / "cpu.max").write_text("50000 100000", encoding="ascii")
    capacity = harness._linux_cpu_capacity(tmp_path, "0::/parent/worker")
    assert capacity == 0.5
    (leaf / "cpu.max").unlink()
    assert harness._linux_cpu_capacity(tmp_path, "0::/parent/worker") == 0.5
    (leaf.parent / "cpu.max").unlink()
    assert harness._linux_cpu_capacity(tmp_path, "0::/parent/worker") == os.cpu_count()
    (leaf / "cgroup.procs").write_text("", encoding="ascii")
    assert harness._linux_cpu_capacity(tmp_path, "0::/parent/worker") is None
    scope = {"affinity": [0, 1, 2, 3], "cpu_capacity": 4}
    assert harness._affinity_reason([{"cpu_scope": scope}]) is None
    assert harness._affinity_reason([{"cpu_scope": scope | {"cpu_capacity": 0.5}}])
    assert harness._affinity_reason([{"cpu_scope": scope | {"affinity": [0, 1]}}])


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_nondefault_arrow_allocator_cannot_qualify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ARROW_DEFAULT_MEMORY_POOL", "system")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "measure",
            "--workdir",
            str(tmp_path),
            "--report",
            str(tmp_path / "r.json"),
            "--released-wheel",
            "released.whl",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        harness.main()
    assert exc.value.code == 2
    assert "unset ARROW_DEFAULT_MEMORY_POOL" in capsys.readouterr().err


def _isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path.parent / f"{tmp_path.name}-gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config))


def _commit_generator(root: Path, monkeypatch: pytest.MonkeyPatch, seed: int = 1) -> Path:
    _isolated_git(root, monkeypatch)
    subprocess.run(["git", "init", "-q", "--template="], cwd=root, check=True)
    source = root / "generator.py"
    source.write_text(f"seed = {seed}\n", encoding="utf-8")
    subprocess.run(["git", "add", source.name], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Record generator",
        ],
        cwd=root,
        check=True,
    )
    return source


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_unreported_generator_changes_prevent_qualification(tmp_path: Path, monkeypatch, flag: str) -> None:
    monkeypatch.setattr(harness, "REPO", tmp_path)
    source = _commit_generator(tmp_path, monkeypatch)
    assert not harness._checkout_dirty()
    subprocess.run(["git", "update-index", flag, source.name], cwd=tmp_path, check=True)
    source.write_text("seed = 2\n", encoding="utf-8")
    assert harness._checkout_dirty()


def test_git_probes_ignore_inherited_repository_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    measured, sibling = tmp_path / "measured", tmp_path / "sibling"
    measured.mkdir()
    sibling.mkdir()
    source = _commit_generator(measured, monkeypatch)
    _commit_generator(sibling, monkeypatch, seed=7)
    expected = subprocess.check_output(["git", "-C", str(measured), "rev-parse", "HEAD"], encoding="utf-8")
    source.write_text("seed = 2\n", encoding="utf-8")
    monkeypatch.setattr(harness, "REPO", measured)
    monkeypatch.setenv("GIT_DIR", str(sibling / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sibling))
    assert harness._checkout_dirty()
    assert harness._checkout_head() == expected.strip()


def test_git_probes_refuse_a_checkout_nested_in_another_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit_generator(tmp_path, monkeypatch)
    nested = tmp_path / "nested"
    nested.mkdir()
    monkeypatch.setattr(harness, "REPO", nested)
    with pytest.raises(ValueError, match="measured checkout"):
        harness._checkout_head()


@pytest.mark.parametrize("extension", ["benchbox/core/generator.abi3.so", "sitecustomize.abi3.so"])
def test_ignored_compiled_generator_prevents_qualification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extension: str
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".git/info/exclude").write_text("*.so\n__pycache__/\n", encoding="utf-8")
    monkeypatch.setattr(harness, "REPO", tmp_path)
    package = tmp_path / "benchbox" / "core"
    (package / "__pycache__").mkdir(parents=True)
    (package / "__pycache__" / "generator.pyc").touch()
    assert not harness._checkout_dirty()
    (tmp_path / extension).touch()
    assert harness._checkout_dirty()


def test_wheel_label_alone_does_not_verify_released_build(tmp_path: Path) -> None:
    lock = tomllib.loads((harness.REPO / "uv.lock").read_text(encoding="utf-8"))
    pin = next(package for package in lock["package"] if package["name"] == "benchbox-datagen")
    wheel = tmp_path / Path(pin["wheels"][0]["url"]).name
    wheel.write_bytes(b"locally built artifact")
    with pytest.raises(ValueError, match="does not match the released benchbox-datagen pin"):
        harness._verified_wheel(wheel, tmp_path / "private")


def test_tsbs_worker_includes_host_generation_in_measured_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from benchbox.core.tsbs_devops import benchmark
    from benchbox.core.tsbs_devops.generator import TSBSDevOpsDataGenerator

    class SmallTSBS(benchmark.TSBSDevOpsBenchmark):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(num_hosts=2, duration_days=1, interval_seconds=43_200, **kwargs)

    generate_hosts = TSBSDevOpsDataGenerator._generate_host_metadata
    boundaries = []

    def observe_hosts(generator: TSBSDevOpsDataGenerator) -> None:
        boundaries.append(((tmp_path / harness.WORK_START).exists(), (tmp_path / harness.WORK_END).exists()))
        generate_hosts(generator)

    monkeypatch.setattr(benchmark, "TSBSDevOpsBenchmark", SmallTSBS)
    monkeypatch.setattr(TSBSDevOpsDataGenerator, "_generate_host_metadata", observe_hosts)
    harness._measure("tsbs_devops", 0.01, tmp_path, "plain")
    receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert boundaries == [(True, False)]
    assert set(receipt["columns"]) >= {"tags", "cpu"}


def test_worker_removes_thread_and_layout_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAYON_NUM_THREADS", "2")
    monkeypatch.setenv("RAYON_RS_NUM_CPUS", "3")
    monkeypatch.setenv("DSS_DIST", "custom.dss")
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, "override")
    env = harness._worker_env()
    assert "RAYON_NUM_THREADS" not in env
    assert "RAYON_RS_NUM_CPUS" not in env
    assert "DSS_DIST" not in env
    assert env[DATA_ORGANIZATION_ENV] == ""


@pytest.mark.parametrize("key", ["MallocScribble", "PYTHONMALLOC", "MALLOC_CONF", "GLIBC_TUNABLES", "LD_PRELOAD"])
def test_qualified_workers_exclude_allocator_controls(monkeypatch, key):
    monkeypatch.setenv(key, "1")
    assert key not in harness._worker_env(qualified=True)


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
@pytest.mark.parametrize(("elapsed", "on_time"), [(0.99, True), (1.01, False), (-1.0, False), (float("nan"), False)])
def test_worker_completion_time_decides_deadline_even_after_late_poll(tmp_path, monkeypatch, elapsed, on_time):
    clock = iter((10.0, 12.0))
    monkeypatch.setattr(harness, "mono_time", lambda: next(clock))
    reader, writer = harness.socket.socketpair(type=harness.socket.SOCK_DGRAM)
    with reader, writer:
        writer.send(str(10 + elapsed).encode())
        worker = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
        _, failure = harness._observe(tmp_path, 1, worker, reader)
    assert (failure is None) == on_time


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX")
def test_finished_worker_requires_completion_evidence(tmp_path):
    reader, writer = harness.socket.socketpair(type=harness.socket.SOCK_DGRAM)
    with reader, writer:
        worker = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
        _, failure = harness._observe(tmp_path, 1, worker, reader)
    assert failure == "missing worker completion timestamp"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX signals")
@pytest.mark.parametrize("code,status", [("pass", 0), ("import os; os.kill(os.getpid(), 9)", -9)])
def test_missing_completion_keeps_worker_exit_status(tmp_path, monkeypatch, code, status):
    launch = harness._managed_worker
    monkeypatch.setattr(harness, "_managed_worker", lambda cmd, **kw: launch([sys.executable, "-c", code], **kw))
    sample = harness._sample("ssb", 0.01, tmp_path / "sample", "plain", 5, 0, tmp_path / "cache")
    assert sample["failure"] == "crash"
    assert "missing worker completion timestamp" in sample["detail"]
    assert sample["worker_returncode"] == status


@posix_only
def test_a_worker_past_its_deadline_is_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launch = harness._managed_worker
    monkeypatch.setattr(
        harness,
        "_managed_worker",
        lambda cmd, **kw: launch([sys.executable, "-c", "import time; time.sleep(10)"], **kw),
    )
    sample = harness._sample("ssb", 0.01, tmp_path / "sample", "plain", 0.05, 0, tmp_path / "cache")
    assert sample["failure"] == "timeout"


def test_output_older_than_the_work_window_is_reported(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    for name in ("old.parquet", "new.parquet", harness.MANIFEST_FILENAME):
        (data / name).touch()
    (tmp_path / harness.WORK_START).touch()
    started = (tmp_path / harness.WORK_START).stat().st_mtime_ns
    os.utime(data / "old.parquet", ns=(started - 1, started - 1))
    for name in ("new.parquet", harness.MANIFEST_FILENAME):
        os.utime(data / name, ns=(started, started))
    assert harness._stale_outputs(tmp_path, data) == ["old.parquet"]


def test_late_exit_does_not_bypass_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "elapsed_seconds", lambda start: 1.1)
    worker = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
    assert harness._observe(tmp_path, 1, worker) == (0, "timed out after 1 s")


def test_process_tree_peak_excludes_worker_setup_and_validation(tmp_path: Path) -> None:
    rss = [(90, 10), (20, 30), (40, 25), (99, 99)]
    step = 0
    child = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=rss[step][1]))
    parent = SimpleNamespace(
        children=lambda recursive: [child],
        memory_info=lambda: SimpleNamespace(rss=rss[step][0]),
    )

    def status() -> str:
        nonlocal step
        step += 1
        if step == 1:
            (tmp_path / harness.WORK_START).touch()
        if step == 3:
            (tmp_path / harness.WORK_END).touch()
        return psutil.STATUS_ZOMBIE if step == 4 else psutil.STATUS_RUNNING

    parent.status = status
    assert harness._observe(tmp_path, 1, parent) == (65, None)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_qualified_worker_skips_user_site_startup_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    site_probe = "import site; print(site.getusersitepackages())"
    user_site = Path(
        subprocess.check_output(
            [sys.executable, "-c", site_probe], env={**os.environ, "HOME": str(home)}, encoding="utf-8"
        ).strip()
    )
    user_site.mkdir(parents=True)
    (user_site / "usercustomize.py").write_text("import builtins; builtins.USER_HOOK = True\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    launch = harness._managed_worker
    seen: dict[str, Any] = {}

    def inspect(cmd, **kwargs):
        code = (
            "import builtins, os, pathlib, sys; "
            "pathlib.Path(os.environ['TMPDIR'], 'seen').write_text(repr(hasattr(builtins, 'USER_HOOK')))"
        )
        seen["env"] = kwargs["env"]
        return launch([*cmd[: cmd.index("-m")], "-c", code], **kwargs)

    monkeypatch.setattr(harness, "_managed_worker", inspect)
    monkeypatch.setattr(harness, "_observe", lambda *args: (0, None))
    harness._sample(
        "coffeeshop", 0.01, tmp_path / "sample", "plain", 5, 0, tmp_path / "cache", wheel_root=tmp_path / "wheel"
    )
    assert (tmp_path / "sample" / "seen").read_text(encoding="utf-8") == "False"
    assert not {"PYTHONSTARTUP", "PYTHONHOME"} & seen["env"].keys()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize("status", [0, 3])
def test_exited_worker_leaves_no_descendant_holding_the_pipe(status: int, tmp_path: Path) -> None:
    command = [sys.executable, "-c", f"import os,time\nif os.fork(): os._exit({status})\ntime.sleep(10)"]
    with harness._managed_worker(command, stdout=subprocess.PIPE, start_new_session=True) as worker:
        assert harness._observe(tmp_path, 3, psutil.Process(worker.pid))[1] is None
    assert worker.returncode == status
    assert worker.stdout is not None
    with worker.stdout as stream:
        readable, _, _ = select.select([stream], [], [], 2)
        assert readable and stream.read() == b""


@pytest.mark.skipif(os.name != "posix", reason="organized comparison requires POSIX process groups")
def test_timeout_stops_in_group_children_before_returning(tmp_path: Path) -> None:
    with harness._managed_worker(
        [
            sys.executable,
            "-c",
            "import os, time\nif not os.fork(): print('ready', flush=True)\ntime.sleep(5)",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    ) as worker:
        assert worker.stdout is not None
        readable, _, _ = select.select([worker.stdout], [], [], 3)
        assert readable and worker.stdout.readline() == b"ready\n"
        _, failure = harness._observe(tmp_path, 0.01, psutil.Process(worker.pid))
        assert failure == "timed out after 0.01 s"
    with worker.stdout as stream:
        readable, _, _ = select.select([stream], [], [], 1)
        assert readable and stream.read() == b""


@pytest.mark.parametrize(("total_gib", "limit_mib"), [(4, 2457), (16, 3072), (128, 3072)])
def test_validation_leaves_room_under_the_heavy_work_memory_budget(total_gib: int, limit_mib: int) -> None:
    assert harness._validation_memory_mib(total_gib * 1024**3) == limit_mib
