import json
import logging
import os
import re
import shlex
import sys
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import click
import typer
from click.core import ParameterSource
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from .config import resolve_api_key, save_api_key
from .folder_config import initialize_configs, load_guidance
from .models import Decision, DecisionStatus, ProposedFolder
from .plans import PlanError, PlanStore
from .privacy import PrivacyError
from .scanner import scan

if TYPE_CHECKING:
    from typesafe_sdk import TypeSafeError

    from .evaluation import EvaluationAnalysis, Metrics
    from .organizer import Progress

MIN_THRESHOLD = 0.70
PACKAGE_NAME = "jev-file-organizer"
PREVIEW_ROWS = 50
STATUS_LABELS = {
    DecisionStatus.MOVE: "[green]move[/green]",
    DecisionStatus.NO_MATCH: "[dim]no match[/dim]",
    DecisionStatus.LOW_CONFIDENCE: "[yellow]low conf[/yellow]",
    DecisionStatus.COLLISION: "[red]collision[/red]",
    DecisionStatus.MISSING: "[red]missing[/red]",
}
STAY_REASONS = {
    DecisionStatus.NO_MATCH: "no matching folder",
    DecisionStatus.LOW_CONFIDENCE: "below the confidence threshold",
    DecisionStatus.COLLISION: "destination exists; use --collision rename",
    DecisionStatus.MISSING: "file vanished before the plan was saved",
}
PROGRESS_PHASES = {"extract": "Extracting", "classify": "Asking Jev", "done": "Finishing"}
console = Console(emoji=False)
err_console = Console(stderr=True, emoji=False)
app = typer.Typer(
    name="jfo",
    help="Plan, apply, and undo recursive file organization with Jev.",
    epilog="Typical flow: jfo → jfo apply <plan-id> → jfo undo",
    invoke_without_command=True,
    no_args_is_help=False,
    pretty_exceptions_show_locals=False,
)
cache_app = typer.Typer(help="Inspect or clear JFO's local extraction caches.")
app.add_typer(cache_app, name="cache")

Threshold = Annotated[
    float,
    typer.Option("--threshold", "-t", help="Minimum Jev confidence (cannot be below 0.70)."),
]
Model = Annotated[str, typer.Option("--model", help="Jev model alias or pinned version.")]
MaxChars = Annotated[
    int,
    typer.Option(
        "--max-chars", min=100, metavar="N", help="Maximum extracted characters per file."
    ),
]
MaxPages = Annotated[
    int,
    typer.Option(
        "--max-pages", min=1, metavar="N", help="Maximum page-marked sections retained per file."
    ),
]
RefreshCache = Annotated[
    bool, typer.Option("--refresh-cache", help="Re-extract files and replace cache entries.")
]
IncludeHidden = Annotated[
    bool, typer.Option("--include-hidden", help="Include hidden files and folders.")
]
PlanPath = Annotated[Path, typer.Option("--path", "-p", help="Folder the plan was created for.")]
Verbose = Annotated[
    bool, typer.Option("--verbose", "-v", help="Show diagnostic logs and tracebacks.")
]


