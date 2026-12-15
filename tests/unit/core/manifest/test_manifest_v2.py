import errno
import json
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from benchbox.core.manifest import (
    ConvertedFileEntry,
    FileEntry,
    ManifestV1,
    ManifestV2,
    TableFormats,
    detect_version,
    get_files_for_format,
    get_preferred_format,
    load_manifest,
    upgrade_v1_to_v2,
    verify_recorded_sha256,
    write_manifest,
)
from benchbox.utils import atomic_manifest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
]


class TestManifestModels:
    def test_file_entry_creation(self):

        entry = FileEntry(path="customer.tbl", size_bytes=100, row_count=10)
        assert entry.path == "customer.tbl"
        assert entry.size_bytes == 100
        assert entry.row_count == 10

    def test_converted_file_entry_creation(self):

        entry = ConvertedFileEntry(
            path="customer.parquet",
            size_bytes=50,
            row_count=10,
            converted_from="tbl",
            converted_at="2025-11-24T10:00:00Z",
            compression="snappy",
            row_groups=1,
            conversion_options={"merge_shards": True},
        )
        assert entry.path == "customer.parquet"
        assert entry.converted_from == "tbl"
        assert entry.compression == "snappy"

    def test_table_formats_creation(self):

        formats = TableFormats(
            formats={
                "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                "parquet": [ConvertedFileEntry(path="customer.parquet", size_bytes=50, row_count=10)],
            }
        )
        assert "tbl" in formats.formats
        assert "parquet" in formats.formats
        assert len(formats.formats["tbl"]) == 1

    def test_manifest_v1_creation(self):
        manifest = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={"customer": [FileEntry(path="customer.tbl", size_bytes=100, row_count=10)]},
        )
        assert manifest.benchmark == "tpch"
        assert manifest.scale_factor == 0.01
        assert "customer" in manifest.tables

    def test_manifest_v2_creation(self):
        manifest = ManifestV2(
            version=2,
            benchmark="tpch",
            scale_factor=0.01,
            format_preference=["parquet", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={"tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)]}
                )
            },
        )
        assert manifest.version == 2
        assert manifest.format_preference == ["parquet", "tbl"]
        assert "customer" in manifest.tables


class TestVersionDetection:
    def test_detect_v1_no_version_field(self):
        data = {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "tables": {"customer": [{"path": "customer.tbl", "size_bytes": 100, "row_count": 10}]},
        }
        assert detect_version(data) == 1

    def test_detect_v2_with_version_field(self):
        data = {
            "version": 2,
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "tables": {
                "customer": {"formats": {"tbl": [{"path": "customer.tbl", "size_bytes": 100, "row_count": 10}]}}
            },
        }
        assert detect_version(data) == 2

    def test_detect_v2_by_structure(self):
        data = {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "tables": {
                "customer": {"formats": {"tbl": [{"path": "customer.tbl", "size_bytes": 100, "row_count": 10}]}}
            },
        }
        assert detect_version(data) == 2

    def test_detect_empty_tables(self):

        data = {"benchmark": "tpch", "scale_factor": 0.01, "tables": {}}
        assert detect_version(data) == 1


@pytest.mark.parametrize(
    ("checksum", "metadata", "expected"),
    [
        ("AB" * 32, {}, True),
        (None, {"sha256": "AB" * 32}, True),
        ("", {}, False),
        (None, {}, False),
    ],
)
def test_verify_recorded_sha256(checksum, metadata, expected):
    entry = ConvertedFileEntry("customer.csv", 20, 1, checksum=checksum, metadata=metadata)
    assert verify_recorded_sha256(entry, "ab" * 32) is expected


