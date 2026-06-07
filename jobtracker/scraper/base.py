"""Base class, shared dataclass, and deduplication logic for all scrapers."""

import hashlib
import string
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from typing import Optional


@dataclass
class JobPosting:
    """Normalised representation of a single job posting.

    Every scraper returns a list of these. Fields are stored as-is (original
    casing) — normalisation for dedup happens in the DB layer.
    """

    company: str
    role_title: str
    location: str
    url: str
    date_posted: Optional[date]
    source: str
    raw_text: str = field(default="")


class BaseScraper(ABC):
    """Abstract base class that all scrapers must implement."""

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Unique identifier for this source, stored in the DB."""
        ...

    @abstractmethod
    def scrape(self) -> list[JobPosting]:
        """Fetch and parse postings from this source.

        Must return an empty list on failure — must never raise.
        """
        ...


# ---------------------------------------------------------------------------
# Normalization and deduplication
# ---------------------------------------------------------------------------

_PUNCT_TABLE = str.maketrans("", "", string.punctuation)


def _normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace — for hashing and fuzzy matching."""
    return " ".join(text.lower().translate(_PUNCT_TABLE).split())


def compute_dedup_hash(posting: JobPosting) -> str:
    """Return the sha256 dedup hash for a posting (company + role_title, normalized)."""
    key = f"{_normalize(posting.company)}|{_normalize(posting.role_title)}"
    return hashlib.sha256(key.encode()).hexdigest()


def deduplicate_postings(
    postings: list[JobPosting],
    db_path: str,
) -> tuple[list[JobPosting], list[JobPosting]]:
    """Deduplicate postings against each other and the existing DB.

    Returns ``(new_postings, updated_postings)``:
    - ``new_postings``   — not yet in DB; ready to insert.
    - ``updated_postings`` — already in DB; ``last_seen`` has been bumped.

    Three-step process:
      1. Cross-batch dedup by hash (first occurrence wins, later dupes dropped).
      2. Exact DB lookup by dedup hash.
      3. Fuzzy title match within the same company (rapidfuzz ratio >= 88).
    """
    from rapidfuzz import fuzz  # noqa: PLC0415

    from jobtracker.db import (  # noqa: PLC0415
        get_connection,
        get_job_by_hash,
        get_jobs_by_company,
        update_job_last_seen,
    )

    # Step 1: cross-batch dedup — keep first occurrence per hash.
    seen: dict[str, bool] = {}
    batch_unique: list[JobPosting] = []
    for posting in postings:
        h = compute_dedup_hash(posting)
        if h not in seen:
            seen[h] = True
            batch_unique.append(posting)

    new_postings: list[JobPosting] = []
    updated_postings: list[JobPosting] = []

    conn = get_connection(db_path)
    try:
        with conn:
            for posting in batch_unique:
                h = compute_dedup_hash(posting)

                # Step 2: exact hash match.
                existing = get_job_by_hash(conn, h)
                if existing is not None:
                    update_job_last_seen(conn, existing["id"])
                    updated_postings.append(posting)
                    continue

                # Step 3: fuzzy title match within same company.
                norm_title = _normalize(posting.role_title)
                company_jobs = get_jobs_by_company(conn, posting.company)
                fuzzy_match_id: Optional[int] = None
                for row in company_jobs:
                    if fuzz.ratio(norm_title, _normalize(row["role_title"])) >= 88:
                        fuzzy_match_id = row["id"]
                        break

                if fuzzy_match_id is not None:
                    update_job_last_seen(conn, fuzzy_match_id)
                    updated_postings.append(posting)
                else:
                    new_postings.append(posting)
    finally:
        conn.close()

    return new_postings, updated_postings
