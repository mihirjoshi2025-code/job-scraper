"""Scraper orchestrator — runs all sources, deduplicates, and inserts into DB."""

import time
from typing import Any

from rich.console import Console

from jobtracker.scraper.base import JobPosting, compute_dedup_hash, deduplicate_postings

console = Console()

ALL_SOURCES: list[str] = ["pittcsc", "simplify", "careers", "linkedin"]


def run_all_scrapers(
    db_path: str,
    config: dict[str, Any],
    sources: list[str] | None = None,
) -> dict[str, Any]:
    """Run selected scrapers, deduplicate results, insert new postings, and log runs.

    Args:
        db_path: Path to the SQLite database file.
        config:  Config dict from ``jobtracker.config.load_config()``.
        sources: Scrapers to run. Defaults to all four sources.

    Returns:
        A dict keyed by source name (each value is a stats sub-dict) plus the
        special keys ``_total_new`` (int) and ``_all_failed`` (bool).
    """
    from jobtracker.db import (  # noqa: PLC0415
        expire_old_jobs,
        get_connection,
        init_db,
        insert_job,
        log_scraper_run,
    )
    from jobtracker.scraper.careers import CareersScraper  # noqa: PLC0415
    from jobtracker.scraper.linkedin import LinkedInScraper  # noqa: PLC0415
    from jobtracker.scraper.pittcsc import PittCSCScraper  # noqa: PLC0415
    from jobtracker.scraper.simplify import SimplifyScraper  # noqa: PLC0415

    if sources is None:
        sources = ALL_SOURCES

    scraper_classes: dict[str, type] = {
        "pittcsc": PittCSCScraper,
        "simplify": SimplifyScraper,
        "careers": CareersScraper,
        "linkedin": LinkedInScraper,
    }

    init_db(db_path)

    summary: dict[str, Any] = {}
    all_postings: list[JobPosting] = []

    # ── Phase 1: run each scraper ──────────────────────────────────────────
    for source_name in sources:
        scraper_cls = scraper_classes.get(source_name)
        if scraper_cls is None:
            console.print(
                f"[yellow]orchestrator:[/yellow] unknown source {source_name!r} — skipping"
            )
            continue

        console.print(f"\n[bold cyan]→ {source_name}[/bold cyan]")
        t0 = time.monotonic()
        errors: list[str] = []
        postings: list[JobPosting] = []

        try:
            scraper = scraper_cls()
            postings = scraper.scrape()
        except Exception as exc:
            errors.append(str(exc))
            console.print(
                f"[red]{source_name}:[/red] unhandled exception from scraper:"
            )
            console.print_exception()

        duration = time.monotonic() - t0
        all_postings.extend(postings)
        summary[source_name] = {
            "found": len(postings),
            "new": 0,
            "updated": 0,
            "errors": len(errors),
            "error_messages": errors,
            "duration": duration,
        }
        console.print(
            f"[dim]{source_name}: {len(postings)} postings in {duration:.1f}s[/dim]"
        )

    # ── Phase 2: dedup ────────────────────────────────────────────────────
    console.print(
        f"\n[bold]Deduplicating {len(all_postings)} postings…[/bold]"
    )
    new_postings, updated_postings = deduplicate_postings(all_postings, db_path)
    console.print(
        f"[green]{len(new_postings)} new[/green] | "
        f"[dim]{len(updated_postings)} already known (last_seen bumped)[/dim]"
    )

    # Tally per-source new/updated counts.
    for p in new_postings:
        if p.source in summary:
            summary[p.source]["new"] += 1
    for p in updated_postings:
        if p.source in summary:
            summary[p.source]["updated"] += 1

    # ── Phase 3: insert new postings ──────────────────────────────────────
    conn = get_connection(db_path)
    try:
        with conn:
            for p in new_postings:
                insert_job(
                    conn,
                    company=p.company,
                    role_title=p.role_title,
                    location=p.location,
                    url=p.url,
                    source=p.source,
                    raw_text=p.raw_text,
                    date_posted=p.date_posted,
                    dedup_hash=compute_dedup_hash(p),
                )
    finally:
        conn.close()

    # ── Phase 4: log scraper runs ─────────────────────────────────────────
    conn = get_connection(db_path)
    try:
        with conn:
            for source_name, stats in summary.items():
                log_scraper_run(
                    conn,
                    source=source_name,
                    postings_found=stats["found"],
                    new_postings=stats["new"],
                    errors=stats["error_messages"],
                    duration_seconds=stats["duration"],
                )
    finally:
        conn.close()

    # ── Phase 5: expire stale postings ────────────────────────────────────
    expired = expire_old_jobs(db_path, days=5)
    if expired:
        console.print(
            f"[dim]Marked {expired} posting(s) as expired "
            f"(status=new, not seen in 5+ days)[/dim]"
        )

    # ── Build final summary ───────────────────────────────────────────────
    source_stats = [v for v in summary.values() if isinstance(v, dict)]
    summary["_total_new"] = len(new_postings)
    summary["_all_failed"] = bool(source_stats) and all(
        s["errors"] > 0 for s in source_stats
    )

    return summary
