from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from benchbox.cli.app import cli
from benchbox.cli.exit_codes import ExitCode
from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging, S3Staging
from benchbox.platforms.base.dataset_upload import upload_dataset

pytestmark = [pytest.mark.unit, pytest.mark.fast]

BUCKET_ROOT = "s3://bucket/data"


class FakeS3:
    exceptions = SimpleNamespace(ClientError=KeyError)

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_after: int | None = None

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        self.objects[key] = Path(filename).read_bytes()

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self.exceptions.ClientError()

    def get_paginator(self, name):
        return self

    def paginate(self, Bucket, Prefix):
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        for start in range(0, len(keys), 2):
            yield {"Contents": [{"Key": key, "Size": len(self.objects[key])} for key in keys[start : start + 2]]}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        if self.fail_after is not None:
            if not self.fail_after:
                raise ConnectionError("connection lost")
            self.fail_after -= 1
        self.objects.pop(Key, None)


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(S3Staging, "_get_client", lambda self: fake)
    return fake


def _upload(tmp_path: Path, root: str, content: str) -> str:
    sources = []
    for name in ("a.csv", "b.csv"):
        source = tmp_path / f"{content}-{name}"
        source.write_text(f"{content},{name}\n", encoding="utf-8")
        sources.append((source, name))
    uris, _ = upload_dataset(
        CloudSparkStaging.from_uri(root),
        root_uri=root,
        benchmark="tpch",
        scale=0.01,
        file_format="csv",
        platform_name="glue",
        tables={"lineitem": sources},
    )
    return uris["lineitem"].rstrip("/").split("/")[-2]


def _keys(fingerprint: str, prefix: str = "data/") -> set[str]:
    return {f"{prefix}{fingerprint}/{name}" for name in ("_benchbox.json", "lineitem/a.csv", "lineitem/b.csv")}


def _forge(s3: FakeS3, folder: str, changes: dict) -> None:
    key = f"data/{folder}/_benchbox.json"
    s3.objects[key] = json.dumps(json.loads(s3.objects[key]) | changes).encode("utf-8")


def _files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def _run(*args: str, **kwargs):
    return CliRunner().invoke(cli, ["uploads", *args], **kwargs)


def test_listing_shows_datasets_and_changes_nothing(tmp_path, s3):
    first = _upload(tmp_path, BUCKET_ROOT, "one")
    second = _upload(tmp_path, BUCKET_ROOT, "two")
    s3.objects["data/unrelated/file"] = b"x"
    s3.objects["data-other/file"] = b"x"
    before = dict(s3.objects)

    result = _run(BUCKET_ROOT)

    assert result.exit_code == 0, result.output
    rows = {line.split("\t")[0]: line.split("\t") for line in result.output.splitlines() if "\t" in line}
    assert set(rows) == {"FINGERPRINT", first, second}
    assert rows[first][1:4] == ["tpch", "0.01", "csv"]
    assert rows[first][4].endswith("B")
    assert rows[first][6] == "glue"
    assert s3.objects == before


def test_listing_shows_the_upload_date_of_each_dataset(tmp_path, s3):
    first = _upload(tmp_path, BUCKET_ROOT, "one")
    second = _upload(tmp_path, BUCKET_ROOT, "two")
    _forge(s3, first, {"created_at": "2020-02-03T04:05:06+00:00"})
    _forge(s3, second, {"created_at": "2021-12-31T23:59:59+00:00"})

    result = _run(BUCKET_ROOT)

    assert result.exit_code == 0, result.output
    rows = {line.split("\t")[0]: line.split("\t") for line in result.output.splitlines() if "\t" in line}
    assert rows["FINGERPRINT"][5] == "CREATED"
    assert (rows[first][5], rows[second][5]) == ("2020-02-03", "2021-12-31")


def test_deletes_only_the_named_dataset_on_a_local_folder(tmp_path):
    root = tmp_path / "staging"
    first = _upload(tmp_path, str(root), "one")
    second = _upload(tmp_path, str(root), "two")

    result = _run(str(root), "--delete", first, "--yes")

    assert result.exit_code == 0, result.output
    assert "external tables on any platform may still use" in result.output
    assert _files(root) == {key.removeprefix("data/") for key in _keys(second)}