@pytest.mark.parametrize(
    ("checksum", "metadata", "message"),
    [
        ("cd" * 32, {}, "Manifest source content differs"),
        ("cd" * 32, {"sha256": "ab" * 32}, "Manifest source content differs"),
        ("ab" * 32, {"sha256": "cd" * 32}, "Manifest source content differs"),
        (None, {"sha256": "invalid"}, "Invalid manifest SHA-256"),
        ("legacy opaque checksum", {}, "Unsupported manifest checksum"),
    ],
)
def test_verify_recorded_sha256_rejects_conflicting_evidence(checksum, metadata, message):
    entry = ConvertedFileEntry("customer.csv", 20, 1, checksum=checksum, metadata=metadata)
    with pytest.raises(ValueError, match=message):
        verify_recorded_sha256(entry, "ab" * 32)


class TestManifestIO:
    def test_checksum_round_trips_through_v1_and_upgrade(self, tmp_path):
        checksum = "ab" * 32
        entry = {"path": "customer.csv", "size_bytes": 100, "row_count": 10, "checksum": checksum}
        v1_data = {"benchmark": "tpcdi", "scale_factor": 1, "tables": {"customer": [entry]}}
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(v1_data), encoding="utf-8")

        v1 = load_manifest(path)
        assert isinstance(v1, ManifestV1)
        write_manifest(v1, path)
        assert json.loads(path.read_text(encoding="utf-8"))["tables"]["customer"] == [entry]

        restored_v1 = load_manifest(path)
        assert isinstance(restored_v1, ManifestV1)
        write_manifest(upgrade_v1_to_v2(restored_v1), path)
        v2 = load_manifest(path)
        assert isinstance(v2, ManifestV2)
        assert verify_recorded_sha256(v2.tables["customer"].formats["csv"][0], checksum)
        write_manifest(v2, path)
        assert json.loads(path.read_text(encoding="utf-8"))["tables"]["customer"]["formats"]["csv"] == [entry]

    def test_v2_format_names_and_preferences_are_case_insensitive(self, tmp_path):
        entry = {"path": "customer.parquet", "size_bytes": 50, "row_count": 10}
        path = tmp_path / "manifest.json"
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "format_preference": ["PARQUET"],
                    "tables": {"customer": {"formats": {"PARQUET": [entry]}}},
                }
            ),
            encoding="utf-8",
        )

        manifest = load_manifest(path)
        assert isinstance(manifest, ManifestV2)
        assert manifest.format_preference == ["parquet"]
        assert get_files_for_format(manifest, "customer", "parquet") == ["customer.parquet"]

    def test_v2_rejects_format_case_collisions(self, tmp_path):
        path = tmp_path / "manifest.json"
        path.write_text(
            json.dumps({"version": 2, "tables": {"customer": {"formats": {"parquet": [], "PARQUET": []}}}}),
            encoding="utf-8",
        )

        with pytest.raises(ValueError, match="Duplicate manifest format"):
            load_manifest(path)

    def test_load_v1_manifest(self, tmp_path):
        manifest_data = {
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "tables": {"customer": [{"path": "customer.tbl", "size_bytes": 100, "row_count": 10}]},
        }

        manifest_path = tmp_path / "manifest.json"
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f)

        manifest = load_manifest(manifest_path)
        assert isinstance(manifest, ManifestV1)
        assert manifest.benchmark == "tpch"
        assert "customer" in manifest.tables

    def test_load_v2_manifest(self, tmp_path):
        manifest_data = {
            "version": 2,
            "benchmark": "tpch",
            "scale_factor": 0.01,
            "format_preference": ["parquet", "tbl"],
            "tables": {
                "customer": {"formats": {"tbl": [{"path": "customer.tbl", "size_bytes": 100, "row_count": 10}]}}
            },
        }

        manifest_path = tmp_path / "manifest.json"
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest_data, f)

        manifest = load_manifest(manifest_path)
        assert isinstance(manifest, ManifestV2)
        assert manifest.version == 2
        assert manifest.format_preference == ["parquet", "tbl"]
        assert "customer" in manifest.tables

    def test_write_v1_manifest(self, tmp_path):
        manifest = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={"customer": [FileEntry(path="customer.tbl", size_bytes=100, row_count=10)]},
        )

        manifest_path = tmp_path / "manifest.json"
        write_manifest(manifest, manifest_path)

        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)

        assert data["benchmark"] == "tpch"
        assert "customer" in data["tables"]
        assert "version" not in data

    def test_write_v2_manifest(self, tmp_path):
        manifest = ManifestV2(
            version=2,
            benchmark="tpch",
            scale_factor=0.01,
            format_preference=["parquet", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={"tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)]}
                )
            },
        )

        manifest_path = tmp_path / "manifest.json"
        write_manifest(manifest, manifest_path)

        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)

        assert data["version"] == 2
        assert data["format_preference"] == ["parquet", "tbl"]
        assert "customer" in data["tables"]
        assert "formats" in data["tables"]["customer"]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_replacement_preserves_shared_manifest_permissions(self, tmp_path):
        path = tmp_path / "manifest.json"
        path.write_text("{}")
        path.chmod(0o640)
        before = path.stat()
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)
        after = path.stat()
        assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
        assert stat.S_IMODE(after.st_mode) == 0o640
        assert load_manifest(path).benchmark == "tpch"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
    def test_new_manifest_uses_directory_defaults_and_updates_through_links(self, tmp_path):
        path = tmp_path / "manifest.json"
        peer = tmp_path / "peer"
        peer.touch()
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)
        assert stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(peer.stat().st_mode)
        link = tmp_path / "alias.json"
        link.symlink_to(path)
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=2, tables={}), link)
        assert link.is_symlink()
        assert load_manifest(path).scale_factor == 2

    @pytest.mark.skipif(os.name == "nt", reason="POSIX group ownership")
    def test_replacement_preserves_nondefault_group(self, tmp_path):
        path = tmp_path / "manifest.json"
        path.write_text("{}", encoding="utf-8")
        default_gid = path.stat().st_gid
        if os.getuid() == 0:
            other_gid = default_gid + 1
        else:
            other_gid = next((gid for gid in os.getgroups() if gid != default_gid), None)
            if other_gid is None:
                pytest.skip("No supplementary group available")
        os.chown(path, -1, other_gid)

        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)

        assert path.stat().st_gid == other_gid

    @pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX ACL xattrs")
    def test_replacement_preserves_linux_posix_acl(self, tmp_path, monkeypatch):
        path = tmp_path / "manifest.json"
        path.write_text("{}", encoding="utf-8")
        acl_name = "system.posix_acl_access"
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, perms, qualifier)
            for tag, perms, qualifier in [
                (0x01, 6, 0xFFFFFFFF),
                (0x02, 4, os.getuid() + 1),
                (0x04, 0, 0xFFFFFFFF),
                (0x10, 4, 0xFFFFFFFF),
                (0x20, 0, 0xFFFFFFFF),
            ]
        )
        try:
            os.setxattr(path, acl_name, acl)
            default_acl = bytearray(acl)
            struct.pack_into("<H", default_acl, 6, 5)
            os.setxattr(tmp_path, "system.posix_acl_default", default_acl)
        except OSError as error:
            if error.errno != errno.ENOTSUP:
                raise
            pytest.skip("Filesystem does not support POSIX ACLs")
        acl_before = os.getxattr(path, acl_name)
        setxattr = os.setxattr

        def assert_private_during_acl_install(target, name, value):
            assert target.parent != tmp_path.resolve()
            assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
            assert path.read_text(encoding="utf-8") == "{}"
            setxattr(target, name, value)

        monkeypatch.setattr(os, "setxattr", assert_private_during_acl_install)
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)

        assert os.getxattr(path, acl_name) == acl_before
        assert load_manifest(path).benchmark == "tpch"

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
    def test_replacement_preserves_macos_extended_acl(self, tmp_path, monkeypatch):
        path = tmp_path / "manifest.json"
        path.write_text("{}", encoding="utf-8")
        subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(path)], check=True)
        subprocess.run(["/bin/chmod", "+a", "everyone allow search,directory_inherit", str(tmp_path)], check=True)

        def acl_lines():
            return subprocess.check_output(["/bin/ls", "-le", str(path)], text=True).splitlines()[1:]

        before = acl_lines()
        assert any("everyone allow read" in line for line in before)

        open_file = os.open

        def assert_private_before_open(target, flags, mode):
            target = Path(target)
            assert target.parent != tmp_path.resolve()
            assert stat.S_IMODE(target.parent.stat().st_mode) & 0o077 == 0
            directory_acl = subprocess.check_output(["/bin/ls", "-led", str(target.parent)], text=True)
            assert not directory_acl.splitlines()[1:]
            return open_file(target, flags, mode)

        monkeypatch.setattr(os, "open", assert_private_before_open)
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)

        assert acl_lines() == before
        assert load_manifest(path).benchmark == "tpch"

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows DACLs")
    def test_replacement_preserves_windows_protected_dacl(self, tmp_path, monkeypatch):
        path = tmp_path / "manifest.json"
        path.write_text("{}", encoding="utf-8")
        subprocess.run(["icacls", str(path), "/inheritance:d", "/grant", "*S-1-1-0:(R)"], check=True)
        before = subprocess.check_output(["icacls", str(path)])
        copy_security = atomic_manifest._copy_windows_security

        def assert_private_during_dacl_install(source, target):
            with pytest.raises(PermissionError):
                target.read_bytes()
            assert path.read_text(encoding="utf-8") == "{}"
            copy_security(source, target)

        monkeypatch.setattr(atomic_manifest, "_copy_windows_security", assert_private_during_dacl_install)
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)

        assert subprocess.check_output(["icacls", str(path)]) == before
        assert load_manifest(path).benchmark == "tpch"

    def test_failed_access_preservation_keeps_manifest_and_leaves_no_staging_file(self, tmp_path, monkeypatch):
        path = tmp_path / "manifest.json"
        write_manifest(ManifestV2(benchmark="tpch", scale_factor=1, tables={}), path)

        def reject_access(source, target, original):
            raise PermissionError(errno.EACCES, "Cannot preserve manifest access", target)

        monkeypatch.setattr(atomic_manifest, "_preserve_access", reject_access)
        with pytest.raises(PermissionError, match="Cannot preserve manifest access"):
            write_manifest(ManifestV2(benchmark="tpch", scale_factor=2, tables={}), path)

        assert load_manifest(path).scale_factor == 1
        assert list(tmp_path.iterdir()) == [path]

    def test_failed_replacement_keeps_manifest_and_leaves_no_staging_file(self, tmp_path, monkeypatch):
        path = tmp_path / "manifest.json"
        original = ManifestV2(benchmark="tpch", scale_factor=1, tables={})
        write_manifest(original, path)

        def reject_replace(source, target):
            raise PermissionError(errno.EACCES, "Cannot replace manifest", target)

        monkeypatch.setattr(os, "replace", reject_replace)
        with pytest.raises(PermissionError):
            write_manifest(ManifestV2(benchmark="tpch", scale_factor=2, tables={}), path)

        assert load_manifest(path).scale_factor == 1
        assert list(tmp_path.iterdir()) == [path]

    def test_write_v2_with_conversion_metadata(self, tmp_path):
        manifest = ManifestV2(
            version=2,
            benchmark="tpch",
            scale_factor=0.01,
            format_preference=["parquet", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "parquet": [
                            ConvertedFileEntry(
                                path="customer.parquet",
                                size_bytes=50,
                                row_count=10,
                                converted_from="tbl",
                                converted_at="2025-11-24T10:00:00Z",
                                compression="snappy",
                                row_groups=1,
                                conversion_options={"merge_shards": True},
                            )
                        ],
                    }
                )
            },
        )

        manifest_path = tmp_path / "manifest.json"
        write_manifest(manifest, manifest_path)

        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)

        parquet_files = data["tables"]["customer"]["formats"]["parquet"]
        assert parquet_files[0]["converted_from"] == "tbl"
        assert parquet_files[0]["compression"] == "snappy"
        assert parquet_files[0]["conversion_options"]["merge_shards"] is True


