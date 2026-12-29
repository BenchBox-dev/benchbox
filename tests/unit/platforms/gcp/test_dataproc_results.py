import runpy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from benchbox.platforms.gcp import dataproc_adapter, dataproc_serverless_adapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


class LocalDataproc:
    def __init__(self, driver_dir, staging, rows, failure):
        self.driver_dir = driver_dir
        self.staging = staging
        self.rows = rows
        self.failure = failure
        self.queries = []
        self.objects = {}
        self.stopped = False

    def bucket(self, name):
        root = f"gs://{name}/"

        def list_blobs(*, prefix):
            return (
                SimpleNamespace(name=uri.removeprefix(root), size=len(content))
                for uri, content in self.objects.items()
                if uri.startswith(root + prefix)
            )

        return SimpleNamespace(blob=lambda key: self.blob(root + key), list_blobs=list_blobs)

    def blob(self, uri):
        return SimpleNamespace(
            upload_from_string=lambda text: self.objects.__setitem__(uri, text.encode()),
            download_as_string=lambda: self.objects[uri],
        )

    def submit_job_as_operation(self, *, job, **_):
        self.run(job["reference"]["job_id"], job["pyspark_job"])
        return SimpleNamespace(
            result=lambda **_: SimpleNamespace(status=SimpleNamespace(state=SimpleNamespace(name="DONE")))
        )

    def create_batch(self, *, request):
        self.run(request["batch_id"], request["batch"]["pyspark_batch"])
        return SimpleNamespace(result=lambda **_: SimpleNamespace(state=SimpleNamespace(name="SUCCEEDED")))

    def run(self, job_id, config):
        script = config["main_python_file_uri"]
        assert script == f"{self.staging}/scripts/{job_id}.py"
        self.result_uri = f"{self.staging}/results/{job_id}"
        driver = self.driver_dir / f"{job_id}.py"
        driver.write_bytes(self.objects[script])
        namespace = runpy.run_path(str(driver))
        (argument,) = config["args"]
        namespace["main"](self, argument, self.result_files)
        self.objects[f"{self.result_uri}-sibling/part-0.json"] = b"other job"

    def result_files(self, spark, uri):
        assert uri == self.result_uri
        return SimpleNamespace(part_sizes=self.part_sizes, write_receipt=self.write_receipt)

    def part_sizes(self):
        prefix = f"{self.result_uri}/"
        return {key.removeprefix(prefix): len(value) for key, value in self.objects.items() if key.startswith(prefix)}

    def write_receipt(self, name, receipt):
        if self.failure != "missing receipt":
            self.objects[f"{self.result_uri}/{name}"] = receipt
        if self.failure == "invalid receipt":
            self.objects[f"{self.result_uri}/{name}"] = receipt[:-1]
        if self.failure == "missing part":
            self.objects.pop(f"{self.result_uri}/part-1.json")
        if self.failure == "unlisted part":
            self.objects[f"{self.result_uri}/part-extra.json"] = PARTS[0]
        if self.failure == "schema without parts":
            for part in self.part_sizes():
                if part.endswith(".json"):
                    del self.objects[f"{self.result_uri}/{part}"]
            self.objects[f"{self.result_uri}/{name}"] = b'{"columns":["leading","n","trailing"],"parts":{}}'
        if self.failure == "truncated part":
            self.objects[f"{self.result_uri}/part-1.json"] = b'{"n": 4}\n'

    def sql(self, statement):
        self.queries.append(statement)
        if not statement.startswith("USE ") and self.failure == "query":
            raise RuntimeError("query failed")
        return SimpleNamespace(columns=[] if self.rows is None else ["leading", "n", "trailing"], write=self)

    def mode(self, mode):
        assert mode == "overwrite"
        return self

    def option(self, key, value):
        assert (key, value) == ("timestampNTZFormat", "yyyy-MM-dd'T'HH:mm:ss.SSSSSS")
        return self

    def json(self, uri, *, compression, ignoreNullFields, timestampFormat):
        assert timestampFormat == "yyyy-MM-dd'T'HH:mm:ss.SSSSSSXXX"
        assert uri == self.result_uri
        assert compression == "none"
        assert ignoreNullFields is False
        if self.failure == "write":
            raise RuntimeError("write failed")
        for index, part in enumerate(self.rows):
            self.objects[f"{uri}/part-{index}.json"] = part

    def stop(self):
        self.stopped = True


