"""All SQLite database operations for jobtracker.

This is the single source of truth for database access. No raw SQL should
appear anywhere else in the codebase.
"""

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_CURRENT_SCHEMA_VERSION = 1

_CREATE_SCHEMA_VERSION = """
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER NOT NULL,
    applied_at  TEXT    NOT NULL
);
"""

_CREATE_JOBS = """
CREATE TABLE IF NOT EXISTS jobs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    company          TEXT    NOT NULL,
    role_title       TEXT    NOT NULL,
    location         TEXT    NOT NULL DEFAULT '',
    url              TEXT    NOT NULL UNIQUE,
    source           TEXT    NOT NULL,
    raw_text         TEXT    NOT NULL DEFAULT '',
    date_posted      TEXT,
    first_seen       TEXT    NOT NULL,
    last_seen        TEXT    NOT NULL,
    status           TEXT    NOT NULL DEFAULT 'new'
                             CHECK(status IN ('new','interested','applied','rejected','expired')),
    relevance_score  REAL,
    relevance_reason TEXT,
    role_type        TEXT,
    required_skills  TEXT    NOT NULL DEFAULT '[]',
    preferred_skills TEXT    NOT NULL DEFAULT '[]',
    deadline         TEXT,
    sponsorship      INTEGER,
    notes            TEXT    NOT NULL DEFAULT '',
    dedup_hash       TEXT    NOT NULL UNIQUE
);
"""

_CREATE_APPLICATIONS = """
CREATE TABLE IF NOT EXISTS applications (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id               INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    applied_date         TEXT    NOT NULL,
    cover_letter_path    TEXT,
    resume_version_path  TEXT,
    referral             INTEGER NOT NULL DEFAULT 0,
    outcome              TEXT    NOT NULL DEFAULT 'pending'
                                  CHECK(outcome IN ('pending','interview','offer','rejected')),
    last_updated         TEXT    NOT NULL
);
"""

_CREATE_SCRAPER_RUNS = """
CREATE TABLE IF NOT EXISTS scraper_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date         TEXT    NOT NULL,
    source           TEXT    NOT NULL,
    postings_found   INTEGER NOT NULL DEFAULT 0,
    new_postings     INTEGER NOT NULL DEFAULT 0,
    errors           TEXT    NOT NULL DEFAULT '[]',
    duration_seconds REAL    NOT NULL DEFAULT 0.0
);
"""

_CREATE_USER_PROFILE = """
CREATE TABLE IF NOT EXISTS user_profile (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_text      TEXT    NOT NULL DEFAULT '',
    skills_list      TEXT    NOT NULL DEFAULT '[]',
    target_role_types TEXT   NOT NULL DEFAULT '[]',
    voice_sample     TEXT    NOT NULL DEFAULT '',
    last_updated     TEXT    NOT NULL
);
"""

_ALL_DDL = [
    _CREATE_SCHEMA_VERSION,
    _CREATE_JOBS,
    _CREATE_APPLICATIONS,
    _CREATE_SCRAPER_RUNS,
    _CREATE_USER_PROFILE,
]

# ---------------------------------------------------------------------------
# Connection factory
# ---------------------------------------------------------------------------