@app.callback()
def main(
    ctx: typer.Context,
    show_version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the installed JFO version and exit.",
            is_eager=True,
        ),
    ] = False,
    path: Annotated[Path, typer.Option("--path", "-p", help="Folder to organize.")] = Path("."),
    apply: Annotated[
        bool, typer.Option("--apply", help="Move approved files after showing the plan.")
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Skip the --apply confirmation prompt.")
    ] = False,
    threshold: Threshold = MIN_THRESHOLD,
    model: Model = "jev-latest",
    max_chars: MaxChars = 12_000,
    max_pages: MaxPages = 5,
    discover_folders: Annotated[
        bool,
        typer.Option(
            "--discover/--no-discover",
            help="Propose missing child folders or use only folders already present.",
            rich_help_panel="Folder discovery",
        ),
    ] = True,
    legacy_discover: Annotated[
        bool | None,
        typer.Option("--discover-folders/--existing-folders-only", hidden=True),
    ] = None,
    max_new_folders: Annotated[
        int,
        typer.Option(
            "--max-new-folders",
            min=1,
            max=20,
            metavar="N",
            help="Limit proposed folders per parent.",
            rich_help_panel="Folder discovery",
        ),
    ] = 5,
    min_folder_files: Annotated[
        int,
        typer.Option(
            "--min-folder-files",
            min=2,
            metavar="N",
            help="Require N qualifying files before creating a folder.",
            rich_help_panel="Folder discovery",
        ),
    ] = 2,
    cache: Annotated[
        bool,
        typer.Option(
            "--cache/--no-cache", help="Use the extraction cache in your user cache directory."
        ),
    ] = True,
    refresh_cache: RefreshCache = False,
    include_hidden: IncludeHidden = False,
    collision: Annotated[
        str,
        typer.Option(
            click_type=click.Choice(["skip", "rename"]),
            help="Existing destination policy.",
        ),
    ] = "skip",
    # claim: 2026-09-23-explicit-folder-option
    folders: Annotated[
        list[str] | None,
        typer.Option(
            "--folders",
            "-f",
            help="Root destination names, comma-separated or supplied more than once.",
        ),
    ] = None,
    concurrency: Annotated[
        int,
        typer.Option(
            "--concurrency", min=1, max=16, metavar="N", help="Parallel Jev requests per folder."
        ),
    ] = 4,
    show_all: Annotated[
        bool,
        typer.Option("--all", help=f"Show every file, not only the first {PREVIEW_ROWS} moves."),
    ] = False,
    verbose: Verbose = False,
) -> None:
    if show_version:
        console.print(version(PACKAGE_NAME))
        raise typer.Exit()
    if ctx.invoked_subcommand is not None:
        if early := [
            "/".join(param.opts + param.secondary_opts)
            for param in ctx.command.params
            if ctx.get_parameter_source(param.name) == ParameterSource.COMMANDLINE
        ]:
            raise click.UsageError(
                f"{', '.join(early)} cannot come before '{ctx.invoked_subcommand}'; put options "
                f"after the subcommand (see jfo {ctx.invoked_subcommand} --help).",
                ctx,
            )
        return
    if legacy_discover is not None and (
        ctx.get_parameter_source("discover_folders") == ParameterSource.COMMANDLINE
    ):
        raise click.UsageError(
            "use either --discover/--no-discover or the legacy "
            "--discover-folders/--existing-folders-only, not both",
            ctx,
        )
    configure_logging(verbose)
    run(
        path,
        apply,
        yes,
        threshold,
        model,
        max_chars,
        max_pages,
        discover_folders if legacy_discover is None else legacy_discover,
        max_new_folders,
        min_folder_files,
        cache,
        refresh_cache,
        include_hidden,
        collision,
        concurrency,
        show_all,
        verbose,
        parse_folder_names(folders or []),
    )


@app.command()
def configure(
    api_key: Annotated[
        str | None,
        typer.Option(
            "--api-key",
            help="Key value. Omit this option for a hidden prompt (recommended).",
            hide_input=True,
            prompt=False,
        ),
    ] = None,
) -> None:
    """Save a TypeSafe API key in the user's private config directory."""
    value = api_key or typer.prompt("TypeSafe API key", hide_input=True)
    if not value.strip():
        raise typer.BadParameter("API key cannot be empty")
    path = save_api_key(value)
    console.print(f"[green]Saved TypeSafe credentials to {path}[/green]")


@app.command()
def doctor(
    path: Annotated[Path, typer.Option("--path", "-p", help="Folder to inspect.")] = Path("."),
) -> None:
    """Check the installation, credentials, and current folder without changing files."""
    root = validated_root(path)
    api_configured = configured_api_key() is not None
    checks = [
        ("JFO", version(PACKAGE_NAME), True),
        ("Python", sys.version.split()[0], (3, 12) <= sys.version_info[:2] < (3, 14)),
        (
            "TypeSafe API key",
            "configured (not validated)" if api_configured else "missing; run jfo configure",
            api_configured,
        ),
        ("Folder", str(root), os.access(root, os.R_OK | os.W_OK)),
    ]
    table = Table(title="JFO doctor", header_style="bold cyan")
    table.add_column("Check")
    table.add_column("Result")
    table.add_column("Status")
    for name, result, healthy in checks:
        table.add_row(name, result, "[green]ok[/green]" if healthy else "[red]fix needed[/red]")
    console.print(table)
    if not all(healthy for _, _, healthy in checks):
        raise typer.Exit(1)


@app.command("init")
def initialize(
    path: Annotated[Path, typer.Argument(help="Folder to configure.")] = Path("."),
    recursive: Annotated[
        bool, typer.Option("--recursive", "-r", help="Add templates to existing subfolders.")
    ] = False,
) -> None:
    """Create optional .jfo.toml configuration templates."""
    root = validated_root(path)
    created = initialize_configs(root, recursive)
    if created:
        console.print(f"[green]Created {plural(len(created), 'configuration file')}.[/green]")
        for config_path in created:
            console.print(f"  {config_path.relative_to(root)}")
    else:
        console.print("[dim]All selected folders already have .jfo.toml files.[/dim]")