class TestManifestUpgrade:
    def test_upgrade_v1_to_v2(self):
        v1 = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={"customer": [FileEntry(path="customer.tbl", size_bytes=100, row_count=10)]},
        )

        v2 = upgrade_v1_to_v2(v1)

        assert isinstance(v2, ManifestV2)
        assert v2.version == 2
        assert v2.benchmark == "tpch"
        assert v2.scale_factor == 0.01
        assert "customer" in v2.tables
        assert "tbl" in v2.tables["customer"].formats
        assert "tbl" in v2.format_preference

    def test_upgrade_preserves_metadata(self):

        v1 = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={"customer": [FileEntry(path="customer.tbl", size_bytes=100, row_count=10)]},
            compression={"type": "zstd", "level": 3},
            parallel=4,
            created_at="2025-11-24T09:00:00Z",
            generator_version="0.1.0",
        )

        v2 = upgrade_v1_to_v2(v1)

        assert v2.compression == {"type": "zstd", "level": 3}
        assert v2.parallel == 4
        assert v2.created_at == "2025-11-24T09:00:00Z"
        assert v2.generator_version == "0.1.0"

    def test_upgrade_detects_parquet_format(self):

        v1 = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={"customer": [FileEntry(path="customer.parquet", size_bytes=100, row_count=10)]},
        )

        v2 = upgrade_v1_to_v2(v1)

        assert "parquet" in v2.tables["customer"].formats
        assert "parquet" in v2.format_preference

    def test_upgrade_detects_csv_format(self):

        v1 = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={"customer": [FileEntry(path="customer.csv", size_bytes=100, row_count=10)]},
        )

        v2 = upgrade_v1_to_v2(v1)

        assert "csv" in v2.tables["customer"].formats


