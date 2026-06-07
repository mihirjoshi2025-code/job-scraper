# This scraper is best-effort. Expect occasional failures due to LinkedIn anti-bot measures.
"""Scraper for LinkedIn public job search (no authentication).

Uses Playwright to render the JS-heavy search page. Full JD fetching is
deliberately omitted — LinkedIn detail pages require auth or trigger bot
detection. raw_text is always empty for LinkedIn postings.
"""

import json
import random
import re
import time
import traceback
from datetime import date, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from rich.console import Console

from jobtracker.scraper.base import BaseScraper, JobPosting

console = Console()

# Selectors tried in order for job card containers.
_CARD_SELECTORS = ["div.base-card", "li.jobs-search-results__list-item"]

# Relative date patterns in LinkedIn's "posted X ago" text.
_DAYS_RE = re.compile(r"(\d+)\s+day", re.IGNORECASE)
_WEEKS_RE = re.compile(r"(\d+)\s+week", re.IGNORECASE)
_MONTHS_RE = re.compile(r"(\d+)\s+month", re.IGNORECASE)
_TODAY_RE = re.compile(r"\b(today|just now|hour|minute)\b", re.IGNORECASE)

# After 3 consecutive blocks, skip LinkedIn entirely without launching a browser.
_BLOCK_THRESHOLD = 3