@app.command()
def candidates(
    path: Annotated[Path, typer.Argument(help="Folder to inspect.")] = Path("."),
    max_chars: MaxChars = 12_000,
    max_pages: MaxPages = 5,
    refresh_cache: RefreshCache = False,
    include_hidden: IncludeHidden = False,
) -> None:
    """Show every locally generated folder candidate before Jev filtering."""
    from .discovery import MAX_CANDIDATES, FolderIndex, build_corpus
    from .extraction import TextExtractor

    root = validated_root(path)
    privacy = privacy_policy(root)
    extractor = TextExtractor(
        root, max_chars, max_pages, refresh_cache=refresh_cache, privacy=privacy
    )
    rows = []
    omitted = 0
    batches, folders = scan(root, include_hidden=include_hidden, include_without_destinations=True)
    index = FolderIndex(folders)
    try:
        for batch in batches:
            if privacy.excludes(root, batch.parent):
                continue
            evidence = [
                extractor.extract(file) for file in batch.files if not privacy.excludes(root, file)
            ]
            guidance = load_guidance(root, batch.parent)
            corpus = build_corpus(
                evidence,
                batch.parent,
                index,
                guidance.candidate_names,
                eligible=privacy.allows_child(root, batch.parent),
            )
            omitted += corpus.omitted_candidates
            rows.extend(
                (batch.parent.relative_to(root), name, reason)
                for name, reason in zip(
                    corpus.candidate_names,
                    corpus.candidate_reasons,
                    strict=True,
                )
            )
            extractor.flush()
        extractor.cache.reconcile()
    except PrivacyError as error:
        privacy_error(error)
    except BaseException:
        extractor.flush()
        raise
    extractor.flush()

    table = Table(title="Folder candidates sent to Jev", header_style="bold magenta")
    table.add_column("Parent")
    table.add_column("Candidate")
    table.add_column("Source")
    for parent, name, reason in rows:
        table.add_row(str(parent) if str(parent) != "." else "root", name, reason)
    console.print(table)
    console.print(f"[dim]{plural(len(rows), 'candidate')}; no Jev request was made.[/dim]")
    if omitted:
        err_console.print(
            f"[yellow]{plural(omitted, 'more candidate')} omitted "
            f"(limit {MAX_CANDIDATES} per folder).[/yellow]"
        )


@app.command()
def payloads(
    path: Annotated[Path, typer.Argument(help="Folder to inspect.")] = Path("."),
    max_chars: MaxChars = 12_000,
    max_pages: MaxPages = 5,
    include_hidden: IncludeHidden = False,
) -> None:
    """Preview redacted file evidence and context without contacting Jev."""
    from .extraction import TextExtractor
    from .folder_config import read_folder_config

    root = validated_root(path)
    privacy = privacy_policy(root)
    extractor = TextExtractor(root, max_chars, max_pages, privacy=privacy)
    outbound = []
    excluded = []
    try:
        batches, _ = scan(root, include_hidden=include_hidden, include_without_destinations=True)
        for batch in batches:
            if privacy.excludes(root, batch.parent):
                excluded.extend(str(file.relative_to(root)) for file in batch.files)
                continue
            guidance = load_guidance(root, batch.parent)
            folders = [
                {
                    "name": folder.name,
                    "description": read_folder_config(folder).description,
                }
                for folder in batch.destinations
                if not privacy.excludes(root, folder)
            ]
            for file in batch.files:
                if privacy.excludes(root, file):
                    excluded.append(str(file.relative_to(root)))
                    continue
                evidence = extractor.extract(file)
                outbound.append(
                    privacy.sanitize(
                        {
                            "file": str(file.relative_to(root)),
                            "filename": file.name,
                            "extracted_text": evidence.content,
                            "extraction_method": evidence.extraction,
                            "available_folders": folders,
                            "organization_context": list(guidance.context),
                            "organization_rules": list(guidance.rules),
                        }
                    )
                )
        extractor.cache.reconcile()
    except PrivacyError as error:
        privacy_error(error)
    except BaseException:
        extractor.flush()
        raise
    extractor.flush()
    typer.echo(
        json.dumps({"excluded": excluded, "payloads": outbound}, indent=2, ensure_ascii=False)
    )
    err_console.print("[dim]No Jev request was made.[/dim]")


@cache_app.command("inspect")
def inspect_cache(
    path: Annotated[Path, typer.Argument(help="Folder to inspect.")] = Path("."),
) -> None:
    """Summarize local caches without displaying cached content."""
    from .cache import inspect_caches

    files, entries, classifications, size = inspect_caches(validated_root(path))
    console.print(
        f"{plural(files, 'cache file')}, {plural(entries, 'extraction')}, "
        f"{plural(classifications, 'classification')}, {plural(size, 'byte')}."
    )


