from __future__ import annotations

import json
import re

import click

from benchbox.cli.prompt_guard import confirm_or_refuse
from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging
from benchbox.platforms.base.dataset_upload import MARKER_FILENAME
from benchbox.utils.formatting import format_bytes

_FINGERPRINT = re.compile(r"[0-9a-f]{16}")


@click.command(
    "uploads",
    help=(
        "List or delete the dataset folders BenchBox uploaded under ROOT_URI.\n"
        "\n"
        "ROOT_URI is the staging location that holds the dataset folders "
        "(s3://, gs://, abfss://, wasbs://, az://, dbfs:/ or a local path). "
        "Without --delete nothing is changed."
    ),
)
@click.argument("root_uri")
@click.option(
    "--delete",
    "fingerprints",
    multiple=True,
    metavar="FINGERPRINT",
    help="Delete this dataset folder (repeatable).",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
def uploads(root_uri: str, fingerprints: tuple[str, ...], yes: bool) -> None:
    try:
        storage = CloudSparkStaging.from_uri(root_uri)
    except ValueError as error:
        raise click.BadParameter(str(error), param_hint="ROOT_URI") from error
    sizes = storage.list_sizes()
    if fingerprints:
        _delete(storage, sizes, root_uri, dict.fromkeys(fingerprints), yes)
    else:
        _list(storage, sizes, root_uri)


def _list(storage: CloudSparkStaging, sizes: dict[str, int], root_uri: str) -> None:
    folders = sorted(path.split("/")[0] for path in sizes if path.split("/")[1:] == [MARKER_FILENAME])
    if not folders:
        click.echo(f"No BenchBox dataset folders directly under {root_uri}")
        return
    click.echo("FINGERPRINT\tBENCHMARK\tSCALE\tFORMAT\tSIZE\tCREATED\tCREATOR")
    for folder in folders:
        try:
            manifest, _ = _read_manifest(storage, sizes, folder)
        except ValueError as error:
            click.echo(f"{folder}\tcannot be deleted by BenchBox: {error}")
            continue
        size = sum(size for path, size in sizes.items() if path.startswith(f"{folder}/"))
        click.echo(
            "\t".join(
                str(value)
                for value in (
                    folder,
                    manifest.get("benchmark"),
                    manifest.get("scale"),
                    manifest.get("format"),
                    format_bytes(size),
                    str(manifest.get("created_at"))[:10],
                    manifest.get("created_by"),
                )
            )
        )


def _delete(
    storage: CloudSparkStaging,
    sizes: dict[str, int],
    root_uri: str,
    fingerprints: dict[str, None],
    yes: bool,
) -> None:
    plans: list[tuple[str, list[str]]] = []
    refused = False
    for fingerprint in fingerprints:
        try:
            _, listed = _read_manifest(storage, sizes, fingerprint)
        except ValueError as error:
            click.echo(f"Refused {fingerprint}: {error}. Nothing in this folder is deleted.", err=True)
            refused = True
            continue
        marker = f"{fingerprint}/{MARKER_FILENAME}"
        present = [path for path in listed if path in sizes]
        extra = sorted(path for path in sizes if path.startswith(f"{fingerprint}/") and path not in {marker, *listed})
        click.echo(f"{fingerprint}: {len(present)} dataset file(s) and the manifest will be deleted.")
        if extra:
            click.echo(f"Not listed in the manifest, left in place ({len(extra)}):")
            for path in extra:
                click.echo(f"  {path}")
        plans.append((fingerprint, [*present, marker]))

    if plans:
        click.echo(
            f"Warning: external tables may still use these folders under {root_uri}. "
            "BenchBox does not change catalogs or databases."
        )
        if not yes and not confirm_or_refuse(
            "deleting uploaded datasets",
            flag="--yes",
            ask=lambda: click.confirm("Delete these files?", default=False),
        ):
            click.echo("Cancelled.")
            return
        for fingerprint, paths in plans:
            for path in paths:
                storage.delete_path(path)
            click.echo(f"Deleted {fingerprint}")

    if refused:
        raise click.exceptions.Exit(1)


def _read_manifest(storage: CloudSparkStaging, sizes: dict[str, int], fingerprint: str) -> tuple[dict, list[str]]:
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("a fingerprint is 16 lowercase hexadecimal characters")
    marker = f"{fingerprint}/{MARKER_FILENAME}"
    if marker not in sizes:
        raise ValueError(f"there is no {MARKER_FILENAME} manifest")
    try:
        manifest = json.loads(storage.read_file(marker))
    except ValueError as error:
        raise ValueError("the manifest is not valid JSON") from error
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("the manifest version is not supported")
    if manifest.get("fingerprint") != fingerprint:
        raise ValueError("the manifest fingerprint differs from the folder name")
    tables = manifest.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("the manifest has no table list")
    listed = []
    for table, entry in tables.items():
        files = entry.get("files") if isinstance(entry, dict) else None
        if not isinstance(files, list):
            raise ValueError(f"the manifest has no file list for table {table!r}")
        for name in (table, *files):
            if not _is_inside(name):
                raise ValueError(f"the manifest has an unsafe path {name!r}")
        listed.extend(f"{fingerprint}/{table}/{name}" for name in files)
    return manifest, listed


def _is_inside(path: object) -> bool:
    if not isinstance(path, str) or "\\" in path or ".." in path:
        return False
    return all(part not in ("", ".") for part in path.split("/"))
