"""Config-driven scraper for target company career pages.

Each company entry in data/targets.yaml specifies how to fetch and parse
its listings. Three strategies are supported:

  greenhouse_id  — fetch the Greenhouse public JSON API (most reliable)
  render_js: false — plain requests + BeautifulSoup
  render_js: true  — Playwright headless Chromium
"""

import random
import re
import time
from pathlib import Path
from typing import Optional

import requests
import yaml
from bs4 import BeautifulSoup
from rich.console import Console

from jobtracker.scraper.base import BaseScraper, JobPosting

console = Console()

_ROLE_KEEP_RE = re.compile(
    r"\bintern(ship)?\b|\bnew\s*grad\b|\bco-?op\b|\buniversity\b", re.IGNORECASE
)

_GREENHOUSE_BASE = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"

_STATIC_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class CareersScraper(BaseScraper):
    """Config-driven scraper for a curated list of target company career pages.

    Company configs are loaded from data/targets.yaml. Each entry specifies
    either a Greenhouse API slug (preferred) or CSS selectors for HTML
    scraping with or without Playwright.
    """

    source_name = "careers"
    TARGETS_PATH = Path("data/targets.yaml")
    MAX_JD_FETCHES = 30

    def __init__(self) -> None:
        self.targets = self._load_targets()
        self._jd_fetches_used = 0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def scrape(self) -> list[JobPosting]:
        """Scrape all configured companies and return combined results.

        One company failing never aborts the others.
        """
        all_postings: list[JobPosting] = []
        self._jd_fetches_used = 0

        for cfg in self.targets:
            name = cfg.get("name", "unknown")
            try:
                postings = self._scrape_company(cfg)
                all_postings.extend(postings)
            except Exception:
                console.print(
                    f"[red]careers:[/red] {name} failed with unhandled exception"
                )
                console.print_exception()

        console.print(
            f"[bold]careers:[/bold] "
            f"{len(self.targets)} companies scraped | "
            f"{len(all_postings)} total postings | "
            f"{self._jd_fetches_used} full JDs fetched"
        )
        return all_postings

    # ------------------------------------------------------------------
    # Per-company dispatch
    # ------------------------------------------------------------------

    def _scrape_company(self, cfg: dict) -> list[JobPosting]:
        """Scrape a single company. Returns its postings (possibly empty)."""
        name = cfg.get("name", "unknown")

        if "greenhouse_id" in cfg:
            postings = self._scrape_greenhouse(cfg)
        elif cfg.get("render_js"):
            postings = self._scrape_playwright(cfg)
        else:
            postings = self._scrape_static(cfg)

        # Fetch full JDs (rate-limited across all companies).
        fetched = 0
        for p in postings:
            if self._jd_fetches_used >= self.MAX_JD_FETCHES:
                break
            if p.url and not p.raw_text:
                p.raw_text = self._fetch_full_jd(p.url)
                if p.raw_text:
                    fetched += 1
                    self._jd_fetches_used += 1
                time.sleep(random.uniform(1, 2))

        console.print(
            f"[bold]careers:[/bold] {name} — "
            f"{len(postings)} postings | "
            f"{fetched} JDs fetched"
        )
        return postings

    # ------------------------------------------------------------------
    # Greenhouse JSON API
    # ------------------------------------------------------------------

    def _scrape_greenhouse(self, cfg: dict) -> list[JobPosting]:
        """Fetch jobs from the Greenhouse public API.

        Returns only roles whose title matches the intern/new-grad filter.
        No HTML parsing needed — the API returns structured JSON.
        """
        slug = cfg["greenhouse_id"]
        name = cfg.get("name", slug)
        url = _GREENHOUSE_BASE.format(slug=slug)

        try:
            resp = requests.get(url, headers=_STATIC_HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as exc:
            console.print(
                f"[yellow]careers:[/yellow] {name} Greenhouse API failed: {exc}"
            )
            return []

        jobs = resp.json().get("jobs", [])
        postings: list[JobPosting] = []
        skipped = 0

        for job in jobs:
            title: str = job.get("title", "")
            if not _ROLE_KEEP_RE.search(title):
                skipped += 1
                continue

            location_obj = job.get("location") or {}
            location = location_obj.get("name", "") if isinstance(location_obj, dict) else ""

            postings.append(
                JobPosting(
                    company=name,
                    role_title=title,
                    location=location,
                    url=job.get("absolute_url", ""),
                    date_posted=None,
                    source=self.source_name,
                    raw_text="",
                )
            )

        console.print(
            f"[dim]careers: {name} (Greenhouse) — "
            f"{len(jobs)} total, {skipped} skipped, {len(postings)} kept[/dim]"
        )
        return postings

    # ------------------------------------------------------------------
    # Static HTML scraping
    # ------------------------------------------------------------------

    def _scrape_static(self, cfg: dict) -> list[JobPosting]:
        """Fetch a careers page with requests and parse with BeautifulSoup."""
        name = cfg.get("name", "unknown")
        url = cfg["careers_url"]

        try:
            resp = requests.get(url, headers=_STATIC_HEADERS, timeout=20)
            resp.raise_for_status()
        except Exception as exc:
            console.print(
                f"[yellow]careers:[/yellow] {name} HTTP fetch failed: {exc}"
            )
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        return self._parse_cards(soup, cfg)

    # ------------------------------------------------------------------
    # Playwright scraping
    # ------------------------------------------------------------------

    def _scrape_playwright(self, cfg: dict) -> list[JobPosting]:
        """Render a careers page with Playwright and parse with BeautifulSoup."""
        name = cfg.get("name", "unknown")
        url = cfg["careers_url"]
        card_selector = cfg.get("job_card_selector", "")

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            console.print(
                "[red]playwright not found — run: playwright install chromium[/red]"
            )
            return []

        html: Optional[str] = None

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()
                page.set_viewport_size({"width": 1280, "height": 900})
                page.goto(url, wait_until="domcontentloaded", timeout=30000)

                if card_selector:
                    try:
                        page.wait_for_selector(card_selector, timeout=10000)
                    except Exception:
                        console.print(
                            f"[yellow]careers:[/yellow] {name} — "
                            f"selector timed out: {card_selector!r}"
                        )
                else:
                    time.sleep(5)

                html = page.content()
                browser.close()
        except Exception:
            console.print(
                f"[yellow]careers:[/yellow] {name} Playwright fetch failed"
            )
            console.print_exception()
            return []

        soup = BeautifulSoup(html, "html.parser")
        return self._parse_cards(soup, cfg)

    # ------------------------------------------------------------------
    # Card parsing
    # ------------------------------------------------------------------

    def _parse_cards(self, soup: BeautifulSoup, cfg: dict) -> list[JobPosting]:
        """Extract JobPosting objects from a BeautifulSoup page using config selectors."""
        name = cfg.get("name", "unknown")
        company = cfg.get("company_override") or name
        card_selector = cfg.get("job_card_selector", "")
        title_sel = cfg.get("title_selector", "")
        loc_sel = cfg.get("location_selector", "")
        link_sel = cfg.get("link_selector", "")
        link_prefix = cfg.get("link_prefix", "")

        if not card_selector:
            console.print(
                f"[yellow]careers:[/yellow] {name} — no job_card_selector configured"
            )
            return []

        cards = soup.select(card_selector)
        if not cards:
            console.print(
                f"[yellow]careers:[/yellow] No job cards found for {name} — "
                f"selector may need updating: {card_selector!r}"
            )
            return []

        postings: list[JobPosting] = []
        skipped = 0

        for card in cards:
            try:
                # Title
                title_el = card.select_one(title_sel) if title_sel else None
                if title_el is None and title_sel:
                    skipped += 1
                    continue
                title = title_el.get_text(strip=True) if title_el else card.get_text(strip=True)[:80]

                # Role filter
                if not _ROLE_KEEP_RE.search(title):
                    skipped += 1
                    continue

                # Location
                loc_el = card.select_one(loc_sel) if loc_sel else None
                location = loc_el.get_text(strip=True) if loc_el else "Unknown"

                # URL — "self" means the card element is the <a> tag
                href = ""
                if link_sel == "self":
                    href = card.get("href", "") if card.name == "a" else ""
                elif link_sel:
                    link_el = card.select_one(link_sel)
                    href = link_el.get("href", "") if link_el else ""
                else:
                    a = card.find("a", href=True)
                    href = a.get("href", "") if a else ""

                if href and href.startswith("/"):
                    href = link_prefix + href

                postings.append(
                    JobPosting(
                        company=company,
                        role_title=title,
                        location=location,
                        url=href,
                        date_posted=None,
                        source=self.source_name,
                        raw_text="",
                    )
                )
            except Exception as exc:
                console.print(
                    f"[yellow]careers:[/yellow] {name} card parse error: {exc}"
                )
                skipped += 1

        console.print(
            f"[dim]careers: {name} — "
            f"{len(cards)} cards found, "
            f"{skipped} skipped, "
            f"{len(postings)} kept[/dim]"
        )
        return postings

    # ------------------------------------------------------------------
    # Full JD fetch
    # ------------------------------------------------------------------

    def _fetch_full_jd(self, url: str) -> str:
        """Extract job description text using trafilatura.

        Returns empty string on failure.
        """
        if not url:
            return ""
        try:
            import trafilatura  # noqa: PLC0415

            downloaded = trafilatura.fetch_url(url)
            if not downloaded:
                return ""
            return trafilatura.extract(downloaded) or ""
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # Config loader
    # ------------------------------------------------------------------

    def _load_targets(self) -> list[dict]:
        """Load company targets from data/targets.yaml."""
        path = self.TARGETS_PATH
        if not path.exists():
            console.print(
                f"[red]careers:[/red] targets file not found: {path}"
            )
            return []
        with path.open() as f:
            data = yaml.safe_load(f)
        return data.get("companies", [])


# ---------------------------------------------------------------------------
# Standalone runner — tests first 3 companies only
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from rich.table import Table

    # Only scrape first 3 companies for the test run.
    scraper = CareersScraper()
    scraper.targets = scraper.targets[:3]

    results = scraper.scrape()

    # Group by company for the summary table.
    from collections import defaultdict
    by_company: dict[str, list[JobPosting]] = defaultdict(list)
    for p in results:
        by_company[p.company].append(p)

    tbl = Table(
        title=f"careers — first 3 companies, {len(results)} total postings",
        show_lines=True,
    )
    tbl.add_column("Company", style="cyan", no_wrap=True)
    tbl.add_column("Postings", style="green", justify="right")
    tbl.add_column("Sample Role", style="white")
    tbl.add_column("Location", style="yellow")
    tbl.add_column("JD chars", style="dim", justify="right")
    tbl.add_column("Status", style="bold")

    for cfg in scraper.targets:
        name = cfg.get("name", "?")
        company = cfg.get("company_override") or name
        postings = by_company.get(company, [])
        status = "[green]OK[/green]" if postings else "[red]ZERO — check selector[/red]"
        sample = postings[0] if postings else None
        tbl.add_row(
            company,
            str(len(postings)),
            sample.role_title[:55] if sample else "—",
            sample.location[:35] if sample else "—",
            str(len(sample.raw_text)) if sample else "—",
            status,
        )

    console.print(tbl)

    # Flag any zero-result companies.
    for cfg in scraper.targets:
        name = cfg.get("company_override") or cfg.get("name", "?")
        if not by_company.get(name):
            console.print(
                f"[red]⚠  {name}: 0 postings — "
                f"selector to check: {cfg.get('job_card_selector', 'n/a')!r}[/red]"
            )