@cache_app.command("clear")
def clear_cache(
    path: Annotated[Path, typer.Argument(help="Folder whose caches will be removed.")] = Path("."),
    everything: Annotated[
        bool, typer.Option("--all", help="Remove every folder's cache, even for deleted folders.")
    ] = False,
) -> None:
    """Remove regenerable JFO caches, leaving plans and user files untouched."""
    from .cache import clear_all_caches, clear_caches

    if everything:
        try:
            removed_home = clear_all_caches()
        except ValueError as error:
            raise typer.BadParameter(str(error)) from error
        console.print(f"[green]Removed {removed_home}.[/green]")
        return
    removed = clear_caches(validated_root(path))
    console.print(f"[green]Removed {plural(removed, 'cache file')}.[/green]")


@app.command("apply")
def apply_saved(
    plan_id: Annotated[str, typer.Argument(help="Plan identifier from a preview.")],
    path: PlanPath = Path("."),
    verbose: Verbose = False,
) -> None:
    """Apply a previously previewed plan after validating every source."""
    configure_logging(verbose)
    result = apply_plan(plan_store(validated_root(path)), plan_id)
    console.print(
        f"[green]Applied plan {result['id']}:[/green] {plural(result['moves'], 'move')}, "
        f"{plural(result['folders'], 'folder')} created."
    )


@app.command("undo")
def undo_saved(
    plan_id: Annotated[
        str | None,
        typer.Argument(help="Plan ID; defaults to an interrupted plan, else the last applied."),
    ] = None,
    path: PlanPath = Path("."),
    verbose: Verbose = False,
) -> None:
    """Reverse an applied plan, or recover an interrupted one."""
    configure_logging(verbose)
    store = plan_store(validated_root(path))
    try:
        result = store.undo(plan_id)
    except PlanError as error:
        plan_error(error)
    except KeyboardInterrupt:
        interrupted(store, plan_id)
    if result.get("rolled_back"):
        console.print(
            f"[green]Rolled back the interrupted apply of plan {result['id']}; "
            "it is a preview again.[/green]"
        )
        return
    console.print(
        f"[green]Undid plan {result['id']}:[/green] {plural(result['moves'], 'move')}, "
        f"{plural(result['folders'], 'empty folder')} removed."
    )


@app.command("plans")
def list_plans(path: PlanPath = Path("."), verbose: Verbose = False) -> None:
    """List saved plans for a folder, newest first."""
    configure_logging(verbose)
    root = validated_root(path)
    documents = list(plan_store(root).documents())
    if not documents:
        console.print(f"No saved plans for {root}.")
        return
    table = Table(title="Plans", header_style="bold cyan")
    table.add_column("Plan ID", no_wrap=True, min_width=22)
    for column in ("Created", "Status"):
        table.add_column(column)
    table.add_column("Moves", justify="right")
    for document in documents:
        table.add_row(
            document["id"],
            f"{datetime.fromisoformat(document['created_at']).astimezone():%Y-%m-%d %H:%M}",
            document["status"],
            str(sum(item["status"] == DecisionStatus.MOVE for item in document["decisions"])),
        )
    console.print(table)


