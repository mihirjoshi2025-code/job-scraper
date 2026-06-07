"""Scraper for the pittcsc / Simplify Summer 2026 Internships GitHub list.

Fetches the raw README from the SimplifyJobs/Summer2026-Internships repo
and parses all five HTML tables (SWE, PM, Data Science/AI/ML, Quant, Hardware).
No browser automation needed — plain HTTP request.
"""

import re
import traceback
from datetime import date, timedelta
from typing import Optional

import requests
from bs4 import BeautifulSoup, Tag
from rich.console import Console

from jobtracker.scraper.base import BaseScraper, JobPosting

console = Console()

# Emoji flags that can appear before a company name — strip these before storing.
_COMPANY_EMOJI_RE = re.compile(r"^[\U0001F300-\U0001FFFF☀-➿\s]+")

# Matches the age cell: "0d", "14d", "120d", etc.
_AGE_RE = re.compile(r"^(\d+)d$")

# Role filter — keep only rows mentioning intern(ship) or new grad.
_ROLE_KEEP_RE = re.compile(r"intern|new\s*grad", re.IGNORECASE)


class PittCSCScraper(BaseScraper):
    """Scraper for the community-maintained pittcsc/Simplify internship list.

    Parses the HTML tables embedded in the repository README. All five role
    categories (SWE, PM, Data Science/AI/ML, Quant, Hardware) are scraped
    in a single request.
    """

    source_name = "pittcsc"
    RAW_URL = (
        "https://raw.githubusercontent.com/SimplifyJobs/"
        "Summer2026-Internships/dev/README.md"
    )

    def scrape(self) -> list[JobPosting]:
        """Fetch the README and return parsed job postings.

        Returns an empty list if the HTTP request fails. Individual row parse
        errors are logged and skipped without aborting the overall scrape.
        """
        try:
            content = self._fetch()
        except Exception:
            console.print_exception()
            return []

        return self._parse(content)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _fetch(self) -> str:
        """Fetch the raw README text. Raises on non-200 or connection error."""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        }
        resp = requests.get(self.RAW_URL, headers=headers, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(
                f"pittcsc: HTTP {resp.status_code} fetching README"
            )
        return resp.text

    def _parse(self, content: str) -> list[JobPosting]:
        """Parse all HTML tables in the README and return JobPosting objects."""
        soup = BeautifulSoup(content, "html.parser")
        tables = soup.find_all("table")

        total_rows = 0
        skipped_no_url = 0
        skipped_not_intern = 0
        parse_errors = 0
        postings: list[JobPosting] = []

        today = date.today()

        for table in tables:
            tbody = table.find("tbody")
            if not isinstance(tbody, Tag):
                continue

            last_company: Optional[str] = None

            for tr in tbody.find_all("tr", recursive=False):
                cells = tr.find_all("td", recursive=False)
                if len(cells) < 5:
                    continue

                total_rows += 1

                try:
                    company_cell, role_cell, location_cell, app_cell, age_cell = (
                        cells[0], cells[1], cells[2], cells[3], cells[4],
                    )

                    # --- company ---
                    company_text = company_cell.get_text(separator=" ", strip=True)
                    if company_text == "↳":
                        # continuation row — reuse the previous company
                        if last_company is None:
                            console.print(
                                "[yellow]pittcsc:[/yellow] ↳ row found before any company — skipping"
                            )
                            skipped_no_url += 1
                            continue
                        company = last_company
                    else:
                        company = _clean_company(company_text)
                        last_company = company

                    # --- role ---
                    role_title = role_cell.get_text(separator=" ", strip=True)

                    # --- role filter ---
                    if not _ROLE_KEEP_RE.search(role_title):
                        skipped_not_intern += 1
                        continue

                    # --- application URL ---
                    url = _extract_apply_url(app_cell)
                    if url is None:
                        skipped_no_url += 1
                        continue

                    # --- location ---
                    # <br> tags separate multiple locations; join with " / "
                    location = " / ".join(
                        loc.strip()
                        for loc in location_cell.get_text(separator="\n").split("\n")
                        if loc.strip()
                    )

                    # --- date posted (derived from age) ---
                    date_posted = _parse_age(age_cell.get_text(strip=True), today)

                    postings.append(
                        JobPosting(
                            company=company,
                            role_title=role_title,
                            location=location,
                            url=url,
                            date_posted=date_posted,
                            source=self.source_name,
                            raw_text="",
                        )
                    )

                except Exception:
                    parse_errors += 1
                    raw = tr.get_text(separator="|", strip=True)[:200]
                    console.print(
                        f"[yellow]pittcsc:[/yellow] failed to parse row: {raw!r}"
                    )
                    console.print_exception()

        console.print(
            f"[bold]pittcsc:[/bold] "
            f"{total_rows} rows found | "
            f"{skipped_not_intern} skipped (not intern/new-grad) | "
            f"{skipped_no_url} skipped (no valid URL) | "
            f"{parse_errors} parse errors | "
            f"[green]{len(postings)} parsed[/green]"
        )
        return postings


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _clean_company(raw: str) -> str:
    """Strip emoji prefixes and extra whitespace from a company cell's text."""
    # BeautifulSoup already strips HTML tags; remove leading emoji/symbols.
    cleaned = _COMPANY_EMOJI_RE.sub("", raw).strip()
    # Also strip bold markers that sometimes survive as asterisks in plain text.
    cleaned = cleaned.strip("*").strip()
    return cleaned or raw.strip()


def _extract_apply_url(app_cell: Tag) -> Optional[str]:
    """Return the best application URL from the application cell.

    Preference order:
    1. First <a> whose img has alt="Apply" (direct company URL).
    2. First <a> with an href that looks like an external URL (fallback).

    Returns None if no valid URL is found or the cell is just a lock emoji.
    """
    # Skip cells that are just a closed-listing lock emoji (no links expected).
    text = app_cell.get_text(strip=True)
    if text == "🔒":
        return None

    links = app_cell.find_all("a", href=True)
    if not links:
        return None

    # Prefer the link whose child img has alt="Apply"
    for a in links:
        img = a.find("img")
        if img and str(img.get("alt", "")).lower() == "apply":
            href = str(a["href"])
            if href.startswith("http"):
                return href

    # Fallback: first external href
    for a in links:
        href = str(a["href"])
        if href.startswith("http"):
            return href

    return None


def _parse_age(age_text: str, today: date) -> Optional[date]:
    """Convert an age string like '3d' to an absolute date.

    Returns None if the format is unrecognised.
    """
    m = _AGE_RE.match(age_text.strip())
    if not m:
        return None
    return today - timedelta(days=int(m.group(1)))


# ---------------------------------------------------------------------------
# Standalone runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from rich.table import Table

    scraper = PittCSCScraper()
    results = scraper.scrape()

    table = Table(title=f"pittcsc — first 10 of {len(results)} postings", show_lines=True)
    table.add_column("Company", style="cyan", no_wrap=True)
    table.add_column("Role Title", style="white")
    table.add_column("Location", style="green")
    table.add_column("Date Posted", style="yellow", no_wrap=True)

    for posting in results[:10]:
        table.add_row(
            posting.company,
            posting.role_title,
            posting.location,
            str(posting.date_posted) if posting.date_posted else "—",
        )

    console.print(table)
