# Copyright 2026 Joe Harris / BenchBox Project

# Licensed under the MIT License. See LICENSE file in the project root for details.

from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import click
from rich.markup import escape

from benchbox.cli.exit_codes import ExitCode, exit_code_help
from benchbox.cli.output import ResultExporter
from benchbox.cli.prompt_guard import confirm_or_refuse
from benchbox.cli.pseudonym_salt import ensure_publication_salt
from benchbox.cli.publication_guard import (
    MAINTAINER_LABEL_ENV_VAR,
    enforce_maintainer_label,
    maintainer_label_refusal,
)
from benchbox.cli.shared import console
from benchbox.core.publishing.admission import is_tpcds_result, publish_admission, unofficial_result_subject
from benchbox.core.publishing.bundle_publisher import COMPANION_SUFFIXES, VALID_LABELS, BundlePublisher
from benchbox.core.publishing.store import PublicationStore
from benchbox.core.results.anonymization import (
    AnonymizationConfig,
    MissingPublicPseudonymSaltError,
    find_public_path_leaks,
    is_unstructured_plan,
    public_plans_payload,
)
from benchbox.core.results.canonical_json import canonical_json_text
from benchbox.core.results.loader import ResultLoadError, UnsupportedSchemaError, load_result_file
from benchbox.core.runtime_paths import resolve_results_dir_from_env
from benchbox.validation.bundle import (
    OVERRIDE_SUFFIX,
    contains_raw_plan_text,
    unanonymized_plans_findings,
    unanonymized_tuning_findings,
)

PLANS_SUFFIX = ".plans.json"

PUBLISH_EXIT_CODES = (ExitCode.SUCCESS, ExitCode.ERROR, ExitCode.ACKNOWLEDGEMENT_REQUIRED)


@click.group(
    "publish",
    help=(
        "Publish and track schema-v2 result bundles.\n"
        "\n"
        "Copies an already-exported result bundle to a storage destination and\n"
        "records a durable reference in the publication history. Distinct from\n"
        "'benchbox export', which serialises live benchmark results to disk.\n"
        "\n"
        "\b\n"
        "Backends and reference types:\n"
        "  local path         -> file:///abs/path/to/bundle.json\n"
        "  s3://bucket/prefix -> s3://bucket/prefix/bundle.json\n"
        "  gs://bucket/prefix -> gs://bucket/prefix/bundle.json\n"
        "  abfss://...        -> abfss://.../bundle.json\n"
        "\n"
        "\b\n"
        "The 'maintainer-run' trust label is restricted: it is refused unless\n"
        f"{MAINTAINER_LABEL_ENV_VAR}=1 is set. Choose another label otherwise.\n"
        "\n"
        "\b\n"
        "Examples:\n"
        "  benchbox publish run results/tpch_sf1_duckdb.json\n"
        "  benchbox publish run results/tpch_sf1_duckdb.json --target /mnt/shared/benchbox\n"
        "  benchbox publish run results/tpch_sf1_duckdb.json --target s3://my-bucket/benchbox\n"
        "  benchbox publish run results/tpch_sf1_duckdb.json --label community-submission\n"
        "  benchbox publish list\n"
        "  benchbox publish show abc123def456\n"
        "  benchbox publish remove abc123def456\n"
        "\n"
        "\b\n"
        "Exit codes:\n"
        f"{exit_code_help(PUBLISH_EXIT_CODES)}"
    ),
)
def publish() -> None:
    pass