@app.command("evaluate")
def evaluate_command(
    path: Annotated[Path, typer.Argument(help="Labeled sample folder.")],
    manifest: Annotated[
        Path, typer.Option("--manifest", "-m", help="JSON file containing expected destinations.")
    ],
    report: Annotated[
        Path | None, typer.Option("--report", help="Write detailed JSON results here.")
    ] = None,
    threshold: Threshold = MIN_THRESHOLD,
    thresholds: Annotated[
        str,
        typer.Option(help="Comma-separated confidence thresholds for calibration."),
    ] = "0.70,0.75,0.80,0.85,0.90,0.95",
    target_precision: Annotated[
        float,
        typer.Option(help="Minimum move precision for a recommended threshold."),
    ] = 0.95,
    model: Model = "jev-latest",
    max_chars: MaxChars = 12_000,
    max_pages: MaxPages = 5,
    verbose: Verbose = False,
) -> None:
    """Measure Jev decisions against a labeled manifest without moving files."""
    from typesafe_sdk import TypeSafeError

    from .classifier import JevClassifier
    from .evaluation import accepted_hops, analyze, evaluate, load_manifest, write_report
    from .extraction import TextExtractor
    from .organizer import create_plan, format_route, select_batches

    configure_logging(verbose)
    root = validated_root(path)
    validate_threshold(threshold)
    if not 0 < target_precision <= 1:
        raise typer.BadParameter("target precision must be above 0 and at most 1")
    calibration_thresholds = parse_thresholds(thresholds, threshold)
    privacy = privacy_policy(root)
    selection = select_batches(root, privacy)
    try:
        expected = load_manifest(
            manifest,
            root,
            {str(source.relative_to(root)) for batch in selection[0] for source in batch.files},
        )
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    api_key = require_api_key()
    classifier = JevClassifier(api_key, model, privacy)
    try:
        extractor = TextExtractor(root, max_chars, max_pages, privacy=privacy)
        decisions, latency = create_plan(
            root, classifier, extractor, MIN_THRESHOLD, privacy=privacy, selection=selection
        )
    except TypeSafeError as error:
        api_error(error, model)
    except PrivacyError as error:
        privacy_error(error)
    finally:
        classifier.close()

    analysis = analyze(
        root,
        decisions,
        expected,
        calibration_thresholds,
        threshold,
        target_precision,
    )
    metrics = evaluate(root, decisions, expected, latency, threshold)
    for decision in decisions:
        accepted = accepted_hops(decision, root, threshold)
        if route := accepted or decision.hops[:1]:
            shown = route[-1]
            decision.hops = route
            decision.destination = root / shown.folder / decision.source.name
            decision.choice = shown.choice
            decision.probabilities = shown.probabilities
            decision.request_id = shown.request_id
            decision.confidence = min(hop.confidence for hop in route)
            decision.status = DecisionStatus.MOVE if accepted else DecisionStatus.LOW_CONFIDENCE
            decision.detail = format_route(route)
    cache = extractor.cache
    render_plan(root, decisions, show_all=True, verbose=True)
    render_metrics(metrics)
    if cache.classification_hits:
        err_console.print(
            f"[yellow]Latency includes "
            f"{plural(cache.classification_hits, 'cached classification')}; "
            "it is not model latency.[/yellow]"
        )
    render_analysis(analysis)
    if report:
        write_report(
            report,
            root,
            decisions,
            metrics,
            analysis,
            {
                "model": model,
                "threshold": threshold,
                "thresholds": calibration_thresholds,
                "target_precision": target_precision,
                "timestamp": datetime.now(UTC).isoformat(),
                "jfo_version": version(PACKAGE_NAME),
                "classification_cache_hits": cache.classification_hits,
                "classification_cache_misses": cache.classification_misses,
                "latency_cached": cache.classification_hits > 0,
            },
        )
        console.print(f"[green]Report written to {report}[/green]")


def run(
    path: Path,
    should_apply: bool,
    yes: bool,
    threshold: float,
    model: str,
    max_chars: int,
    max_pages: int,
    discover_folders: bool,
    max_new_folders: int,
    min_folder_files: int,
    cache: bool,
    refresh_cache: bool,
    include_hidden: bool,
    collision: str,
    concurrency: int,
    show_all: bool,
    verbose: bool,
    requested_folders: tuple[str, ...] = (),
) -> None:
    from typesafe_sdk import TypeSafeError

    from .classifier import JevClassifier
    from .extraction import TextExtractor
    from .organizer import create_intelligent_plan
    from .plans import resolve_collisions

    started = time.perf_counter()
    root = validated_root(path)
    validate_threshold(threshold)
    store = plan_store(root)
    if interrupted := store.interrupted():
        plan_error(
            PlanError(
                f"plan {interrupted['id']} was interrupted while {interrupted['status']}; "
                f"run jfo undo {interrupted['id']} to recover it first"
            )
        )
    api_key = require_api_key()
    privacy = privacy_policy(root)
    classifier = JevClassifier(api_key, model, privacy, concurrency)
    try:
        extractor = TextExtractor(
            root,
            max_chars,
            max_pages,
            cache_enabled=cache,
            refresh_cache=refresh_cache,
            privacy=privacy,
        )
        with progress() as on_progress:
            result = create_intelligent_plan(
                root,
                classifier,
                extractor,
                threshold,
                include_hidden=include_hidden,
                discover_folders=discover_folders,
                max_new_folders=max_new_folders,
                min_folder_files=min_folder_files,
                requested_folders=requested_folders,
                privacy=privacy,
                on_progress=on_progress,
            )
    except TypeSafeError as error:
        api_error(error, model)
    except PrivacyError as error:
        privacy_error(error)
    finally:
        classifier.close()

    render_proposed_folders(root, result.proposed_folders)
    if result.omitted_candidates:
        err_console.print(
            f"[yellow]{plural(result.omitted_candidates, 'more folder candidate')} "
            "not sent to Jev "
            "(limit reached).[/yellow]"
        )
    if result.excluded_files:
        err_console.print(
            f"[yellow]Excluded {plural(len(result.excluded_files), 'file')} "
            "by privacy policy.[/yellow]"
        )
    if not result.decisions:
        hidden = not include_hidden and any(
            batch.files
            for batch in scan(root, include_hidden=True, include_without_destinations=True)[0]
        )
        console.print(
            f"No files to organize in {escape(str(root))}."
            + (" (hidden files are skipped; use --include-hidden)" if hidden else ""),
            soft_wrap=True,
        )
        return
    resolve_collisions(result.decisions, collision)
    render_plan(root, result.decisions, show_all, verbose)
    moved = sum(decision.status == DecisionStatus.MOVE for decision in result.decisions)
    if not moved:
        console.print(f"Nothing to move: {plural(len(result.decisions), 'file')} left in place.")
        return
    plan_id = store.create(result.decisions, result.proposed_folders, threshold, model)
    console.print(f"[cyan]Plan ID:[/cyan] {plan_id}")
    if should_apply and not yes and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            should_apply = typer.confirm(
                f"Apply {plural(moved, 'move')} and create "
                f"{plural(len(result.proposed_folders), 'folder')}?"
            )
        except click.Abort as abort:
            if not isinstance(abort.__context__, KeyboardInterrupt):
                raise
            err_console.print(
                "Interrupted: the plan was saved as a preview; run "
                f"jfo apply {plan_id}{path_option(root)} to apply it.",
                markup=False,
                soft_wrap=True,
            )
            raise typer.Exit(130) from None
    if should_apply:
        applied = apply_plan(store, plan_id)
        console.print(
            f"[green]Applied {plural(applied['moves'], 'move')} and created "
            f"{plural(applied['folders'], 'folder')}.[/green]"
        )
    console.print(
        f"\n[bold]Previewed {plural(len(result.decisions), 'file')} in "
        f"{time.perf_counter() - started:.2f}s; "
        f"{moved} approved at confidence >= {threshold:.2f}.[/bold]"
    )
    if cache:
        console.print(
            f"[dim]Extraction cache: {plural(extractor.cache.hits, 'hit')}, "
            f"{plural(extractor.cache.misses, 'miss', 'misses')}.[/dim]"
        )
        console.print(
            f"[dim]Jev classification cache: "
            f"{plural(extractor.cache.classification_hits, 'hit')}, "
            f"{plural(extractor.cache.classification_misses, 'miss', 'misses')}.[/dim]"
        )
    if not should_apply:
        typer.echo(f"Run jfo apply {plan_id}{path_option(root)} to perform this exact plan.")