def get_connection(db_path: str | Path) -> sqlite3.Connection:
    """Open a SQLite connection with sensible defaults.

    Enables WAL mode and foreign key enforcement. The returned connection
    uses row_factory so rows can be accessed by column name.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


# ---------------------------------------------------------------------------
# Schema init / migrations
# ---------------------------------------------------------------------------


def init_db(db_path: str | Path) -> None:
    """Create all tables and stamp schema_version if this is a fresh database.

    Safe to call on every startup — all statements use CREATE TABLE IF NOT EXISTS.
    """
    conn = get_connection(db_path)
    try:
        with conn:
            for ddl in _ALL_DDL:
                conn.execute(ddl)

            row = conn.execute("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                    (_CURRENT_SCHEMA_VERSION, _now()),
                )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Job helpers
# ---------------------------------------------------------------------------


def insert_job(
    conn: sqlite3.Connection,
    *,
    company: str,
    role_title: str,
    location: str,
    url: str,
    source: str,
    raw_text: str,
    date_posted: Optional[date],
    dedup_hash: str,
    role_type: Optional[str] = None,
    sponsorship: Optional[bool] = None,
) -> Optional[int]:
    """Insert a new job posting. Returns the new row id, or None if the URL already exists.

    Callers should check for None to detect duplicates rather than catching
    IntegrityError — this function handles that internally.
    """
    now = _now()
    try:
        cur = conn.execute(
            """
            INSERT INTO jobs
                (company, role_title, location, url, source, raw_text,
                 date_posted, first_seen, last_seen, status,
                 dedup_hash, role_type, sponsorship)
            VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)
            """,
            (
                company,
                role_title,
                location,
                url,
                source,
                raw_text,
                date_posted.isoformat() if date_posted else None,
                now,
                now,
                dedup_hash,
                role_type,
                int(sponsorship) if sponsorship is not None else None,
            ),
        )
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None


def get_job_by_hash(conn: sqlite3.Connection, dedup_hash: str) -> Optional[sqlite3.Row]:
    """Return the jobs row matching dedup_hash, or None if not found."""
    return conn.execute(
        "SELECT * FROM jobs WHERE dedup_hash = ?", (dedup_hash,)
    ).fetchone()


def get_job_by_id(conn: sqlite3.Connection, job_id: int) -> Optional[sqlite3.Row]:
    """Return the jobs row for the given primary key, or None if not found."""
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def update_job_last_seen(conn: sqlite3.Connection, job_id: int) -> None:
    """Bump last_seen to now for a job that already exists in the database."""
    conn.execute(
        "UPDATE jobs SET last_seen = ? WHERE id = ?",
        (_now(), job_id),
    )


def update_job_status(conn: sqlite3.Connection, job_id: int, status: str) -> None:
    """Update the status field for a job posting.

    Valid values: new | interested | applied | rejected | expired
    """
    valid = {"new", "interested", "applied", "rejected", "expired"}
    if status not in valid:
        raise ValueError(f"Invalid status '{status}'. Must be one of {valid}.")
    conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))


def update_job_enrichment(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    relevance_score: float,
    relevance_reason: str,
    role_type: Optional[str] = None,
    required_skills: Optional[list[str]] = None,
    preferred_skills: Optional[list[str]] = None,
    sponsorship: Optional[bool] = None,
    deadline: Optional[date] = None,
) -> None:
    """Persist AI-enrichment results for a job posting."""
    conn.execute(
        """
        UPDATE jobs SET
            relevance_score  = ?,
            relevance_reason = ?,
            role_type        = COALESCE(?, role_type),
            required_skills  = ?,
            preferred_skills = ?,
            sponsorship      = COALESCE(?, sponsorship),
            deadline         = COALESCE(?, deadline)
        WHERE id = ?
        """,
        (
            relevance_score,
            relevance_reason,
            role_type,
            json.dumps(required_skills or []),
            json.dumps(preferred_skills or []),
            int(sponsorship) if sponsorship is not None else None,
            deadline.isoformat() if deadline else None,
            job_id,
        ),
    )


def get_new_jobs_since(
    conn: sqlite3.Connection,
    since: datetime,
    *,
    min_score: Optional[float] = None,
) -> list[sqlite3.Row]:
    """Return all jobs first seen after `since`, optionally filtered by minimum relevance score.

    Results are ordered by relevance_score DESC, then first_seen DESC.
    """
    params: list[Any] = [since.isoformat()]
    score_clause = ""
    if min_score is not None:
        score_clause = "AND (relevance_score IS NULL OR relevance_score >= ?)"
        params.append(min_score)

    return conn.execute(
        f"""
        SELECT * FROM jobs
        WHERE first_seen > ?
        {score_clause}
        ORDER BY relevance_score DESC, first_seen DESC
        """,
        params,
    ).fetchall()


def get_all_jobs(
    conn: sqlite3.Connection,
    *,
    status: Optional[str] = None,
    min_score: Optional[float] = None,
    limit: int = 100,
    offset: int = 0,
    sort_by: str = "relevance_score",
) -> list[sqlite3.Row]:
    """Return jobs with optional filters for status and minimum relevance score.

    sort_by must be one of: relevance_score | first_seen | date_posted
    """
    valid_sorts = {"relevance_score", "first_seen", "date_posted"}
    if sort_by not in valid_sorts:
        raise ValueError(f"Invalid sort_by '{sort_by}'. Must be one of {valid_sorts}.")

    clauses: list[str] = []
    params: list[Any] = []

    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if min_score is not None:
        clauses.append("relevance_score >= ?")
        params.append(min_score)

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.extend([limit, offset])

    return conn.execute(
        f"""
        SELECT * FROM jobs
        {where}
        ORDER BY {sort_by} DESC
        LIMIT ? OFFSET ?
        """,
        params,
    ).fetchall()


# ---------------------------------------------------------------------------
# Scraper run logging
# ---------------------------------------------------------------------------


def log_scraper_run(
    conn: sqlite3.Connection,
    *,
    source: str,
    postings_found: int,
    new_postings: int,
    errors: list[str],
    duration_seconds: float,
) -> int:
    """Insert a record into scraper_runs. Returns the new row id."""
    cur = conn.execute(
        """
        INSERT INTO scraper_runs
            (run_date, source, postings_found, new_postings, errors, duration_seconds)
        VALUES
            (?, ?, ?, ?, ?, ?)
        """,
        (
            _now(),
            source,
            postings_found,
            new_postings,
            json.dumps(errors),
            duration_seconds,
        ),
    )
    return cur.lastrowid  # type: ignore[return-value]


def get_jobs_by_company(conn: sqlite3.Connection, company: str) -> list[sqlite3.Row]:
    """Return id, role_title, and dedup_hash for all jobs matching company (case-insensitive)."""
    return conn.execute(
        "SELECT id, role_title, dedup_hash FROM jobs WHERE lower(company) = lower(?)",
        (company,),
    ).fetchall()


def expire_old_jobs(db_path: str | Path, days: int = 5) -> int:
    """Set status='expired' for 'new' jobs not seen in the last `days` days.

    Only jobs with status='new' are affected — user-touched statuses are left
    alone. Returns the number of rows updated.
    """
    conn = get_connection(db_path)
    try:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=days)
        ).isoformat(timespec="seconds")
        with conn:
            cur = conn.execute(
                """
                UPDATE jobs
                   SET status = 'expired'
                 WHERE status = 'new'
                   AND last_seen < ?
                """,
                (cutoff,),
            )
        return cur.rowcount
    finally:
        conn.close()


def get_last_run(conn: sqlite3.Connection, source: str) -> Optional[sqlite3.Row]:
    """Return the most recent scraper_runs record for the given source."""
    return conn.execute(
        "SELECT * FROM scraper_runs WHERE source = ? ORDER BY run_date DESC LIMIT 1",
        (source,),
    ).fetchone()


# ---------------------------------------------------------------------------
# User profile
# ---------------------------------------------------------------------------


def upsert_user_profile(
    conn: sqlite3.Connection,
    *,
    resume_text: str,
    skills_list: list[str],
    target_role_types: list[str],
    voice_sample: str,
) -> None:
    """Insert or replace the single user_profile row."""
    existing = conn.execute("SELECT id FROM user_profile LIMIT 1").fetchone()
    if existing:
        conn.execute(
            """
            UPDATE user_profile SET
                resume_text       = ?,
                skills_list       = ?,
                target_role_types = ?,
                voice_sample      = ?,
                last_updated      = ?
            WHERE id = ?
            """,
            (
                resume_text,
                json.dumps(skills_list),
                json.dumps(target_role_types),
                voice_sample,
                _now(),
                existing["id"],
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO user_profile
                (resume_text, skills_list, target_role_types, voice_sample, last_updated)
            VALUES (?, ?, ?, ?, ?)
            """,
            (resume_text, json.dumps(skills_list), json.dumps(target_role_types), voice_sample, _now()),
        )


def get_user_profile(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    """Return the user_profile row, or None if not yet populated."""
    return conn.execute("SELECT * FROM user_profile LIMIT 1").fetchone()


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def get_pipeline_stats(conn: sqlite3.Connection) -> dict[str, int]:
    """Return counts of jobs grouped by status for the funnel stats view."""
    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
    ).fetchall()
    return {row["status"]: row["cnt"] for row in rows}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
