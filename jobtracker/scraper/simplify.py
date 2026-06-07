"""Scraper for Simplify.jobs internship listings.

Simplify.jobs is a Next.js SPA — the listing page is fully client-side rendered.
Static HTML contains no job data, so this scraper:
  1. Tries a plain requests fetch and detects the SPA shell (fast fail).
  2. Falls back to Playwright, which loads the page and intercepts the
     Typesense search API call (js-ha.simplify.jobs) to extract the
     read-only API key.
  3. Uses that key to paginate the Typesense API directly via requests —
     much faster than loading each page in a browser.
  4. Optionally fetches full JD text via trafilatura for new postings.
"""

import hashlib
import random
import sqlite3
import time
from datetime import date, datetime, timezone
from typing import Optional
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup
from rich.console import Console

from jobtracker.scraper.base import BaseScraper, JobPosting

console = Console()

_TYPESENSE_HOST = "https://js-ha.simplify.jobs"
_SEARCH_FILTER = (
    "experience_level:[`Internship`] && functions:=[`Software Engineering`]"
)

# Keep rows whose title mentions intern, internship, or co-op.
import re

_ROLE_KEEP_RE = re.compile(r"intern(ship)?|co-?op", re.IGNORECASE)

# Skip roles that look senior or require multi-year experience.
_SENIORITY_RE = re.compile(
    r"\bsenior\b|\b[23]\+\s*years?\b|\b[23]\+yr", re.IGNORECASE
)