def apply_plan(store: PlanStore, plan_id: str) -> dict[str, object]:
    try:
        return store.apply(plan_id)
    except PlanError as error:
        plan_error(error)
    except KeyboardInterrupt:
        interrupted(store, plan_id)


def interrupted(store: PlanStore, plan_id: str | None) -> None:
    try:
        document = store.load(plan_id) if plan_id else store.interrupted()
    except PlanError:
        document = None
    if document is None:
        message = f"Interrupted; check jfo plans{path_option(store.root)}."
    else:
        undo = f"jfo undo {document['id']}{path_option(store.root)}"
        message = {
            "preview": "Interrupted: no moves from this plan remain.",
            "applied": f"Interrupted after the plan was applied; use {undo} to reverse it.",
            "undone": "Interrupted: undo had completed.",
        }.get(document["status"], f"Interrupted: run {undo} to recover.")
    err_console.print(message, markup=False, soft_wrap=True)
    raise typer.Exit(130)


def path_option(root: Path) -> str:
    return "" if root == Path.cwd() else f" --path {shlex.quote(str(root))}"


def plural(count: int, singular: str, plural_form: str = "") -> str:
    return f"{count} {singular if count == 1 else plural_form or singular + 's'}"


def validated_root(path: Path) -> Path:
    root = path.expanduser().resolve()
    if not root.is_dir():
        raise typer.BadParameter(f"not a directory: {root}")
    from .state import cache_directory, plan_directory

    try:
        cache_directory(root), plan_directory(root)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error
    return root


def plan_store(root: Path) -> PlanStore:
    if (root / ".jfo").exists():
        err_console.print(
            "[yellow]Legacy in-tree plans in .jfo/ are not read; review and reverse those "
            "moves manually or restore from a trusted backup, then delete .jfo/ and any "
            ".jfo-cache.json files.[/yellow]"
        )
    return PlanStore(root)


def privacy_policy(root: Path):
    from .folder_config import load_privacy_policy

    try:
        return load_privacy_policy(root)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


def parse_folder_names(values: list[str]) -> tuple[str, ...]:
    validated = []
    seen = set()
    for name in (part for value in values for part in value.split(",")):
        cleaned = " ".join(name.split())
        if (
            not cleaned
            or cleaned in {".", ".."}
            or Path(cleaned).name != cleaned
            or "\\" in cleaned
        ):
            raise typer.BadParameter(f"invalid folder name: {name!r}")
        if cleaned.casefold() not in seen:
            validated.append(cleaned)
            seen.add(cleaned.casefold())
    return tuple(validated)