def test_interactive_answer_decides(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")

    declined = _run(BUCKET_ROOT, "--delete", fingerprint, input="n\n")

    assert declined.exit_code == 0, declined.output
    assert set(s3.objects) == _keys(fingerprint)

    accepted = _run(BUCKET_ROOT, "--delete", fingerprint, input="y\n")

    assert accepted.exit_code == 0, accepted.output
    assert s3.objects == {}


def test_without_an_answer_or_yes_nothing_is_deleted(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")

    result = _run(BUCKET_ROOT, "--delete", fingerprint)

    assert result.exit_code == ExitCode.ACKNOWLEDGEMENT_REQUIRED
    assert "--yes" in result.output
    assert set(s3.objects) == _keys(fingerprint)


def test_unlisted_files_are_reported_and_kept(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")
    extra = {f"data/{fingerprint}/notes.txt", f"data/{fingerprint}/lineitem/mine.csv"}
    s3.objects.update(dict.fromkeys(extra, b"mine"))
    del s3.objects[f"data/{fingerprint}/lineitem/a.csv"]

    result = _run(BUCKET_ROOT, "--delete", fingerprint, "--yes")

    assert result.exit_code == 0, result.output
    assert f"{fingerprint}/notes.txt" in result.output
    assert f"{fingerprint}/lineitem/mine.csv" in result.output
    assert set(s3.objects) == extra


def test_interrupted_delete_can_be_run_again(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")
    s3.fail_after = 1

    failed = _run(BUCKET_ROOT, "--delete", fingerprint, "--yes")

    assert failed.exit_code == 1
    assert f"Stopped {fingerprint}: connection lost. Deleted 1 of 3 files." in failed.output
    assert set(s3.objects) == _keys(fingerprint) - {f"data/{fingerprint}/lineitem/a.csv"}

    s3.fail_after = None
    retried = _run(BUCKET_ROOT, "--delete", fingerprint, "--yes")

    assert retried.exit_code == 0, retried.output
    assert s3.objects == {}


def test_upload_after_an_interrupted_delete_restores_the_dataset(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")
    s3.fail_after = 1
    _run(BUCKET_ROOT, "--delete", fingerprint, "--yes")

    assert _upload(tmp_path, BUCKET_ROOT, "one") == fingerprint
    assert set(s3.objects) == _keys(fingerprint)


def test_one_failed_folder_does_not_stop_the_next(tmp_path, s3, monkeypatch):
    first = _upload(tmp_path, BUCKET_ROOT, "one")
    second = _upload(tmp_path, BUCKET_ROOT, "two")
    delete = s3.delete_object

    def deny_first(Bucket, Key):
        if first in Key:
            raise ConnectionError("denied")
        delete(Bucket, Key)

    monkeypatch.setattr(s3, "delete_object", deny_first)
    result = _run(BUCKET_ROOT, "--delete", first, "--delete", second, "--yes")

    assert result.exit_code == 1
    assert f"Stopped {first}: denied. Deleted 0 of 3 files." in result.output
    assert set(s3.objects) == _keys(first)


def test_a_dataset_uploaded_again_during_the_prompt_is_kept(tmp_path, s3, monkeypatch):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")

    def upload_again(*args, **kwargs):
        _forge(s3, fingerprint, {"created_at": "later"})
        return True

    monkeypatch.setattr("benchbox.cli.commands.uploads.confirm_or_refuse", upload_again)
    result = _run(BUCKET_ROOT, "--delete", fingerprint)

    assert result.exit_code == 1
    assert "uploaded again after it was listed" in result.output
    assert set(s3.objects) == _keys(fingerprint)


def test_a_refused_folder_fails_the_command_even_when_the_rest_is_declined(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")
    result = _run(BUCKET_ROOT, "--delete", "0" * 16, "--delete", fingerprint, input="n\n")
    assert result.exit_code == 1
    assert set(s3.objects) == _keys(fingerprint)


def test_listing_the_staging_location_points_to_the_datasets_folder(tmp_path, s3):
    _upload(tmp_path, f"{BUCKET_ROOT}/datasets", "one")
    result = _run(BUCKET_ROOT)
    assert result.exit_code == 0, result.output
    assert f"Found dataset folders under {BUCKET_ROOT}/datasets" in result.output


def test_folder_without_manifest_is_refused_and_others_are_deleted(tmp_path, s3):
    broken = _upload(tmp_path, BUCKET_ROOT, "one")
    good = _upload(tmp_path, BUCKET_ROOT, "two")
    del s3.objects[f"data/{broken}/_benchbox.json"]
    before = {key for key in s3.objects if broken in key}

    result = _run(BUCKET_ROOT, "--delete", broken, "--delete", good, "--yes")

    assert result.exit_code == 1
    assert f"Refused {broken}" in result.output
    assert set(s3.objects) == before


@pytest.mark.parametrize(
    "changes",
    [
        {"fingerprint": "0" * 16},
        {"version": 2},
        {"tables": {"lineitem": {"files": {"a.csv": 1, "../../keep": 4}}}},
        {"tables": {"lineitem": {"files": {"a.csv": 1, "/data/keep": 4}}}},
        {"tables": {"lineitem": {"files": {"a.csv": 1, "s3://bucket/data/keep": 4}}}},
        {"tables": {"lineitem": {"files": {"a.csv": 1, "x\\y": 4}}}},
        {"tables": {"lineitem": {"files": {"a.csv": 1, "": 4}}}},
        {"tables": {"..": {"files": {"keep": 4}}}},
        {"tables": {"": {"files": {"keep": 4}}}},
        {"tables": {"/data": {"files": {"keep": 4}}}},
    ],
)
def test_forged_manifest_deletes_nothing(tmp_path, s3, changes):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")
    s3.objects["data/keep"] = b"keep"
    _forge(s3, fingerprint, changes)

    result = _run(BUCKET_ROOT, "--delete", fingerprint, "--yes")

    assert result.exit_code == 1, result.output
    assert set(s3.objects) == _keys(fingerprint) | {"data/keep"}


def test_invalid_json_manifest_deletes_nothing(tmp_path, s3):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")
    s3.objects[f"data/{fingerprint}/_benchbox.json"] = b"{"

    result = _run(BUCKET_ROOT, "--delete", fingerprint, "--yes")

    assert result.exit_code == 1, result.output
    assert set(s3.objects) == _keys(fingerprint)


@pytest.mark.parametrize("name", ["*", "..", "0123456789ABCDEF", ""])
def test_only_exact_fingerprints_are_accepted(tmp_path, s3, name):
    fingerprint = _upload(tmp_path, BUCKET_ROOT, "one")

    result = _run(BUCKET_ROOT, "--delete", name, "--yes")

    assert result.exit_code == 1, result.output
    assert set(s3.objects) == _keys(fingerprint)


@pytest.mark.parametrize("root", ["{fingerprint}", ".."])
def test_wrong_root_lists_and_deletes_nothing(tmp_path, root):
    staging = tmp_path / "parent" / "staging"
    fingerprint = _upload(tmp_path, str(staging), "one")
    before = _files(staging)
    wrong = str(staging / fingerprint if root != ".." else staging.parent)

    listed = _run(wrong)
    deleted = _run(wrong, "--delete", fingerprint, "--yes")

    assert listed.exit_code == 0, listed.output
    assert "No BenchBox dataset folders" in listed.output
    assert deleted.exit_code == 1, deleted.output
    assert _files(staging) == before


def test_symlinked_table_folder_is_not_followed(tmp_path):
    root = tmp_path / "staging"
    fingerprint = _upload(tmp_path, str(root), "one")
    table = root / fingerprint / "lineitem"
    outside = tmp_path / "outside"
    table.rename(outside)
    table.symlink_to(outside, target_is_directory=True)

    result = _run(str(root), "--delete", fingerprint, "--yes")

    assert result.exit_code == 0, result.output
    assert _files(outside) == {"a.csv", "b.csv"}
