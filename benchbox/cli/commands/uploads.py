from __future__ import annotations

import click

from benchbox.cli.prompt_guard import confirm_or_refuse
from benchbox.platforms.base.cloud_spark.staging import CloudSparkStaging
from benchbox.platforms.base.dataset_upload import MARKER_FILENAME, read_manifest
from benchbox.utils.formatting import format_bytes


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
        nested = {
            path.rsplit("/", 2)[0] for path in sizes if path.count("/") > 1 and path.endswith(f"/{MARKER_FILENAME}")
        }
        for parent in sorted(nested):
            click.echo(f"Found dataset folders under {root_uri.rstrip('/')}/{parent}")
        return
    click.echo("FINGERPRINT\tBENCHMARK\tSCALE\tFORMAT\tSIZE\tCREATED\tCREATOR")
    for folder in folders:
        try:
            manifest, _ = read_manifest(storage, sizes, folder)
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
    plans: list[tuple[str, dict, list[str]]] = []
    failed = False
    for fingerprint in fingerprints:
        try:
            manifest, listed = read_manifest(storage, sizes, fingerprint)
        except ValueError as error:
            click.echo(f"Refused {fingerprint}: {error}. Nothing in this folder is deleted.", err=True)
            failed = True
            continue
        marker = f"{fingerprint}/{MARKER_FILENAME}"
        present = [path for path in listed if path in sizes]
        extra = sorted(path for path in sizes if path.startswith(f"{fingerprint}/") and path not in {marker, *listed})
        click.echo(
            f"{fingerprint}: {manifest.get('benchmark')} scale {manifest.get('scale')} ({manifest.get('format')}), "
            f"last uploaded by {manifest.get('created_by')}. "
            f"{len(present)} dataset file(s) and the manifest will be deleted."
        )
        if extra:
            click.echo(f"Not listed in the manifest, left in place ({len(extra)}):")
            for path in extra:
                click.echo(f"  {path}")
        plans.append((fingerprint, manifest, [*present, marker]))

    if plans:
        click.echo(
            f"Warning: external tables on any platform may still use these folders under {root_uri}. "
            "BenchBox does not change catalogs or databases."
        )
        if not yes and not confirm_or_refuse(
            "deleting uploaded datasets",
            flag="--yes",
            ask=lambda: click.confirm("Delete these files?", default=False),
        ):
            click.echo("Cancelled.")
        else:
            for fingerprint, manifest, paths in plans:
                failed = not _delete_folder(storage, fingerprint, manifest, paths) or failed

    if failed:
        raise click.exceptions.Exit(1)


def _delete_folder(storage: CloudSparkStaging, fingerprint: str, manifest: dict, paths: list[str]) -> bool:
    deleted = 0
    try:
        current, _ = read_manifest(storage, storage.list_sizes(fingerprint), fingerprint)
        if current != manifest:
            raise ValueError("the dataset was uploaded again after it was listed")
        for path in paths:
            storage.delete_path(path)
            deleted += 1
    except Exception as error:
        click.echo(
            f"Stopped {fingerprint}: {error}. Deleted {deleted} of {len(paths)} files. "
            "Run the same command again to finish.",
            err=True,
        )
        return False
    click.echo(f"Deleted {fingerprint}")
    return True