def validate_threshold(threshold: float) -> None:
    if not MIN_THRESHOLD <= threshold <= 1:
        raise typer.BadParameter("threshold must be between 0.70 and 1.00")


def parse_thresholds(value: str, selected: float) -> tuple[float, ...]:
    try:
        thresholds = {float(part.strip()) for part in value.split(",") if part.strip()}
    except ValueError as error:
        raise typer.BadParameter("thresholds must be comma-separated numbers") from error
    thresholds.add(selected)
    if not thresholds or any(not MIN_THRESHOLD <= threshold <= 1 for threshold in thresholds):
        raise typer.BadParameter("calibration thresholds must be between 0.70 and 1.00")
    return tuple(sorted(thresholds))


def configured_api_key() -> str | None:
    try:
        return resolve_api_key()
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


def require_api_key() -> str:
    if api_key := configured_api_key():
        return api_key
    err_console.print(
        "[red]No TypeSafe API key found.[/red] Run [cyan]jfo configure[/cyan] or set "
        "[cyan]TYPESAFE_API_KEY[/cyan]."
    )
    raise typer.Exit(2)


def api_error(error: "TypeSafeError", model: str) -> None:
    from typesafe_sdk import (
        TypeSafeAuthenticationError,
        TypeSafeBadRequestError,
        TypeSafeNotFoundError,
    )

    logging.getLogger(__name__).info("[JEV] request_failed", exc_info=error)
    err_console.print(
        f"[red]Jev request failed:[/red] {escape(' '.join(str(error).split()))}", soft_wrap=True
    )
    if isinstance(error, TypeSafeAuthenticationError):
        err_console.print(
            "Check your key with [cyan]jfo configure[/cyan] or [cyan]TYPESAFE_API_KEY[/cyan]."
        )
    elif isinstance(error, TypeSafeBadRequestError | TypeSafeNotFoundError) and re.search(
        "unknown model|model not found", str(error.body), re.IGNORECASE
    ):
        err_console.print(f"Check the model passed to [cyan]--model[/cyan]: {escape(model)}")
    raise typer.Exit(1)


def plan_error(error: PlanError) -> None:
    err_console.print(f"[red]Plan operation refused:[/red] {error}")
    raise typer.Exit(1)


def privacy_error(error: PrivacyError) -> None:
    err_console.print(f"[red]Privacy policy error:[/red] {error}")
    raise typer.Exit(1)


def render_proposed_folders(root: Path, folders: list[ProposedFolder]) -> None:
    if not folders:
        return
    table = Table(title="Proposed folders", header_style="bold magenta")
    table.add_column("Folder")
    table.add_column("Discovery confidence", justify="right")
    table.add_column("Supporting files", justify="right")
    table.add_column("Candidate source")
    for folder in folders:
        table.add_row(
            str(folder.path.relative_to(root)),
            f"{folder.confidence:.2f}",
            str(len(folder.supporting_files)),
            folder.rationale,
        )
    console.print(table)


def render_plan(root: Path, decisions: list[Decision], show_all: bool, verbose: bool) -> None:
    moves = [decision for decision in decisions if decision.status == DecisionStatus.MOVE]
    summary = Table(title="Summary", header_style="bold cyan")
    summary.add_column("Outcome", overflow="fold")
    summary.add_column("Files", justify="right")
    for folder, count in Counter(
        decision.destination.parent.relative_to(root) for decision in moves
    ).items():
        summary.add_row(Text(f"→ {folder}"), str(count))
    for status, count in Counter(
        decision.status for decision in decisions if decision.status != DecisionStatus.MOVE
    ).items():
        summary.add_row(f"stays: {STAY_REASONS[status]}", str(count))
    console.print(summary)

    rows = (
        decisions
        if show_all
        else [
            decision
            for decision in decisions
            if decision.status in {DecisionStatus.MOVE, DecisionStatus.COLLISION}
        ][:PREVIEW_ROWS]
    )
    if rows:
        table = Table(title="Organization preview", header_style="bold cyan")
        table.add_column("Status", no_wrap=True)
        table.add_column("Conf", justify="right", no_wrap=True)
        table.add_column("Evidence", no_wrap=True)
        table.add_column("File → destination", overflow="fold")
        for decision in rows:
            table.add_row(
                STATUS_LABELS[decision.status],
                "—"
                if decision.status == DecisionStatus.NO_MATCH and not decision.probabilities
                else f"{decision.confidence:.2f}",
                evidence_label(decision.extraction),
                file_cell(root, decision, verbose),
            )
        console.print(table)
    if hidden := len(decisions) - len(rows):
        console.print(f"… {hidden} more (use --all)")