@pytest.fixture(params=[dataproc_adapter, dataproc_serverless_adapter])
def configured_adapter(request, monkeypatch, tmp_path):
    module = request.param
    monkeypatch.setattr(module, "GOOGLE_CLOUD_AVAILABLE", True)
    monkeypatch.setattr(module.CloudSparkStaging, "from_uri", lambda *_: None)

    def configure(staging, rows, failure=None, *, canonical=None):
        local = LocalDataproc(tmp_path, canonical or staging.rstrip("/"), rows, failure)
        kwargs = {"project_id": "proj", "gcs_staging_dir": staging, "database": 'quote"slash\\tline\nbreak'}
        if module is dataproc_adapter:
            adapter = module.DataprocAdapter(**kwargs)
            monkeypatch.setattr(adapter, "_ensure_cluster_exists", lambda: None)
            monkeypatch.setattr(adapter, "_get_job_client", lambda: local)
        else:
            adapter = module.DataprocServerlessAdapter(**kwargs)
            monkeypatch.setattr(adapter, "_get_batch_client", lambda: local)
        monkeypatch.setattr(adapter, "_get_storage_client", lambda: local)
        return adapter, local

    return configure


PARTS = [
    b'{"n":9007199254740992.17,"trailing":null,"leading":null}\n',
    b'{"trailing":null,"n":null,"leading":null}\n{"leading":5,"n":null,"trailing":null}\n',
]
QUERY = 'SELECT """quote\\t and\nnewline"""'


@pytest.mark.parametrize(
    "staging, canonical",
    [
        ("gs://bucket", "gs://bucket"),
        ("gs://bucket/", "gs://bucket"),
        ("gs://bucket/deep/path", "gs://bucket/deep/path"),
        ("gs://bucket/deep/path///", "gs://bucket/deep/path"),
        ("gs://bucket//deep/stage/.././path/", "gs://bucket/deep/path"),
    ],
)
def test_complete_multipart_results(configured_adapter, staging, canonical):
    adapter, local = configured_adapter(staging, PARTS, canonical=canonical)
    result = adapter.execute_query(None, QUERY, "q1")
    assert result["status"] == "SUCCESS", result
    assert result["rows_returned"] == 3
    assert [list(row.items()) for row in result["results"]] == [
        [("leading", None), ("n", Decimal("9007199254740992.17")), ("trailing", None)],
        [("leading", None), ("n", None), ("trailing", None)],
        [("leading", 5), ("n", None), ("trailing", None)],
    ]
    assert local.queries == ['USE `quote"slash\\tline\nbreak`', QUERY]
    assert local.stopped


@pytest.mark.parametrize("rows, query", [(None, "CREATE TABLE t (n INT)"), ([b""], "SELECT n FROM t WHERE FALSE")])
def test_complete_empty_results(configured_adapter, rows, query):
    adapter, local = configured_adapter("gs://bucket/", rows)
    result = adapter.execute_query(None, query, "q1")
    assert result["status"] == "SUCCESS", result
    assert result["rows_returned"] == 0
    assert result["results"] == []
    assert local.queries[-1] == query


@pytest.mark.parametrize(
    "failure",
    [
        "missing receipt",
        "invalid receipt",
        "missing part",
        "unlisted part",
        "schema without parts",
        "truncated part",
        "query",
        "write",
    ],
)
def test_incomplete_results_fail_closed(configured_adapter, failure):
    adapter, local = configured_adapter("gs://bucket/path/", PARTS, failure)
    result = adapter.execute_query(None, QUERY, "q1")
    assert result["status"] == "FAILED"
    assert "results" not in result
    assert local.stopped


def test_row_producing_write_without_parts_never_publishes_receipt(configured_adapter):
    adapter, local = configured_adapter("gs://bucket/", [])
    result = adapter.execute_query(None, QUERY, "q1")
    assert result["status"] == "FAILED"
    assert "Missing Spark result parts" in result["error"]
    assert f"{local.result_uri}/_BENCHBOX_COMPLETE" not in local.objects


def test_schema_bootstrap_quotes_database_without_selecting_it(configured_adapter):
    adapter, local = configured_adapter("gs://bucket/", None)
    adapter.database = "my`db LOCATION 'gs://wrong/place'"
    adapter.create_schema(None, None)
    assert local.queries == ["CREATE DATABASE IF NOT EXISTS `my``db LOCATION 'gs://wrong/place'`"]


def test_schema_bootstrap_refuses_variable_substitution_before_upload(configured_adapter):
    adapter, local = configured_adapter("gs://bucket/", None)
    adapter.database = "${spark.some.database}"
    with pytest.raises(ValueError, match="variable substitution"):
        adapter.create_schema(None, None)
    assert local.objects == {}
    assert local.queries == []