class LinkedInScraper(BaseScraper):
    """Scraper for LinkedIn's public internship search.

    Best-effort: if LinkedIn blocks the session or the DOM changes, this
    scraper returns an empty list rather than crashing the pipeline.
    """

    source_name = "linkedin"
    SEARCH_URL = (
        "https://www.linkedin.com/jobs/search/"
        "?keywords=software+engineer+intern"
        "&location=United+States"
        "&f_JT=I"
        "&f_E=1"
        "&sortBy=DD"
    )
    COOKIES_PATH = Path("data/.linkedin_cookies.json")
    BLOCKED_PATH = Path("data/.linkedin_blocked")
    MAX_POSTINGS = 75

    def scrape(self) -> list[JobPosting]:
        """Fetch LinkedIn internship listings via Playwright.

        Returns an empty list on any failure — never raises.
        """
        if self._is_blocked():
            console.print(
                "[yellow]linkedin:[/yellow] Skipping — blocked "
                f"{_BLOCK_THRESHOLD}+ consecutive sessions. "
                "Delete data/.linkedin_blocked to retry."
            )
            return []

        try:
            from playwright.sync_api import TimeoutError as PWTimeout
            from playwright.sync_api import sync_playwright
        except ImportError:
            console.print(
                "[red]linkedin:[/red] playwright not installed — "
                "run: pip install playwright && playwright install chromium"
            )
            return []

        postings: list[JobPosting] = []
        blocked_this_run = False

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                context = browser.new_context(
                    viewport={"width": 1280, "height": 800},
                    user_agent=(
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    locale="en-US",
                    extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                )

                self._load_cookies(context)

                page = context.new_page()

                # Random pre-navigation delay to appear more human.
                time.sleep(random.uniform(3, 6))

                page.goto(self.SEARCH_URL, timeout=30000)

                # Random mouse movement after page load.
                for _ in range(random.randint(2, 3)):
                    page.mouse.move(
                        random.randint(100, 1100),
                        random.randint(100, 700),
                    )

                # Check for auth wall / CAPTCHA before waiting for cards.
                current_url = page.url
                page_title = page.title()
                if self._looks_blocked(current_url, page_title):
                    console.print(
                        "[yellow]linkedin:[/yellow] LinkedIn blocked this session. "
                        "Skipping LinkedIn source."
                    )
                    blocked_this_run = True
                    browser.close()
                    self._record_block()
                    return []

                # Wait for job cards.
                card_selector = self._find_card_selector(page)
                if card_selector is None:
                    console.print(
                        "[yellow]linkedin:[/yellow] LinkedIn job cards did not "
                        "load within 15s — returning empty list."
                    )
                    browser.close()
                    return []

                # Scroll to trigger lazy-loading.
                for _ in range(4):
                    page.evaluate("window.scrollBy(0, window.innerHeight * 2)")
                    time.sleep(2)

                # Re-check for block after scrolling (sometimes the wall appears later).
                if self._looks_blocked(page.url, page.title()):
                    console.print(
                        "[yellow]linkedin:[/yellow] LinkedIn blocked this session. "
                        "Skipping LinkedIn source."
                    )
                    blocked_this_run = True
                    browser.close()
                    self._record_block()
                    return []

                # Extract cards.
                cards = page.query_selector_all(card_selector)
                console.print(
                    f"[dim]linkedin: {len(cards)} cards found "
                    f"(cap {self.MAX_POSTINGS})[/dim]"
                )

                for card in cards[: self.MAX_POSTINGS]:
                    posting = self._parse_card(card)
                    if posting is not None:
                        postings.append(posting)

                # Random delay before closing.
                time.sleep(random.uniform(3, 6))

                self._save_cookies(context)
                browser.close()

        except Exception:
            console.print(
                "[yellow]linkedin:[/yellow] Unexpected error during Playwright session:"
            )
            console.print_exception()
            return []

        if not blocked_this_run:
            self._clear_block()

        console.print(
            f"[bold]linkedin:[/bold] "
            f"{len(postings)} postings extracted | "
            f"raw_text intentionally empty (auth required for JDs)"
        )
        return postings

    # ------------------------------------------------------------------
    # Block tracking
    # ------------------------------------------------------------------

    def _is_blocked(self) -> bool:
        """Return True if LinkedIn has blocked this scraper >= threshold times in a row."""
        if not self.BLOCKED_PATH.exists():
            return False
        try:
            data = json.loads(self.BLOCKED_PATH.read_text())
            return int(data.get("consecutive_blocks", 0)) >= _BLOCK_THRESHOLD
        except Exception:
            return False

    def _record_block(self) -> None:
        """Increment the consecutive block counter."""
        count = 0
        if self.BLOCKED_PATH.exists():
            try:
                data = json.loads(self.BLOCKED_PATH.read_text())
                count = int(data.get("consecutive_blocks", 0))
            except Exception:
                pass
        self.BLOCKED_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.BLOCKED_PATH.write_text(json.dumps({"consecutive_blocks": count + 1}))
        console.print(
            f"[dim]linkedin: block counter now {count + 1}/{_BLOCK_THRESHOLD}[/dim]"
        )

    def _clear_block(self) -> None:
        """Reset the consecutive block counter after a successful session."""
        if self.BLOCKED_PATH.exists():
            self.BLOCKED_PATH.write_text(json.dumps({"consecutive_blocks": 0}))

    # ------------------------------------------------------------------
    # Cookie persistence
    # ------------------------------------------------------------------

    def _load_cookies(self, context: object) -> None:
        """Load saved cookies into the browser context if the file exists."""
        if not self.COOKIES_PATH.exists():
            return
        try:
            state = json.loads(self.COOKIES_PATH.read_text())
            cookies = state.get("cookies", [])
            if cookies:
                context.add_cookies(cookies)  # type: ignore[attr-defined]
                console.print(
                    f"[dim]linkedin: loaded {len(cookies)} saved cookies[/dim]"
                )
        except Exception as exc:
            console.print(
                f"[yellow]linkedin:[/yellow] Failed to load cookies: {exc}"
            )

    def _save_cookies(self, context: object) -> None:
        """Persist the current browser state (cookies) to disk."""
        try:
            self.COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
            state = context.storage_state()  # type: ignore[attr-defined]
            self.COOKIES_PATH.write_text(json.dumps(state, indent=2))
            cookie_count = len(state.get("cookies", []))
            console.print(
                f"[dim]linkedin: saved {cookie_count} cookies to "
                f"{self.COOKIES_PATH}[/dim]"
            )
        except Exception as exc:
            console.print(
                f"[yellow]linkedin:[/yellow] Failed to save cookies: {exc}"
            )

    # ------------------------------------------------------------------
    # Detection helpers
    # ------------------------------------------------------------------

    def _looks_blocked(self, url: str, title: str) -> bool:
        """Return True if the URL or title indicates an auth wall or CAPTCHA."""
        url_lower = url.lower()
        title_lower = title.lower()
        return (
            "authwall" in url_lower
            or "checkpoint" in url_lower
            or "challenge" in url_lower
            or "sign in" in title_lower
            or "log in" in title_lower
        )

    def _find_card_selector(self, page: object) -> Optional[str]:
        """Wait for one of the known card selectors to appear; return the one that works.

        Returns None if neither loads within 15 seconds.
        """
        for selector in _CARD_SELECTORS:
            try:
                page.wait_for_selector(selector, timeout=15000)  # type: ignore[attr-defined]
                return selector
            except Exception:
                continue
        return None

    # ------------------------------------------------------------------
    # Card parsing
    # ------------------------------------------------------------------

    def _parse_card(self, card: object) -> Optional[JobPosting]:
        """Extract a JobPosting from a single Playwright element handle.

        Returns None if required fields are missing.
        """
        try:
            # Role title — h3 inside the card.
            title_el = card.query_selector("h3")  # type: ignore[attr-defined]
            role_title = title_el.inner_text().strip() if title_el else ""

            # Company — h4 or a subtitle element.
            company = ""
            for sel in ["h4.base-search-card__subtitle", "h4", ".base-search-card__subtitle"]:
                el = card.query_selector(sel)  # type: ignore[attr-defined]
                if el:
                    company = el.inner_text().strip()
                    break

            # Location.
            location = ""
            for sel in [
                "span.job-search-card__location",
                ".base-search-card__metadata span",
                "span[class*='location']",
            ]:
                el = card.query_selector(sel)  # type: ignore[attr-defined]
                if el:
                    location = el.inner_text().strip()
                    break

            # URL — the main anchor pointing to /jobs/view/.
            url = ""
            for sel in [
                "a.base-card__full-link",
                "a[href*='/jobs/view/']",
                "a[href*='linkedin.com/jobs']",
            ]:
                el = card.query_selector(sel)  # type: ignore[attr-defined]
                if el:
                    href = el.get_attribute("href") or ""
                    url = _strip_query(href)
                    break

            # Date — prefer the datetime attribute on a <time> element.
            date_posted: Optional[date] = None
            time_el = card.query_selector("time")  # type: ignore[attr-defined]
            if time_el:
                dt_attr = time_el.get_attribute("datetime") or ""
                if dt_attr:
                    date_posted = _parse_iso_date(dt_attr)
                if date_posted is None:
                    date_text = time_el.inner_text().strip()
                    date_posted = self._parse_relative_date(date_text)

            if not role_title or not url:
                return None

            return JobPosting(
                company=company or "Unknown",
                role_title=role_title,
                location=location,
                url=url,
                date_posted=date_posted,
                source=self.source_name,
                raw_text="",
            )

        except Exception:
            console.print(
                "[yellow]linkedin:[/yellow] Failed to parse a card:"
            )
            console.print_exception()
            return None

    def _parse_relative_date(self, date_str: str) -> Optional[date]:
        """Convert LinkedIn's relative date strings to an absolute date.

        Handles: "today", "just now", "X hours ago", "X days ago",
        "X weeks ago", "X months ago". Returns None if unparseable.
        """
        today = date.today()
        s = date_str.lower().strip()

        if not s:
            return None

        if _TODAY_RE.search(s):
            return today

        m = _DAYS_RE.search(s)
        if m:
            return today - timedelta(days=int(m.group(1)))

        m = _WEEKS_RE.search(s)
        if m:
            return today - timedelta(weeks=int(m.group(1)))

        m = _MONTHS_RE.search(s)
        if m:
            # Approximate months as 30 days.
            return today - timedelta(days=int(m.group(1)) * 30)

        return None


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------


def _strip_query(url: str) -> str:
    """Remove query parameters and fragments from a URL, keeping the base path."""
    if not url:
        return url
    parsed = urlparse(url)
    return parsed._replace(query="", fragment="").geturl()


def _parse_iso_date(dt_str: str) -> Optional[date]:
    """Parse an ISO-8601 date string (YYYY-MM-DD or datetime). Returns None on failure."""
    try:
        # Take only the date portion in case it's a full datetime.
        return date.fromisoformat(dt_str[:10])
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Standalone runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from rich.table import Table

    scraper = LinkedInScraper()
    results = scraper.scrape()

    if not results:
        console.print(
            "\n[bold yellow]LinkedIn scraper returned 0 results.[/bold yellow]\n"
            "Possible reasons:\n"
            "  • [yellow]Blocked:[/yellow] LinkedIn detected the session "
            "(check data/.linkedin_blocked — delete to reset)\n"
            "  • [yellow]Auth wall:[/yellow] LinkedIn redirected to sign-in "
            "page before cards loaded\n"
            "  • [yellow]Timeout:[/yellow] Job cards selector not found within 15s\n"
            "  • [yellow]DOM change:[/yellow] LinkedIn updated their markup "
            "(card selectors may need updating)"
        )
    else:
        tbl = Table(
            title=f"LinkedIn — first 10 of {len(results)} postings",
            show_lines=True,
        )
        tbl.add_column("Company", style="cyan", no_wrap=True)
        tbl.add_column("Role Title", style="white")
        tbl.add_column("Location", style="green")
        tbl.add_column("Date Posted", style="yellow", no_wrap=True)
        tbl.add_column("URL", style="dim")

        for p in results[:10]:
            tbl.add_row(
                p.company,
                p.role_title,
                p.location,
                str(p.date_posted) if p.date_posted else "—",
                p.url[:60] + "…" if len(p.url) > 60 else p.url,
            )

        console.print(tbl)
