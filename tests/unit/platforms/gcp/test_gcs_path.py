from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.gcp._gcs_path import GcsStagingPath, parse_gcs_staging_dir, read_gcs_json_lines, upload_gcs_text

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class TestParseGcsStagingDir:
    def test_returns_bucket_and_empty_prefix_when_no_path(self) -> None:
        parsed = parse_gcs_staging_dir("gs://my-bucket")
        assert parsed == GcsStagingPath(bucket="my-bucket", prefix="", uri="gs://my-bucket")

    def test_returns_bucket_and_prefix_when_path_given(self) -> None:
        parsed = parse_gcs_staging_dir("gs://my-bucket/staging/bench")
        assert parsed.bucket == "my-bucket"
        assert parsed.prefix == "staging/bench"
        assert parsed.uri == "gs://my-bucket/staging/bench"

    def test_strips_trailing_slash_on_uri(self) -> None:
        parsed = parse_gcs_staging_dir("gs://my-bucket/staging/")
        assert parsed.uri == "gs://my-bucket/staging"
        assert parsed.prefix == "staging/"

    def test_deep_prefix_preserved(self) -> None:
        parsed = parse_gcs_staging_dir("gs://b/a/b/c/d")
        assert parsed.prefix == "a/b/c/d"

    def test_missing_raises_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError, match="gcs_staging_dir is required"):
            parse_gcs_staging_dir(None)

    def test_empty_raises_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError, match="gcs_staging_dir is required"):
            parse_gcs_staging_dir("")

    def test_wrong_scheme_raises_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError, match="Must start with gs://"):
            parse_gcs_staging_dir("s3://my-bucket/path")

    def test_bare_slash_raises_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError, match="Must start with gs://"):
            parse_gcs_staging_dir("/my-bucket/path")


class TestUploadGcsText:
    @pytest.mark.parametrize("path", ["gs://my-bucket/a/b.py", "my-bucket/a/b.py"])
    def test_splits_bucket_and_blob_with_or_without_scheme(self, path: str) -> None:
        client = MagicMock()
        upload_gcs_text(client, path, "payload")
        client.bucket.assert_called_once_with("my-bucket")
        client.bucket.return_value.blob.assert_called_once_with("a/b.py")
        client.bucket.return_value.blob.return_value.upload_from_string.assert_called_once_with("payload")

    def test_bucket_only_path_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            upload_gcs_text(MagicMock(), "gs://my-bucket", "payload")


class TestReadGcsJsonLines:
    def test_parses_json_blobs_skips_blank_lines_and_ignores_other_blobs(self) -> None:
        json_blob = MagicMock()
        json_blob.name = "p/results/j/part.json"
        json_blob.download_as_string.return_value = b'{"a": 1}\n\n{"b": 9007199254740992.17}\n'
        other_blob = MagicMock()
        other_blob.name = "p/results/j/_SUCCESS"
        client = MagicMock()
        client.bucket.return_value.list_blobs.return_value = [json_blob, other_blob]

        assert read_gcs_json_lines(client, "bkt", "p/results/j/") == [{"a": 1}, {"b": Decimal("9007199254740992.17")}]
        client.bucket.assert_called_once_with("bkt")
        client.bucket.return_value.list_blobs.assert_called_once_with(prefix="p/results/j/")
        other_blob.download_as_string.assert_not_called()
