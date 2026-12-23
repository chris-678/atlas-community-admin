# Jobs Engine API — for bot + marketing integration

`jobs.py` (stdlib only) fetches real listings from free public job-board
APIs, matches them to Skillzversity courses/learning paths, caches them in
`jobs_cache.json`, and formats them for Telegram/Discord. It never posts
anywhere and never invents a listing: every job shown carries its real
link, source, and posted date, with honest "no outcome is guaranteed"
copy. Posting approval stays with Chris / the marketing flow.

## Sources

| Source | Endpoint | Notes |
|---|---|---|
| Remotive | `https://remotive.com/api/remote-jobs` (+ `?search=…` ×5) | Remote roles. From this network it returns a small, older set; the 14-day filter keeps only fresh matches. |
| Arbeitnow | `https://www.arbeitnow.com/api/job-board-api?page=1..3` | High volume, EU-skewed (many German-language/on-site roles). Country-domain mirrors are deduped. |
| RemoteOK | `https://remoteok.com/api` | Remote roles; first array element is a legal notice and is skipped. |

Pipeline: fetch → normalize → score vs skill map → relevance filter →
dedupe (title+company+url, Arbeitnow hosts normalised) → recency filter
(≤ 14 days, undated dropped) → rank. Ranking favours strong skill matches,
junior/intern titles, and remote roles; senior titles rank down but are
never hidden.

## Job dict schema

```python
{
  "title": str, "company": str, "location": str,   # "Remote" / city / "See listing"
  "url": str,                                       # real posting link (always present)
  "date_posted": "YYYY-MM-DD", "source": "Remotive|Arbeitnow|RemoteOK",
  "job_type": str, "tags": [str],
  "matched_course": str | None,                     # exact knowledge.json course title
  "matched_path": str | None,                       # exact knowledge.json path name
  "matched_keywords": [str], "score": int,
}
```

Cache file `jobs_cache.json`:
`{"fetched_at": ISO-8601 UTC, "sources": {name: {ok, fetched, kept, error}}, "jobs": [...]}`.
Path overridable via `JOBS_CACHE_PATH` env or the `cache_path=` argument.

## Functions

```python
import jobs

jobs.get_top_jobs(n=5, query=None, jobs=None, cache_path=None, now=None) -> list[dict]
# Top-ranked fresh (≤14d) jobs. query="data analyst" filters to and boosts
# query-relevant roles; query=None returns strongest matches overall.
# jobs=None reads the cache.

jobs.format_jobs(jobs, platform="telegram", query=None, fetched_at=None) -> str
# Ready-to-send message for up to 5 jobs. platform="telegram" → plain text
# with raw links; "discord" → markdown with [View listing](url) links.
# Each job: title — company, location, posted date, source, "Matches your
# <path> path", one honest encouraging line, link. Footer cites fetch date.

jobs.format_digest(jobs=None, platform="telegram", n=5, fetched_at=None, cache_path=None) -> str
# Daily digest DRAFT: best job per path first (diversified across paths),
# then filled by score. Draft only — caller handles approval + posting.

jobs.handle_jobs_query(query=None, platform="telegram", cache_path=None, now=None) -> str
# Bot entry point. Cache-only (no live fetch on a member message). Returns
# formatted jobs, or an honest message when no fetch has run / nothing
# fresh matches the query.

jobs.is_jobs_intent(text) -> bool          # "any data analyst jobs?" → True;
                                           # "I want to become a data analyst" → False
jobs.extract_jobs_query(text) -> str|None  # focus phrase, e.g. "power bi"
jobs.parse_jobs_command(text) -> str|None  # "/jobs power bi" → "power bi"

jobs.fetch_all(now=None) -> (jobs, meta)   # live fetch all sources
jobs.load_cache(cache_path=None) -> dict|None
jobs.save_cache(jobs, meta, cache_path=None, now=None) -> Path
jobs.load_skill_map() -> {"paths": {...}, "courses": {...}}
```

## Marketing-agent usage

```python
import jobs

# Daily digest draft for Chris's approval (does not post):
draft = jobs.format_digest(platform="discord")          # or "telegram"

# Path-specific post draft:
top = jobs.get_top_jobs(5, query="data analyst")
post = jobs.format_jobs(top, platform="telegram", query="data analyst",
                        fetched_at=jobs.load_cache()["fetched_at"])

# Raw data for custom layouts:
for j in jobs.get_top_jobs(10):
    print(j["title"], j["company"], j["date_posted"], j["url"], j["matched_path"])
```

Guardrails for any reuse: keep the real link + source + date on every
listing, keep the no-guarantee footer, never apply on a student's behalf,
and treat output as a draft until Chris approves posting.

## CLI

```bash
python3 jobs.py --fetch                          # refresh jobs_cache.json (live)
python3 jobs.py --digest [--platform discord]    # print digest draft
python3 jobs.py --query "data analyst"           # print top matches
python3 jobs.py --self-test                      # offline mock tests (no network)
```

## Suggested VPS cron (daily fetch, 06:00 UTC)

```cron
0 6 * * * cd /path/to/community-admin/bot && /usr/bin/python3 jobs.py --fetch >> jobs-fetch.log 2>&1
5 6 * * * cd /path/to/community-admin/bot && /usr/bin/python3 jobs.py --digest > digest-draft.txt 2>&1
```

The digest file is a draft for review — nothing posts automatically.
Bot replies degrade honestly if the cache is missing or stale (they cite
the fetch date and never fill gaps with invented roles).