@publish.command(
    "run",
    help=(
        "Publish a schema-v2 result bundle to a storage destination.\n"
        "\n"
        "RESULT_FILE: Path to the primary .json result file (optional; use --last for auto-select).\n"
        "\n"
        f"The 'maintainer-run' label needs {MAINTAINER_LABEL_ENV_VAR}=1; without it publish exits 6."
    ),
)
@click.argument("result_file", required=False, type=click.Path())
@click.option(
    "--target",
    default="benchmark_runs/published",
    show_default=True,
    help="Destination directory or cloud URI (s3://, gs://, abfss://).",
)
@click.option(
    "--label",
    type=click.Choice(list(VALID_LABELS), case_sensitive=False),
    default="maintainer-run",
    show_default=True,
    help="Trust / provenance label for this publication.",
)
@click.option(
    "--last",
    is_flag=True,
    help="Publish the most recent result file.",
)
@click.option("--benchmark", type=str, help="Filter by benchmark name when using --last.")
@click.option("--platform", type=str, help="Filter by platform name when using --last.")
@click.option("--dry-run", is_flag=True, help="Preview without publishing.")
@click.pass_context
def publish_run(ctx, result_file, target, label, last, benchmark, platform, dry_run):
    enforce_maintainer_label(label.lower())
    source_path = _resolve_source(result_file, last, benchmark, platform)
    if source_path is None:
        return

    try:
        _result, _ = load_result_file(source_path)
        _decision = publish_admission(_result, label)
        if not _decision.allowed:
            if _decision.code == "unofficial_compliance":
                console.print(
                    f"\n[red]❌ Publish refused: compliance_class={_decision.reason}[/red]\n"
                    f"   This result was produced with {unofficial_result_subject(_result)}.\n"
                    "   To publish anyway, add: [bold]--label unofficial-research[/bold]\n"
                    "   Note: unofficial results must not be used for comparative benchmarking."
                )
                if is_tpcds_result(_result):
                    console.print("   See _sources/tpcds-subscale-contract.md for details.")
            elif _decision.code == "legacy_tpcdi":
                console.print(f"\n[red]❌ Publish refused: {_decision.reason}[/red]")
            else:
                console.print(
                    f"\n[red]❌ Publish refused: result is not a clean pass ({_decision.reason})[/red]\n"
                    "   Partial runs remain available as local artifacts but are not publishable."
                )
            raise SystemExit(1)
    except (ResultLoadError, UnsupportedSchemaError, FileNotFoundError):
        pass

    if dry_run:
        _preview_publish(source_path, target, label)
        return

    publish_source, scratch = _redacted_publish_source(source_path)
    if publish_source is None:
        console.print("[red]Publish refused:[/red] could not produce a complete anonymized bundle.")
        raise SystemExit(1)
    companion_count = _count_companions(publish_source)
    try:
        store = PublicationStore()
        publisher = BundlePublisher(destination=target, store=store, label=label)
        result = publisher.publish(publish_source, record_source=source_path)
    finally:
        if scratch is not None:
            scratch.cleanup()
    if not result.success:
        for err in result.errors:
            console.print(f"[red]Error:[/red] {err}")
        raise SystemExit(1)

    if result.errors:
        for err in result.errors:
            console.print(f"[yellow]Warning:[/yellow] {err}")

    console.print(f"[green]Published:[/green] {publish_source.name}")
    if result.record:
        console.print(f"  ID:        {result.record.pub_id}")
    console.print(f"  Reference: {result.reference}")
    console.print(f"  Label:     {label}")

    if companion_count:
        console.print(f"  + {companion_count} companion file(s) also published")


@publish.command("list", help=("List published artifacts from the publication history."))
@click.option("--benchmark", type=str, help="Filter by benchmark name.")
@click.option("--platform", type=str, help="Filter by platform name.")
@click.option("--label", type=str, help="Filter by label.")
def publish_list(benchmark, platform, label):
    store = PublicationStore()
    records = store.list_all()

    if benchmark:
        records = [r for r in records if benchmark.lower() in r.benchmark.lower()]
    if platform:
        records = [r for r in records if platform.lower() in r.platform.lower()]
    if label:
        records = [r for r in records if r.label == label]

    if not records:
        console.print("[yellow]No publications found.[/yellow]")
        console.print("[dim]Tip: Use 'benchbox publish run results/your-result.json' to publish a result.[/dim]")
        return

    console.print(f"\n[bold]Published artifacts ({len(records)} total)[/bold]")
    console.print(f"Store: [dim]{store.store_path}[/dim]\n")

    try:
        from rich.table import Table

        table = Table(show_header=True)
        table.add_column("ID", style="cyan", width=14)
        table.add_column("Benchmark", style="green")
        table.add_column("Platform", style="blue")
        table.add_column("Label", style="dim")
        table.add_column("Published At", style="dim")
        table.add_column("Reference", style="dim")

        for rec in records:
            ts = rec.published_at[:19].replace("T", " ") if rec.published_at else ""
            ref = rec.reference
            if len(ref) > 60:
                ref = "..." + ref[-57:]
            table.add_row(rec.pub_id, rec.benchmark, rec.platform, rec.label, ts, ref)

        console.print(table)
    except Exception:
        for rec in records:
            ts = rec.published_at[:19].replace("T", " ") if rec.published_at else ""
            console.print(f"  {rec.pub_id}  {rec.benchmark}/{rec.platform}  {ts}")
            console.print(f"    -> {rec.reference}")