class SimplifyScraper(BaseScraper):
    """Scraper for Simplify.jobs internship listings.

    Uses a static-first approach that fast-fails on the SPA shell, then
    falls back to Playwright to capture the Typesense API key. All
    pagination is done via direct requests to the Typesense endpoint.
    """

    source_name = "simplify"
    BASE_URL = "https://simplify.jobs/jobs"
    LISTING_URL = (
        "https://simplify.jobs/jobs"
        "?category=Software+Engineering&experience=Internship"
    )
    MAX_POSTINGS = 150
    MAX_JD_FETCHES = 50
    _PER_PAGE = 21

    def __init__(self, db_conn: Optional[sqlite3.Connection] = None) -> None:
        """
        Args:
            db_conn: Optional open DB connection used to skip JD fetches for
                     postings already stored (checked via dedup hash).
        """
        self._api_key: Optional[str] = None
        self._api_jobs: list[dict] = []
        self._db_conn = db_conn

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def scrape(self) -> list[JobPosting]:
        """Fetch internship listings from Simplify.jobs.

        Returns whatever was collected up to the point of any unhandled
        exception — never raises.
        """
        pages_fetched = 0
        jd_fetched = 0

        try:
            # 1. Try static fetch (will return None for the SPA shell).
            soup = self._fetch_static(self.LISTING_URL)

            if soup is None:
                console.print(
                    "[yellow]simplify:[/yellow] no job cards in static HTML "
                    "— falling back to Playwright"
                )
                soup = self._fetch_playwright(self.LISTING_URL)

            if soup is None:
                console.print(
                    "[red]simplify:[/red] Playwright fetch failed — "
                    "returning empty list"
                )
                return []

            # _api_jobs was populated by _paginate_api inside _fetch_playwright.
            postings = self._parse_cards(soup)
            pages_fetched = (len(self._api_jobs) + self._PER_PAGE - 1) // self._PER_PAGE

            # 2. Fetch full JDs for postings not already in the DB.
            for posting in postings:
                if jd_fetched >= self.MAX_JD_FETCHES:
                    break
                if self._is_already_stored(posting):
                    continue
                posting.raw_text = self._fetch_full_jd(posting.url)
                jd_fetched += 1
                time.sleep(random.uniform(1, 2))

            console.print(
                f"[bold]simplify:[/bold] "
                f"{pages_fetched} pages fetched | "
                f"{len(postings)} postings | "
                f"{jd_fetched} full JDs fetched"
            )
            return postings

        except Exception:
            console.print_exception()
            # Return anything collected before the exception.
            if self._api_jobs:
                return self._convert_api_jobs()
            return []

    # ------------------------------------------------------------------
    # Fetch methods
    # ------------------------------------------------------------------

    def _fetch_static(self, url: str) -> Optional[BeautifulSoup]:
        """Attempt a plain HTTP fetch.

        Returns a BeautifulSoup if job cards are present in the raw HTML,
        otherwise returns None (SPA detected).
        """
        try:
            resp = requests.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept": (
                        "text/html,application/xhtml+xml,"
                        "application/xml;q=0.9,*/*;q=0.8"
                    ),
                },
                timeout=20,
            )
            if resp.status_code != 200:
                return None
            soup = BeautifulSoup(resp.text, "html.parser")
            if soup.find("div", attrs={"data-testid": "job-card"}):
                return soup
            return None
        except Exception:
            return None

    def _fetch_playwright(self, url: str) -> Optional[BeautifulSoup]:
        """Load the page with Playwright to capture the Typesense API key.

        Intercepts the outbound multi_search request to extract the
        read-only API key, then calls _paginate_api() to collect all
        postings via direct requests. Returns the rendered HTML as soup
        (job cards visible but no href links — data comes from _api_jobs).
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            console.print(
                "[red]playwright not found — run: playwright install chromium[/red]"
            )
            return None

        captured_key: list[Optional[str]] = [None]
        rendered_html: list[Optional[str]] = [None]

        def _run() -> None:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page()

                def on_request(request: object) -> None:
                    req_url: str = request.url  # type: ignore[attr-defined]
                    if (
                        "js-ha.simplify.jobs" in req_url
                        and "multi_search" in req_url
                        and captured_key[0] is None
                    ):
                        params = parse_qs(urlparse(req_url).query)
                        key = params.get("x-typesense-api-key", [None])[0]
                        if key:
                            captured_key[0] = key

                page.on("request", on_request)
                page.goto(url, wait_until="domcontentloaded", timeout=30000)

                try:
                    page.wait_for_selector(
                        '[data-testid="job-card"]', timeout=15000
                    )
                except Exception:
                    # Cards may not appear (auth wall) — continue anyway if
                    # we already captured the key.
                    pass

                time.sleep(2)
                rendered_html[0] = page.content()
                browser.close()

        try:
            _run()
        except Exception:
            console.print_exception()
            return None

        if not captured_key[0]:
            console.print(
                "[red]simplify:[/red] failed to capture Typesense API key "
                "— no API calls intercepted"
            )
            return None

        self._api_key = captured_key[0]
        console.print(
            "[dim]simplify: Typesense API key captured — "
            f"{len(self._api_key)} chars[/dim]"
        )
        self._paginate_api()

        if rendered_html[0]:
            return BeautifulSoup(rendered_html[0], "html.parser")
        return BeautifulSoup("", "html.parser")

    # ------------------------------------------------------------------
    # API pagination
    # ------------------------------------------------------------------

    def _paginate_api(self) -> None:
        """Paginate the Typesense search API and populate self._api_jobs.

        Fetches up to MAX_POSTINGS internship postings using the key
        captured by _fetch_playwright. Applies a 2-4 second courtesy
        delay between requests.
        """
        if not self._api_key:
            return

        page_num = 1
        found_total = 0

        while len(self._api_jobs) < self.MAX_POSTINGS:
            time.sleep(random.uniform(2, 4))

            try:
                resp = requests.post(
                    f"{_TYPESENSE_HOST}/multi_search",
                    params={
                        "use_cache": "true",
                        "x-typesense-api-key": self._api_key,
                    },
                    json={
                        "searches": [
                            {
                                "collection": "jobs",
                                "q": "*",
                                "query_by": "title,company_name,functions,locations",
                                "filter_by": _SEARCH_FILTER,
                                "per_page": self._PER_PAGE,
                                "page": page_num,
                                "sort_by": (
                                    "_text_match:desc,"
                                    "shuffle_key:asc,"
                                    "posting_id:desc"
                                ),
                            }
                        ]
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Origin": "https://simplify.jobs",
                    },
                    timeout=15,
                )
            except Exception as exc:
                console.print(
                    f"[yellow]simplify:[/yellow] API request failed on page "
                    f"{page_num}: {exc}"
                )
                break

            if resp.status_code != 200:
                console.print(
                    f"[yellow]simplify:[/yellow] API returned HTTP "
                    f"{resp.status_code} on page {page_num}"
                )
                break

            results = resp.json().get("results", [])
            if not results:
                break

            result = results[0]
            hits = result.get("hits", [])
            if not hits:
                break

            if page_num == 1:
                found_total = result.get("found", 0)
                console.print(
                    f"[dim]simplify: {found_total} total internship postings "
                    f"in index (capped at {self.MAX_POSTINGS})[/dim]"
                )

            for hit in hits:
                self._api_jobs.append(hit["document"])
                if len(self._api_jobs) >= self.MAX_POSTINGS:
                    break

            console.print(
                f"[dim]simplify: page {page_num} — "
                f"{len(hits)} hits, "
                f"{len(self._api_jobs)}/{min(self.MAX_POSTINGS, found_total)} "
                f"collected[/dim]"
            )

            # Stop if we've exhausted the result set.
            if len(self._api_jobs) >= found_total:
                break
            if page_num * self._PER_PAGE >= found_total:
                break

            page_num += 1

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------

    def _parse_cards(self, soup: BeautifulSoup) -> list[JobPosting]:
        """Convert collected API job documents to JobPosting objects.

        Falls back to parsing rendered HTML cards if no API data was
        captured (no URLs will be available in that case).
        """
        if self._api_jobs:
            return self._convert_api_jobs()

        # Fallback: parse rendered HTML cards (no job URL available).
        console.print(
            "[yellow]simplify:[/yellow] no API data — parsing rendered "
            "HTML cards (no job URLs)"
        )
        postings: list[JobPosting] = []
        skipped = 0
        for card in soup.find_all("div", attrs={"data-testid": "job-card"}):
            try:
                title_el = card.find("h3")
                company_el = card.find(
                    "span", class_=lambda c: c and "text-left" in c
                )
                if not title_el or not company_el:
                    skipped += 1
                    continue
                title = title_el.get_text(strip=True)
                company = company_el.get_text(strip=True)
                if not _ROLE_KEEP_RE.search(title) or _SENIORITY_RE.search(title):
                    skipped += 1
                    continue
                postings.append(
                    JobPosting(
                        company=company,
                        role_title=title,
                        location="",
                        url="",
                        date_posted=None,
                        source=self.source_name,
                    )
                )
            except Exception as exc:
                console.print(
                    f"[yellow]simplify:[/yellow] card parse error: {exc}"
                )
                skipped += 1

        console.print(
            f"[dim]simplify: HTML fallback — {len(postings)} parsed, "
            f"{skipped} skipped[/dim]"
        )
        return postings

    def _convert_api_jobs(self) -> list[JobPosting]:
        """Convert raw Typesense job documents to JobPosting objects."""
        postings: list[JobPosting] = []
        skipped_role = 0
        skipped_senior = 0

        for doc in self._api_jobs:
            title: str = doc.get("title", "")
            company: str = doc.get("company_name", "")
            locations: list[str] = doc.get("locations", [])
            location = " / ".join(locations)
            job_id: str = doc.get("id", "")
            url = f"https://simplify.jobs/jobs/{job_id}" if job_id else ""

            # Role filter: must mention intern/internship/co-op.
            if not _ROLE_KEEP_RE.search(title):
                skipped_role += 1
                continue

            # Seniority filter: skip senior / multi-year-exp titles.
            if _SENIORITY_RE.search(title):
                skipped_senior += 1
                continue

            # date_posted: prefer start_date, fall back to updated_date.
            ts: Optional[int] = doc.get("start_date") or doc.get("updated_date")
            date_posted: Optional[date] = None
            if ts:
                date_posted = datetime.fromtimestamp(ts, tz=timezone.utc).date()

            postings.append(
                JobPosting(
                    company=company,
                    role_title=title,
                    location=location,
                    url=url,
                    date_posted=date_posted,
                    source=self.source_name,
                    raw_text="",
                )
            )

        console.print(
            f"[dim]simplify: {len(postings)} kept | "
            f"{skipped_role} skipped (not intern/co-op) | "
            f"{skipped_senior} skipped (senior/exp)[/dim]"
        )
        return postings

    # ------------------------------------------------------------------
    # Full JD fetch
    # ------------------------------------------------------------------

    def _fetch_full_jd(self, url: str) -> str:
        """Fetch and extract job description text using trafilatura.

        Returns an empty string if extraction fails or the page is
        behind a login wall (common for Simplify job pages).
        """
        if not url:
            return ""
        try:
            import trafilatura  # noqa: PLC0415

            downloaded = trafilatura.fetch_url(url)
            if downloaded is None:
                return ""
            text = trafilatura.extract(downloaded)
            return text or ""
        except Exception as exc:
            console.print(
                f"[yellow]simplify:[/yellow] JD fetch failed for {url}: {exc}"
            )
            return ""

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_already_stored(self, posting: JobPosting) -> bool:
        """Return True if this posting already exists in the database."""
        if self._db_conn is None:
            return False
        from jobtracker.db import get_job_by_hash

        norm_company = _normalize(posting.company)
        norm_title = _normalize(posting.role_title)
        dedup_hash = hashlib.sha256(
            f"{norm_company}|{norm_title}".encode()
        ).hexdigest()
        return get_job_by_hash(self._db_conn, dedup_hash) is not None


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace — for hashing only."""
    import string

    text = text.lower()
    text = text.translate(str.maketrans("", "", string.punctuation))
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Standalone runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from rich.table import Table

    scraper = SimplifyScraper()
    results = scraper.scrape()

    tbl = Table(
        title=f"Simplify.jobs — first 10 of {len(results)} postings",
        show_lines=True,
    )
    tbl.add_column("Company", style="cyan", no_wrap=True)
    tbl.add_column("Role Title", style="white")
    tbl.add_column("Location", style="green")
    tbl.add_column("Date Posted", style="yellow", no_wrap=True)
    tbl.add_column("JD chars", style="dim", no_wrap=True)

    for p in results[:10]:
        tbl.add_row(
            p.company,
            p.role_title,
            p.location,
            str(p.date_posted) if p.date_posted else "—",
            str(len(p.raw_text)),
        )

    console.print(tbl)

    # Show JD sample for first posting with non-empty raw_text.
    for p in results:
        if p.raw_text:
            console.print(
                f"\n[bold]Sample JD ({p.company} — {p.role_title[:50]}):[/bold]"
            )
            console.print(p.raw_text[:400])
            break
    else:
        console.print(
            "\n[dim]No JD text extracted "
            "(Simplify job pages are behind a login wall)[/dim]"
        )