def evidence_label(extraction: str) -> str:
    return "name only" if extraction.removeprefix("cache:").startswith("filename") else "text"


def file_cell(root: Path, decision: Decision, verbose: bool) -> Text:
    cell = Text(str(decision.source.relative_to(root)))
    if decision.status == DecisionStatus.MOVE:
        destination = (
            decision.destination.parent
            if decision.destination.name == decision.source.name
            else decision.destination
        )
        cell.append(f"\n→ {destination.relative_to(root)}")
    elif decision.status == DecisionStatus.COLLISION:
        cell.append(
            f"\n→ {decision.destination.parent.relative_to(root)} "
            "(exists — use --collision rename)",
            style="red",
        )
    elif verbose and decision.destination:
        cell.append(f"\n(best guess: {decision.destination.parent.relative_to(root)})", style="dim")
    if verbose and decision.detail and decision.status != DecisionStatus.COLLISION:
        cell.append(f"\n{decision.detail}", style="dim")
    return cell


@contextmanager
def progress() -> Iterator["Progress"]:
    if not sys.stderr.isatty():
        yield lambda done, total, phase: None
        return
    with err_console.status("Scanning…") as status:
        yield lambda done, total, phase: status.update(progress_text(done, total, phase))


def progress_text(done: int, total: int, phase: str) -> str:
    return f"{PROGRESS_PHASES[phase]} · {done}/{total} files routed"


def render_metrics(metrics: "Metrics") -> None:
    table = Table(title="Evaluation", header_style="bold magenta")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    values = {
        "Accuracy": f"{metrics.accuracy:.1%}",
        "Move precision": f"{metrics.precision:.1%}",
        "Move recall": f"{metrics.recall:.1%}",
        "Coverage": f"{metrics.coverage:.1%}",
        "Abstention rate": f"{metrics.abstention_rate:.1%}",
        "Correct": f"{metrics.correct}/{metrics.total}",
        "Latency": f"{metrics.latency_seconds:.2f}s",
    }
    for name, value in values.items():
        table.add_row(name, value)
    console.print(table)


def render_analysis(analysis: "EvaluationAnalysis") -> None:
    curve = Table(title="Threshold calibration", header_style="bold magenta")
    for column in ("Threshold", "Precision", "Recall", "Coverage", "Accuracy", "Moves"):
        curve.add_column(column, justify="right")
    for threshold, metrics in analysis.thresholds.items():
        curve.add_row(
            threshold,
            f"{metrics.precision:.1%}",
            f"{metrics.recall:.1%}",
            f"{metrics.coverage:.1%}",
            f"{metrics.accuracy:.1%}",
            str(metrics.predicted_moves),
        )
    console.print(curve)
    if analysis.recommended_threshold is None:
        console.print(
            f"[yellow]No tested threshold reached "
            f"{analysis.target_precision:.0%} precision.[/yellow]"
        )
    else:
        console.print(
            f"[green]Recommended threshold on this corpus: "
            f"{analysis.recommended_threshold}[/green] "
            f"(target precision {analysis.target_precision:.0%})."
        )

    bands = Table(title="Confidence reliability", header_style="bold cyan")
    bands.add_column("Band")
    bands.add_column("Selections", justify="right")
    bands.add_column("Mean confidence", justify="right")
    bands.add_column("Observed accuracy", justify="right")
    for band in analysis.confidence_bands:
        bands.add_row(
            band.label,
            str(band.total),
            f"{band.mean_confidence:.1%}",
            f"{band.accuracy:.1%}",
        )
    console.print(bands)

    types = Table(title="Performance by file type", header_style="bold cyan")
    types.add_column("Type")
    types.add_column("Files", justify="right")
    types.add_column("Precision", justify="right")
    types.add_column("Recall", justify="right")
    types.add_column("Coverage", justify="right")
    for extension, metrics in analysis.by_extension.items():
        types.add_row(
            extension,
            str(metrics.total),
            f"{metrics.precision:.1%}",
            f"{metrics.recall:.1%}",
            f"{metrics.coverage:.1%}",
        )
    console.print(types)

    console.print(
        "[dim]Actions: "
        + ", ".join(f"{name.replace('_', ' ')}={count}" for name, count in analysis.actions.items())
        + "[/dim]"
    )


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(message)s",
        handlers=[RichHandler(console=err_console, show_path=False, rich_tracebacks=True)],
        force=True,
    )
    os.environ.setdefault("TYPESAFE_LOG_LEVEL", "INFO" if verbose else "WARNING")
