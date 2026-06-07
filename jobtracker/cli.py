"""CLI entry points for jobtracker."""

import sys

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()


@click.group()
def cli() -> None:
    """jobtracker — personal internship pipeline CLI."""


@cli.command()
@click.option(
    "--sources",
    default="all",
    show_default=True,
    help="Comma-separated sources to run: pittcsc,simplify,careers,linkedin,all",
)
@click.option(
    "--no-enrich",
    is_flag=True,
    help="Skip AI enrichment step (Phase 2)",
)
def run(sources: str, no_enrich: bool) -> None:
    """Trigger a full scrape + dedup + DB insert cycle."""
    from jobtracker.config import get_db_path, load_config  # noqa: PLC0415
    from jobtracker.scraper import ALL_SOURCES, run_all_scrapers  # noqa: PLC0415

    config = load_config()
    db_path = get_db_path(config)

    # Resolve --sources flag.
    if sources.strip().lower() == "all":
        selected = list(ALL_SOURCES)
    else:
        selected = [s.strip() for s in sources.split(",") if s.strip()]
        unknown = [s for s in selected if s not in ALL_SOURCES]
        if unknown:
            console.print(
                f"[red]Unknown source(s): {unknown}[/red]\n"
                f"Valid sources: {ALL_SOURCES}"
            )
            sys.exit(1)

    console.print(
        Panel(
            f"Running scrapers: [bold]{', '.join(selected)}[/bold]\n"
            f"Database: [dim]{db_path}[/dim]",
            title="[bold cyan]jobtracker run[/bold cyan]",
            border_style="cyan",
        )
    )

    summary = run_all_scrapers(db_path, config, sources=selected)

    # ── Summary table ──────────────────────────────────────────────────────
    tbl = Table(show_lines=True, title="Scrape Summary")
    tbl.add_column("Source", style="cyan", no_wrap=True)
    tbl.add_column("Found", justify="right")
    tbl.add_column("New", justify="right", style="green")
    tbl.add_column("Updated", justify="right", style="dim")
    tbl.add_column("Errors", justify="right")
    tbl.add_column("Duration", justify="right", style="dim")

    total_found = total_new = total_updated = total_errors = 0

    for source_name in selected:
        stats = summary.get(source_name)
        if not isinstance(stats, dict):
            continue
        errors_str = f"[red]{stats['errors']}[/red]" if stats["errors"] else "0"
        tbl.add_row(
            source_name,
            str(stats["found"]),
            str(stats["new"]),
            str(stats["updated"]),
            errors_str,
            f"{stats['duration']:.1f}s",
        )
        total_found += stats["found"]
        total_new += stats["new"]
        total_updated += stats["updated"]
        total_errors += stats["errors"]

    tbl.add_section()
    tbl.add_row(
        "[bold]Total[/bold]",
        str(total_found),
        f"[bold green]{total_new}[/bold green]",
        str(total_updated),
        f"[red]{total_errors}[/red]" if total_errors else "0",
        "",
    )
    console.print(tbl)

    # ── Error panels ───────────────────────────────────────────────────────
    for source_name in selected:
        stats = summary.get(source_name)
        if isinstance(stats, dict) and stats["error_messages"]:
            for msg in stats["error_messages"]:
                console.print(
                    Panel(
                        msg,
                        title=f"[red]{source_name} error[/red]",
                        border_style="red",
                    )
                )

    # ── Outcome messages ───────────────────────────────────────────────────
    actual_new: int = summary.get("_total_new", total_new)  # type: ignore[assignment]
    if actual_new:
        console.print(
            f"\n[bold green]{actual_new} new posting(s) added.[/bold green] "
            "Run [bold]jobtracker digest[/bold] to review."
        )
    else:
        console.print("\n[dim]No new postings found this run.[/dim]")

    if not no_enrich:
        console.print(
            "[dim]Skipping enrichment — run [bold]jobtracker enrich[/bold] "
            "to score new postings.[/dim]"
        )

    # ── Exit code ──────────────────────────────────────────────────────────
    if summary.get("_all_failed"):
        sys.exit(1)