@publish.command("show", help=("Show details of a published artifact by ID."))
@click.argument("pub_id")
def publish_show(pub_id):
    store = PublicationStore()
    rec = store.get(pub_id)

    if rec is None:
        console.print(f"[red]No publication found with ID: {pub_id}[/red]")
        raise SystemExit(1)

    console.print(f"\n[bold]Publication {rec.pub_id}[/bold]")
    console.print(f"  Benchmark:    {rec.benchmark or '(unknown)'}")
    console.print(f"  Platform:     {rec.platform or '(unknown)'}")
    console.print(f"  Scale factor: {rec.scale_factor}")
    console.print(f"  Label:        {rec.label}")
    console.print(f"  Published at: {rec.published_at}")
    console.print(f"  Source:       {rec.source_path}")
    console.print(f"  Destination:  {rec.destination}")
    console.print(f"  Reference:    {rec.reference}")


@publish.command(
    "remove",
    help=(
        "Remove a publication record.\n"
        "\n"
        "This removes the metadata entry only. The underlying artifact files are\n"
        "NOT deleted from the destination.\n"
        "\n"
        "PUB_ID: The publication ID to remove (from 'benchbox publish list')."
    ),
)
@click.argument("pub_id")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
def publish_remove(pub_id, yes):
    store = PublicationStore()
    rec = store.get(pub_id)

    if rec is None:
        console.print(f"[red]No publication found with ID: {pub_id}[/red]")
        raise SystemExit(1)

    console.print("[bold]Publication to remove:[/bold]")
    console.print(f"  ID:        {rec.pub_id}")
    console.print(f"  Benchmark: {rec.benchmark}/{rec.platform}")
    console.print(f"  Reference: {rec.reference}")
    console.print("[dim]Note: artifact files are NOT deleted from the destination.[/dim]")

    if not yes:
        if not confirm_or_refuse(
            "removing a publication record",
            flag="--yes",
            ask=lambda: click.confirm("\nRemove this publication record?", default=False),
        ):
            console.print("[yellow]Cancelled.[/yellow]")
            return

    store.remove(pub_id)
    console.print(f"[green]Removed publication {pub_id}[/green]")


def _resolve_source(
    result_file: str | None,
    last: bool,
    benchmark: str | None,
    platform: str | None,
) -> Path | None:
    if result_file:
        path = Path(result_file)
        if not path.exists():
            console.print(f"[red]File not found: {result_file}[/red]")
            return None
        return path

    if last:
        from benchbox.core.results.loader import find_latest_result

        default_results_dir = resolve_results_dir_from_env()
        path = find_latest_result(default_results_dir, benchmark=benchmark, platform=platform)
        if not path:
            console.print("[yellow]No results found.[/yellow]")
            if benchmark or platform:
                filters = []
                if benchmark:
                    filters.append(f"benchmark={benchmark}")
                if platform:
                    filters.append(f"platform={platform}")
                console.print(f"  Filters: {', '.join(filters)}")
            return None
        console.print(f"[blue]Using latest result:[/blue] {path.name}")
        return path

    console.print("[yellow]Please specify a result file or use --last.[/yellow]")
    console.print("\n[bold]Examples:[/bold]")
    console.print("  benchbox publish run results/tpch_sf1_duckdb.json")
    console.print("  benchbox publish run --last --benchmark tpch")
    console.print("  benchbox publish list")
    return None


def _raw_plan_refused(payload: dict[str, Any]) -> bool:
    if not contains_raw_plan_text(payload):
        return False
    console.print(
        "[red]Publish refused:[/red] Raw engine plan text cannot be published. Export structural plans instead."
    )
    return True


