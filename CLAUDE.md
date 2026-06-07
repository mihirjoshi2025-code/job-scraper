# jobtracker — CLAUDE.md

Reference document for the full project. Read this before making any changes.

---

## Project Overview

A Python CLI tool that scrapes job postings daily from multiple sources, scores them for relevance
using the Claude API, stores everything in SQLite, and generates tailored application materials.

Built for personal use. Target: software engineering and ML research internships for summer 2026.
Applications begin August 2026.

---

## User Profile (used in AI scoring prompts)

- **School:** Cornell University, CS + Math, class of 2027
- **Skills:** Python, Java, PyTorch, LangChain, Claude API, Selenium, AWS (basic), SQL
- **Projects:**
  - GPT-style LLM from scratch in PyTorch
  - Cold email automation tool using Claude API + RAG
  - Canvas lecture scraper using Selenium + Anthropic API
- **Interests:** ML research roles, SWE internships at technically interesting companies, AI/LLM infrastructure
- **Community:** Member of Generative AI @ Cornell
- **Target companies:** Google, Meta, Anthropic, OpenAI, Jane Street, Citadel, Two Sigma, Stripe,
  Databricks, Hugging Face, strong early-stage AI startups
- **Location:** Open anywhere; slight preference for SF / NYC / remote
- **Sponsorship:** Not needed (US citizen)

---

## Tech Stack

| Concern | Library |
|---------|---------|
| Scraping (JS-heavy) | `playwright` |
| Scraping (static) | `requests` + `BeautifulSoup` |
| Content extraction | `trafilatura` |
| Fuzzy matching | `rapidfuzz` |
| Database | SQLite via `sqlite3` stdlib — no ORM |
| CLI | `click` + `rich` |
| AI | Anthropic Python SDK — haiku-3-5 for bulk scoring, sonnet-4-20250514 for tailoring |
| Templating | Jinja2 (email digest), python-docx (resume output) |
| Scheduling | System cron (not APScheduler) |
| Config | `.env` for secrets, `config.yaml` for user preferences |
| Notifications | SMTP email via Gmail app password |

---

## Project Structure

```
jobtracker/
  __init__.py
  cli.py              # click entry points
  db.py               # all SQLite operations
  config.py           # loads .env and config.yaml
  scraper/
    __init__.py
    base.py           # BaseScraper + JobPosting dataclass
    pittcsc.py
    simplify.py
    careers.py        # target company career pages
    linkedin.py
  enrichment/
    __init__.py
    scorer.py         # Claude relevance scoring
    extractor.py      # Claude metadata extraction
  tailoring/
    __init__.py
    resume.py
    cover_letter.py
  notifications/
    __init__.py
    email.py
    digest.py
  templates/
    digest.html.j2
  data/
    master_resume.md  # user maintains this
    voice_sample.txt  # user maintains this
    targets.yaml      # target company career pages
  applications/       # generated cover letters and resumes saved here
CLAUDE.md
pyproject.toml
.env.example
config.yaml.example
README.md
```

---

## Database Schema

Five tables. **Never use an ORM — write raw SQL always.**

### `jobs`
```sql
id, company, role_title, location, url (UNIQUE), source, raw_text,
date_posted, first_seen, last_seen,
status           -- new | interested | applied | rejected | expired
relevance_score, relevance_reason,
role_type,
required_skills  -- JSON array
preferred_skills -- JSON array
deadline, sponsorship, notes
```

### `applications`
```sql
id, job_id (FK -> jobs.id), applied_date,
cover_letter_path, resume_version_path,
referral        -- bool
outcome         -- pending | interview | offer | rejected
last_updated
```

### `scraper_runs`
```sql
id, run_date, source, postings_found, new_postings,
errors          -- JSON array
duration_seconds
```

### `user_profile`
```sql
id, resume_text, skills_list (JSON), target_role_types (JSON),
voice_sample, last_updated
```

### `schema_version`
```sql
version (int), applied_at
```

---

## JobPosting Dataclass

Defined in `scraper/base.py`. Every scraper returns `List[JobPosting]`.

```python
@dataclass
class JobPosting:
    company: str
    role_title: str
    location: str
    url: str
    date_posted: Optional[date]
    source: str
    raw_text: str = ""
```

### Normalization rules (applied before DB insert)
- `company` and `role_title`: lowercase, strip punctuation, collapse whitespace — **for hashing only**; store original casing in DB
- **Dedup hash:** `sha256(normalized_company + "|" + normalized_role_title)`
- **Fuzzy dedup threshold:** rapidfuzz ratio ≥ 88 within same company

---

## Key Conventions

1. All scraper classes inherit `BaseScraper` from `scraper/base.py`. Interface: `scrape() -> List[JobPosting]` and `source_name` property.
2. **All DB operations go through `db.py`** — no raw SQL anywhere else in the codebase.
3. Secrets (API keys, email password) live only in `.env`, never hardcoded.
4. Each scraper run is logged to `scraper_runs` regardless of success or failure.
5. Errors in one scraper must not crash others — wrap each in `try/except` and log.
6. Use `rich.console.Console` for all terminal output — **never bare `print()`**.
7. All Claude API calls use `async` with the Anthropic async client.
8. Config is loaded **once at startup** via `config.py` and passed around — never re-read mid-run.
9. Type hints everywhere — no untyped function signatures.
10. Docstring on every class and every public method.
11. When a scraper fails during development, print full error + traceback via `rich`, not a bare string.
12. Never silently swallow exceptions.

---

## CLI Commands

| Command | Description |
|---------|-------------|
| `jobtracker run` | Trigger full scrape + enrich cycle |
| `jobtracker digest` | Show new postings since last session |
| `jobtracker list` | Show all postings with filters |
| `jobtracker view <id>` | Show full details for a posting |
| `jobtracker status <id>` | Update status of a posting |
| `jobtracker apply <id>` | Trigger tailoring workflow |
| `jobtracker stats` | Show pipeline funnel stats |

---

## Build Phases

| Phase | Scope |
|-------|-------|
| **1** | Scrapers (pittcsc, simplify, careers, linkedin) + normalization + dedup + DB insert |
| **2** | AI enrichment (Claude scoring + metadata extraction) |
| **3** | CLI dashboard (all commands above) |
| **4** | Daily digest email |
| **5** | Cover letter + resume tailoring |

**Build one phase at a time. Do not scaffold future phases — only create files relevant to the current task.**

---

## AI Model Usage

- **`claude-haiku-3-5`** — bulk relevance scoring (Phase 2). Fast + cheap; runs on every new posting.
- **`claude-sonnet-4-20250514`** — cover letter and resume tailoring (Phase 5). Quality matters here.
- Always use the Anthropic async client (`AsyncAnthropic`).
- Include prompt caching where applicable (long system prompts with user profile).
