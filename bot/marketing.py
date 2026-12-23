"""Skillzversity community marketing engine (Capability 3).

Draft-first marketing for the Telegram/Discord community admins: course
spotlights, social proof from real student reviews, a Monday weekly digest,
jobs-to-course upsells, catalogue-change alerts, and coupon promos.

Voice: Atlas — Career Pathfinder (Chris, 2026-12-15). Display
"Atlas • Skillzversity" (Telegram @Atlasbot — Telegram requires bot
usernames to end in "bot"; the display name, description and Atlas's
self-introduction carry no "bot" — Discord simply "Atlas").
All copy speaks as Atlas: calm, confident pathfinder — maps routes from a student's current point to their dream job; warm mentor + sharp closer, "Atlas here
from Skillzversity" style intros. Honest AI disclosure if asked directly:
"I'm Atlas, Skillzversity's AI guide — happy to help either way." Atlas never
claims to be human and never impersonates Chris or any instructor.

Honesty guardrails (Chris, 2026-12-15/16) — enforced in code:
- Sell careers/futures, taught by real instructors. Never "learn from AI
  tutors" (the in-course AI assistant is a support feature, not the teacher).
- Confident and warm, zero hype: no fake scarcity, countdowns, "hurry",
  invented discounts/deadlines/prices, or guaranteed-employment claims.
- Every price quoted must exist in knowledge.json (catalogue price or the
  course page's own list price). No "% off" math is ever computed.
- Reviews are quoted verbatim from reviews.json (fetched from the public
  course pages) with the author name exactly as shown on the site.
- Promos exist ONLY for coupons verified live in coupons.json (re-checked
  against expiry at draft time). No live coupon -> coupon_promo() is None.
- Draft-first: every draft carries "[DRAFT — awaiting Chris approval]" in
  its admin form. Nothing here posts publicly; post_public() is stubbed
  behind MARKETING_AUTO_POST (default off) and still requires an explicit
  approved=True from Chris's approval step.

Data sources (all local files next to this module):
- knowledge.json        courses, paths, study guidance (Capability 1 refresh)
- reviews.json          23 approved on-site reviews, verbatim
- coupons.json          WooCommerce coupon verification (read-only SSH)
- jobs.py / jobs_cache.json   Capability 2 jobs feed (optional, graceful)
- last_refresh_diff.json      Capability 1 catalogue diff (optional)

CLI:
  python3 marketing.py spotlight|digest|proof|promo|alerts [--platform telegram|discord]
                       [--course "Title"] [--index N] [--raw]
  python3 marketing.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_PATH", HERE / "knowledge.json"))
REVIEWS_PATH = HERE / "reviews.json"
COUPONS_PATH = HERE / "coupons.json"
JOBS_CACHE_PATH = HERE / "jobs_cache.json"
DIFF_PATH = HERE / "last_refresh_diff.json"
STATE_PATH = HERE / "marketing_state.json"

APPROVAL_HEADER = "[DRAFT — awaiting Chris approval]"
AUTO_POST_ENABLED = os.environ.get("MARKETING_AUTO_POST", "0") == "1"

# Atlas — Career Pathfinder identity (Chris, 2026-12-15).
ATLAS_NAME = "Atlas"
ATLAS_DISPLAY = "Atlas • Skillzversity"
ATLAS_TELEGRAM_HANDLE = "@Atlasbot"  # Telegram mandates the "bot" suffix on usernames only; fallbacks if taken: @AtlasSkillzBot, @AskAtlasBot, @AtlasGuidesBot
ATLAS_DISCORD_NAME = "Atlas"
ATLAS_INTRO = "Atlas here from Skillzversity"
ATLAS_SIGNOFF = "— Atlas, your Skillzversity pathfinder"
ATLAS_AI_DISCLOSURE = "I'm Atlas, Skillzversity's AI guide — happy to help either way."

PLATFORM_LIMITS = {"telegram": 4096, "discord": 2000}

# Phrases that must never appear in a member-facing draft.
BANNED_PHRASES = [
    "learn from ai tutors", "ai tutors", "guaranteed job", "guarantee you a job",
    "guaranteed employment", "job guarantee", "limited time", "limited-time",
    "hurry", "act now", "only a few spots", "spots left", "countdown",
    "offer ends", "sale ends", "last chance", "don't miss out", "do not miss out",
    "% off", "percent off", "discount code", "promo code",
]
MONEY_RE = re.compile(r"\$(\d+(?:\.\d{2})?)")


# ---------------------------------------------------------------------------
# Loading helpers
# ---------------------------------------------------------------------------

def load_knowledge() -> dict:
    with open(KNOWLEDGE_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def load_reviews() -> list:
    try:
        data = json.loads(REVIEWS_PATH.read_text(encoding="utf-8"))
        return data.get("reviews", data if isinstance(data, list) else [])
    except (OSError, ValueError):
        return []


def load_coupons() -> dict:
    try:
        return json.loads(COUPONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"coupons": []}


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError:
        pass  # rotation state must never crash drafting


def _next_index(key: str, total: int) -> int:
    """Rotating index persisted across runs (spotlights/proof cycle fairly)."""
    if total <= 0:
        return 0
    state = _load_state()
    idx = int(state.get(key, 0)) % total
    state[key] = (idx + 1) % total
    _save_state(state)
    return idx


# ---------------------------------------------------------------------------
# Draft container + formatting
# ---------------------------------------------------------------------------

@dataclass
class Draft:
    kind: str                      # spotlight | proof | digest | promo | alert | upsell
    text: str                      # clean member-facing post text
    platform: str = "telegram"
    course: str = ""
    meta: dict = field(default_factory=dict)

    def admin_text(self) -> str:
        """What Chris sees: approval header + clean text + source notes."""
        lines = [APPROVAL_HEADER, f"Kind: {self.kind} · Platform: {self.platform}"]
        if self.course:
            lines.append(f"Course: {self.course}")
        for k, v in self.meta.items():
            lines.append(f"{k}: {v}")
        lines += ["", "— — — post text below — — —", "", self.text]
        return "\n".join(lines)


def _h(text: str, platform: str) -> str:
    """Section header: Discord markdown bold, Telegram plain (no parse mode)."""
    return f"**{text}**" if platform == "discord" else text.upper()


def _fit(text: str, platform: str) -> str:
    """Character-safe length: drop trailing paragraphs, never cut mid-quote.

    Drafts are composed to fit; this is a safety net that removes whole
    trailing paragraphs (keeping the first two) until the text fits.
    """
    limit = PLATFORM_LIMITS.get(platform, 4096)
    if len(text) <= limit:
        return text
    paras = text.split("\n\n")
    while len(paras) > 2 and len("\n\n".join(paras)) > limit:
        paras.pop()
    fitted = "\n\n".join(paras)
    if len(fitted) > limit:  # last resort: hard cap at a word boundary
        fitted = fitted[: limit - 1].rsplit(" ", 1)[0]
    return fitted


def _price(course: dict) -> str:
    p = course.get("price_usd")
    return f"${p:.2f}" if p is not None else "see course page"


def _price_line(course: dict) -> str:
    line = f"Price: {_price(course)} USD"
    lp = course.get("list_price_usd")
    if lp and course.get("price_usd") is not None and lp > course["price_usd"]:
        line += f" (course page list price ${lp:.2f})"
    line += " — the site also shows NGN/CAD/EUR/GBP via the currency toggle."
    return line


def _trim(text: str, cap: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= cap:
        return text
    return text[: cap - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def _course_by_title(kb: dict, title: str) -> dict | None:
    for c in kb.get("courses", []):
        if c["title"].lower() == (title or "").strip().lower():
            return c
    return None


def _find_course(kb: dict, query: str) -> dict | None:
    """Exact title, then substring/skill match (for /spotlight <words>)."""
    hit = _course_by_title(kb, query)
    if hit:
        return hit
    q = (query or "").lower()
    # A query naming something no current course offers (e.g. a removed
    # "bootcamp") must not fuzzy-match a different course on generic
    # words like "data" — honest no-match beats a wrong spotlight (AI-1).
    vocab: set = set()
    for c in kb.get("courses", []):
        vocab |= set(re.findall(r"[a-z]{3,}", c["title"].lower()))
        vocab |= {s.lower() for s in c.get("skills", [])}
    q_words = [w for w in re.findall(r"[a-z]{4,}", q)
               if w not in ("course", "with", "from", "that", "this", "about")]
    if any(w not in vocab for w in q_words):
        return None
    best, score = None, 0
    for c in kb.get("courses", []):
        s = sum(1 for w in re.findall(r"[a-z]{3,}", c["title"].lower()) if w in q)
        s += 2 * sum(1 for sk in c.get("skills", []) if sk in q)
        # Title-phrase bonus so "Power BI DAX" picks the DAX course,
        # not the core Power BI course (mirrors admin_core scoring).
        tokens = re.findall(r"[a-z0-9]+", c["title"].lower())
        s += 3 * sum(1 for i in range(len(tokens) - 1) if f"{tokens[i]} {tokens[i + 1]}" in q)
        if s > score:
            best, score = c, s
    return best if score >= 1 else None


# ---------------------------------------------------------------------------
# Guardrail validation
# ---------------------------------------------------------------------------

def validate_draft(text: str, kb: dict, allow_promo_terms: bool = False) -> list:
    """Return guardrail violations (empty list = clean)."""
    violations = []
    low = text.lower()
    for phrase in BANNED_PHRASES:
        if allow_promo_terms and phrase in ("% off", "percent off", "discount code", "promo code"):
            continue
        if phrase in low:
            violations.append(f"banned phrase: {phrase!r}")
    allowed = set()
    for c in kb.get("courses", []) + kb.get("bundles", []):
        for key in ("price_usd", "list_price_usd"):
            if c.get(key) is not None:
                allowed.add(f"{c[key]:.2f}")
    for amount in MONEY_RE.findall(text):
        norm = f"{float(amount):.2f}"
        if norm not in allowed:
            violations.append(f"price ${amount} not in catalogue")
    return violations


# ---------------------------------------------------------------------------
# Spotlight
# ---------------------------------------------------------------------------

def spotlight(course=None, platform: str = "telegram", index=None, kb: dict | None = None) -> Draft:
    """Ready-to-post course spotlight from real catalogue facts only.

    course: title/query string, a course dict, or None to rotate.
    index: deterministic rotation override for tests (does not touch state).
    """
    kb = kb or load_knowledge()
    courses = kb.get("courses", [])
    if isinstance(course, dict):
        c = course
    elif course:
        c = _find_course(kb, str(course))
        if c is None:
            raise ValueError(f"no course matches {course!r}")
    elif index is not None:
        c = courses[index % len(courses)]
    else:
        c = courses[_next_index("spotlight_index", len(courses))]

    careers = c.get("careers", [])
    career_lead = careers[0] if careers else ""
    # Only use the "work as a …" framing when careers[0] reads like a role.
    if career_lead and len(career_lead) <= 45 and not career_lead.lower().startswith(("learners", "anyone", "people")):
        lead = f"Building toward work as a {career_lead}? This is one of the steps that gets you there"
    else:
        lead = "Building toward your next career step? This is one of the steps that gets you there"
    outcomes = [_trim(o, 140) for o in c.get("outcomes", [])[:3]]
    lines = [
        _h(f"Course spotlight: {c['title']}", platform),
        "",
        f"{ATLAS_INTRO} — your career pathfinder in this community. {lead} — "
        f"{c['lessons']} project-based lessons with {c['instructor']}, taught step by step by a real instructor.",
    ]
    if careers:
        lines += ["", f"Made for: {'; '.join(careers)}"]
    lines += [
        "",
        _h("What you'll be able to do", platform),
    ]
    lines += [f"• {o}" for o in outcomes]
    if c.get("projects"):
        lines += ["", f"Projects you'll build: {_trim(c['projects'], 220)}"]
    lines += [
        "",
        _price_line(c),
        "Lifetime access, and a verifiable certificate once you complete every lesson and "
        "pass every quiz (70% pass mark) — issued automatically, with short quizzes after "
        "lessons so the learning sticks.",
        "",
        f"Start with the free preview lesson — no commitment, just feel the pace: {c.get('url', kb['brand']['courses_url'])}",
        "",
        "Tell me the career you're aiming for and I'll map this into your path — that's my favourite part of the job.",
        ATLAS_SIGNOFF,
    ]
    text = _fit("\n".join(lines), platform)
    return Draft(
        kind="spotlight", text=text, platform=platform, course=c["title"],
        meta={"Price source": "knowledge.json catalogue (live site fetch)", "URL": c.get("url", "")},
    )


# ---------------------------------------------------------------------------
# Social proof (verbatim reviews)
# ---------------------------------------------------------------------------

def _usable_reviews() -> list:
    return [r for r in load_reviews() if r.get("marketing_usable")]


def social_proof(platform: str = "telegram", index=None, kb: dict | None = None) -> Draft | None:
    """Draft quoting one real review verbatim, with attribution + course link."""
    kb = kb or load_knowledge()
    usable = _usable_reviews()
    if not usable:
        return None
    r = usable[index % len(usable)] if index is not None else usable[_next_index("proof_index", len(usable))]
    course = _course_by_title(kb, r["course"])
    url = (course or {}).get("url") or r.get("source_url", kb["brand"]["courses_url"])
    lines = [
        _h("From a Skillzversity learner", platform),
        "",
        f"{ATLAS_INTRO}. I could talk about our courses all day — but our learners say it better:",
        "",
        f"“{r['text']}”",
        "",
        f"— {r['author_as_shown']}, on {r['course']} ({r['rating']}/5)",
        "",
        f"Read more learner reviews and try the free preview lesson: {url}",
        "",
        "Want a path like theirs? Tell me your goal and I'll point you to the right first step.",
        ATLAS_SIGNOFF,
    ]
    text = _fit("\n".join(lines), platform)
    return Draft(
        kind="proof", text=text, platform=platform, course=r["course"],
        meta={"Review source": r.get("source_url", ""), "Review date": r.get("review_date", "")},
    )


# ---------------------------------------------------------------------------
# Upsell / next-step guidance
# ---------------------------------------------------------------------------

def _next_path_step(kb: dict, course_title: str) -> tuple | None:
    """(path, next_course_dict, why) for the course after course_title."""
    for path in kb.get("learning_paths", []):
        titles = [s["course"] for s in path.get("steps", [])]
        if course_title in titles:
            i = titles.index(course_title)
            if i + 1 < len(titles):
                nxt = _course_by_title(kb, titles[i + 1])
                return path, nxt, path["steps"][i + 1].get("why", "")
            return path, None, ""
    return None


def _course_for_skill(kb: dict, skill: str) -> tuple | None:
    """(course, path_name) best matching a job-listing skill, or None."""
    s = skill.strip().lower()
    if not s:
        return None
    # Prefer the earliest path step that teaches the skill.
    for path in kb.get("learning_paths", []):
        for step in path.get("steps", []):
            c = _course_by_title(kb, step["course"])
            if c and (s in [sk.lower() for sk in c.get("skills", [])] or s in c["title"].lower()):
                return c, path["name"]
    for c in kb.get("courses", []):
        if s in [sk.lower() for sk in c.get("skills", [])] or s in c["title"].lower():
            return c, ""
    return None


def upsell(context, platform: str = "telegram", kb: dict | None = None) -> Draft | None:
    """Next-step suggestion after a course Q&A or a jobs digest.

    context forms:
      {"type": "course", "course": "<title>"}      -> next path step
      {"type": "jobs", "skills": ["Power BI"]}     -> skill-to-course tie-in
      {"type": "jobs", "jobs": [job, ...]}         -> skills read from jobs
    Returns None when there is no honest next step to suggest.
    """
    kb = kb or load_knowledge()
    if not isinstance(context, dict):
        return None
    ctype = context.get("type", "")

    if ctype == "course":
        course = _find_course(kb, str(context.get("course", "")))
        if course is None:
            return None
        found = _next_path_step(kb, course["title"])
        if not found:
            return None
        path, nxt, why = found
        if nxt is None:
            alt = path.get("alternative")
            if not alt:
                return None
            text = (
                f"Atlas's pathfinder take: that completes the {path['name']} steps. "
                f"Prefer one structured programme instead? {alt} "
                f"Details and a free preview: {kb['brand']['courses_url']}"
            )
            return Draft(kind="upsell", text=_fit(text, platform), platform=platform, course=course["title"])
        text = (
            f"Atlas's pathfinder take — natural next step on the {path['name']}: {nxt['title']} "
            f"({_price(nxt)} USD, {nxt['lessons']} lessons) — {why} "
            f"Free preview lesson here: {nxt.get('url', kb['brand']['courses_url'])}"
        )
        return Draft(kind="upsell", text=_fit(text, platform), platform=platform, course=nxt["title"])

    if ctype == "jobs":
        lines, seen = [], set()
        # Prefer Capability 2's own matching (matched_course per listing).
        for job in context.get("jobs", []):
            if not isinstance(job, dict):
                continue
            course = _course_by_title(kb, job.get("matched_course") or "")
            if course is None or course["title"] in seen:
                continue
            seen.add(course["title"])
            path_bit = f"the {job['matched_path']} covers its skills in" if job.get("matched_path") else "we cover its skills in"
            lines.append(
                f"• “{job.get('title', 'This role')}” — {path_bit} {course['title']} "
                f"({_price(course)} USD, {course['lessons']} lessons): {course.get('url', '')}"
            )
            if len(lines) >= 3:
                break
        skills = list(context.get("skills", []))
        for job in context.get("jobs", []):
            if isinstance(job, dict):
                skills += list(job.get("skills", []) or []) + list(job.get("matched_keywords", []) or [])
        for skill in skills:
            hit = _course_for_skill(kb, str(skill))
            if not hit:
                continue
            course, path_name = hit
            if course["title"] in seen:
                continue
            seen.add(course["title"])
            path_bit = f"the {path_name} covers it in" if path_name else "we cover it in"
            lines.append(
                f"• This role asks for {skill} — {path_bit} {course['title']} "
                f"({_price(course)} USD, {course['lessons']} lessons): {course.get('url', '')}"
            )
            if len(lines) >= 3:
                break
        if not lines:
            return None
        text = "Atlas's pathfinder take — skills in these listings that you can build here:\n" + "\n".join(lines)
        return Draft(kind="upsell", text=_fit(text, platform), platform=platform)

    return None


# ---------------------------------------------------------------------------
# Jobs (Capability 2 interface, graceful fallback)
# ---------------------------------------------------------------------------

def _jobs_from_cache(limit: int) -> list:
    try:
        data = json.loads(JOBS_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs", []) if isinstance(data, dict) else data
    return [j for j in jobs if isinstance(j, dict)][:limit]


def get_jobs(limit: int = 5) -> tuple:
    """(jobs, source_note). Prefers jobs.py API; falls back to the cache file."""
    try:
        import jobs as jobs_mod  # Capability 2, may not exist yet
        result = jobs_mod.get_top_jobs(limit)
        if result:
            return list(result)[:limit], "jobs.py"
    except Exception:  # noqa: BLE001 - absence/failure must degrade honestly
        pass
    cached = _jobs_from_cache(limit)
    return cached, ("jobs_cache.json" if cached else "none")


def _format_jobs(jobs: list, platform: str) -> str:
    """Compact jobs block for embedding in the weekly digest.

    Ranking/matching comes from jobs.py (Capability 2: get_top_jobs +
    matched_path/matched_course per listing); this formatter stays compact so
    the digest fits Discord's 2000-char limit without losing other sections.
    The standalone daily jobs digest uses jobs.format_digest directly.
    """
    if not jobs:
        return ("No fresh listings in the jobs cache right now — we'll share new roles here "
                "as the feed refills. Meanwhile, the skill-building continues below.")
    lines = []
    for j in jobs:
        title = j.get("title") or j.get("role") or "Role"
        company = j.get("company") or j.get("employer") or ""
        location = j.get("location") or ""
        url = j.get("url") or j.get("link") or ""
        head = f"• {title}" + (f" — {company}" if company else "") + (f" ({location})" if location else "")
        lines.append(head)
        match = j.get("matched_path") or j.get("matched_course") or ""
        detail = []
        if match:
            detail.append(f"Matches: {match}")
        if url:
            detail.append(url)
        if detail:
            lines.append("  " + " · ".join(detail))
    lines.append("Listings from public job boards — always check the posting itself before applying; "
                 "roles can close early and no outcome is guaranteed.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Weekly digest (Monday)
# ---------------------------------------------------------------------------

STUDY_TIP_KEYS = ["pacing", "quizzes", "getting_unstuck", "certificates", "how_lessons_work", "between_lesson_support"]

# Member-facing study tips, written from knowledge.json study_guidance facts
# (the raw guidance strings contain bot-internal directives, so they are
# rephrased here in learner voice — facts unchanged).
STUDY_TIPS = {
    "pacing": "Steady beats rushed: course pages suggest about 30 minutes a day. Lessons are bite-size and access is lifetime, so a small daily session compounds fast.",
    "quizzes": "Use the short quizzes after each lesson — the instant feedback explains the 'why', and that is exactly what makes the final assessment feel familiar.",
    "getting_unstuck": "Stuck on a step? Re-watch that exact segment, then ask the in-course assistant about the precise step you're on — it answers from the lesson material with worked examples. Still stuck, post the lesson name and what you tried here.",
    "certificates": "Finish the lessons and pass the final assessment to earn your verifiable Skillzversity certificate — downloadable and shareable, including on LinkedIn.",
    "how_lessons_work": "Your progress syncs across phone, tablet and laptop, and lessons can be downloaded — so a commute or a lunch break can be a study session.",
    "between_lesson_support": "Your instructor leads every lesson; between lessons, the in-course assistant answers questions in plain language and can quiz you on the spot, so you never stay blocked.",
}


def _monday_of(today: date) -> date:
    return today - timedelta(days=today.weekday())


def weekly_digest(platform: str = "telegram", index=None, kb: dict | None = None,
                  today: date | None = None, jobs_limit: int = 3) -> Draft:
    """Monday digest: learner wins + jobs corner + spotlight + study tip."""
    kb = kb or load_knowledge()
    today = today or date.today()
    monday = _monday_of(today)
    sg = kb.get("study_guidance", {})
    tip_key = STUDY_TIP_KEYS[(index or 0) % len(STUDY_TIP_KEYS)] if index is not None else \
        STUDY_TIP_KEYS[monday.toordinal() % len(STUDY_TIP_KEYS)]
    tip = STUDY_TIPS.get(tip_key, sg.get("pacing", ""))

    jobs, jobs_source = get_jobs(jobs_limit)
    spot = spotlight(platform=platform, index=index, kb=kb)
    course = _course_by_title(kb, spot.course) or {}
    usable = _usable_reviews()

    def assemble(jobs_n: int, with_tie: bool, review, blurb_cap: int) -> str:
        parts = [
            _h(f"Skillzversity Weekly — week of {monday.strftime('%B %d, %Y')}", platform),
            f"{ATLAS_INTRO} with your Monday roundup: learner wins, fresh roles, one course to explore, and a study tip.",
            "",
            _h("Learner wins", platform),
        ]
        if review is not None:
            rc = _course_by_title(kb, review["course"]) or {}
            parts.append(
                f"“{review['text']}”\n\n— {review['author_as_shown']}, on {review['course']} ({review['rating']}/5)\n\n"
                f"More reviews + free preview: {rc.get('url') or review.get('source_url', kb['brand']['courses_url'])}"
            )
        else:
            parts.append("Reviews are being refreshed — learner stories return next week.")
        shown_jobs = jobs[:jobs_n]
        parts += ["", _h("Jobs corner", platform), _format_jobs(shown_jobs, platform)]
        if with_tie and shown_jobs:
            tie = upsell({"type": "jobs", "jobs": shown_jobs}, platform=platform, kb=kb)
            if tie is not None:
                parts += ["", tie.text]
        parts += [
            "",
            _h("Course spotlight", platform),
            f"{spot.course} — {course.get('lessons', '')} lessons with {course.get('instructor', '')}, "
            f"{_price(course)} USD. {_trim(course.get('blurb', ''), blurb_cap)}",
            f"Free preview lesson: {course.get('url', kb['brand']['courses_url'])}",
            "",
            _h("Study tip", platform),
            tip,
            "",
            "What are you learning this week? Tell me your goal and I'll point you to the right next step.",
            ATLAS_SIGNOFF,
        ]
        return "\n\n".join(p for p in parts if p != "")

    review = None
    if usable:
        review = usable[index % len(usable)] if index is not None else usable[_next_index("proof_index", len(usable))]
    limit = PLATFORM_LIMITS.get(platform, 4096)
    # Fit by shrinking optional bulk first (jobs count, tie-in, blurb), then
    # by choosing the shortest substantive review — never by cutting a quote
    # or dropping the spotlight/tip sections.
    text = assemble(jobs_limit, True, review, 180)
    if len(text) > limit:
        text = assemble(min(2, jobs_limit), True, review, 140)
    if len(text) > limit:
        text = assemble(2, False, review, 120)
    if len(text) > limit and usable:
        shortest = min(usable, key=lambda r: len(r["text"]))
        text = assemble(2, False, shortest, 120)
    if len(text) > limit:
        text = assemble(1, False, shortest if usable else review, 100)
    text = _fit(text, platform)
    return Draft(
        kind="digest", text=text, platform=platform, course=spot.course,
        meta={"Jobs source": jobs_source, "Week of": monday.isoformat(), "Study tip": tip_key},
    )


# ---------------------------------------------------------------------------
# Catalogue change alerts (Capability 1 diff)
# ---------------------------------------------------------------------------

def _diff_entries(diff) -> tuple:
    """Normalize last_refresh_diff.json -> (new_courses, price_changes, removed, new_lessons).

    Real schema (refresh_knowledge.py): courses_added [{course, price_usd,
    lessons, url}], price_changes [{course, old, new}], courses_removed,
    new_lessons [{id, course, lesson}]. Older/alternate key spellings are
    also accepted so a schema tweak never silently drops an alert.
    """
    if isinstance(diff, list):
        diff = {"changes": diff}
    if not isinstance(diff, dict):
        return [], [], [], []
    new = diff.get("courses_added") or diff.get("new_courses") or diff.get("added") or diff.get("new") or []
    prices = diff.get("price_changes") or diff.get("price_changed") or []
    removed = diff.get("courses_removed") or diff.get("removed_courses") or diff.get("removed") or []
    lessons = diff.get("new_lessons") or []
    for change in diff.get("changes", []) or []:
        if not isinstance(change, dict):
            continue
        kind = str(change.get("type") or change.get("change") or "").lower()
        if "price" in kind:
            prices.append(change)
        elif "new" in kind or "add" in kind:
            new.append(change)
        elif "remov" in kind:
            removed.append(change)
    return new, prices, removed, lessons


def change_alerts(platform: str = "telegram", kb: dict | None = None, diff_path: Path | None = None) -> list:
    """Draft alerts from last_refresh_diff.json. Honest no-op ([]) if absent."""
    kb = kb or load_knowledge()
    path = diff_path or DIFF_PATH
    try:
        diff = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    new, prices, removed, new_lessons = _diff_entries(diff)
    drafts = []
    for item in new:
        title = item.get("title") or item.get("course") or item.get("name") if isinstance(item, dict) else str(item)
        course = _course_by_title(kb, title or "")
        if course:
            text = (
                f"{ATLAS_INTRO} with good news — new in the catalogue: {course['title']} — {course['lessons']} lessons with "
                f"{course['instructor']}, {_price(course)} USD. {_trim(course.get('blurb', ''), 160)} "
                f"Free preview lesson: {course.get('url', '')} Tell me your goal and I'll tell you where it fits your path. {ATLAS_SIGNOFF}"
            )
            drafts.append(Draft(kind="alert", text=_fit(text, platform), platform=platform, course=course["title"],
                                meta={"Source": "last_refresh_diff.json (new course)"}))
    for item in prices:
        if not isinstance(item, dict):
            continue
        title = item.get("title") or item.get("course") or item.get("name") or ""
        course = _course_by_title(kb, title)
        new_price = item.get("new_price", item.get("new", item.get("price_usd")))
        old_price = item.get("old_price", item.get("old"))
        if course is None or new_price is None:
            continue
        # Only announce prices that match the refreshed catalogue.
        if course.get("price_usd") is not None and abs(float(new_price) - float(course["price_usd"])) > 0.005:
            continue
        old_bit = f" (was ${float(old_price):.2f})" if old_price is not None else ""
        text = (
            f"{ATLAS_INTRO} with a price update: {course['title']} is now ${float(new_price):.2f} USD{old_bit} — "
            f"{course['lessons']} lessons, lifetime access. See it on the course page: {course.get('url', '')} {ATLAS_SIGNOFF}"
        )
        drafts.append(Draft(kind="alert", text=_fit(text, platform), platform=platform, course=course["title"],
                            meta={"Source": "last_refresh_diff.json (price change)"}))
    for item in removed:
        title = item.get("title") or item.get("course") or item.get("name") if isinstance(item, dict) else str(item)
        if not title:
            continue
        trashed = bool(item.get("trashed")) if isinstance(item, dict) else False
        if trashed:
            # A trashed course is gone, not just unlisted: its legacy
            # students may NOT keep access, so never claim lifetime
            # access for them — direct them to support instead (AI-10).
            text = (
                f"{ATLAS_INTRO} with a catalogue note: {title} is no longer offered. "
                f"If you were enrolled in it, please email support@skillzversity.com so the team can help with your access. "
                f"For alternatives matched to your goal, ask me here or browse {kb['brand']['courses_url']} {ATLAS_SIGNOFF}"
            )
        else:
            text = (
                f"{ATLAS_INTRO} with a catalogue note: {title} is no longer listed for new enrolments. Enrolled learners keep lifetime access; "
                f"for alternatives matched to your goal, ask me here or browse {kb['brand']['courses_url']} {ATLAS_SIGNOFF}"
            )
        drafts.append(Draft(kind="alert", text=_fit(text, platform), platform=platform, course=title,
                            meta={"Source": "last_refresh_diff.json (removed course)",
                                  "Trashed": str(trashed)}))
    # New lessons: group by course, but suppress baseline floods (the first
    # index build lists every lesson as "new" — that is not news). A genuine
    # lesson drop is small; new courses are already announced above.
    if 0 < len(new_lessons) <= 15:
        by_course: dict = {}
        for item in new_lessons:
            if isinstance(item, dict) and item.get("course"):
                by_course.setdefault(item["course"], []).append(item.get("lesson", ""))
        for title, lesson_names in by_course.items():
            course = _course_by_title(kb, title)
            if course is None:
                continue
            names = [n for n in lesson_names if n][:5]
            name_bit = f" New: {'; '.join(names)}." if names else ""
            text = (
                f"{ATLAS_INTRO} — fresh lessons added to {course['title']} ({course['lessons']} lessons now, "
                f"{_price(course)} USD, lifetime access).{name_bit} "
                f"Enrolled learners: they're waiting in your player. New here? Free preview: {course.get('url', '')} {ATLAS_SIGNOFF}"
            )
            drafts.append(Draft(kind="alert", text=_fit(text, platform), platform=platform, course=course["title"],
                                meta={"Source": "last_refresh_diff.json (new lessons)"}))
    return drafts


# ---------------------------------------------------------------------------
# Coupon promo (verified live coupons only)
# ---------------------------------------------------------------------------

def _coupon_is_live(coupon: dict, now_unix: float | None = None) -> bool:
    if str(coupon.get("status", "")).lower() != "live":
        return False
    expiry = coupon.get("date_expires_unix")
    if expiry:
        return float(expiry) > (now_unix if now_unix is not None else time.time())
    return True


def coupon_promo(platform: str = "telegram", kb: dict | None = None,
                 coupons_data: dict | None = None, now_unix: float | None = None) -> Draft | None:
    """Promo draft ONLY for a verified live coupon; otherwise None."""
    kb = kb or load_knowledge()
    data = coupons_data if coupons_data is not None else load_coupons()
    live = [c for c in data.get("coupons", []) if _coupon_is_live(c, now_unix)]
    if not live:
        return None
    c = live[0]
    code = c.get("code", "")
    if c.get("discount_type") == "percent" and c.get("amount_percent") is not None:
        terms = f"{c['amount_percent']}% off"
    elif c.get("amount") is not None:
        terms = f"${float(c['amount']):.2f} off"
    else:
        return None  # unverifiable terms -> no promo, ever
    expiry_bit = ""
    if c.get("date_expires_unix"):
        expiry_bit = f" It runs until {time.strftime('%B %d, %Y', time.gmtime(float(c['date_expires_unix'])))} (UTC)."
    scope = c.get("restricted_courses") or []
    scope_bit = f" Applies to: {', '.join(scope)}." if scope else ""
    lines = [
        _h("A genuine offer from Skillzversity", platform),
        "",
        f"{ATLAS_INTRO}. Use code {code} at checkout for {terms}.{scope_bit}{expiry_bit}",
        "",
        f"Browse the courses and try a free preview lesson first: {kb['brand']['courses_url']}",
        "Questions about which course fits your career goal? Ask me — mapping paths is my job.",
        ATLAS_SIGNOFF,
    ]
    text = _fit("\n".join(lines), platform)
    return Draft(
        kind="promo", text=text, platform=platform,
        meta={"Coupon": code, "Verified": data.get("verified_at", ""), "Terms": terms},
    )


# ---------------------------------------------------------------------------
# Posting stub (approval-gated; never auto-posts by default)
# ---------------------------------------------------------------------------

def post_public(draft: Draft, approved: bool = False) -> dict:
    """Stub for the future posting step.

    Returns without posting unless BOTH the MARKETING_AUTO_POST env flag is
    on AND Chris's approval step passed approved=True. Platform adapters send
    drafts to the admin chat/mod-log instead; public posting stays a human
    decision until Chris grants autonomy (see MARKETING.md).
    """
    if not AUTO_POST_ENABLED:
        return {"posted": False, "reason": "MARKETING_AUTO_POST is off (draft-first default)"}
    if not approved:
        return {"posted": False, "reason": "draft has not been approved by Chris"}
    return {"posted": False, "reason": "posting transport not wired in marketing.py; adapters post approved drafts"}


# ---------------------------------------------------------------------------
# Self-test (offline; no network, no posting)
# ---------------------------------------------------------------------------

def self_test() -> int:
    kb = load_knowledge()
    failures = []

    def check(name, ok, detail=""):
        print(f"[{name}] {'OK' if ok else 'FAIL'} {detail}")
        if not ok:
            failures.append(name)

    # 1. Spotlight: real price + real outcome, no invented discount.
    spot = spotlight(index=0, kb=kb)
    course0 = kb["courses"][0]
    check("spotlight-price", f"${course0['price_usd']:.2f}" in spot.text, f"({spot.course})")
    check("spotlight-outcome", any(o[:40] in spot.text for o in course0["outcomes"]))
    check("spotlight-url", course0["url"] in spot.text)
    check("spotlight-free-preview", "free preview" in spot.text.lower())
    v = validate_draft(spot.text, kb)
    check("spotlight-guardrails", v == [], str(v))
    check("spotlight-admin-header", APPROVAL_HEADER in spot.admin_text() and APPROVAL_HEADER not in spot.text)

    # Every course spotlight must validate clean (no invented prices/phrases).
    bad = []
    for i in range(len(kb["courses"])):
        d = spotlight(index=i, kb=kb)
        vv = validate_draft(d.text, kb)
        if vv:
            bad.append((d.course, vv))
    check("spotlight-all-courses-clean", bad == [], str(bad[:2]))

    # 2. Social proof quotes reviews.json verbatim.
    reviews = load_reviews()
    usable = _usable_reviews()
    check("reviews-loaded", len(reviews) == 23 and len(usable) >= 10, f"({len(reviews)} total, {len(usable)} usable)")
    proof = social_proof(index=0, kb=kb)
    check("proof-exists", proof is not None)
    if proof:
        r0 = usable[0]
        check("proof-verbatim-quote", r0["text"] in proof.text)
        check("proof-attribution", r0["author_as_shown"] in proof.text and r0["course"] in proof.text)
        check("proof-guardrails", validate_draft(proof.text, kb) == [])
    bad_quotes = [i for i in range(len(usable))
                  if usable[i]["text"] not in social_proof(index=i, kb=kb).text]
    check("proof-all-verbatim", bad_quotes == [], str(bad_quotes))

    # 3. Upsell: Excel -> next Data Analyst path step (MySQL).
    up = upsell({"type": "course", "course": "Data Analysis with Microsoft Excel"}, kb=kb)
    check("upsell-excel-next", up is not None and "Database Management with MySQL" in up.text,
          (up.text[:90] if up else "None"))
    up_jobs = upsell({"type": "jobs", "skills": ["Power BI"]}, kb=kb)
    check("upsell-jobs-powerbi", up_jobs is not None and "Business Intelligence with Power BI" in up_jobs.text)
    check("upsell-unknown-none", upsell({"type": "course", "course": "Underwater Basket Weaving"}, kb=kb) is None)

    # 4. Digest assembles reviews + jobs(or honest absence) + spotlight + tip.
    digest = weekly_digest(index=0, kb=kb)
    check("digest-review", any(r["text"] in digest.text for r in usable))
    check("digest-spotlight", kb["courses"][0]["title"] in digest.text and "course spotlight" in digest.text.lower())
    check("digest-tip", "Study tip" in digest.text or "STUDY TIP" in digest.text)
    jobs, _src = get_jobs(3)
    check("digest-jobs-section", "Jobs corner" in digest.text or "JOBS CORNER" in digest.text)
    if jobs:
        check("digest-jobs-real-listing", jobs[0]["title"][:30] in digest.text, f"({_src})")
    else:
        check("digest-jobs-honest-absence", "No fresh listings" in digest.text)
    check("digest-guardrails", validate_draft(digest.text, kb) == [], str(validate_draft(digest.text, kb)))
    d_discord = weekly_digest(platform="discord", index=0, kb=kb)
    check("digest-discord-length", len(d_discord.text) <= PLATFORM_LIMITS["discord"], f"({len(d_discord.text)} chars)")
    check("digest-discord-sections",
          "Course spotlight" in d_discord.text and "Study tip" in d_discord.text
          and any(r["text"] in d_discord.text for r in usable))
    check("digest-telegram-length", len(digest.text) <= PLATFORM_LIMITS["telegram"], f"({len(digest.text)} chars)")

    # 5. Coupon promo: absent with real coupons.json (WORKSHOP2.0 expired).
    promo = coupon_promo(kb=kb)
    check("promo-absent-no-live-coupon", promo is None, f"(live={load_coupons().get('live_coupon_count')})")
    fixture = {"verified_at": "test", "coupons": [{
        "code": "TESTLIVE", "status": "live", "discount_type": "percent", "amount_percent": 20,
        "date_expires_unix": time.time() + 86400 * 30, "restricted_courses": ["Data Analysis with Microsoft Excel"],
    }]}
    promo2 = coupon_promo(kb=kb, coupons_data=fixture)
    check("promo-live-fixture", promo2 is not None and "TESTLIVE" in promo2.text and "20% off" in promo2.text)
    expired_fixture = {"coupons": [dict(fixture["coupons"][0], date_expires_unix=time.time() - 60)]}
    check("promo-expired-fixture-none", coupon_promo(kb=kb, coupons_data=expired_fixture) is None)

    # 6. Change alerts: no-op without diff; alert with fixture diff.
    check("alerts-noop-without-diff", change_alerts(kb=kb, diff_path=HERE / "does-not-exist.json") == [])
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"new_courses": [{"title": "Database Management with MySQL"}],
                   "price_changes": [{"title": "Data Analysis with Microsoft Excel",
                                      "old_price": 50.0, "new_price": kb["courses"][0]["price_usd"]}]}, fh)
        fixture_path = Path(fh.name)
    alerts = change_alerts(kb=kb, diff_path=fixture_path)
    check("alerts-fixture", len(alerts) == 2 and all(validate_draft(a.text, kb) == [] for a in alerts),
          f"({len(alerts)} alerts)")
    fixture_path.unlink(missing_ok=True)

    # 7. Posting stub never posts by default.
    check("post-stub-blocked", post_public(spot, approved=True)["posted"] is False)

    # 8. Atlas identity: every draft kind speaks as Atlas; disclosure is exact.
    check("atlas-disclosure", ATLAS_AI_DISCLOSURE == "I'm Atlas, Skillzversity's AI guide — happy to help either way.")
    check("atlas-spotlight", ATLAS_INTRO in spot.text and ATLAS_SIGNOFF in spot.text)
    check("atlas-proof", proof is not None and ATLAS_INTRO in proof.text and ATLAS_SIGNOFF in proof.text)
    check("atlas-digest", ATLAS_INTRO in digest.text and ATLAS_SIGNOFF in digest.text)
    check("atlas-upsell", up is not None and "Atlas" in up.text)
    check("atlas-promo-fixture", promo2 is not None and ATLAS_INTRO in promo2.text)
    check("atlas-alerts-fixture", bool(alerts) and all("Atlas" in a.text for a in alerts))

    print("MARKETING SELF-TEST", "PASSED" if not failures else f"FAILED ({failures})")
    return 0 if not failures else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Skillzversity marketing drafts (draft-first; never posts)")
    parser.add_argument("command", nargs="?", choices=["spotlight", "digest", "proof", "promo", "alerts", "upsell"])
    parser.add_argument("--platform", choices=["telegram", "discord"], default="telegram")
    parser.add_argument("--course", default=None, help="course title/query for spotlight/upsell")
    parser.add_argument("--skills", default=None, help="comma-separated skills for upsell")
    parser.add_argument("--index", type=int, default=None, help="deterministic rotation index")
    parser.add_argument("--raw", action="store_true", help="print clean post text only (no approval header)")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return self_test()
    if not args.command:
        parser.print_help()
        return 2

    def emit(draft):
        if draft is None:
            print("No draft: nothing honest to post for this request right now "
                  "(e.g. no verified live coupon, or no next step).")
            return 0
        print(draft.text if args.raw else draft.admin_text())
        return 0

    if args.command == "spotlight":
        return emit(spotlight(course=args.course, platform=args.platform, index=args.index))
    if args.command == "digest":
        return emit(weekly_digest(platform=args.platform, index=args.index))
    if args.command == "proof":
        return emit(social_proof(platform=args.platform, index=args.index))
    if args.command == "promo":
        return emit(coupon_promo(platform=args.platform))
    if args.command == "alerts":
        alerts = change_alerts(platform=args.platform)
        if not alerts:
            print("No catalogue changes to announce (no last_refresh_diff.json, or no changes in it).")
            return 0
        for a in alerts:
            emit(a)
            print("\n---\n")
        return 0
    if args.command == "upsell":
        if args.skills:
            ctx = {"type": "jobs", "skills": [s.strip() for s in args.skills.split(",") if s.strip()]}
        else:
            ctx = {"type": "course", "course": args.course or ""}
        return emit(upsell(ctx, platform=args.platform))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