def _source_bundle_is_clean_and_complete(source: Path, payload: object) -> bool | None:
    if not isinstance(payload, dict):
        return False
    if _raw_plan_refused(payload):
        return None
    export_data = payload.get("export")
    if (
        not isinstance(export_data, dict)
        or export_data.get("anonymized") is not True
        or unanonymized_tuning_findings(payload)
        or unanonymized_plans_findings(payload, primary=payload)
        or find_public_path_leaks(payload, roots=_local_roots(source))
    ):
        return False
    for suffix in COMPANION_SUFFIXES:
        companion = source.parent / (source.stem + suffix)
        if not companion.exists():
            continue
        try:
            companion_payload = json.loads(companion.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(companion_payload, dict):
            return None
        if _raw_plan_refused(companion_payload):
            return None
        queries = companion_payload.get("queries")
        if suffix == PLANS_SUFFIX and isinstance(queries, dict):
            if any(is_unstructured_plan(e) for e in queries.values() if isinstance(e, dict)):
                return False
        if (
            unanonymized_tuning_findings(companion_payload)
            or unanonymized_plans_findings(companion_payload, primary=payload)
            or find_public_path_leaks(companion_payload, roots=_local_roots(source))
        ):
            return False
    return True


def _local_roots(source: Path) -> list[str]:
    return [str(source.parent.resolve())]


def _report_path_leaks(path: Path, leaks: list[str]) -> None:
    fields = ", ".join(escape(field) for field in sorted(set(leaks))[:5])
    console.print(f"[red]Publish refused:[/red] {escape(path.name)} contains a local path in field(s): {fields}")


def _preview_publish(source_path: Path, target: str, label: str) -> None:
    try:
        payload = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = None
    if _obt_evidence_refused(payload):
        raise SystemExit(1)
    console.print(f"[bold]Dry run - would publish:[/bold] {source_path}")
    console.print(f"  Target:  {target}")
    console.print(f"  Label:   {label}")
    companion_count = _count_companions(source_path)
    if companion_count:
        console.print(f"  + {companion_count} companion file(s)")


def _obt_evidence_refused(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    from benchbox.validation.bundle import obt_eligibility_errors

    errors = obt_eligibility_errors(payload)
    if errors:
        console.print(f"[red]Publish refused:[/red] {escape(errors[0])}")
    return bool(errors)


def _redacted_publish_source(source_bundle: Path) -> tuple[Path | None, TemporaryDirectory[str] | None]:
    source = Path(source_bundle)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if _obt_evidence_refused(payload):
        return None, None
    source_status = _source_bundle_is_clean_and_complete(source, payload)
    if source_status is None:
        return None, None
    if source_status:
        return source, None
    try:
        loaded, _ = load_result_file(source_bundle)
    except (ResultLoadError, UnsupportedSchemaError, FileNotFoundError, OSError, ValueError):
        return None, None
    try:
        salt = ensure_publication_salt()
    except MissingPublicPseudonymSaltError as exc:
        console.print(f"[red]Publish refused:[/red] {escape(str(exc))}")
        return None, None
    scratch = TemporaryDirectory(prefix="benchbox-publish-")
    try:
        loaded.output_filename = Path(source_bundle).name
        exporter = ResultExporter(
            output_dir=scratch.name,
            anonymize=True,
            anonymization_config=AnonymizationConfig(machine_id_salt=salt),
        )
        exported = exporter.export_result(loaded, ["json"])
    except Exception:
        scratch.cleanup()
        return None, None
    redacted = exported.get("json")
    if redacted is None:
        scratch.cleanup()
        return None, None
    redacted_path = Path(redacted)
    if not _redacted_bundle_is_complete_and_clean(source, redacted_path, payload):
        scratch.cleanup()
        return None, None
    return redacted_path, scratch


def _redacted_bundle_is_complete_and_clean(source: Path, redacted_path: Path, primary: dict[str, Any]) -> bool:
    roots = _local_roots(source)
    for suffix in COMPANION_SUFFIXES:
        source_companion = source.parent / (source.stem + suffix)
        if not source_companion.exists():
            continue
        output_companion = redacted_path.parent / (redacted_path.stem + suffix)
        if suffix == OVERRIDE_SUFFIX:
            if source_companion.is_symlink() or not source_companion.is_file():
                return False
            try:
                shutil.copyfile(source_companion, output_companion)
            except OSError:
                return False
            if not _redacted_output_is_clean(output_companion, roots=roots, primary=primary):
                return False
            continue
        if output_companion.is_file():
            if suffix != PLANS_SUFFIX:
                continue
            if not _redacted_output_is_clean(output_companion, roots=roots, primary=primary):
                return False
        if suffix in (".plans.json", ".tuning.json", ".applied.json"):
            if _copy_clean_companion(source_companion, output_companion, primary) is not True:
                return False
        else:
            return False
    if not _redacted_output_is_clean(redacted_path, roots=roots, require_anonymized_marker=True):
        return False
    for suffix in COMPANION_SUFFIXES:
        if suffix == OVERRIDE_SUFFIX:
            continue
        output_companion = redacted_path.parent / (redacted_path.stem + suffix)
        if output_companion.exists() and not _redacted_output_is_clean(output_companion, roots=roots, primary=primary):
            return False
    return True


def _copy_clean_companion(source: Path, destination: Path, primary: dict[str, Any]) -> bool | None:
    if source.is_symlink() or not source.is_file():
        return None
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    roots = _local_roots(source)
    if destination.name.endswith(PLANS_SUFFIX):
        if _raw_plan_refused(payload):
            return False
        sanitized = public_plans_payload(payload, roots, primary=primary)
    else:
        sanitized = payload
    leaks = find_public_path_leaks(sanitized, roots=roots)
    if leaks:
        _report_path_leaks(source, leaks)
        return False
    if unanonymized_tuning_findings(sanitized) or unanonymized_plans_findings(sanitized, primary=primary):
        return False
    try:
        if sanitized == payload:
            shutil.copyfile(source, destination)
        else:
            destination.write_text(canonical_json_text(sanitized), encoding="utf-8")
    except OSError:
        return None
    return True


def _redacted_output_is_clean(
    path: Path,
    *,
    roots: list[str] | None = None,
    require_anonymized_marker: bool = False,
    primary: dict[str, Any] | None = None,
) -> bool:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if require_anonymized_marker:
        export_data = payload.get("export")
        if not isinstance(export_data, dict) or export_data.get("anonymized") is not True:
            return False
    leaks = find_public_path_leaks(payload, roots=roots or ())
    if leaks:
        _report_path_leaks(path, leaks)
        return False
    return not unanonymized_tuning_findings(payload) and not unanonymized_plans_findings(
        payload, primary=payload if require_anonymized_marker else primary
    )


def _count_companions(source: Path) -> int:
    stem = source.stem
    return sum(1 for s in COMPANION_SUFFIXES if (source.parent / (stem + s)).exists())


def publish_bundle(
    source_bundle: Path,
    target: str = "benchmark_runs/published",
    label: str = "maintainer-run",
    quiet: bool = False,
) -> str | None:
    if label not in VALID_LABELS:
        console.print(
            f"[red]Publish refused:[/red] invalid trust label '{label}'. Must be one of: {', '.join(VALID_LABELS)}."
        )
        return None

    refusal = maintainer_label_refusal(label)
    if refusal is not None:
        console.print(f"[red]Publish refused:[/red] {escape(refusal)}")
        return None

    try:
        _result, _ = load_result_file(source_bundle)
        _decision = publish_admission(_result, label)
        if not _decision.allowed:
            if _decision.code == "unofficial_compliance":
                console.print(
                    f"[red]Publish refused:[/red] This result has compliance_class '{_decision.reason}' "
                    f"({unofficial_result_subject(_result)}) and cannot be published under label "
                    f"'{label}'. Add [bold]--label unofficial-research[/bold] to publish it as unofficial research."
                )
            elif _decision.code == "legacy_tpcdi":
                console.print(f"[red]Publish refused:[/red] {_decision.reason}")
            else:
                console.print(
                    "[red]Publish refused:[/red] This result is not a clean pass "
                    f"({_decision.reason}) and cannot be published."
                )
            return None
    except (ResultLoadError, UnsupportedSchemaError, FileNotFoundError):
        pass

    publish_source, scratch = _redacted_publish_source(Path(source_bundle))
    if publish_source is None:
        console.print("[red]Publish refused:[/red] could not produce a complete anonymized bundle.")
        return None
    try:
        store = PublicationStore()
        publisher = BundlePublisher(destination=target, store=store, label=label)
        result = publisher.publish(publish_source, record_source=Path(source_bundle))
    finally:
        if scratch is not None:
            scratch.cleanup()

    if not result.success:
        for err in result.errors:
            console.print(f"[red]Publish error:[/red] {err}")
        return None

    if result.errors and not quiet:
        for err in result.errors:
            console.print(f"[yellow]Publish warning:[/yellow] {err}")

    if not quiet:
        console.print(f"[green]Published:[/green] {result.reference}")

    return result.reference


__all__ = ["publish", "publish_bundle"]
