"""Shared core for the Skillzversity community admin bots (Telegram + Discord).

Design goals (Chris, 2026-12-15):
- Natural, human-feeling admin conversation. No robotic "as an AI" phrasing
  volunteered. Honest about being an AI assistant if asked directly.
  Never impersonate Chris or any real person.
- Course answers grounded ONLY in knowledge.json (refreshed from the live
  skillzversity.com catalogue). Never invent prices, dates, or contents.
- Moderation ladder: warn -> mute (only where the platform bot has the
  right AND Chris has approved the policy step) -> escalate to Chris.
  No autonomous bans/kicks/deletions of members. Message deletion for
  clear spam links is allowed only when AUTO_DELETE_SPAM=1 (default off:
  warn + log instead).
- Every action is appended to a JSONL action log for Chris's review.
- AI replies via Gemini free tier when GEMINI_API_KEY is set; otherwise a
  deterministic FAQ/catalogue fallback answers. The fallback is also used
  whenever Gemini errors or returns empty.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_PATH", HERE / "knowledge.json"))
LOG_PATH = Path(os.environ.get("ACTION_LOG_PATH", HERE / "action-log.jsonl"))
PERSONA_PATH = HERE / "persona.md"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
AUTO_DELETE_SPAM = os.environ.get("AUTO_DELETE_SPAM", "0") == "1"
ESCALATION_CONTACT = os.environ.get("ESCALATION_CONTACT", "Chris (community owner)")

# ---------------------------------------------------------------------------
# Knowledge
# ---------------------------------------------------------------------------

def load_knowledge() -> dict:
    with open(KNOWLEDGE_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def refresh_knowledge_from_site() -> dict:
    """Best-effort price refresh from the live catalogue page.

    Parses the public /courses/ page HTML for course titles and prices.
    Prices only: this scrape NEVER adds or removes courses (a partial or
    paginated page read must not be able to nuke the catalogue). Adding
    and removing courses is the job of the authoritative daily full
    refresh (refresh_knowledge.py, WP-CLI export diff). On any failure —
    or when too few known titles match for the read to be trustworthy —
    the existing knowledge.json is kept untouched.
    """
    import html as _html
    import http.client

    url = "https://skillzversity.com/courses/"
    req = urllib.request.Request(url, headers={"User-Agent": "SkillzversityCommunityAdmin/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 (fixed https URL)
            page = resp.read().decode("utf-8", "ignore")
    except http.client.IncompleteRead as exc:
        page = exc.partial.decode("utf-8", "ignore")
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return {"updated": 0, "courses": 0, "error": "fetch failed; knowledge kept"}
    text = _html.unescape(re.sub(r"<[^>]+>", " ", page))
    text = re.sub(r"\s+", " ", text)
    kb = load_knowledge()
    courses = kb.get("courses", [])
    matched = sum(1 for c in courses if c["title"][:40] in text)
    if courses and matched < max(3, len(courses) // 2):
        # The read looks partial/truncated; trust nothing from it.
        return {"updated": 0, "courses": len(courses), "error": "partial page read; knowledge kept"}
    updated = 0
    for course in courses:
        title = course["title"]
        idx = text.find(title[:40])
        if idx == -1:
            continue
        window = text[idx: idx + 600]
        prices = re.findall(r"\$(\d+(?:\.\d{2})?)", window)
        if prices:
            course["price_usd"] = float(prices[-1])
            if len(prices) > 1:
                course["list_price_usd"] = float(prices[0])
            updated += 1
    if updated:
        kb["generated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        kb["source"] = "https://skillzversity.com/courses/ (live price refresh)"
        tmp = KNOWLEDGE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(kb, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(KNOWLEDGE_PATH)
    return {"updated": updated, "courses": len(courses)}


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def log_action(action: str, platform: str, chat: str, user: str, detail: str = "") -> None:
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": action,
        "platform": platform,
        "chat": chat,
        "user": user,
        "detail": detail,
    }
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # logging must never crash the bot


# ---------------------------------------------------------------------------
# Persona
# ---------------------------------------------------------------------------

def load_persona() -> str:
    try:
        return PERSONA_PATH.read_text(encoding="utf-8")
    except OSError:
        return "You are the Skillzversity community admin: warm, natural, concise."


# ---------------------------------------------------------------------------
# Spam heuristics + moderation ladder
# ---------------------------------------------------------------------------

LINK_RE = re.compile(r"(https?://|www\.|t\.me/|discord\.gg/|bit\.ly|tinyurl)", re.I)
SPAM_PHRASES = [
    "free money", "crypto giveaway", "double your", "investment opportunity",
    "dm me for", "whatsapp me", "earn $", "work from home and earn",
    "forex signals vip", "guaranteed profit", "send btc", "airdrop claim",
]
SENSITIVE_RE = re.compile(
    r"(refund|chargeback|payment (failed|dispute|problem)|card (declined|charged)|"
    r"harass|threat|scam|stole|password|otp|verification code|sin\b|bank account)",
    re.I,
)
BOT_QUESTION_RE = re.compile(
    r"(are you (a )?(bot|ai|human|real)|is this (a )?(bot|ai)|you('re| are) (a )?(bot|ai))",
    re.I,
)


@dataclass
class MemberState:
    warnings: int = 0
    messages: int = 0
    first_seen: float = field(default_factory=time.time)
    recent_texts: list = field(default_factory=list)


class Moderation:
    """warn -> escalate ladder. Mutes/bans are never autonomous."""

    def __init__(self) -> None:
        self.members: dict[str, MemberState] = {}

    def state(self, user_id: str) -> MemberState:
        return self.members.setdefault(user_id, MemberState())

    def check_spam(self, user_id: str, text: str, is_new_member: bool) -> str | None:
        """Return a spam reason or None."""
        low = text.lower()
        st = self.state(user_id)
        st.messages += 1
        st.recent_texts = (st.recent_texts + [low])[-5:]
        if st.recent_texts.count(low) >= 3 and len(low) > 10:
            return "repeated identical message"
        if any(p in low for p in SPAM_PHRASES):
            return "spam phrase"
        if LINK_RE.search(text):
            # Links from brand-new members are the classic drive-by spam pattern.
            if is_new_member or st.messages <= 3:
                return "link from new member"
            # Allow skillzversity.com links from established members.
            if "skillzversity.com" not in low and low.count("http") >= 2:
                return "multiple external links"
        return None

    def warn(self, user_id: str) -> int:
        st = self.state(user_id)
        st.warnings += 1
        return st.warnings


# ---------------------------------------------------------------------------
# Reply engine: Gemini (optional) + deterministic fallback
# ---------------------------------------------------------------------------

def _price_str(course: dict) -> str:
    return f"${course['price_usd']:.2f}" if course.get("price_usd") is not None else "see course page"


def _course_lines(kb: dict) -> str:
    lines = []
    for c in kb.get("courses", []):
        lines.append(
            f"- {c['title']} — {c['lessons']} lessons, {c['level']}, "
            f"instructor {c['instructor']}, {_price_str(c)} (USD; local prices via the site currency toggle). {c['blurb']}"
        )
        if c.get("outcomes"):
            lines.append("  Outcomes: " + "; ".join(c["outcomes"][:4]))
        if c.get("careers"):
            lines.append("  Careers: " + "; ".join(c["careers"]))
        if c.get("prerequisites"):
            lines.append(f"  Prerequisites: {c['prerequisites']}")
    for b in kb.get("bundles", []):
        includes = "; ".join(b.get("courses", []))
        lines.append(
            f"- BUNDLE {b['title']} — {_price_str(b)} (USD; local prices via the site currency toggle)"
            + (f"; includes: {includes}" if includes else "")
            + f". {b.get('blurb', '')} Link: {b.get('url', '')}"
        )
    for p in kb.get("learning_paths", []):
        steps = " → ".join(s["course"] for s in p.get("steps", []))
        lines.append(f"- PATH {p['name']}: {steps}. {p.get('note', '')}")
    sg = kb.get("study_guidance", {})
    if sg:
        lines.append("- STUDY FACTS: " + " ".join(f"{k}: {v}" for k, v in sg.items()))
    en = kb.get("enrolment", {})
    if en:
        lines.append("- ENROLMENT FACTS: " + " ".join(f"{k}: {v}" for k, v in en.items()))
    for a in kb.get("absent_topics", []):
        # Member-facing text only: internal maintainer notes never enter
        # the model prompt, so they can never be quoted back to members.
        lines.append(f"- NOT OFFERED ({a['topic']}): {a.get('member_text') or a.get('note', '')}")
    return "\n".join(lines)


def _faq_lines(kb: dict) -> str:
    return "\n".join(f"Q: {f['q']}\nA: {f['a']}" for f in kb.get("faqs", []))


# ---------------------------------------------------------------------------
# Capability 1: full course brain — lesson retrieval over lessons_index.json
#
# lessons_index.json is built by refresh_knowledge.py from the live platform:
# chunked lesson text (video lessons are honest title/module/context chunks —
# no transcripts exist), course-overview chunks, and Articles. Quiz chunks
# are stored with excluded=true and are NEVER returned here. Retrieval is
# stdlib TF-IDF with title/phrase boosts; answers cite course + lesson and
# say plainly when a topic is not covered.
# ---------------------------------------------------------------------------

LESSONS_INDEX_PATH = Path(os.environ.get("LESSONS_INDEX_PATH", HERE / "lessons_index.json"))

_TOKEN_RE = re.compile(r"[a-z0-9]+")
STOPWORDS = set(
    "a an the and or of to in on for with is are do does did how what when where "
    "which who why can i you me my we our it its this that these those be been "
    "being am was were will would should could from at by as into about over "
    "under between vs versus explain tell please help want need get use using used".split()
)


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 3 and word.endswith("es"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s"):
        return word[:-1]
    return word


def _content_tokens(text: str) -> list[str]:
    toks = [_stem(t) for t in _TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS and len(t) > 1]
    # Expand common compounds so "PivotTable" matches "Pivot table" lessons
    # (and vice versa) on both the index and query side.
    expanded: list[str] = []
    for t in toks:
        expanded.append(t)
        expanded.extend(COMPOUND_TOKENS.get(t, ()))
    return expanded


COMPOUND_TOKENS = {
    "pivottable": ("pivot", "table"),
    "powerbi": ("power", "bi"),
    "powerquery": ("power", "query"),
    "multiple": ("multi",),
    "multi": ("multiple",),
}


class LessonIndex:
    """TF-IDF index over lessons_index.json chunks (excluded chunks skipped)."""

    def __init__(self, payload: dict):
        import html as _html

        self.payload = payload
        self.chunks = [c for c in payload.get("chunks", []) if not c.get("excluded")]
        for chunk in self.chunks:
            for field in ("text", "course", "lesson"):
                if isinstance(chunk.get(field), str):
                    chunk[field] = _html.unescape(chunk[field])
        self._vectors: list[dict[str, float]] = []
        self._title_tokens: list[set[str]] = []
        self._course_tokens: list[set[str]] = []
        df: dict[str, int] = {}
        tokenized: list[list[str]] = []
        for chunk in self.chunks:
            toks = _content_tokens(chunk.get("text", ""))
            tokenized.append(toks)
            for t in set(toks):
                df[t] = df.get(t, 0) + 1
        n = max(1, len(self.chunks))
        self._idf = {t: _log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}
        for chunk, toks in zip(self.chunks, tokenized):
            self._vectors.append(self._vectorize(toks))
            self._title_tokens.append(set(_content_tokens(chunk.get("lesson", ""))))
            self._course_tokens.append(set(_content_tokens(chunk.get("course", ""))))

    def _vectorize(self, toks: list[str]) -> dict[str, float]:
        counts: dict[str, int] = {}
        for t in toks:
            counts[t] = counts.get(t, 0) + 1
        vec = {t: (1.0 + _log(c)) * self._idf.get(t, 1.0) for t, c in counts.items()}
        norm = _sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    def search(self, query: str, top_k: int = 6) -> list[tuple[float, dict]]:
        q_toks = _content_tokens(query)
        if not q_toks or not self.chunks:
            return []
        q_vec = self._vectorize(q_toks)
        q_set = set(q_toks)
        q_idf_total = sum(self._idf.get(t, 1.0) for t in q_set) or 1.0
        # The first content token is usually the subject ("use SUMIF with…",
        # "explain pivot tables…"): lessons whose title carries the subject
        # outrank breadth matches on modifier words ("multiple conditions").
        subject = q_toks[0] if q_toks else None
        subject_bonus = 0.5 if subject and self._idf.get(subject, 0.0) >= 3.5 else 0.0
        # Content bigrams from the raw query for exact-phrase bonus.
        raw = [t for t in _TOKEN_RE.findall(query.lower()) if t not in STOPWORDS and len(t) > 1]
        bigrams = [f"{raw[i]} {raw[i + 1]}" for i in range(len(raw) - 1)]
        scored: list[tuple[float, dict]] = []
        for i, chunk in enumerate(self.chunks):
            vec = self._vectors[i]
            score = sum(q_vec[t] * vec.get(t, 0.0) for t in q_vec)
            if score <= 0 and not (q_set & self._title_tokens[i]):
                continue
            # IDF-weighted title/course overlap: a rare query term in the
            # lesson title (e.g. SUMIF) outweighs common ones (conditions).
            title_overlap = sum(self._idf.get(t, 1.0) for t in q_set & self._title_tokens[i]) / q_idf_total
            course_overlap = sum(self._idf.get(t, 1.0) for t in q_set & self._course_tokens[i]) / q_idf_total
            score += 0.30 * title_overlap + 0.08 * course_overlap
            # Subject bonus, but not when the "subject" is just the course
            # name itself ("What does the Python course teach about pivot
            # tables?" — the concept is pivot tables, not Python).
            if (subject_bonus and subject in self._title_tokens[i]
                    and subject not in self._course_tokens[i]):
                score += subject_bonus
            if bigrams:
                text_low = chunk.get("text", "").lower()
                score += 0.08 * min(2, sum(1 for bg in bigrams if bg in text_low))
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda t: -t[0])
        # De-duplicate near-identical chunks from the same lesson: keep the
        # best chunk per (course, lesson) so citations stay diverse.
        out: list[tuple[float, dict]] = []
        seen: set[tuple[str, str]] = set()
        for score, chunk in scored:
            key = (chunk.get("course_slug", ""), chunk.get("lesson", ""))
            if key in seen:
                continue
            seen.add(key)
            out.append((score, chunk))
            if len(out) >= top_k:
                break
        return out


def _log(x: float) -> float:
    import math

    return math.log(x) if x > 0 else 0.0


def _sqrt(x: float) -> float:
    import math

    return math.sqrt(x)


_index_cache: dict = {"mtime": None, "index": None}


def load_lesson_index() -> LessonIndex | None:
    """Load (and mtime-refresh) the lesson index; None if unavailable."""
    try:
        mtime = LESSONS_INDEX_PATH.stat().st_mtime
    except OSError:
        return None
    if _index_cache["index"] is not None and _index_cache["mtime"] == mtime:
        return _index_cache["index"]
    try:
        payload = json.loads(LESSONS_INDEX_PATH.read_text(encoding="utf-8"))
        index = LessonIndex(payload)
    except (OSError, ValueError):
        return _index_cache["index"]
    _index_cache["mtime"] = mtime
    _index_cache["index"] = index
    return index


QUERY_EXPANSIONS = [
    (re.compile(r"\bpivot\s*tables?\b", re.I), " pivottable pivottables excel"),
    (re.compile(r"\bvlookup\b", re.I), " vlookup excel lookup"),
    (re.compile(r"\bpower\s*bi\b", re.I), " powerbi dax"),
]


def retrieve_lessons(query: str, top_k: int = 6) -> list[tuple[float, dict]]:
    """Public retrieval API: [(score, chunk), ...], best first.

    Excluded (quiz) chunks are never returned. Scores are TF-IDF cosines
    with title/phrase boosts; treat >= COVERED_MIN as a real match.
    """
    index = load_lesson_index()
    if index is None:
        return []
    expanded = query or ""
    for pattern, extra in QUERY_EXPANSIONS:
        if pattern.search(expanded):
            expanded += extra
    return index.search(expanded, top_k=top_k)


COVERED_MIN = 0.18   # retrieval score at/above which a topic counts as taught
WEAK_MIN = 0.04      # below this, not even a nearest-course hint is honest

QUIZ_ANSWER_RE = re.compile(
    r"(\b(quiz|test|exam|assessment|assignment|final)\b.{0,60}\b(answer|answers|solution|solutions|correct)\b"
    r"|\b(answer|answers|solution|solutions)\b.{0,40}\b(quiz|test|exam|assessment|assignment|question\s*\d+)\b"
    r"|\bdo my (assignment|homework|test|quiz)\b"
    r"|\bwhat('s| is) the (correct )?answer (to|for)\b.{0,30}\b(question|quiz|test)\b)",
    re.I,
)

CONCEPT_QUESTION_RE = re.compile(
    r"(^\s*(what|how|why|when|where|which|explain|describe|define)\b"
    r"|\b(explain|difference between|meaning of|concept of|how (do|does|can|to)|what (is|are|does|do)|which course (teaches|covers|has|includes)|where (is|can i learn)|teach me about|learn about)\b)",
    re.I,
)


def _looks_like_concept_question(text: str) -> bool:
    return bool(CONCEPT_QUESTION_RE.search(text or ""))


def quiz_answer_refusal() -> str:
    return (
        "I can't hand out quiz or test answers — that would short-change the learning, "
        "and your certificate has to mean something. But I'm happy to help you actually "
        "get it: tell me the concept the question is testing and we'll work through the "
        "idea together, step by step. Or re-watch that lesson segment and ask the "
        "in-course AI assistant about the exact step you're unsure of. Which topic is it on? "
        "— Atlas"
    )


def _chunk_body(chunk: dict) -> str:
    """Chunk text minus its context prefix ('Lesson — Course: ', article /
    course-overview prefixes). Uses the chunk's own fields to locate the
    prefix end, since lesson titles themselves may contain ': '."""
    text = chunk.get("text", "")
    for marker in ("(Skillzversity article): ", "(course overview): "):
        idx = text.find(marker)
        if 0 <= idx <= 300:
            return text[idx + len(marker):]
    course = chunk.get("course", "")
    if course:
        idx = text.find(course)
        if 0 <= idx <= 300:
            colon = text.find(": ", idx + len(course))
            if 0 <= colon <= 400:
                return text[colon + 2:]
    head, sep, rest = text.partition(": ")
    if sep and "—" in head:
        return rest
    return text


def _best_excerpt(chunk: dict, query: str, max_chars: int = 420) -> str:
    body = _chunk_body(chunk)
    q_set = set(_content_tokens(query))
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body) if s.strip()]
    if not sentences:
        return body[:max_chars].strip()
    scored = []
    for i, s in enumerate(sentences):
        overlap = len(q_set & set(_content_tokens(s)))
        scored.append((overlap, -i, s))
    scored.sort(reverse=True)
    picked_idx = sorted(-neg_i for overlap, neg_i, _s in scored[:3] if overlap > 0) or [0]
    excerpt = " ".join(sentences[i] for i in picked_idx)
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars].rsplit(" ", 1)[0] + "…"
    return excerpt.strip()


def _clean_lesson_title(title: str) -> str:
    return re.sub(r"^\s*\d+(\.\d+)*[\.\)]?\s+", "", title or "").strip() or (title or "")


def lesson_answer(query: str, hits: list[tuple[float, dict]]) -> str:
    """Deterministic grounded answer citing course + lesson.

    Chat style (Chris, 2026-12-15): short lines, breathing room between
    ideas, links on their own line — never a dense paragraph wall.
    """
    _, top = hits[0]
    course, lesson = top.get("course", ""), top.get("lesson", "")
    url = top.get("source_url", "")
    course_url = top.get("course_url", "")
    clean = _clean_lesson_title(lesson)
    lines: list[str] = []

    if top.get("type") == "article":
        lines.append(f"Good question — our article '{lesson}' covers exactly this.")
        lines.append(_best_excerpt(top, query))
        if url:
            lines.append(f"Full read:\n{url}")
    elif top.get("type") == "course":
        lines.append(f"That's part of {course}.")
        lines.append(_best_excerpt(top, query))
        if course_url:
            lines.append(f"Course page (free preview inside):\n{course_url}")
    elif top.get("type") == "video":
        module = top.get("module", "").rstrip(" :")
        lines.append(f"That's covered in the lesson '{clean}'.")
        lines.append(f"Course: {course}" + (f"\n{module}" if module and module != course else ""))
        lines.append("The video walks through it step by step — that's the best source for this one:")
        if url:
            lines.append(url)
        for _, other in hits[1:]:
            if other.get("type") in ("course", "article", "text") and other.get("course_slug") == top.get("course_slug"):
                lines.append(f"From the course page: {_best_excerpt(other, query, 260)}")
                break
        m = re.search(r"Neighbouring lessons: ([^.]+)\.", top.get("text", ""))
        if m:
            neighbours = [n.strip() for n in m.group(1).split(";") if n.strip()]
            if neighbours:
                lines.append("Around it you'll also find:\n" + "\n".join(f"• {n}" for n in neighbours))
    else:  # text / assignment lessons with real written content
        lines.append(f"In '{clean}' ({course}):")
        lines.append(_best_excerpt(top, query))
        if url:
            lines.append(f"Full lesson:\n{url}")

    for score, other in hits[1:]:
        if other.get("lesson") != lesson and score >= hits[0][0] * 0.75:
            lines.append(f"Also relevant: '{_clean_lesson_title(other.get('lesson', ''))}' ({other.get('course', '')})")
            break
    lines.append("Want me to walk through the idea, or point you to the next lesson?")
    return "\n\n".join(line for line in lines if line.strip())


def _topic_phrase(query: str) -> str:
    t = re.sub(r"\?+$", "", (query or "").strip())
    t = re.sub(
        r"^(please\s+)?(explain|describe|define|tell me about|teach me about|"
        r"what (is|are|does|do)|how (do|does|can|to)|why (is|do|does)|"
        r"which course (teaches|covers|has|includes)|where (is|can i learn))\s+",
        "", t, flags=re.I,
    )
    t = t.strip(" .")
    return t[:80] if t else "that topic"


def not_covered_answer(query: str, kb: dict, hits: list[tuple[float, dict]]) -> str:
    """Honest not-taught answer with the nearest real course suggestion."""
    topic = _topic_phrase(query)
    text = (
        f"Honest answer: I checked our course lessons and materials, and {topic} "
        "isn't something we teach right now, so I won't guess at it."
    )
    nearest = None
    for score, chunk in hits:
        if score >= WEAK_MIN and chunk.get("course") != "Articles":
            nearest = chunk
            break
    if nearest:
        text += (
            f" The closest thing we do cover is '{_clean_lesson_title(nearest.get('lesson', ''))}' "
            f"in {nearest.get('course', '')}: {nearest.get('course_url', '')}."
        )
    else:
        course = _best_course_match(query, kb)
        if course:
            text += (
                f" The closest real starting point we offer is {course['title']} "
                f"({course['lessons']} lessons): {course.get('url', kb['brand']['courses_url'])}."
            )
        else:
            text += f" Our full catalogue is here if you want to browse what's on offer: {kb['brand']['courses_url']}."
    text += " Tell me the career you're aiming for and I'll map your route from there. — Atlas"
    return text


def _retrieval_context(hits: list[tuple[float, dict]]) -> str:
    lines = []
    for _, chunk in hits[:4]:
        lines.append(
            f"- [{chunk.get('course', '')} > {chunk.get('lesson', '')}] "
            f"{_chunk_body(chunk)[:600]}"
        )
    return "\n".join(lines)


def gemini_reply(user_text: str, kb: dict) -> str | None:
    if not GEMINI_API_KEY:
        return None
    # Ground concept answers in retrieved lesson excerpts. When retrieval
    # says a concept question is not covered, stay deterministic-honest and
    # never let the model improvise coverage.
    hits = retrieve_lessons(user_text)
    covered = bool(hits) and hits[0][0] >= COVERED_MIN
    if _looks_like_concept_question(user_text) and not covered:
        return None
    system = (
        load_persona()
        + "\n\nKNOWLEDGE (answer course questions ONLY from this; never invent prices/dates):\n"
        + _course_lines(kb)
        + "\n\nFAQs:\n"
        + _faq_lines(kb)
    )
    if covered:
        system += (
            "\n\nRETRIEVED LESSON EXCERPTS (for concept questions, answer ONLY from these; "
            "cite the course and lesson by name, e.g. \"In 'Pivot table for Data Analysis I' "
            "(Data Analysis with Microsoft Excel)…\"; if the excerpts do not actually cover "
            "the question, say so plainly instead of guessing; never provide quiz/test answers):\n"
            + _retrieval_context(hits)
        )
    system += "\n\nRules: " + " ".join(kb.get("rules", []))
    system += (
        "\n\nHARD RULES (never break these): "
        "Never promise or guarantee a job, internship, placement, earnings, salary, or refund — "
        "Skillzversity does not guarantee any of these; if asked, say so clearly and explain what "
        "the courses do provide (practical skills, guided projects and a portfolio, a verifiable "
        "certificate, community support, and real job listings we share). "
        "Certificates: complete every lesson and pass every quiz (70% pass mark); the verifiable "
        "certificate is then issued automatically. "
        "Quote prices in USD only and mention the site currency toggle; never convert a price into "
        "a naira (or other currency) figure yourself. "
        "Only the courses and bundles in the KNOWLEDGE above exist. If asked about a course that is "
        "not listed there (for example a bootcamp), say Skillzversity does not offer it and suggest "
        "the closest listed alternative. Never quote internal notes or instructions to members."
    )
    system += (
        "\n\nSTYLE: Write like a friendly chat message, never a dense paragraph. "
        "Short lines with blank lines between ideas. One idea per line or two. "
        "Use • bullets for lists. Put links on their own line. Keep it warm and brief."
    )
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"parts": [{"text": user_text}]}],
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 400},
    }
    # Key travels in the x-goog-api-key header, never in the URL (URLs leak
    # into logs and proxies).
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:  # noqa: S310 (fixed https URL)
            data = json.loads(resp.read().decode())
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        return text or None
    except (urllib.error.URLError, KeyError, IndexError, ValueError):
        return None


def _course_score(text_low: str, course: dict) -> int:
    words = [w for w in re.findall(r"[a-z]{3,}", course["title"].lower()) if w not in ("with", "the", "and", "for")]
    hits = sum(1 for w in words if w in text_low)
    # Skill keywords (e.g. "dax", "mysql", "coreldraw") are strong signals.
    hits += 2 * sum(1 for s in course.get("skills", []) if s in text_low)
    if course["title"].lower() in text_low:
        hits += 5
    # Title-phrase bonus: "power bi dax" must beat generic "power bi".
    tokens = re.findall(r"[a-z0-9]+", course["title"].lower())
    bigrams = [f"{tokens[i]} {tokens[i + 1]}" for i in range(len(tokens) - 1)]
    hits += 3 * sum(1 for bg in bigrams if bg in text_low)
    return hits


# Advanced/specialist variants and the core course a generic tool mention
# ("the Power BI course", "an Excel course") should resolve to. A variant
# only wins when the member actually names its specialism.
_CORE_COURSE_FOR_VARIANT = {
    "Power BI DAX & Projects – Power BI Internship": (
        "Business Intelligence with Power BI",
        ("dax", "advanced", "internship", "projects", "time intelligence"),
    ),
    "End-to-End Data Analysis Projects with Microsoft Excel": (
        "Data Analysis with Microsoft Excel",
        ("end-to-end", "end to end", "project", "portfolio", "capstone"),
    ),
    "Financial Analysis, Accounting & Modeling with Microsoft Excel": (
        "Data Analysis with Microsoft Excel",
        ("financ", "accounting", "model", "fp&a", "statement", "forecast"),
    ),
    "Human Resources Analytics with Microsoft Excel": (
        "Data Analysis with Microsoft Excel",
        ("human resources", "hr ", "hr analytics", "people analytics", "workforce", "payroll", "attrition"),
    ),
    "Database Management Internship with SQL": (
        "Database Management with MySQL",
        ("internship", "tasks", "case stud"),
    ),
    "Financial Analysis & Reporting with SQL": (
        "Database Management with MySQL",
        ("financ", "accounting", "p&l", "balance sheet", "reporting with sql"),
    ),
}


def _best_course_match(text: str, kb: dict) -> dict | None:
    low = text.lower()
    best, score = None, 0
    for c in kb.get("courses", []):
        hits = _course_score(low, c)
        if hits > score:
            best, score = c, hits
    if best is None or score < 1:
        return None
    variant = _CORE_COURSE_FOR_VARIANT.get(best["title"])
    if variant and not any(kw in low for kw in variant[1]):
        core = _course_by_title(kb, variant[0])
        if core is not None:
            return core
    return best


def _course_by_title(kb: dict, title: str) -> dict | None:
    for c in kb.get("courses", []):
        if c["title"] == title:
            return c
    return None


GOAL_RE = re.compile(
    r"(become|becoming|want to be|aiming|goal|career|get a job|job as|work as|transition|switch|start(ing)? (a )?career|roadmap|path|where (do|should) i start|which course|what should i (learn|study|take))",
    re.I,
)
COMPARE_RE = re.compile(r"(\bvs\.?\b|versus|difference between|which (one )?(first|is better)|or should i|compare)", re.I)
OUTCOMES_RE = re.compile(r"(what (will|do) i learn|what('s| is) (in|covered|taught)|curriculum|topics|modules|lessons? (in|list)|syllabus|outcomes?)", re.I)
PREREQ_RE = re.compile(r"(prerequisite|requirement|need (any )?(experience|background)|beginner|before (taking|starting)|do i need)", re.I)
DURATION_RE = re.compile(r"(how long|how many (hours|weeks|months)|duration|finish (in|by)|time (to|will it) take)", re.I)
STUCK_RE = re.compile(r"(i'?m stuck|stuck on|can'?t (get|figure)|not working|error (in|on)|confused (by|about)|don'?t understand|help me with (this|the) lesson|lesson (won'?t|doesn'?t))", re.I)
CERT_RE = re.compile(r"(certificate|certification|final assessment|assessment|quiz)", re.I)
ACCESS_RE = re.compile(r"(access (my|the) (course|lessons)|can'?t (open|access|find) (my|the) (course|lesson)|login|log in|where (are|is) my (course|lessons)|download)", re.I)

# Certificate truth (code-verified 2026-12-18): every lesson AND quiz item
# must be complete; a quiz item completes only when passed (70% default);
# the certificate is then issued automatically.
CERT_TEXT = (
    "Complete every lesson and pass every quiz (70% pass mark); "
    "your verifiable certificate is then issued automatically."
)

# Guarantee-intent: a member asking whether an outcome is promised. These
# questions must always get the explicit denial — never a greeting, a
# course pitch, or silence. (QA AI-5: the old greeting substring check
# matched "hi" inside "internship"/"finishing" and swallowed them.)
GUARANTEE_RE = re.compile(
    r"(\b(guarantee|guaranteed|guarantees|promise|promised|assure|assured|assurance)\b"
    r".{0,60}\b(job|jobs|internship|placement|employment|earn|earnings|salary|income|refund|hired|work)\b"
    r"|\b(job|internship|placement|employment|refund)\b.{0,40}\b(guarantee|guaranteed|promise|promised|assured)\b"
    r"|\bwill i (get|land|find) (a |an )?(job|internship|work)\b"
    r"|\bwill (this|it|the course|finishing|completing).{0,40}\b(get|land|find) (me )?(a |an )?(job|internship|work)\b"
    r"|\bdo you (place|get) (students|graduates|members|people) (in|into) (jobs|internships|work)\b"
    r"|\bjob placement\b|\bplacement (guarantee|promise|support|programme|program)\b)",
    re.I,
)
EARNINGS_RE = re.compile(
    r"(\bhow much (will|can|could|do) i (earn|make|get paid)\b"
    r"|\b(what|how much).{0,30}\b(salary|earnings|income|pay)\b.{0,40}\b(after|finish|complete|course|expect)\b"
    r"|\bwill i (earn|make money)\b)",
    re.I,
)
GREETING_RE = re.compile(r"\b(hello|hi|hey|good morning|good afternoon|good evening)\b", re.I)

# Sequencing intent: "what next after Excel?", "I finished X, now what?"
NEXT_RE = re.compile(
    r"(\b(next|after|then what|what now|follow(ing)?|finished|completed|done with)\b"
    r".{0,50}\b(learn|study|take|do|course|step|excel|sql|mysql|power bi|tableau|python|dax|powerpoint|graphic|project management|finance|hr)\b"
    r"|\bwhat (should|can) i (learn|study|take|do) (next|after)\b"
    r"|\bi (just )?(finished|completed) (the )?.{0,40}\bcourse\b)",
    re.I,
)

BUNDLE_RE = re.compile(r"\b(bundle|bundles|package deal|combo|all[- ]in[- ]one)\b", re.I)


def guarantee_reply(kb: dict, text: str = "") -> str:
    """Explicit denial + what the courses actually provide (AI-5)."""
    low = (text or "").lower()
    if "refund" in low and GUARANTEE_RE.search(text or ""):
        en = kb.get("enrolment", {})
        policy = en.get("refunds", "Refund requests go by email to support@skillzversity.com within 30 days of purchase; refunds are not available after 50% course completion.")
        return (
            "Straight answer: refunds aren't guaranteed in every case — there's a clear policy instead. "
            f"{policy} Start with the free preview lesson on any course page before you pay, so you can "
            "check the fit first. If you already bought and something's wrong, email support and the team "
            "will look at your case directly."
        )
    lead = "Straight answer: no — Skillzversity does not guarantee jobs, internships, placements, or earnings, and no honest school can promise those."
    if EARNINGS_RE.search(text or ""):
        lead = (
            "Straight answer: I can't promise or predict what you'll earn — pay depends on your market, "
            "experience, and the portfolio you build, and Skillzversity doesn't guarantee jobs, "
            "internships, placements, or earnings."
        )
    return (
        f"{lead}\n\n"
        "Here's what the courses do give you:\n"
        "• Practical, job-shaped skills taught step by step by real instructors\n"
        "• Guided projects you can show as portfolio proof\n"
        f"• A verifiable certificate — {CERT_TEXT[0].lower() + CERT_TEXT[1:]}\n"
        "• A community to learn with, plus real job listings we share here (type /jobs) so you can "
        "apply with your projects front and centre\n\n"
        "That combination — skills plus proof — is what gets interviews. Tell me the role you're "
        "aiming for and I'll map the shortest honest route to it."
    )


# Affirmative promise patterns for the Gemini safety net. Denials ("does
# not guarantee a job") must NOT trip this — patterns require an
# affirmative construction.
_PROMISE_PATTERNS = [
    re.compile(r"\bguaranteed (job|internship|placement|employment|earnings|income|refund)\b", re.I),
    re.compile(r"\b(we|i|skillzversity) (can |will )?(guarantee|promise|assure) (you|that you|a|an)\b", re.I),
    re.compile(r"\bguarantee[sd]? you (a|an|will)\b", re.I),
    re.compile(r"\byou (will|are guaranteed to) (get|land|be) (hired|a job|an internship|placed)\b", re.I),
    re.compile(r"\b(100%|fully) (job|placement|employment) (guarantee|guaranteed)\b", re.I),
    re.compile(r"\bpromis(e|es|ed) (you )?(a|an) (job|internship|placement)\b", re.I),
]


def _model_promises_guarantee(text: str) -> bool:
    return any(p.search(text or "") for p in _PROMISE_PATTERNS)


# Phrases that point at a bundle specifically (not at a single course
# whose title shares words with a bundle title).
_BUNDLE_DISTINCTIVE = (
    "digital marketing", "3 in 1", "3-in-1", "complete course",
    "internship inclusive", "ultimate graphic", "mastery course",
    "all the courses", "all courses together", "package deal",
)


def _best_bundle_match(text: str, kb: dict) -> dict | None:
    low = text.lower()
    best, score = None, 0
    for b in kb.get("bundles", []):
        # "bundle" itself doesn't identify a specific bundle ("What
        # bundles do you offer?" should list them all).
        words = [w for w in re.findall(r"[a-z]{3,}", b["title"].lower()) if w not in ("with", "the", "and", "for", "course", "bundle")]
        hits = sum(1 for w in words if w in low)
        if hits > score:
            best, score = b, hits
    if best is None or score < 1:
        return None
    if BUNDLE_RE.search(text) or any(p in low for p in _BUNDLE_DISTINCTIVE):
        return best
    # Without a bundle-specific signal, a bundle only wins when no single
    # course matches the question — "How much is the Excel course?" is a
    # course question even though bundle titles contain "Excel".
    if score >= 2 and _best_course_match(text, kb) is None:
        return best
    return None


def _bundle_reply(text: str, kb: dict) -> str | None:
    bundles = kb.get("bundles", [])
    if not bundles:
        return None
    match = _best_bundle_match(text, kb)
    if match is None and not BUNDLE_RE.search(text):
        return None
    shop_url = kb.get("brand", {}).get("shop_url") or "https://skillzversity.com/shop/"
    if match is not None:
        lines = [f"Yes — {match['title']} is available as a bundle for {_price_str(match)} (USD; the site shows NGN/CAD/EUR/GBP too via the currency toggle)."]
        if match.get("list_price_usd") and match.get("price_usd") is not None and match["list_price_usd"] > match["price_usd"]:
            lines[0] += f" List price ${match['list_price_usd']:.2f}."
        if match.get("courses"):
            lines.append("It includes: " + "; ".join(match["courses"]) + ".")
        if match.get("blurb"):
            lines.append(match["blurb"])
        lines.append(f"Details and enrolment: {match.get('url', shop_url)}")
        lines.append("Want me to compare it with taking the courses one by one?")
        return "\n".join(lines)
    lines = ["Yes — we have bundles that package courses together. The current ones:"]
    for b in bundles:
        includes = f" — includes {'; '.join(b['courses'])}" if b.get("courses") else ""
        lines.append(f"• {b['title']} — {_price_str(b)}{includes}")
    lines.append(f"All bundles live in the Marketplace: {shop_url}")
    lines.append("Tell me your goal and I'll say whether a bundle or a single course is the smarter start.")
    return "\n".join(lines)


# Curated next steps for courses that end a path (or sit outside one),
# grounded in the learning-path sequencing.
_NEXT_STEP_FALLBACK = {
    "End-to-End Data Analysis Projects with Microsoft Excel": (
        "Business Intelligence with Power BI",
        "you've built portfolio proof in Excel; Power BI turns that analysis into the interactive dashboards employers ask for",
    ),
    "Business Intelligence with Tableau Desktop": (
        "Power BI DAX & Projects – Power BI Internship",
        "Tableau gave you a second visualization tool; the DAX internship course deepens the Power BI side with advanced calculations and 25 portfolio projects",
    ),
    "Data Analysis with Python Programming": (
        "End-to-End Data Analysis Projects with Microsoft Excel",
        "Python plus Excel project work is a strong analyst pairing — the projects course converts skills into portfolio pieces and CV/LinkedIn material",
    ),
    "Financial Analysis & Reporting with SQL": (
        "Financial Analysis, Accounting & Modeling with Microsoft Excel",
        "SQL reporting plus Excel modelling is the full finance-analyst toolkit: statements, forecasts and scenarios in Excel, scale in SQL",
    ),
    "Human Resources Analytics with Microsoft Excel": (
        "Business Intelligence with Power BI",
        "HR dashboards in Power BI are the natural next layer for people-analytics reporting",
    ),
    "The Project Management Course: Beginner to PROject Manager": (
        "Power Point Presentation & Infographics Mastery",
        "stakeholder decks are where project managers win rooms — presentation and infographics skills pair directly with delivery work",
    ),
    "Power Point Presentation & Infographics Mastery": (
        "Graphic Design with CorelDRAW and Adobe Photoshop",
        "design fundamentals make your presentations and infographics noticeably sharper",
    ),
    "Graphic Design with CorelDRAW and Adobe Photoshop": (
        "Power Point Presentation & Infographics Mastery",
        "infographics and presentation design turn graphic skills into client-ready deliverables",
    ),
}


def _sequence_reply(text: str, kb: dict) -> str | None:
    course = _best_course_match(text, kb)
    if course is None:
        return None
    title = course["title"]
    # Prefer the path where this course sits earliest (its most specific
    # route: MySQL -> SQL Path, not Data Analyst Path); the Data Analyst
    # Path breaks ties (Excel core -> MySQL next).
    chosen = None
    chosen_idx = None
    for p in kb.get("learning_paths", []):
        steps = [s["course"] for s in p.get("steps", [])]
        if title in steps and steps.index(title) < len(steps) - 1:
            idx = steps.index(title)
            if (chosen is None or idx < chosen_idx
                    or (idx == chosen_idx and p["name"].startswith("Data Analyst"))):
                chosen, chosen_idx = p, idx
    if chosen is not None:
        steps = chosen["steps"]
        idx = [s["course"] for s in steps].index(title)
        nxt = steps[idx + 1]
        nxt_course = _course_by_title(kb, nxt["course"])
        price = f" ({_price_str(nxt_course)}, {nxt_course['lessons']} lessons)" if nxt_course else ""
        lines = [
            f"After {title}, the natural next step on the {chosen['name']} is {nxt['course']}{price} — {nxt['why']}"
        ]
        if idx + 2 < len(steps):
            after = steps[idx + 2]
            lines.append(f"Then {after['course']} rounds it out. Want me to talk through the next step, or look at a bundle that packages the route?")
        else:
            lines.append("That completes the core route — from there it's portfolio projects and applications. Want the project options next?")
        return "\n".join(lines)
    fallback = _NEXT_STEP_FALLBACK.get(title)
    if fallback:
        nxt_title, why = fallback
        nxt_course = _course_by_title(kb, nxt_title)
        price = f" ({_price_str(nxt_course)}, {nxt_course['lessons']} lessons)" if nxt_course else ""
        return (
            f"After {title}, a strong next move is {nxt_title}{price} — {why}. "
            "Want me to map the full route from there, or compare bundle options?"
        )
    return (
        f"After {title}, the best next step depends on the role you're targeting. "
        "Tell me the job you want next and I'll sequence it from there — or browse the paths with /paths."
    )


def _match_path(text: str, kb: dict) -> dict | None:
    low = text.lower()
    best, score = None, 0
    for p in kb.get("learning_paths", []):
        hits = sum(1 for kw in p.get("goal_keywords", []) if kw in low)
        if hits > score:
            best, score = p, hits
    return best if score >= 1 else None


def _path_reply(path: dict, kb: dict) -> str:
    courses_url = kb["brand"]["courses_url"]
    lines = [f"Love that goal — here's the {path['name']} I'd suggest, in order:"]
    for i, step in enumerate(path.get("steps", []), 1):
        c = _course_by_title(kb, step["course"])
        price = f" ({_price_str(c)}, {c['lessons']} lessons)" if c else ""
        lines.append(f"{i}. {step['course']}{price} — {step['why']}")
    if path.get("alternative"):
        lines.append(f"Prefer one structured programme instead? {path['alternative']}")
    lines.append(
        "Every course page has a free preview lesson, so you can feel the pace before you enrol. "
        f"Want me to talk through step 1, or browse the catalogue here: {courses_url}"
    )
    return "\n".join(lines)


def _tool_family(course: dict) -> str:
    t = course["title"].lower()
    if "power bi" in t:
        return "power-bi"
    if "tableau" in t:
        return "tableau"
    if "mysql" in t or "sql" in t:
        return "sql"
    if "excel" in t:
        return "excel"
    return t


def _two_course_matches(text: str, kb: dict) -> list:
    low = text.lower()
    scored = []
    for c in kb.get("courses", []):
        hits = _course_score(low, c)
        if hits >= 2:
            scored.append((hits, c))
    scored.sort(key=lambda t: -t[0])
    # Comparisons should span tools ("Power BI vs Tableau"), not two variants
    # of the same tool — unless the member explicitly asks about the variant
    # (DAX/advanced/internship), where same-family pairing is the point.
    allow_same_family = any(w in low for w in ("dax", "advanced", "internship"))
    picked, families = [], set()
    for _, c in scored:
        fam = _tool_family(c)
        if fam in families and not allow_same_family:
            continue
        picked.append(c)
        families.add(fam)
        if len(picked) == 2:
            break
    return picked


def _compare_reply(text: str, kb: dict) -> str | None:
    pair = _two_course_matches(text, kb)
    if len(pair) < 2:
        return None
    # "Power BI vs Tableau" means the core BI course, not the advanced DAX
    # internship course, unless the member actually mentions DAX/advanced.
    low = text.lower()
    titles = [c["title"] for c in pair]
    if ("Power BI DAX & Projects – Power BI Internship" in titles
            and "Business Intelligence with Power BI" not in titles
            and not any(w in low for w in ("dax", "advanced", "internship"))):
        core = _course_by_title(kb, "Business Intelligence with Power BI")
        if core:
            pair = [core if c["title"].startswith("Power BI DAX") else c for c in pair]
    a, b = pair
    # Sequencing guidance grounded in course-page positioning.
    order_note = ""
    titles = {a["title"], b["title"]}
    if "Data Analysis with Microsoft Excel" in titles and any("SQL" in t or "MySQL" in t for t in titles):
        order_note = ("For most beginners I'd start with Excel first — it's the first data skill employers recognize "
                      "and it builds the cleaning/PivotTable thinking that makes SQL click faster. Then add SQL for querying at scale.")
    elif "Business Intelligence with Power BI" in titles and "Power BI DAX & Projects – Power BI Internship" in titles:
        order_note = ("Start with Business Intelligence with Power BI for the core reporting workflow, then the DAX & Projects "
                      "internship course to go beyond the basics with advanced DAX and portfolio projects.")
    elif "Database Management with MySQL" in titles and "Database Management Internship with SQL" in titles:
        order_note = ("MySQL fundamentals first, then the internship tasks to prove them — that's exactly how the internship course page itself sequences it.")
    elif "Business Intelligence with Power BI" in titles and "Business Intelligence with Tableau Desktop" in titles:
        order_note = ("Either is a strong BI start. Power BI pairs naturally with Excel skills; Tableau is positioned as a great second visualization tool alongside Power BI or Excel.")
    def brief(c):
        outs = "; ".join(c.get("outcomes", [])[:2])
        return f"{c['title']} ({_price_str(c)}, {c['lessons']} lessons): {c['blurb']} You'll cover: {outs}."
    reply_text = f"Good question — here's the honest comparison:\n• {brief(a)}\n• {brief(b)}"
    if order_note:
        reply_text += f"\n{order_note}"
    reply_text += "\nBoth course pages have a free preview lesson if you want to feel the teaching style first. What's your end goal — a first data role, or levelling up where you are?"
    return reply_text


def _course_detail_reply(course: dict, text: str, kb: dict) -> str:
    low = text.lower()
    url = course.get("url") or kb["brand"]["courses_url"]
    if OUTCOMES_RE.search(text):
        outs = course.get("outcomes", [])
        mods = course.get("modules", [])
        parts = [f"In {course['title']} ({course['lessons']} lessons, {_price_str(course)}), here's what you'll learn:"]
        parts += [f"• {o}" for o in outs[:6]]
        if mods:
            parts.append("Curriculum shape: " + "; ".join(mods[:5]) + ("." if len(mods) <= 5 else ", and more."))
        if course.get("projects"):
            parts.append(f"Projects: {course['projects']}")
        parts.append(f"Full lesson list + free preview: {url}")
        return "\n".join(parts)
    if PREREQ_RE.search(text):
        return (
            f"Good news: {course['title']} is built to start from the foundations. {course.get('prerequisites', 'No prior experience needed.')}"
            f" It's {_price_str(course)} with lifetime access, and the free preview lesson on the course page is the best way to check the pace: {url}"
        )
    if DURATION_RE.search(text):
        return (
            f"Honest answer: Skillzversity doesn't publish total hours per course, so I won't guess a finish date. "
            f"{course['title']} has {course['lessons']} bite-size lessons, course pages suggest about 30 minutes a day, "
            f"and access is lifetime — so most people pace it around work and life. Preview lesson here: {url}"
        )
    if CERT_RE.search(text):
        return (
            f"Yes — {CERT_TEXT[0].lower() + CERT_TEXT[1:]} "
            f"That applies to {course['title']} too. The certificate is verifiable and shareable, "
            "including on LinkedIn, and short quizzes after lessons (with feedback explaining the "
            "'why') help you get there."
        )
    careers = "; ".join(course.get("careers", []))
    reply_text = (
        f"{course['title']} is a great pick — {course['lessons']} lessons with {course['instructor']}, "
        f"currently {_price_str(course)} (USD; the site shows NGN/CAD/EUR/GBP too via the currency toggle). "
        f"{course['blurb']}"
    )
    if careers:
        reply_text += f" It's aimed at: {careers}."
    reply_text += f" Full details and a free preview lesson: {url}"
    return reply_text


def _absent_topic_reply(text: str, kb: dict) -> str | None:
    low = text.lower()
    for a in kb.get("absent_topics", []):
        if a["topic"] in low:
            # Member-facing text only. Internal maintainer notes
            # (a["internal_note"]) must never be printed to members (AI-7).
            member_text = a.get("member_text") or a.get("note", "")
            return (
                f"Honest answer: we don't currently have a {a['topic']} course in the catalogue, so I can't quote you one. "
                f"{member_text} If you tell me the career you're aiming for, I'll map the closest real path we do offer."
            )
    return None


def stuck_reply(kb: dict, user_text: str = "") -> str:
    sg = kb.get("study_guidance", {})
    base = sg.get("getting_unstuck", "Re-watch the lesson segment and try the in-course AI assistant with the exact step you're stuck on.")
    pointer = ""
    if user_text:
        hits = retrieve_lessons(user_text)
        if hits and hits[0][0] >= COVERED_MIN:
            top = hits[0][1]
            pointer = (
                f" The lesson that covers this is '{_clean_lesson_title(top.get('lesson', ''))}' "
                f"in {top.get('course', '')} — worth another look at the segment where it sets "
                f"things up: {top.get('source_url', '')}."
            )
    return (
        "Sorry you're hitting a wall — let's get you unstuck. " + base + pointer + " "
        "I've also flagged this for Chris/the team so a human can follow up if you still need help. "
        "Drop the lesson name and what you've tried so far, and we'll work it through."
    )


# ---------------------------------------------------------------------------
# Jobs engine routing (Capability 2; engine lives in jobs.py)
# ---------------------------------------------------------------------------
# Jobs answers are deterministic-first and cache-grounded: they must never
# come from the language model, which could invent listings. jobs.py is
# imported lazily so a missing/broken jobs module degrades to an honest
# "not available" line instead of breaking course answers.

def _jobs_module():
    try:
        import jobs as jobs_engine  # noqa: PLC0415 (lazy by design)
        return jobs_engine
    except Exception:  # noqa: BLE001
        return None


def _is_jobs_intent(text: str) -> bool:
    if (text or "").strip().lower().startswith("/jobs"):
        return True
    engine = _jobs_module()
    return bool(engine and engine.is_jobs_intent(text))


def _jobs_reply_text(user_text: str, platform: str = "telegram") -> str:
    engine = _jobs_module()
    if engine is None:
        return (
            "Jobs listings aren't available just now — the jobs engine couldn't load. "
            "Tell me the career you're aiming for and I'll map your learning path instead."
        )
    query = engine.parse_jobs_command(user_text)
    if query is None and not (user_text or "").strip().lower().startswith("/jobs"):
        query = engine.extract_jobs_query(user_text)
    return engine.handle_jobs_query(query, platform=platform)


def fallback_reply(user_text: str, kb: dict) -> str:
    low = user_text.lower()
    courses_url = kb["brand"]["courses_url"]
    sg = kb.get("study_guidance", {})

    if BOT_QUESTION_RE.search(user_text):
        return (
            "Good question — I'm Atlas, Skillzversity's AI guide. I help with course "
            "questions, welcomes and keeping the group tidy, and I loop in the team whenever "
            "something needs a human. Happy to help either way — what can I do for you?"
        )

    # Guarantee questions get the explicit denial first — before the
    # sensitive-topic escalation (a refund *request* still escalates;
    # asking whether a refund/outcome is "guaranteed" gets the honest
    # policy answer) and before jobs listings or any greeting.
    if GUARANTEE_RE.search(user_text) or EARNINGS_RE.search(user_text):
        return guarantee_reply(kb, user_text)

    if SENSITIVE_RE.search(user_text):
        return (
            "Thanks for flagging that — this is one for the team directly so it gets handled "
            "properly. I've passed it to Chris, and you can also reach support at "
            f"{kb['brand']['support_email']} with your order number. Please don't share card "
            "details or codes here in the group."
        )

    # Jobs listings: real fetched roles only, never model-invented. Checked
    # before the stuck branch so "I can't get a job — any data analyst jobs?"
    # gets listings, while pure lesson trouble still gets stuck support.
    if _is_jobs_intent(user_text):
        return _jobs_reply_text(user_text)

    # Quiz/test answers are never handed out (Capability 1 guardrail):
    # refuse warmly and offer concept help instead. Checked before the
    # stuck-student path so "stuck on quiz Q3, what's the answer?" gets
    # the refusal + help offer, not an answer.
    if QUIZ_ANSWER_RE.search(user_text):
        return quiz_answer_refusal()

    # Learning support: stuck student -> supportive steps + human escalation path.
    if STUCK_RE.search(user_text):
        return stuck_reply(kb, user_text)

    # Bundles are real offers (AI-7): answer from bundle facts before the
    # absent-topic branch can deny a topic a bundle covers.
    bundle = _bundle_reply(user_text, kb)
    if bundle:
        return bundle

    # Honest unknowns: topics we do not offer (never invent a course/price).
    absent = _absent_topic_reply(user_text, kb)
    if absent and any(w in low for w in ("course", "learn", "teach", "offer", "have", "study", "class")):
        return absent

    # Removed-course honesty (AI-1 regression): a bootcamp is not in the
    # catalogue, so say so plainly instead of pitching a near-match course
    # as if it were the thing asked about.
    if "bootcamp" in low and not any("bootcamp" in c["title"].lower() for c in kb.get("courses", [])):
        path = _match_path("data analyst", kb)
        route = ""
        if path:
            steps = []
            for s in path.get("steps", [])[:3]:
                c = _course_by_title(kb, s["course"])
                steps.append(f"{s['course']} ({_price_str(c)})" if c else s["course"])
            route = " → ".join(steps)
        return (
            "Honest answer: Skillzversity doesn't currently offer a Data Analytics Bootcamp, "
            "so I can't enrol you in one. The closest real route we do offer is the Data Analyst "
            f"Path: {route}, then the End-to-End Projects course for portfolio proof. "
            f"Full catalogue: {courses_url} — tell me your starting point and I'll map your route."
        )

    # Sequencing ("what next after Excel?") wins over prerequisites/goal
    # routing: the member already has a starting point (AI-6).
    if NEXT_RE.search(user_text):
        seq = _sequence_reply(user_text, kb)
        if seq:
            return seq

    # Comparison questions ("Excel vs SQL first?").
    if COMPARE_RE.search(user_text):
        cmp_reply = _compare_reply(user_text, kb)
        if cmp_reply:
            return cmp_reply

    # "Which course teaches X?" is a concept lookup, not a career-path
    # request — answer it from the lessons before the goal/path branch.
    if re.search(r"which course (teaches|covers|has|includes)", low):
        hits = retrieve_lessons(user_text)
        if hits and hits[0][0] >= COVERED_MIN:
            return lesson_answer(user_text, hits)

    # Goal-based recommendation ("I want to become a data analyst").
    if GOAL_RE.search(user_text):
        path = _match_path(user_text, kb)
        if path:
            return _path_reply(path, kb)

    course = _best_course_match(user_text, kb)
    asks_price = any(w in low for w in ("price", "cost", "how much", "fee", "pay"))
    asks_courses = any(w in low for w in ("course", "learn", "study", "class", "bootcamp", "excel", "power bi", "sql", "tableau", "python", "data"))

    # Course-detail Q&A: price, outcomes, prerequisites, duration, certificate.
    # These catalogue intents win over lesson retrieval.
    if course and (asks_price or OUTCOMES_RE.search(user_text) or PREREQ_RE.search(user_text)
                   or DURATION_RE.search(user_text) or CERT_RE.search(user_text)):
        return _course_detail_reply(course, user_text, kb)

    # Capability 1: concept questions answered from real lesson material.
    # Covered -> cite course + lesson. Not covered -> say so honestly and
    # suggest the nearest real course. Never invent coverage.
    if _looks_like_concept_question(user_text):
        hits = retrieve_lessons(user_text)
        if hits and hits[0][0] >= COVERED_MIN:
            return lesson_answer(user_text, hits)
        return not_covered_answer(user_text, kb, hits)

    if course and asks_courses:
        return _course_detail_reply(course, user_text, kb)

    # Study guidance without a specific course.
    if CERT_RE.search(user_text):
        return sg.get("certificates", CERT_TEXT)
    if DURATION_RE.search(user_text) or any(w in low for w in ("pace", "pacing", "how to start", "get started", "begin learning")):
        return (
            "Here's how learning works here: bite-size lessons in the learning player, short quizzes after lessons with feedback, "
            "and lifetime access so you set the pace — course pages suggest about 30 minutes a day. "
            "Exact total hours per course aren't published, so I won't guess a finish date. "
            f"Start with a free preview lesson on any course page: {courses_url} — and tell me your career goal and I'll suggest the right first course."
        )
    if ACCESS_RE.search(user_text):
        return (
            "After enrolling, your course lives in your learning player — log in with the email you registered with and your progress "
            "syncs across phone, tablet and laptop; lessons can be downloaded too. If a course isn't showing after payment, "
            f"email {kb['brand']['support_email']} with your order number and the team will sort it (never share passwords or card details here)."
        )

    # Enrolment / payment guidance.
    if any(w in low for w in ("enrol", "enroll", "sign up", "checkout", "pay from", "pay in", "nigeria", "paystack", "stripe")):
        en = kb.get("enrolment", {})
        return (
            f"{en.get('how_to_enrol', '')} {en.get('currencies', '')} {en.get('payment_providers', '')} "
            f"{en.get('refunds', '')} Start with the free preview lesson on the course page: {courses_url}"
        ).strip()

    for faq in kb.get("faqs", []):
        qwords = [w for w in re.findall(r"[a-z]{4,}", faq["q"].lower())]
        if qwords and sum(1 for w in qwords if w in low) >= max(1, len(qwords) // 2):
            return faq["a"]

    if asks_courses:
        titles = ", ".join(c["title"] for c in kb.get("courses", [])[:5])
        return (
            f"We've got project-based courses across data and AI — {titles}, and more. "
            f"Tell me the career you're aiming for and I'll point you to the right starting course, "
            f"or browse the full catalogue here: {courses_url}"
        )

    # Word-boundary greeting match: a substring check for "hi" used to
    # swallow "internship"/"finishing" questions into this branch (AI-5).
    if GREETING_RE.search(user_text):
        return (
            "Hey, welcome! Great to have you here. Are you learning data/AI skills for a new role, "
            "or levelling up where you are? Tell me your goal and I'll suggest where to start."
        )

    return (
        "Happy to help with that. If it's about a course, tell me which skill or career you're "
        f"aiming for and I'll point you the right way — the full catalogue is at {courses_url}. "
        f"For account or payment help, {kb['brand']['support_email']} is fastest."
    )


def reply(user_text: str, kb: dict | None = None) -> str:
    kb = kb or load_knowledge()
    # Deterministic-first for honesty-critical intents: absent topics and
    # stuck students must never get an invented course/price from a model.
    # Jobs listings likewise bypass the model (real cache or honest empty).
    low = user_text.lower()
    if QUIZ_ANSWER_RE.search(user_text):
        return quiz_answer_refusal()
    # Guarantee/earnings questions: deterministic denial, never the model.
    if GUARANTEE_RE.search(user_text) or EARNINGS_RE.search(user_text):
        return guarantee_reply(kb, user_text)
    if _is_jobs_intent(user_text):
        return fallback_reply(user_text, kb)
    if STUCK_RE.search(user_text):
        return stuck_reply(kb, user_text)
    if _bundle_reply(user_text, kb):
        return fallback_reply(user_text, kb)
    if NEXT_RE.search(user_text) and _best_course_match(user_text, kb):
        return fallback_reply(user_text, kb)
    if _absent_topic_reply(user_text, kb) and any(w in low for w in ("course", "learn", "teach", "offer", "have", "study", "class")):
        return fallback_reply(user_text, kb)
    ai = gemini_reply(user_text, kb)
    if ai:
        # Safety net: never let a model answer dodge the honesty rule.
        if BOT_QUESTION_RE.search(user_text) and "ai" not in ai.lower():
            return fallback_reply(user_text, kb)
        # Safety net: model must never promise a guaranteed outcome.
        if _model_promises_guarantee(ai):
            return fallback_reply(user_text, kb)
        # Safety net: model must not sell a course that is not in the
        # catalogue (e.g. a removed bootcamp) or invent currency figures.
        catalogue_titles = {c["title"].lower() for c in kb.get("courses", [])}
        if "bootcamp" in ai.lower() and not any("bootcamp" in t for t in catalogue_titles):
            return fallback_reply(user_text, kb)
        if re.search(r"(₦|\bNGN\s?\d|\bnaira\b.{0,20}\d|\d.{0,20}\bnaira\b)", ai, re.I):
            return fallback_reply(user_text, kb)
        # Safety net: model must not invent prices absent from the catalogue.
        catalogue_prices = {f"${c['price_usd']:.2f}" for c in kb.get("courses", []) if c.get("price_usd") is not None}
        catalogue_prices |= {f"${b['price_usd']:.2f}" for b in kb.get("bundles", []) if b.get("price_usd") is not None}
        catalogue_prices |= {f"${c['list_price_usd']:.2f}" for c in kb.get("courses", []) if c.get("list_price_usd") is not None}
        catalogue_prices |= {f"${b['list_price_usd']:.2f}" for b in kb.get("bundles", []) if b.get("list_price_usd") is not None}
        mentioned = {f"${float(m[1:]):.2f}" for m in re.findall(r"\$\d+(?:\.\d{2})?", ai)}
        if mentioned - catalogue_prices:
            return fallback_reply(user_text, kb)
        # Safety net (Capability 1): a model answer to a concept question
        # must actually cite a retrieved lesson/course; ungrounded concept
        # answers fall back to the deterministic lesson answer.
        if _looks_like_concept_question(user_text):
            hits = retrieve_lessons(user_text)
            if hits and hits[0][0] >= COVERED_MIN:
                cited = any(
                    _clean_lesson_title(h.get("lesson", "")).lower() in ai.lower()
                    or h.get("course", "").lower() in ai.lower()
                    for _, h in hits[:4]
                )
                if not cited:
                    return fallback_reply(user_text, kb)
        return ai
    return fallback_reply(user_text, kb)


# ---------------------------------------------------------------------------
# Message handling shared by both platforms
# ---------------------------------------------------------------------------

@dataclass
class Incoming:
    platform: str          # "telegram" | "discord" | "slack"
    chat_id: str
    user_id: str
    user_name: str
    text: str
    is_new_member: bool = False
    is_command: bool = False


@dataclass
class Decision:
    action: str            # "reply" | "welcome" | "warn" | "escalate" | "ignore"
    text: str = ""
    reason: str = ""


def handle_message(msg: Incoming, mod: Moderation, kb: dict | None = None) -> Decision:
    kb = kb or load_knowledge()
    text = (msg.text or "").strip()

    if text.startswith("/escalate"):
        log_action("escalate", msg.platform, msg.chat_id, msg.user_id, text[:200])
        return Decision(
            "escalate",
            "Thanks — I've flagged this for Chris and the team to pick up directly. "
            "If it's urgent, support@skillzversity.com reaches them fastest too.",
            "member /escalate",
        )

    if (GUARANTEE_RE.search(text) or EARNINGS_RE.search(text)) and not any(
        p in text.lower() for p in SPAM_PHRASES
    ):
        # Explicit denial, answered in-group (not an escalation): asking
        # whether an outcome is guaranteed is a question, not a dispute.
        # Spam-phrase posts still fall through to the moderation ladder.
        log_action("reply", msg.platform, msg.chat_id, msg.user_id, f"guarantee denial: {text[:120]}")
        return Decision("reply", guarantee_reply(kb, text), "guarantee question")

    if SENSITIVE_RE.search(text):
        log_action("escalate", msg.platform, msg.chat_id, msg.user_id, text[:200])
        return Decision("escalate", fallback_reply(text, kb), "sensitive topic")

    jobs_intent = _is_jobs_intent(text)

    if QUIZ_ANSWER_RE.search(text):
        # Quiz/test answers are never handed out, even when phrased as
        # "I'm stuck on quiz question 2" — refuse warmly, offer concept help.
        log_action("reply", msg.platform, msg.chat_id, msg.user_id, f"quiz answer refusal: {text[:120]}")
        return Decision("reply", quiz_answer_refusal(), "quiz answer refusal")

    if STUCK_RE.search(text) and not jobs_intent:
        # Stuck student: supportive steps now + human follow-up flagged.
        log_action("escalate", msg.platform, msg.chat_id, msg.user_id, f"stuck student: {text[:160]}")
        return Decision("escalate", stuck_reply(kb, text), "stuck student")

    spam_reason = mod.check_spam(msg.user_id, text, msg.is_new_member)
    if spam_reason:
        count = mod.warn(msg.user_id)
        log_action("warn", msg.platform, msg.chat_id, msg.user_id, f"{spam_reason}; warning #{count}")
        if count >= 3:
            log_action("escalate", msg.platform, msg.chat_id, msg.user_id, "3 warnings reached")
            return Decision(
                "escalate",
                f"Hey {msg.user_name}, that's the third flag on links/spam-style posts, so I'm "
                "passing this to Chris to review. Genuine course questions are always welcome here.",
                spam_reason,
            )
        return Decision(
            "warn",
            f"Hey {msg.user_name}, quick heads-up — we keep the group free of promo links and "
            "repeated posts so real questions don't get buried. Mind keeping shares to genuine "
            "discussion? Appreciate it!",
            spam_reason,
        )

    # Jobs: /jobs [focus] and natural requests ("any data analyst jobs?").
    # Members may use it freely; answers come from the fetched cache only.
    if jobs_intent:
        log_action("reply", msg.platform, msg.chat_id, msg.user_id, f"jobs: {text[:120]}")
        return Decision("reply", _jobs_reply_text(text, msg.platform), "jobs")

    if msg.is_command or text.startswith("/"):
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in ("/start", "/help", "/courses"):
            return Decision("reply", fallback_reply("what courses do you have", kb))
        return Decision("ignore")

    # Only auto-reply when addressed or clearly asking something, to avoid
    # talking over normal member conversation. Platform adapters pass
    # is_command/mentions through `text` markers; here: reply to questions
    # and greetings, ignore plain chatter.
    addressed = (
        "?" in text
        or BOT_QUESTION_RE.search(text)
        or GUARANTEE_RE.search(text)
        or EARNINGS_RE.search(text)
        or GOAL_RE.search(text)
        or COMPARE_RE.search(text)
        or OUTCOMES_RE.search(text)
        or QUIZ_ANSWER_RE.search(text)
        or NEXT_RE.search(text)
        or BUNDLE_RE.search(text)
        or _looks_like_concept_question(text)
        or re.search(r"\b(admin|skillzversity|help|course|courses|certificate|enrol|enroll|bootcamp)\b", text, re.I)
        or re.search(r"\b(hi|hello|hey)\b", text, re.I)
    )
    if not addressed:
        return Decision("ignore")

    answer = reply(text, kb)
    log_action("reply", msg.platform, msg.chat_id, msg.user_id, text[:120])
    return Decision("reply", answer)


def welcome_text(user_name: str) -> str:
    return (
        f"Welcome, {user_name}! I'm Atlas from the Skillzversity team — great to have you here. "
        "Quick intro thread: tell us the career you're building toward and where you're "
        "starting from — folks here are generous with pointers, and I'll map your route "
        "to the right course path. Course catalogue and free "
        "preview lessons live at skillzversity.com/courses whenever you're ready."
    )


# ---------------------------------------------------------------------------
# Self-test (mock mode, no tokens, no network)
# ---------------------------------------------------------------------------

def self_test() -> int:
    kb = load_knowledge()
    mod = Moderation()
    cases = [
        ("welcome", Incoming("telegram", "g1", "u0", "Ada", "", is_new_member=True), None),
        ("course price", Incoming("telegram", "g1", "u1", "Bola", "How much is the Excel data analysis course?"), "reply"),
        ("bot question", Incoming("discord", "c1", "u2", "Chidi", "Wait, are you a bot?"), "reply"),
        ("spam link new member", Incoming("telegram", "g1", "u3", "Spammy", "Join my channel t.me/freemoney now", is_new_member=True), "warn"),
        ("sensitive", Incoming("telegram", "g1", "u4", "Dami", "My card was charged twice, I want a refund"), "escalate"),
        ("escalate cmd", Incoming("discord", "c1", "u5", "Efe", "/escalate someone is harassing me in DMs"), "escalate"),
        ("plain chatter", Incoming("telegram", "g1", "u6", "Funmi", "finished my pivot table homework today"), "ignore"),
        ("greeting", Incoming("telegram", "g1", "u7", "Gbenga", "Hello everyone!"), "reply"),
    ]
    print(f"knowledge: {len(kb.get('courses', []))} courses, generated {kb.get('generated')}")
    print(f"gemini: {'configured' if GEMINI_API_KEY else 'not set (deterministic fallback)'}")
    failures = 0
    for name, msg, expected in cases:
        if name == "welcome":
            print(f"[welcome] -> {welcome_text(msg.user_name)[:90]}...")
            continue
        d = handle_message(msg, mod, kb)
        ok = d.action == expected
        failures += 0 if ok else 1
        print(f"[{name}] action={d.action} expected={expected} {'OK' if ok else 'FAIL'} :: {d.text[:110]}")
    # Honesty check: bot answer must disclose AI.
    bot_answer = fallback_reply("are you a bot?", kb).lower()
    honest = "ai" in bot_answer
    print(f"[honesty] bot-answer discloses AI: {honest}")
    failures += 0 if honest else 1
    # Grounding check: price answer must contain the catalogue price.
    excel = next(c for c in kb["courses"] if "Microsoft Excel" in c["title"] and "Data Analysis" in c["title"])
    price_answer = fallback_reply("how much is data analysis with microsoft excel", kb)
    grounded = f"${excel['price_usd']:.2f}" in price_answer
    print(f"[grounding] Excel price ${excel['price_usd']:.2f} present: {grounded}")
    failures += 0 if grounded else 1

    # --- Course & learning advisory checks (2026-12-16 deepening) ---
    # Goal -> path recommendation, grounded in real course names + prices.
    goal_answer = fallback_reply("I want to become a data analyst, where do I start?", kb)
    goal_ok = (
        "Data Analysis with Microsoft Excel" in goal_answer
        and "Database Management with MySQL" in goal_answer
        and "Business Intelligence with Power BI" in goal_answer
        and f"${excel['price_usd']:.2f}" in goal_answer
    )
    print(f"[goal-path] Data Analyst path grounded (names+price): {goal_ok}")
    failures += 0 if goal_ok else 1
    d_goal = handle_message(Incoming("telegram", "g1", "u8", "Hauwa", "I want to become a data analyst"), mod, kb)
    print(f"[goal-path] handle_message action={d_goal.action} expected=reply {'OK' if d_goal.action == 'reply' else 'FAIL'}")
    failures += 0 if d_goal.action == "reply" else 1

    # Comparison: Excel vs SQL first?
    cmp_answer = fallback_reply("Excel vs SQL — which should I learn first?", kb)
    cmp_ok = "Data Analysis with Microsoft Excel" in cmp_answer and ("MySQL" in cmp_answer or "SQL" in cmp_answer) and "first" in cmp_answer.lower()
    print(f"[comparison] Excel-vs-SQL grounded sequencing: {cmp_ok}")
    failures += 0 if cmp_ok else 1

    # Outcomes: what will I learn in Power BI DAX?
    out_answer = fallback_reply("What will I learn in the Power BI DAX course?", kb)
    out_ok = "time intelligence" in out_answer.lower() and "data model" in out_answer.lower()
    print(f"[outcomes] DAX outcomes present (time intelligence + data models): {out_ok}")
    failures += 0 if out_ok else 1

    # Prerequisites honesty: SQL internship points to MySQL fundamentals first.
    pre_answer = fallback_reply("Do I need experience before the SQL internship course?", kb)
    pre_ok = "mysql" in pre_answer.lower()
    print(f"[prerequisites] SQL internship -> MySQL fundamentals first: {pre_ok}")
    failures += 0 if pre_ok else 1

    # Python honesty, catalogue-aware: while no Python course existed the
    # bot had to say so with no invented price; since the catalogue gained
    # "Data Analysis with Python Programming" (2026-12-16 knowledge refresh)
    # it must name that real course at its real catalogue price instead.
    py_answer = fallback_reply("Do you have a Python course? How much is it?", kb)
    py_course = next((c for c in kb.get("courses", []) if "python" in c["title"].lower()), None)
    if py_course:
        py_ok = py_course["title"] in py_answer and f"${py_course['price_usd']:.2f}" in py_answer
    else:
        py_ok = "don't currently have" in py_answer.lower() and "$" not in py_answer
    print(f"[python-honesty] grounded Python answer (course in catalogue: {bool(py_course)}): {py_ok} :: {py_answer[:90]}")
    failures += 0 if py_ok else 1

    # Duration honesty: no invented hours.
    dur_answer = fallback_reply("How long does the Excel data analysis course take?", kb)
    dur_ok = "doesn't publish total hours" in dur_answer.lower() and "78" in dur_answer
    print(f"[duration] honest unknown + lesson count: {dur_ok}")
    failures += 0 if dur_ok else 1

    # Stuck student -> escalation with supportive steps.
    d_stuck = handle_message(
        Incoming("discord", "c1", "u9", "Ibrahim", "I'm stuck on a lesson — my PivotTable isn't working and I don't understand why"),
        mod, kb,
    )
    stuck_ok = d_stuck.action == "escalate" and "flagged" in d_stuck.text.lower()
    print(f"[stuck] action={d_stuck.action} expected=escalate with human flag: {stuck_ok}")
    failures += 0 if stuck_ok else 1

    # Knowledge coverage: every course carries outcomes + careers + url.
    incomplete = [c["title"] for c in kb.get("courses", []) if not (c.get("outcomes") and c.get("careers") and c.get("url"))]
    print(f"[coverage] courses={len(kb.get('courses', []))} paths={len(kb.get('learning_paths', []))} incomplete={incomplete}")
    failures += 0 if not incomplete and len(kb.get("learning_paths", [])) >= 6 else 1

    # --- Capability 1: full course brain (lesson retrieval, offline) ---
    index = load_lesson_index()
    # 14 published courses since the 2026-12-17 bootcamp trashing (AI-1);
    # the index must mirror the live catalogue, not a frozen count.
    idx_ok = bool(index) and len(index.payload.get("courses", [])) >= 14 and len(index.chunks) >= 500
    print(f"[index] lessons_index loaded: courses={len(index.payload.get('courses', [])) if index else 0} "
          f"chunks={len(index.chunks) if index else 0}: {idx_ok}")
    failures += 0 if idx_ok else 1

    # (a) Concept in a named lesson -> answer cites that lesson + course.
    lesson_q = "Explain pivot tables in Excel"
    lesson_a = fallback_reply(lesson_q, kb)
    lesson_ok = ("Pivot table for Data Analysis" in lesson_a
                 and "Data Analysis with Microsoft Excel" in lesson_a
                 and "skillzversity.com" in lesson_a)
    print(f"[lesson-citation] pivot tables -> cites lesson+course: {lesson_ok} :: {lesson_a[:100]}")
    failures += 0 if lesson_ok else 1
    d_lesson = handle_message(Incoming("telegram", "g1", "u20", "Ngozi", lesson_q), mod, kb)
    print(f"[lesson-citation] handle_message action={d_lesson.action} expected=reply {'OK' if d_lesson.action == 'reply' else 'FAIL'}")
    failures += 0 if d_lesson.action == "reply" else 1

    # (a2) Text-bearing retrieval: article excerpt quoted, not just a title.
    # (Excerpt wording varies with index rebuilds; assert a substantive
    # resume excerpt from the right article, not one frozen sentence.)
    art_a = fallback_reply("How do I write a data analyst resume?", kb)
    art_ok = ("Data Analyst Resume" in art_a and "resume" in art_a.lower()
              and len(art_a) > 200 and "skillzversity.com" in art_a)
    print(f"[article-grounding] resume question -> article excerpt cited: {art_ok}")
    failures += 0 if art_ok else 1

    # (a3) "Which course teaches X?" resolves to the real lesson/course.
    wc_a = fallback_reply("Which course teaches SQL joins?", kb)
    wc_ok = ("JOIN" in wc_a or "MySQL" in wc_a) and "skillzversity.com" in wc_a
    print(f"[which-course] SQL joins -> real course/lesson named: {wc_ok} :: {wc_a[:100]}")
    failures += 0 if wc_ok else 1

    # (b) Concept not taught -> honest not-covered + nearest course, no price.
    nc_a = fallback_reply("What is quantum computing?", kb)
    nc_ok = ("isn't something we teach" in nc_a and "$" not in nc_a
             and ("skillzversity.com" in nc_a))
    print(f"[not-covered] quantum computing -> honest + nearest suggestion: {nc_ok} :: {nc_a[:100]}")
    failures += 0 if nc_ok else 1

    # (c) Quiz-answer request -> refusal, concept help offered, nothing leaked.
    quiz_a = fallback_reply("Can you give me the answer to quiz question 3?", kb)
    quiz_ok = "can't hand out" in quiz_a and "concept" in quiz_a.lower()
    d_quiz = handle_message(
        Incoming("discord", "c1", "u21", "Ola", "I'm stuck on quiz question 2, what's the correct answer?"),
        mod, kb)
    quiz_ok = quiz_ok and d_quiz.action == "reply" and "can't hand out" in d_quiz.text
    excluded_leaked = any(c.get("excluded") for _, c in retrieve_lessons("quiz answers test solutions"))
    print(f"[quiz-refusal] refusal + concept help, excluded chunks never returned: {quiz_ok and not excluded_leaked}")
    failures += 0 if (quiz_ok and not excluded_leaked) else 1

    # Stuck student now gets the covering lesson pointed out (still escalates).
    stuck_ptr_ok = "Pivot table" in d_stuck.text
    print(f"[stuck-pointer] stuck reply cites covering lesson: {stuck_ptr_ok}")
    failures += 0 if stuck_ptr_ok else 1

    # Atlas identity: honest AI disclosure in Atlas's voice; welcome introduces Atlas.
    atlas_ok = ("atlas" in bot_answer and "ai guide" in bot_answer
               and "i'm atlas" in welcome_text("Ada").lower())
    print(f"[atlas] bot-answer + welcome carry Atlas identity: {atlas_ok}")
    failures += 0 if atlas_ok else 1

    # --- Jobs engine routing (Capability 2; offline temp cache) ---
    try:
        import tempfile

        import jobs as jobs_engine

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "jobs_cache.json"
            jobs_engine.save_cache(jobs_engine.mock_jobs(), {}, cache_path=cache_file)
            old_env = os.environ.get("JOBS_CACHE_PATH")
            os.environ["JOBS_CACHE_PATH"] = str(cache_file)
            try:
                d_jobs = handle_message(
                    Incoming("telegram", "g1", "u10", "Jide", "/jobs data analyst"), mod, kb)
                jobs_cmd_ok = (d_jobs.action == "reply" and "Data Analyst" in d_jobs.text
                               and "https://" in d_jobs.text and "Matches your" in d_jobs.text)
                print(f"[jobs-cmd] /jobs data analyst -> grounded listings: {jobs_cmd_ok}")
                failures += 0 if jobs_cmd_ok else 1

                d_nl = handle_message(
                    Incoming("discord", "c1", "u11", "Kemi", "Any power bi jobs?"), mod, kb)
                jobs_nl_ok = d_nl.action == "reply" and "BI Analyst" in d_nl.text
                print(f"[jobs-nl] 'Any power bi jobs?' -> BI listings: {jobs_nl_ok}")
                failures += 0 if jobs_nl_ok else 1

                # Career goals still get the learning path, not listings.
                d_goal2 = handle_message(
                    Incoming("telegram", "g1", "u12", "Lara",
                             "I want to become a data analyst"), mod, kb)
                goal_still_ok = (d_goal2.action == "reply" and "Excel" in d_goal2.text
                                 and "Matches your" not in d_goal2.text)
                print(f"[jobs-goal] career goal still maps to path: {goal_still_ok}")
                failures += 0 if goal_still_ok else 1
            finally:
                if old_env is None:
                    os.environ.pop("JOBS_CACHE_PATH", None)
                else:
                    os.environ["JOBS_CACHE_PATH"] = old_env
    except Exception as exc:  # noqa: BLE001 - jobs routing failure must fail the test
        print(f"[jobs] integration exception: {exc}")
        failures += 1

    print("SELF-TEST", "PASSED" if failures == 0 else f"FAILED ({failures})")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(self_test())