class TestFormatPreferences:
    def test_get_preferred_format_manifest_preference_wins_by_default(self):
        manifest = ManifestV2(
            version=2,
            format_preference=["parquet", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "parquet": [ConvertedFileEntry(path="customer.parquet", size_bytes=50, row_count=10)],
                    }
                )
            },
        )

        preferred = get_preferred_format(manifest, "customer", "duckdb")
        assert preferred == "parquet"

        preferred = get_preferred_format(manifest, "customer", "redshift")
        assert preferred == "parquet"

    def test_get_preferred_format_can_prefer_platform_defaults_when_requested(self):

        manifest = ManifestV2(
            version=2,
            format_preference=["parquet", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "parquet": [ConvertedFileEntry(path="customer.parquet", size_bytes=50, row_count=10)],
                    }
                )
            },
        )

        preferred = get_preferred_format(
            manifest,
            "customer",
            "redshift",
            prefer_platform_defaults=True,
        )
        assert preferred == "tbl"

    def test_get_preferred_format_platform_preference_no_manifest_pref(self):

        manifest = ManifestV2(
            version=2,
            format_preference=[],
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "parquet": [ConvertedFileEntry(path="customer.parquet", size_bytes=50, row_count=10)],
                    }
                )
            },
        )

        preferred = get_preferred_format(manifest, "customer", "duckdb")
        assert preferred == "tbl"

    def test_get_preferred_format_external_mode_uses_external_capabilities(self):

        manifest = ManifestV2(
            version=2,
            format_preference=[],
            tables={
                "lineitem": TableFormats(
                    formats={
                        "parquet": [ConvertedFileEntry(path="lineitem.parquet", size_bytes=50, row_count=10)],
                        "delta": [ConvertedFileEntry(path="lineitem", size_bytes=0, row_count=10)],
                    }
                )
            },
        )

        assert get_preferred_format(manifest, "lineitem", "bigquery") == "parquet"
        assert get_preferred_format(manifest, "lineitem", "bigquery", table_mode="external") == "parquet"
        assert (
            get_preferred_format(
                manifest,
                "lineitem",
                "bigquery",
                table_mode="external",
                platform_config={
                    "staging_root": "gs://bucket/prefix",
                    "biglake_connection": "project.us.conn",
                },
            )
            == "delta"
        )

    def test_get_preferred_format_fallback(self):

        manifest = ManifestV2(
            version=2,
            format_preference=[],
            tables={
                "customer": TableFormats(
                    formats={"tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)]}
                )
            },
        )

        preferred = get_preferred_format(manifest, "customer", "duckdb")
        assert preferred == "tbl"

    def test_get_preferred_format_unlisted_platform_falls_back_to_first_available(self):

        manifest = ManifestV2(
            version=2,
            format_preference=["delta", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "delta": [ConvertedFileEntry(path="customer", size_bytes=50, row_count=10)],
                    }
                )
            },
        )

        preferred = get_preferred_format(manifest, "customer", "some-unlisted-platform")
        assert preferred == "tbl"

    def test_get_preferred_format_missing_table(self):

        manifest = ManifestV2(version=2, tables={})

        preferred = get_preferred_format(manifest, "customer", "duckdb")
        assert preferred is None

    def test_get_files_for_format(self):

        manifest = ManifestV2(
            version=2,
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "parquet": [
                            ConvertedFileEntry(path="customer.parquet", size_bytes=50, row_count=10),
                            ConvertedFileEntry(path="customer_2.parquet", size_bytes=50, row_count=10),
                        ],
                    }
                )
            },
        )

        files = get_files_for_format(manifest, "customer", "parquet")
        assert len(files) == 2
        assert "customer.parquet" in files
        assert "customer_2.parquet" in files

    def test_get_files_for_missing_format(self):

        manifest = ManifestV2(
            version=2,
            tables={
                "customer": TableFormats(
                    formats={"tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)]}
                )
            },
        )

        files = get_files_for_format(manifest, "customer", "delta")
        assert files == []

    def test_get_files_for_missing_table(self):

        manifest = ManifestV2(version=2, tables={})

        files = get_files_for_format(manifest, "customer", "tbl")
        assert files == []


class TestManifestRoundTrip:
    def test_v1_roundtrip(self, tmp_path):
        original = ManifestV1(
            benchmark="tpch",
            scale_factor=0.01,
            tables={
                "customer": [FileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                "orders": [FileEntry(path="orders.tbl", size_bytes=200, row_count=20)],
            },
        )

        manifest_path = tmp_path / "manifest.json"
        write_manifest(original, manifest_path)
        loaded = load_manifest(manifest_path)

        assert isinstance(loaded, ManifestV1)
        assert loaded.benchmark == original.benchmark
        assert loaded.scale_factor == original.scale_factor
        assert len(loaded.tables) == 2

    def test_v2_roundtrip(self, tmp_path):
        original = ManifestV2(
            version=2,
            benchmark="tpch",
            scale_factor=0.01,
            format_preference=["parquet", "tbl"],
            tables={
                "customer": TableFormats(
                    formats={
                        "tbl": [ConvertedFileEntry(path="customer.tbl", size_bytes=100, row_count=10)],
                        "parquet": [
                            ConvertedFileEntry(
                                path="customer.parquet",
                                size_bytes=50,
                                row_count=10,
                                converted_from="tbl",
                                converted_at="2025-11-24T10:00:00Z",
                            )
                        ],
                    }
                )
            },
        )

        manifest_path = tmp_path / "manifest.json"
        write_manifest(original, manifest_path)
        loaded = load_manifest(manifest_path)

        assert isinstance(loaded, ManifestV2)
        assert loaded.version == 2
        assert loaded.format_preference == ["parquet", "tbl"]
        assert "parquet" in loaded.tables["customer"].formats


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
