"""Skillzversity jobs engine — real listings matched to learning paths.

Capability 2 for the community-admin bots (Chris, 2026-12-15): search public
job boards for roles that match Skillzversity courses/paths and share them
with students, with encouragement to apply. Guardrails (non-negotiable):

- NEVER invent listings. Every job shown comes from a fetched public API
  payload and carries its real link, source, and posted date.
- No guaranteed-employment claims. Copy encourages a tailored application;
  outcomes are never promised.
- Encouragement only — the bots never apply on a student's behalf.
- If no fetch has happened (or nothing fresh matches), say so honestly
  instead of filling the gap with made-up roles.

Sources (free public APIs, stdlib urllib only):
- Remotive   https://remotive.com/api/remote-jobs
- Arbeitnow  https://www.arbeitnow.com/api/job-board-api
- RemoteOK   https://remoteok.com/api

Pipeline: fetch -> normalize -> score against the Skillzversity skill map
(courses + learning paths from knowledge.json) -> dedupe
(title+company+url) -> recency filter (<= 14 days) -> rank by skill-match
score -> cache to jobs_cache.json with fetched_at. Bot replies read the
cache only (no live fetch on a member's message); a daily cron refreshes it.

Public API (also documented in JOBS_API.md for the marketing agent):

    get_top_jobs(n=5, query=None, jobs=None, cache_path=None) -> list[dict]
        Top-ranked fresh jobs. `query` (e.g. "data analyst", "power bi")
        filters/boosts by query relevance. `jobs` overrides the cache.

    format_jobs(jobs, platform="telegram", query=None, fetched_at=None) -> str
        Ready-to-send list (max 5 shown by callers). platform is
        "telegram" (plain, markdown-ish) or "discord" (markdown links).

    format_digest(jobs=None, platform="telegram", n=5, fetched_at=None,
                  cache_path=None) -> str
        Daily digest DRAFT: top jobs diversified across paths, ready to
        post after human approval. Draft only — this module never posts.

    handle_jobs_query(query=None, platform="telegram", cache_path=None) -> str
        Bot entry point for /jobs and natural-language job requests.
        Returns formatted jobs or an honest no-listings message.

    is_jobs_intent(text) -> bool
    extract_jobs_query(text) -> str | None
        Intent helpers used by admin_core routing.

    fetch_all() -> (jobs, meta)   # live fetch; meta has per-source counts
    load_cache(cache_path=None) -> dict | None
    save_cache(jobs, meta, cache_path=None) -> Path

Job dict schema:
    {title, company, location, url, date_posted (YYYY-MM-DD), source,
     job_type, tags, matched_course, matched_path, matched_keywords, score}

CLI:
    python3 jobs.py --fetch                 # live fetch -> jobs_cache.json
    python3 jobs.py --digest [--platform discord]
    python3 jobs.py --query "data analyst" [--platform telegram]
    python3 jobs.py --self-test             # offline mock tests, no network
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_PATH", HERE / "knowledge.json"))
DEFAULT_CACHE_PATH = HERE / "jobs_cache.json"

RECENCY_DAYS = 14
USER_AGENT = "SkillzversityCommunityAdmin/1.0 (+https://skillzversity.com)"
HTTP_TIMEOUT = 20

REMOTIVE_URL = "https://remotive.com/api/remote-jobs"
ARBEITNOW_URL = "https://www.arbeitnow.com/api/job-board-api"
REMOTEOK_URL = "https://remoteok.com/api"
# Targeted Remotive searches (same endpoint) so path-relevant roles surface
# even when the general feed is dominated by other categories. One daily
# fetch = 6 Remotive requests, well within polite use.
REMOTIVE_SEARCHES = ["data analyst", "business intelligence", "graphic designer",
                     "project manager", "financial analyst"]
ARBEITNOW_PAGES = 3

# ---------------------------------------------------------------------------
# Skill map: Skillzversity paths/courses -> job keywords
# ---------------------------------------------------------------------------
# Path names are the exact learning_paths names in knowledge.json.
PATH_KEYWORDS: dict[str, list[str]] = {
    "Data Analyst Path (beginner to job-ready)": [
        "data analyst", "data analysis", "analytics analyst", "reporting analyst",
        "business analyst", "excel", "sql", "power bi", "tableau", "dashboard",
        "pivot", "data cleaning", "data reporting", "pandas",
    ],
    "Business Intelligence (BI) Analyst Path": [
        "business intelligence", "bi analyst", "bi developer", "bi engineer",
        "bi consultant", "power bi consultant", "business intelligence analyst",
        "power bi", "powerbi", "tableau", "dax", "dashboard", "reporting analyst",
        "data visualization", "data visualisation", "looker", "qlik",
    ],
    "SQL & Database Path": [
        "sql", "mysql", "database", "database administrator", "dba",
        "data engineer", "etl", "postgresql", "postgres", "database developer",
    ],
    "Finance Analyst Path": [
        "financial analyst", "finance analyst", "fp&a", "financial modeling",
        "financial modelling", "financial reporting", "accounting", "finance",
        "budgeting", "forecasting", "financial planning",
    ],
    "HR / People Analytics Path": [
        "people analytics", "hr analyst", "human resources", "hr analytics",
        "people operations", "talent acquisition", "recruiting", "workforce",
        "hris", "hr manager", "hr executive",
    ],
    "Project Manager Path": [
        "project manager", "project management", "program manager",
        "programme manager", "scrum master", "agile", "pmp",
        "project coordinator", "delivery manager", "product manager",
    ],
    "Graphic Designer Path": [
        "graphic designer", "graphic design", "visual designer", "photoshop",
        "illustrator", "coreldraw", "branding", "logo designer", "brand designer",
        "creative designer",
    ],
    "Data Storytelling & Presentation Path": [
        "data storytelling", "presentation designer", "powerpoint",
        "infographic", "pitch deck", "presentation", "data visualization",
        "communications analyst", "storytelling",
    ],
}

PATH_DISPLAY: dict[str, str] = {
    "Data Analyst Path (beginner to job-ready)": "Data Analyst",
    "Business Intelligence (BI) Analyst Path": "BI Analyst",
    "SQL & Database Path": "SQL & Database",
    "Finance Analyst Path": "Finance Analyst",
    "HR / People Analytics Path": "HR/People Analytics",
    "Project Manager Path": "Project Manager",
    "Graphic Designer Path": "Graphic Designer",
    "Data Storytelling & Presentation Path": "Data Storytelling",
}

# Course title (exact, from knowledge.json) -> paths it feeds.
COURSE_TO_PATHS: dict[str, list[str]] = {
    "Data Analysis with Microsoft Excel": ["Data Analyst Path (beginner to job-ready)"],
    "Database Management with MySQL": ["SQL & Database Path", "Data Analyst Path (beginner to job-ready)"],
    "Business Intelligence with Power BI": ["Business Intelligence (BI) Analyst Path"],
    "Power BI DAX & Projects – Power BI Internship": ["Business Intelligence (BI) Analyst Path"],
    "Business Intelligence with Tableau Desktop": [
        "Business Intelligence (BI) Analyst Path", "Data Storytelling & Presentation Path"],
    "End-to-End Data Analysis Projects with Microsoft Excel": ["Data Analyst Path (beginner to job-ready)"],
    "Database Management Internship with SQL": ["SQL & Database Path"],
    "Financial Analysis & Reporting with SQL": ["Finance Analyst Path", "SQL & Database Path"],
    "Financial Analysis, Accounting & Modeling with Microsoft Excel": ["Finance Analyst Path"],
    "Human Resources Analytics with Microsoft Excel": ["HR / People Analytics Path"],
    "The Project Management Course: Beginner to PROject Manager": ["Project Manager Path"],
    "Power Point Presentation & Infographics Mastery": ["Data Storytelling & Presentation Path"],
    "Graphic Design with CorelDRAW and Adobe Photoshop": ["Graphic Designer Path"],
    "Data Analysis with Python Programming": ["Data Analyst Path (beginner to job-ready)"],
}

# Curated course keywords (merged with each course's `skills` from knowledge).
COURSE_KEYWORDS: dict[str, list[str]] = {
    "Data Analysis with Microsoft Excel": ["excel", "spreadsheet", "pivot", "power query", "vlookup", "xlookup", "data cleaning"],
    "Database Management with MySQL": ["mysql", "sql", "database", "joins"],
    "Business Intelligence with Power BI": ["power bi", "powerbi", "dax", "business intelligence"],
    "Power BI DAX & Projects – Power BI Internship": ["dax", "power bi", "data modeling", "data modelling", "time intelligence"],
    "Business Intelligence with Tableau Desktop": ["tableau", "dashboard", "data visualization"],
    "End-to-End Data Analysis Projects with Microsoft Excel": ["excel", "data analysis", "portfolio", "dashboard"],
    "Database Management Internship with SQL": ["sql", "schema", "database"],
    "Financial Analysis & Reporting with SQL": ["sql", "financial reporting", "kpi", "profit and loss", "balance sheet"],
    "Financial Analysis, Accounting & Modeling with Microsoft Excel": ["financial modeling", "financial modelling", "accounting", "forecasting", "excel"],
    "Human Resources Analytics with Microsoft Excel": ["hr analytics", "people analytics", "workforce", "attrition", "payroll"],
    "The Project Management Course: Beginner to PROject Manager": ["project management", "agile", "scrum", "gantt", "kanban"],
    "Power Point Presentation & Infographics Mastery": ["powerpoint", "presentation", "infographic", "pitch deck"],
    "Graphic Design with CorelDRAW and Adobe Photoshop": ["graphic design", "coreldraw", "photoshop", "logo", "branding"],
    "Data Analysis with Python Programming": ["pandas", "jupyter", "python for data", "data analysis with python"],
}

# Phrases members use in /jobs queries, longest first for extraction.
QUERY_PHRASES = [
    "business intelligence", "people analytics", "graphic designer", "graphic design",
    "project manager", "project management", "financial analyst", "data storytelling",
    "data analyst", "bi analyst", "power bi", "powerpoint", "tableau", "mysql",
    "excel", "dax", "sql", "finance", "hr", "design", "data",
]

ENCOURAGING_LINES = [
    "Worth applying — tailor your CV to the listing's keywords.",
    "A strong next step: mirror the listing's key skills in your CV and portfolio.",
    "Worth a shot — lead with your course projects that match this role.",
    "Consider applying — highlight the tools this listing names that you've practised.",
]

MIN_PATH_SCORE = 4   # a job must clear this on a path or a course to be kept
MIN_COURSE_SCORE = 4


def resolve_cache_path(cache_path: str | Path | None = None) -> Path:
    if cache_path is not None:
        return Path(cache_path)
    return Path(os.environ.get("JOBS_CACHE_PATH", DEFAULT_CACHE_PATH))


def load_skill_map(knowledge_path: Path | None = None) -> dict:
    """Build the skill map, merging knowledge.json skills/goal keywords.

    Falls back to the curated maps alone if knowledge.json is unreadable,
    so the engine (and its offline tests) never depends on the file.
    """
    paths = {k: list(v) for k, v in PATH_KEYWORDS.items()}
    courses = {k: list(v) for k, v in COURSE_KEYWORDS.items()}
    try:
        kb = json.loads(Path(knowledge_path or KNOWLEDGE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"paths": paths, "courses": courses}
    for p in kb.get("learning_paths", []):
        name = p.get("name", "")
        if name in paths:
            for kw in p.get("goal_keywords", []):
                if kw not in paths[name]:
                    paths[name].append(kw)
    for c in kb.get("courses", []):
        title = c.get("title", "")
        if title in courses:
            for s in c.get("skills", []):
                if s not in courses[title]:
                    courses[title].append(s)
    # Catalogue truth wins over the curated maps: a course that is no
    # longer in knowledge.json (e.g. trashed/removed) can never be
    # matched to a job again, even if a stale map entry survives (AI-1).
    kb_titles = {c.get("title", "") for c in kb.get("courses", [])}
    if kb_titles:
        courses = {k: v for k, v in courses.items() if k in kb_titles}
    return {"paths": paths, "courses": courses}


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_date(value) -> datetime | None:
    """Parse ISO strings / epoch seconds into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return parse_date(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _date_str(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d") if dt else ""


# ---------------------------------------------------------------------------
# Scoring, dedupe, recency, ranking
# ---------------------------------------------------------------------------

def _keyword_score(keywords: list[str], title_low: str, haystack: str) -> tuple[int, list[str]]:
    score, matched = 0, []
    for kw in keywords:
        k = kw.lower().strip()
        if not k:
            continue
        if k in title_low:
            score += 8 if " " in k else 6
            matched.append(k)
        elif k in haystack:
            score += 3 if " " in k else 2
            matched.append(k)
    return score, matched


def score_job(job: dict, skill_map: dict | None = None) -> dict:
    """Attach matched_course / matched_path / matched_keywords / score."""
    sm = skill_map or load_skill_map()
    title_low = (job.get("title") or "").lower()
    haystack = " ".join([
        title_low,
        (job.get("company") or "").lower(),
        " ".join(str(t).lower() for t in job.get("tags", [])),
        (job.get("_description") or "").lower(),
    ])

    best_path, best_path_score, path_kw = None, 0, []
    for name, kws in sm["paths"].items():
        s, m = _keyword_score(kws, title_low, haystack)
        if s > best_path_score:
            best_path, best_path_score, path_kw = name, s, m

    best_course, best_course_score, course_kw = None, 0, []
    for title, kws in sm["courses"].items():
        s, m = _keyword_score(kws, title_low, haystack)
        if s > best_course_score:
            best_course, best_course_score, course_kw = title, s, m

    # If a course matched strongly but every path scored weakly, credit the
    # course's path (keeping the best-scoring path when it is one of the
    # course's own) so the "Matches your X path" line stays grounded.
    if best_course and best_course_score >= MIN_COURSE_SCORE and best_path_score < MIN_PATH_SCORE:
        course_paths = COURSE_TO_PATHS.get(best_course, [])
        if course_paths:
            best_path = best_path if best_path in course_paths else course_paths[0]
            best_path_score = max(best_path_score, MIN_PATH_SCORE)

    job["matched_path"] = best_path if best_path_score >= MIN_PATH_SCORE else None
    job["matched_course"] = best_course if best_course_score >= MIN_COURSE_SCORE else None
    job["score"] = best_path_score + best_course_score
    job["matched_keywords"] = sorted(set(path_kw + course_kw))

    # Ranking adjustments (relevance is already decided above; these only
    # order results for students, most of whom are early-career and remote):
    # senior-titled roles rank down (never hidden — experienced members may
    # still want them), junior/intern roles and remote roles rank up.
    title = title_low
    for term, penalty in (("senior", 8), ("principal", 8), ("director", 8),
                          ("chief", 8), ("sr.", 8), ("head of", 6), ("lead", 6),
                          ("staff", 4)):
        if term in title:
            job["score"] -= penalty
            break
    if any(t in title for t in ("junior", "entry", "intern", "graduate",
                                "trainee", "associate", "praktikum", "werkstudent")):
        job["score"] += 6
    location_low = (job.get("location") or "").lower()
    if any(t in location_low for t in ("remote", "worldwide", "anywhere")):
        job["score"] += 4
    return job


def is_relevant(job: dict) -> bool:
    return bool(job.get("matched_path") or job.get("matched_course"))


def dedupe_jobs(jobs: list[dict]) -> list[dict]:
    """Dedupe on (title, company, url), keeping the highest-scored copy.

    Arbeitnow mirrors the same posting across country domains
    (arbeitnow.com/.nl/.fr/.ch) with identical slugs — the host is
    normalised in the key so mirrors collapse to one listing.
    """
    seen: dict[tuple, dict] = {}
    for job in jobs:
        url = re.sub(r"arbeitnow\.[a-z]{2,3}", "arbeitnow.com",
                     (job.get("url") or "").strip().lower())
        key = (
            re.sub(r"\s+", " ", (job.get("title") or "").strip().lower()),
            re.sub(r"\s+", " ", (job.get("company") or "").strip().lower()),
            url,
        )
        if key not in seen or job.get("score", 0) > seen[key].get("score", 0):
            seen[key] = job
    return list(seen.values())


def filter_recent(jobs: list[dict], days: int = RECENCY_DAYS, now: datetime | None = None) -> list[dict]:
    now = now or _now()
    cutoff = now - timedelta(days=days)
    kept = []
    for job in jobs:
        dt = parse_date(job.get("date_posted"))
        if dt is None:
            continue  # undated listings can't be proven fresh — drop them
        if cutoff <= dt <= now + timedelta(days=1):
            kept.append(job)
    return kept


def _query_score(job: dict, query: str) -> int:
    q = query.lower().strip()
    if not q:
        return 0
    title_low = (job.get("title") or "").lower()
    haystack = " ".join([
        title_low,
        (job.get("matched_path") or "").lower(),
        (job.get("matched_course") or "").lower(),
        " ".join(job.get("matched_keywords", [])),
        " ".join(str(t).lower() for t in job.get("tags", [])),
    ])
    score = 0
    if q in title_low:
        score += 20
    elif q in haystack:
        score += 10
    for token in re.findall(r"[a-z0-9]+", q):
        if len(token) >= 3 and token in haystack:
            score += 2
    # Path/course affinity: "power bi" should surface BI-path jobs first.
    for name, kws in PATH_KEYWORDS.items():
        if q in kws and job.get("matched_path") == name:
            score += 8
    return score


def rank_jobs(jobs: list[dict], query: str | None = None) -> list[dict]:
    def key(job):
        dt = parse_date(job.get("date_posted")) or datetime.min.replace(tzinfo=timezone.utc)
        return (-(_query_score(job, query) * 100 + job.get("score", 0)) if query else -job.get("score", 0),
                -dt.timestamp())
    ranked = sorted(jobs, key=key)
    if query:
        ranked = [j for j in ranked if _query_score(j, query) > 0]
    return ranked


def process_jobs(raw_jobs: list[dict], skill_map: dict | None = None,
                 now: datetime | None = None) -> list[dict]:
    """Score -> relevance filter -> dedupe -> recency filter -> rank."""
    sm = skill_map or load_skill_map()
    scored = [score_job(dict(j), sm) for j in raw_jobs]
    relevant = [j for j in scored if is_relevant(j) and j.get("url") and j.get("title")]
    deduped = dedupe_jobs(relevant)
    fresh = filter_recent(deduped, now=now)
    ranked = rank_jobs(fresh)
    for j in ranked:
        j.pop("_description", None)  # descriptions are scoring input, not stored
    return ranked


# ---------------------------------------------------------------------------
# Source fetchers + normalizers (stdlib urllib)
# ---------------------------------------------------------------------------

def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:  # noqa: S310 (fixed https URLs)
        return json.loads(resp.read().decode("utf-8", "ignore"))


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def normalize_remotive(payload: dict) -> list[dict]:
    jobs = []
    for j in (payload or {}).get("jobs", []) or []:
        dt = parse_date(j.get("publication_date"))
        jobs.append({
            "title": (j.get("title") or "").strip(),
            "company": (j.get("company_name") or "").strip(),
            "location": (j.get("candidate_required_location") or "Remote").strip(),
            "url": (j.get("url") or "").strip(),
            "date_posted": _date_str(dt),
            "source": "Remotive",
            "job_type": (j.get("job_type") or "").strip(),
            "tags": [str(t) for t in (j.get("tags") or [])] + ([j["category"]] if j.get("category") else []),
            "_description": _strip_html(j.get("description") or "")[:4000],
        })
    return jobs


def normalize_arbeitnow(payload: dict) -> list[dict]:
    jobs = []
    for j in (payload or {}).get("data", []) or []:
        dt = parse_date(j.get("created_at"))
        location = (j.get("location") or "").strip()
        if j.get("remote"):
            location = f"Remote{f' ({location})' if location else ''}"
        jobs.append({
            "title": (j.get("title") or "").strip(),
            "company": (j.get("company_name") or "").strip(),
            "location": location or "See listing",
            "url": (j.get("url") or "").strip(),
            "date_posted": _date_str(dt),
            "source": "Arbeitnow",
            "job_type": ", ".join(j.get("job_types") or []),
            "tags": [str(t) for t in (j.get("tags") or [])],
            "_description": _strip_html(j.get("description") or "")[:4000],
        })
    return jobs


def normalize_remoteok(payload) -> list[dict]:
    jobs = []
    items = payload if isinstance(payload, list) else []
    for j in items:
        if not isinstance(j, dict) or not j.get("position"):
            continue  # first element is RemoteOK's legal notice
        dt = parse_date(j.get("date") or j.get("epoch"))
        jobs.append({
            "title": (j.get("position") or "").strip(),
            "company": (j.get("company") or "").strip(),
            "location": (j.get("location") or "Remote").strip(),
            "url": (j.get("url") or j.get("apply_url") or "").strip(),
            "date_posted": _date_str(dt),
            "source": "RemoteOK",
            "job_type": "",
            "tags": [str(t) for t in (j.get("tags") or [])],
            "_description": _strip_html(j.get("description") or "")[:4000],
        })
    return jobs


def fetch_remotive() -> tuple[list[dict], dict]:
    raw: list[dict] = []
    errors = []
    urls = [REMOTIVE_URL] + [
        f"{REMOTIVE_URL}?search={urllib.parse.quote_plus(s)}" for s in REMOTIVE_SEARCHES
    ]
    for url in urls:
        try:
            raw.extend(normalize_remotive(_get_json(url)))
        except Exception as exc:  # noqa: BLE001 - one bad request must not sink the fetch
            errors.append(f"{url}: {exc}")
    meta = {"ok": bool(raw) or not errors, "fetched": len(raw),
            "error": "; ".join(errors) if errors else None}
    return raw, meta


def fetch_arbeitnow() -> tuple[list[dict], dict]:
    raw: list[dict] = []
    errors = []
    for page in range(1, ARBEITNOW_PAGES + 1):
        try:
            raw.extend(normalize_arbeitnow(_get_json(f"{ARBEITNOW_URL}?page={page}")))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"page {page}: {exc}")
            break
    meta = {"ok": bool(raw) or not errors, "fetched": len(raw),
            "error": "; ".join(errors) if errors else None}
    return raw, meta


def fetch_remoteok() -> tuple[list[dict], dict]:
    try:
        raw = normalize_remoteok(_get_json(REMOTEOK_URL))
        return raw, {"ok": True, "fetched": len(raw), "error": None}
    except Exception as exc:  # noqa: BLE001 - RemoteOK is best-effort
        return [], {"ok": False, "fetched": 0, "error": str(exc)}


def fetch_all(now: datetime | None = None) -> tuple[list[dict], dict]:
    """Live-fetch all sources. Returns (processed_jobs, per-source meta)."""
    now = now or _now()
    sm = load_skill_map()
    all_raw: list[dict] = []
    meta: dict[str, dict] = {}
    for name, fn in (("remotive", fetch_remotive), ("arbeitnow", fetch_arbeitnow),
                     ("remoteok", fetch_remoteok)):
        raw, m = fn()
        kept = process_jobs(raw, sm, now=now)
        m["kept"] = len(kept)
        meta[name] = m
        all_raw.extend(raw)
    jobs = process_jobs(all_raw, sm, now=now)  # cross-source dedupe + rank
    return jobs, meta


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------

def save_cache(jobs: list[dict], meta: dict, cache_path=None, now: datetime | None = None) -> Path:
    path = resolve_cache_path(cache_path)
    payload = {
        "fetched_at": (now or _now()).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sources": meta,
        "jobs": jobs,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def load_cache(cache_path=None) -> dict | None:
    path = resolve_cache_path(cache_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "jobs" not in data:
        return None
    return data


# ---------------------------------------------------------------------------
# Public API: get_top_jobs / formatting / digest / bot handler
# ---------------------------------------------------------------------------

def get_top_jobs(n: int = 5, query: str | None = None, jobs: list[dict] | None = None,
                 cache_path=None, now: datetime | None = None) -> list[dict]:
    """Top-ranked fresh jobs, optionally filtered/boosted by `query`."""
    if jobs is None:
        cache = load_cache(cache_path)
        jobs = (cache or {}).get("jobs", [])
    fresh = filter_recent(list(jobs), now=now)
    return rank_jobs(fresh, query=query)[:n]


def _display_path(job: dict) -> str:
    return PATH_DISPLAY.get(job.get("matched_path") or "", job.get("matched_path") or "Skillzversity")


def _fetched_note(fetched_at: str | None) -> str:
    if not fetched_at:
        return "Listings come from public job boards."
    return f"Listings fetched {fetched_at[:10]} from public job boards."


def _format_one(job: dict, idx: int, platform: str) -> str:
    title = job.get("title") or "Untitled role"
    company = job.get("company") or "Company not stated"
    location = job.get("location") or "See listing"
    date = job.get("date_posted") or "date not stated"
    source = job.get("source") or "public job board"
    url = job.get("url") or ""
    path = _display_path(job)
    line = ENCOURAGING_LINES[(idx - 1) % len(ENCOURAGING_LINES)]
    if platform == "discord":
        return (
            f"**{idx}. {title} — {company}**\n"
            f"{location} · Posted {date} · via {source}\n"
            f"Matches your {path} path\n"
            f"{line}\n"
            f"[View listing]({url})"
        )
    return (
        f"{idx}. {title} — {company}\n"
        f"{location} · Posted {date} · via {source}\n"
        f"Matches your {path} path\n"
        f"{line}\n"
        f"{url}"
    )


def format_jobs(jobs: list[dict], platform: str = "telegram", query: str | None = None,
                fetched_at: str | None = None) -> str:
    """Format up to 5 jobs as a ready-to-send message (no posting done here)."""
    platform = "discord" if platform == "discord" else "telegram"
    shown = jobs[:5]
    if not shown:
        return handle_jobs_query(query, platform)  # honest empty-state copy
    focus = f" for “{query}”" if query else ""
    if platform == "discord":
        header = f"### Fresh roles matching Skillzversity paths{focus}\nAtlas here — I matched these to your route. Worth a look; each one links to the real posting:"
    else:
        header = f"Atlas here — fresh roles matching Skillzversity paths{focus}, matched to your route. Worth a look; each one links to the real posting:"
    body = "\n\n".join(_format_one(j, i + 1, platform) for i, j in enumerate(shown))
    footer = (
        f"{_fetched_note(fetched_at)}\n"
        "Always check the posting itself before applying — roles can close early, and no outcome is guaranteed.\n"
        "A tailored application is a strong step though.\n\n"
        "Want a different focus? Try /jobs data analyst or /jobs power bi."
    )
    return f"{header}\n\n{body}\n\n{footer}"


def _diversify(jobs: list[dict], n: int) -> list[dict]:
    """Best job per path first, then fill by score — a digest across paths."""
    ranked = rank_jobs(jobs)
    picked, seen_paths = [], set()
    for j in ranked:
        p = j.get("matched_path")
        if p not in seen_paths:
            picked.append(j)
            seen_paths.add(p)
        if len(picked) == n:
            return picked
    for j in ranked:
        if j not in picked:
            picked.append(j)
        if len(picked) == n:
            break
    return picked


def format_digest(jobs: list[dict] | None = None, platform: str = "telegram", n: int = 5,
                  fetched_at: str | None = None, cache_path=None) -> str:
    """Daily digest DRAFT (top jobs across paths). Draft only — never posts."""
    platform = "discord" if platform == "discord" else "telegram"
    if jobs is None:
        cache = load_cache(cache_path)
        jobs = (cache or {}).get("jobs", [])
        fetched_at = fetched_at or (cache or {}).get("fetched_at")
    fresh = filter_recent(list(jobs))
    picked = _diversify(fresh, n)
    today = _now().strftime("%Y-%m-%d")
    if not picked:
        return (
            f"Daily jobs digest (draft) — {today}\n\n"
            "No fresh listings matched Skillzversity paths in the last 14 days, "
            "so there's nothing honest to share today. The next fetch may bring more."
        )
    if platform == "discord":
        header = f"### Daily jobs digest — {today}\nAtlas here with today's route-matched roles. Apply through the posting link:"
    else:
        header = f"Daily jobs digest — {today}\nAtlas here with today's route-matched roles. Apply through the posting link:"
    body = "\n\n".join(_format_one(j, i + 1, platform) for i, j in enumerate(picked))
    footer = (
        f"{_fetched_note(fetched_at)} Check each posting before applying — roles can close early, "
        "and no outcome is guaranteed. Tailor your CV to the listing's keywords and lead with your course projects. "
        "Reply /jobs <focus> (e.g. /jobs data analyst) for roles in your path."
    )
    return f"{header}\n\n{body}\n\n{footer}"


def handle_jobs_query(query: str | None = None, platform: str = "telegram",
                      cache_path=None, now: datetime | None = None) -> str:
    """Bot entry point: formatted jobs or an honest no-listings message."""
    platform = "discord" if platform == "discord" else "telegram"
    cache = load_cache(cache_path)
    if cache is None:
        return (
            "I don't have any job listings fetched yet — the daily fetch hasn't run, "
            "so I won't guess at roles. Check back soon. Meanwhile, tell me the career "
            "you're aiming for and I'll map your learning path."
        )
    fetched_at = cache.get("fetched_at")
    jobs = get_top_jobs(5, query=query, jobs=cache.get("jobs", []), now=now)
    if not jobs:
        when = f" (last fetched {fetched_at[:10]})" if fetched_at else ""
        if query:
            return (
                f"No fresh listings matched “{query}” in the last 14 days{when}. "
                "Try /jobs on its own for the strongest matches across paths, "
                "or /jobs data analyst, /jobs power bi, /jobs graphic design."
            )
        return (
            f"No fresh listings matched Skillzversity paths in the last 14 days{when}. "
            "The next daily fetch may bring more — check back tomorrow, and keep building "
            "your portfolio projects in the meantime."
        )
    return format_jobs(jobs, platform=platform, query=query, fetched_at=fetched_at)


# ---------------------------------------------------------------------------
# Intent helpers (used by admin_core routing)
# ---------------------------------------------------------------------------

JOBS_INTENT_RE = re.compile(
    r"(\bjobs\b|\bhiring\b|\bvacanc\w*\b|\bopenings\b|job listings|job openings|"
    r"job posts|find (me )?jobs|show me jobs|any .* jobs)",
    re.I,
)


def is_jobs_intent(text: str) -> bool:
    """True for listing requests ("any data analyst jobs?"), not career goals.

    Singular goal phrasing ("I want to get a job as an analyst") is left to
    admin_core's learning-path recommendation.
    """
    return bool(JOBS_INTENT_RE.search(text or ""))


def extract_jobs_query(text: str) -> str | None:
    """Pull a focus phrase ("data analyst", "power bi") out of a request."""
    low = (text or "").lower()
    for phrase in QUERY_PHRASES:
        if re.search(rf"\b{re.escape(phrase)}\b", low):
            return phrase
    cleaned = re.sub(
        r"\b(show|me|any|find|jobs?|hiring|vacanc\w*|openings?|listings?|please|for|the|a|an|are|there|is|got|have|you)\b",
        " ", low,
    )
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def parse_jobs_command(text: str) -> str | None:
    """Query arg from "/jobs data analyst" / "/jobs@Bot power bi" (or None)."""
    parts = (text or "").strip().split(maxsplit=1)
    if not parts or not parts[0].lower().split("@")[0] == "/jobs":
        return None
    return parts[1].strip() if len(parts) > 1 else None


# ---------------------------------------------------------------------------
# Offline self-test (mock payloads; must pass with no network)
# ---------------------------------------------------------------------------

def _mock_payloads(now: datetime):
    d = lambda days: (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")  # noqa: E731
    epoch = lambda days: int((now - timedelta(days=days)).timestamp())  # noqa: E731
    remotive = {"jobs": [
        {"id": 1, "url": "https://remotive.com/remote-jobs/data/data-analyst-101",
         "title": "Data Analyst", "company_name": "Acme Analytics", "category": "Data",
         "job_type": "full_time", "publication_date": d(1),
         "candidate_required_location": "Worldwide",
         "description": "<p>Excel, SQL and Power BI dashboards. Pivot tables, data cleaning.</p>",
         "tags": ["excel", "sql", "power bi"]},
        {"id": 2, "url": "https://remotive.com/remote-jobs/design/graphic-designer-102",
         "title": "Graphic Designer", "company_name": "Studio North", "category": "Design",
         "job_type": "full_time", "publication_date": d(2),
         "candidate_required_location": "Remote",
         "description": "<p>Photoshop branding, logos and social graphics.</p>",
         "tags": ["photoshop", "branding"]},
        {"id": 3, "url": "https://remotive.com/remote-jobs/data/old-analyst-103",
         "title": "Data Analyst", "company_name": "OldCorp", "category": "Data",
         "job_type": "full_time", "publication_date": d(20),
         "candidate_required_location": "Worldwide",
         "description": "<p>Excel and SQL.</p>", "tags": ["excel"]},
        {"id": 4, "url": "https://remotive.com/remote-jobs/data/data-analyst-101",
         "title": "Data Analyst", "company_name": "Acme Analytics", "category": "Data",
         "job_type": "full_time", "publication_date": d(1),
         "candidate_required_location": "Worldwide",
         "description": "<p>Excel, SQL and Power BI dashboards.</p>", "tags": ["excel", "sql"]},
    ]}
    arbeitnow = {"data": [
        {"slug": "pm-1", "company_name": "BuildWorks", "title": "Project Manager",
         "description": "<p>Agile delivery, Scrum, Gantt planning.</p>", "remote": True,
         "url": "https://www.arbeitnow.com/jobs/project-manager-201",
         "tags": ["agile", "scrum"], "job_types": ["full-time"], "location": "Berlin",
         "created_at": epoch(3)},
        {"slug": "chef-1", "company_name": "TastyCo", "title": "Head Chef",
         "description": "<p>Kitchen leadership and menu design.</p>", "remote": False,
         "url": "https://www.arbeitnow.com/jobs/head-chef-202",
         "tags": ["cooking"], "job_types": ["full-time"], "location": "Munich",
         "created_at": epoch(1)},
        {"slug": "fin-1", "company_name": "Ledgerly", "title": "Financial Analyst",
         "description": "<p>Financial modeling, forecasting and budgeting in Excel.</p>",
         "remote": True, "url": "https://www.arbeitnow.com/jobs/financial-analyst-203",
         "tags": ["finance", "excel"], "job_types": ["full-time"], "location": "Remote",
         "created_at": epoch(4)},
    ]}
    remoteok = [
        {"legal": "RemoteOK API terms placeholder"},
        {"id": "301", "date": d(2), "company": "InsightCo", "position": "BI Analyst",
         "location": "Remote", "tags": ["power bi", "dax", "tableau"],
         "url": "https://remoteok.com/remote-jobs/301-bi-analyst",
         "description": "Business intelligence dashboards with Power BI, DAX and Tableau."},
        {"id": "302", "date": d(5), "company": "PeopleFirst", "position": "HR Analyst",
         "location": "Remote", "tags": ["people analytics", "hr"],
         "url": "https://remoteok.com/remote-jobs/302-hr-analyst",
         "description": "People analytics: workforce dashboards, attrition and hiring metrics."},
    ]
    return remotive, arbeitnow, remoteok


def mock_jobs(now: datetime | None = None) -> list[dict]:
    """Processed mock jobs for tests/integration checks (offline)."""
    now = now or _now()
    remotive, arbeitnow, remoteok = _mock_payloads(now)
    raw = (normalize_remotive(remotive) + normalize_arbeitnow(arbeitnow)
           + normalize_remoteok(remoteok))
    return process_jobs(raw, now=now)


def self_test() -> int:
    failures = 0

    def check(name, ok, detail=""):
        nonlocal failures
        failures += 0 if ok else 1
        print(f"[{name}] {'OK' if ok else 'FAIL'} {detail}")

    now = _now()
    remotive, arbeitnow, remoteok = _mock_payloads(now)

    # Normalization: every source yields the shared schema with link+date.
    for name, jobs in (("remotive", normalize_remotive(remotive)),
                       ("arbeitnow", normalize_arbeitnow(arbeitnow)),
                       ("remoteok", normalize_remoteok(remoteok))):
        ok = bool(jobs) and all(j["title"] and j["url"].startswith("http") and j["date_posted"]
                                and j["source"] for j in jobs)
        check(f"normalize-{name}", ok, f"count={len(jobs)}")

    jobs = mock_jobs(now)
    titles = [j["title"] for j in jobs]
    check("pipeline-keeps-relevant", "Data Analyst" in titles and "BI Analyst" in titles
          and "Graphic Designer" in titles and "Project Manager" in titles
          and "Financial Analyst" in titles and "HR Analyst" in titles, f"titles={titles}")
    check("recency-drops-20d", all(j["company"] != "OldCorp" for j in jobs))
    check("relevance-drops-chef", all(j["title"] != "Head Chef" for j in jobs))
    acme = [j for j in jobs if j["company"] == "Acme Analytics"]
    check("dedupe-title-company-url", len(acme) == 1, f"acme={len(acme)}")
    check("schema-complete", all(
        j.get("url") and j.get("date_posted") and j.get("source")
        and (j.get("matched_path") or j.get("matched_course")) and j.get("score", 0) > 0
        for j in jobs))

    # Skill-map grounding.
    by_title = {j["title"]: j for j in jobs}
    check("map-graphic-designer", by_title["Graphic Designer"]["matched_path"] == "Graphic Designer Path")
    check("map-project-manager", by_title["Project Manager"]["matched_path"] == "Project Manager Path")
    check("map-bi-analyst", by_title["BI Analyst"]["matched_path"] == "Business Intelligence (BI) Analyst Path")

    # Ranking: strongest skill match first; query ranking filters correctly.
    check("ranking-top-is-strongest", jobs[0]["score"] >= jobs[-1]["score"])
    da = get_top_jobs(5, query="data analyst", jobs=jobs, now=now)
    check("query-data-analyst", bool(da) and da[0]["title"] == "Data Analyst",
          f"top={da[0]['title'] if da else None}")
    gd = get_top_jobs(5, query="graphic design", jobs=jobs, now=now)
    check("query-graphic-design", bool(gd) and gd[0]["title"] == "Graphic Designer")
    none_q = get_top_jobs(5, query="underwater basket weaving", jobs=jobs, now=now)
    check("query-no-match-empty", none_q == [])

    # Formatting: real link/date/source/path + encouragement, no guarantees.
    tg = format_jobs(jobs[:3], platform="telegram", fetched_at="2026-12-15T06:00:00Z")
    dc = format_jobs(jobs[:3], platform="discord", fetched_at="2026-12-15T06:00:00Z")
    first = jobs[0]
    check("format-telegram", first["url"] in tg and first["date_posted"] in tg
          and first["source"] in tg and "Matches your" in tg and "tailor your CV" in tg)
    check("format-discord", f"[View listing]({first['url']})" in dc and "**" in dc)
    banned = ("guaranteed job", "guaranteed employment", "you will get hired",
              "guaranteed placement", "we will apply for you")
    check("format-no-guarantees", not any(b in (tg + dc).lower() for b in banned))

    # Digest: diversified across paths, draft-ready.
    digest = format_digest(jobs=jobs, platform="telegram")
    paths_in_digest = {j["matched_path"] for j in _diversify(jobs, 5)}
    check("digest-diversified", len(paths_in_digest) >= 4 and "Daily jobs digest" in digest,
          f"paths={len(paths_in_digest)}")

    # Honest empty states.
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "nope.json"
        msg = handle_jobs_query(None, "telegram", cache_path=missing)
        check("empty-no-cache-honest", "haven't" in msg.lower() or "hasn't run" in msg.lower()
              or "don't have" in msg.lower(), msg[:80])
        cache_file = Path(tmp) / "jobs_cache.json"
        save_cache(jobs, {"remotive": {"ok": True, "fetched": 4, "kept": 3, "error": None}},
                   cache_path=cache_file, now=now)
        msg2 = handle_jobs_query("data analyst", "discord", cache_path=cache_file, now=now)
        check("handler-with-cache", "Data Analyst" in msg2 and "View listing" in msg2)
        msg3 = handle_jobs_query("underwater basket weaving", "telegram",
                                 cache_path=cache_file, now=now)
        check("empty-query-honest", "No fresh listings matched" in msg3)

    # Ranking adjustments: junior/remote outranks senior for students.
    pair = process_jobs([
        {"title": "Senior Data Analyst", "company": "BigCo", "location": "Berlin",
         "url": "https://example.com/senior-da", "date_posted": _date_str(now - timedelta(days=1)),
         "source": "Test", "job_type": "", "tags": ["excel", "sql"],
         "_description": "Excel SQL Power BI dashboards"},
        {"title": "Junior Data Analyst", "company": "SmallCo", "location": "Remote",
         "url": "https://example.com/junior-da", "date_posted": _date_str(now - timedelta(days=1)),
         "source": "Test", "job_type": "", "tags": ["excel", "sql"],
         "_description": "Excel SQL Power BI dashboards"},
    ], now=now)
    check("ranking-junior-remote-first",
          len(pair) == 2 and pair[0]["title"] == "Junior Data Analyst",
          f"order={[j['title'] for j in pair]}")

    # Arbeitnow country-domain mirrors collapse to one listing.
    mirrors = dedupe_jobs([
        {"title": "Data Analyst", "company": "Acme", "score": 10,
         "url": "https://www.arbeitnow.com/jobs/companies/acme/data-analyst-1"},
        {"title": "Data Analyst", "company": "Acme", "score": 12,
         "url": "https://www.arbeitnow.nl/jobs/companies/acme/data-analyst-1"},
        {"title": "Data Analyst", "company": "Acme", "score": 9,
         "url": "https://www.arbeitnow.com/jobs/companies/acme/data-analyst-2"},
    ])
    check("dedupe-arbeitnow-mirrors", len(mirrors) == 2, f"kept={len(mirrors)}")

    # Intent helpers.
    check("intent-jobs", is_jobs_intent("any data analyst jobs?") and is_jobs_intent("show me jobs"))
    check("intent-goal-not-jobs", not is_jobs_intent("I want to become a data analyst"))
    check("extract-query", extract_jobs_query("any data analyst jobs?") == "data analyst")
    check("parse-command", parse_jobs_command("/jobs power bi") == "power bi"
          and parse_jobs_command("/jobs@SkillzBot") is None
          and parse_jobs_command("/help") is None)

    # admin_core integration (offline, temp cache via env).
    try:
        sys.path.insert(0, str(HERE))
        import admin_core as core
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "jobs_cache.json"
            save_cache(jobs, {}, cache_path=cache_file, now=now)
            old = os.environ.get("JOBS_CACHE_PATH")
            os.environ["JOBS_CACHE_PATH"] = str(cache_file)
            try:
                mod = core.Moderation()
                d1 = core.handle_message(
                    core.Incoming("telegram", "g1", "ju1", "Ada", "/jobs data analyst"), mod)
                check("core-/jobs", d1.action == "reply" and "Data Analyst" in d1.text
                      and "remotive.com" in d1.text.lower(), d1.text[:90])
                d2 = core.handle_message(
                    core.Incoming("discord", "c1", "ju2", "Bola", "Any power bi jobs?"), mod)
                check("core-nl-jobs", d2.action == "reply" and "BI Analyst" in d2.text, d2.text[:90])
                d3 = core.handle_message(
                    core.Incoming("telegram", "g1", "ju3", "Chidi",
                                  "I want to become a data analyst"), mod)
                check("core-goal-still-path", d3.action == "reply" and "Excel" in d3.text
                      and "Matches your" not in d3.text, d3.text[:90])
            finally:
                if old is None:
                    os.environ.pop("JOBS_CACHE_PATH", None)
                else:
                    os.environ["JOBS_CACHE_PATH"] = old
    except Exception as exc:  # noqa: BLE001 - surface integration failure as a test failure
        check("core-integration", False, f"exception: {exc}")

    print("JOBS SELF-TEST", "PASSED" if failures == 0 else f"FAILED ({failures})")
    return 0 if failures == 0 else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Skillzversity jobs engine")
    parser.add_argument("--fetch", action="store_true", help="live-fetch all sources into jobs_cache.json")
    parser.add_argument("--digest", action="store_true", help="print the daily digest draft from cache")
    parser.add_argument("--query", metavar="TEXT", help="print top jobs for a focus query")
    parser.add_argument("--platform", choices=("telegram", "discord"), default="telegram")
    parser.add_argument("--self-test", action="store_true", help="offline mock tests (no network)")
    args = parser.parse_args()

    if args.self_test:
        return self_test()
    if args.fetch:
        jobs, meta = fetch_all()
        path = save_cache(jobs, meta)
        for name, m in meta.items():
            print(f"{name}: ok={m['ok']} fetched={m['fetched']} kept={m.get('kept', 0)}"
                  + (f" error={m['error']}" if m.get("error") else ""))
        print(f"cached {len(jobs)} relevant fresh jobs -> {path}")
        for j in jobs[:10]:
            print(f"- {j['title']} — {j['company']} · {j['date_posted']} · {j['source']} · "
                  f"score={j['score']} · {_display_path(j)} · {j['url']}")
        return 0
    if args.digest:
        print(format_digest(platform=args.platform))
        return 0
    if args.query is not None:
        print(handle_jobs_query(args.query or None, platform=args.platform))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
