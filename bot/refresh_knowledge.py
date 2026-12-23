#!/usr/bin/env python3
"""Refresh the Skillzversity community-admin knowledge from the live platform.

Capability 1 (Full course brain): keeps lessons_index.json and knowledge.json
in sync with skillzversity.com so the bots answer from real course material.

What it does
------------
1. SSH (read-only) to the VPS and runs a WP-CLI export script (written to
   /tmp on the server, removed afterwards) that dumps, as JSON:
   - every PUBLISHED sv_course (title, slug, URL, short description, page
     text, curriculum modules + ordered lesson ids, WooCommerce price),
   - every published sv_lesson belonging to a published course (title, type
     video/text/assignment, stripped text content, module, order),
   - quiz TOPICS only: question stems with options/answers/explanations
     stripped server-side (answer-bearing data never leaves the server),
   - Articles (post type `post`, published).
   No database writes, no file changes on the server outside /tmp.
2. Builds lessons_index.json: paragraph-aware chunks (<= ~1200 chars) with
   course/lesson/module context. Video-only lessons (Vimeo, no transcript)
   become honest "video lesson" chunks built from lesson + module + course
   context and any written description — raw Vimeo URLs are NOT stored, so
   paid video links can never leak into chat. Quiz chunks are stored with
   excluded=true and are never returned by retrieval.
3. Syncs knowledge.json catalogue facts from the live site: prices and
   lesson counts for known courses; newly published courses are added with
   entries parsed from their own course pages (outcomes/projects/audience);
   absent_topics entries contradicted by the live catalogue are removed.
4. Writes last_refresh_diff.json (new/changed/removed lessons, price
   changes, courses added/removed) for the marketing agent and for Chris.

Usage
-----
  python3 refresh_knowledge.py            # full refresh
  python3 refresh_knowledge.py --dry-run  # export + report, write nothing
  python3 refresh_knowledge.py --export-file export.json   # rebuild from a
                                          # saved export (offline testing)

Environment
-----------
  SV_SSH_HOST   default root@104.207.66.94
  SV_SSH_KEY    default ~/workspace/proactivity/skillzversity-access/id_ed25519
  SV_DOCROOT    default /home/elajremo/www.skillzversity.com

Scheduling (AI-10, wired 2026-12-18)
-------------------------------------
A Assistant cron ("Atlas daily knowledge + jobs refresh", daily ~03:30 UTC)
runs this script and then `jobs.py --fetch`, and reports removals from
last_refresh_diff.json. Equivalent host cron:

  30 3 * * * cd /path/to/community-admin/bot && /usr/bin/python3 refresh_knowledge.py >> refresh.log 2>&1 && /usr/bin/python3 jobs.py --fetch >> refresh.log 2>&1

The bots pick up the refreshed files automatically: admin_core reloads
lessons_index.json when its mtime changes, and telegram_admin reloads
knowledge.json when its mtime changes (checked every poll). Course
removals surface in last_refresh_diff.json (courses_removed, with a
trashed flag) and in marketing.change_alerts drafts for Chris.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
INDEX_PATH = HERE / "lessons_index.json"
KNOWLEDGE_PATH = HERE / "knowledge.json"
DIFF_PATH = HERE / "last_refresh_diff.json"
LOG_PATH = HERE / "refresh.log"

SSH_HOST = os.environ.get("SV_SSH_HOST", "root@104.207.66.94")
SSH_KEY = os.path.expanduser(
    os.environ.get("SV_SSH_KEY", "~/workspace/proactivity/skillzversity-access/id_ed25519")
)
DOCROOT = os.environ.get("SV_DOCROOT", "/home/elajremo/www.skillzversity.com")
SITE = "https://skillzversity.com"

MAX_CHUNK = 1200

# ---------------------------------------------------------------------------
# Server-side export (PHP run via `wp eval-file`, read-only)
# ---------------------------------------------------------------------------

EXPORT_PHP = r"""<?php
// Read-only export for the community-admin knowledge refresh. Writes JSON to
// the path in $argv[1] (via wp eval-file args) or /tmp/sv_export.json.
$out_path = $args[0] ?? '/tmp/sv_export.json';

function sv_text($html) {
    $t = preg_replace('#</(p|li|h[1-6]|div|tr)>#i', "\n", (string)$html);
    $t = preg_replace('#<br\s*/?>#i', "\n", $t);
    $t = wp_strip_all_tags($t);
    $t = html_entity_decode($t, ENT_QUOTES, 'UTF-8');
    $t = preg_replace('/[ \t]+/', ' ', $t);
    $t = preg_replace("/\n{3,}/", "\n\n", $t);
    return trim($t);
}

$courses = get_posts(['post_type' => 'sv_course', 'post_status' => 'publish', 'numberposts' => -1]);
$course_ids = [];
$out_courses = [];
$lesson_module = [];   // lesson_id => ['module'=>..., 'order'=>int]
foreach ($courses as $c) {
    $course_ids[] = $c->ID;
    $pid = get_post_meta($c->ID, '_sv_product_id', true);
    $price = null; $regular = null;
    if ($pid && function_exists('wc_get_product')) {
        $prod = wc_get_product($pid);
        if ($prod) {
            $price = $prod->get_price() === '' ? null : (float)$prod->get_price();
            $regular = $prod->get_regular_price() === '' ? null : (float)$prod->get_regular_price();
        }
    }
    $uid = get_post_meta($c->ID, '_sv_instructor_id', true);
    $user = $uid ? get_userdata($uid) : null;
    $curriculum = json_decode((string)get_post_meta($c->ID, '_sv_curriculum', true), true);
    $modules = [];
    $order = 0;
    if (is_array($curriculum)) {
        foreach ($curriculum as $mod) {
            $ids = [];
            foreach (($mod['items'] ?? []) as $it) {
                if (($it['type'] ?? '') === 'lesson' && !empty($it['id'])) {
                    $lid = (int)$it['id'];
                    $ids[] = $lid;
                    $lesson_module[$lid] = ['module' => $mod['title'] ?? '', 'order' => $order++];
                }
            }
            $modules[] = ['title' => $mod['title'] ?? '', 'lesson_ids' => $ids];
        }
    }
    // Parse course-page sections for catalogue entries.
    $sections = [];
    if (preg_match_all('#<h[1-4][^>]*>(.*?)</h[1-4]>(.*?)(?=<h[1-4][^>]*>|$)#is', $c->post_content, $m, PREG_SET_ORDER)) {
        foreach ($m as $sec) {
            $head = strtolower(sv_text($sec[1]));
            $items = [];
            if (preg_match_all('#<li[^>]*>(.*?)</li>#is', $sec[2], $lm)) {
                foreach ($lm[1] as $li) { $v = sv_text($li); if ($v !== '') $items[] = $v; }
            }
            $sections[$head] = ['items' => $items, 'text' => sv_text($sec[2])];
        }
    }
    $out_courses[] = [
        'id' => $c->ID,
        'title' => html_entity_decode($c->post_title, ENT_QUOTES, 'UTF-8'),
        'slug' => $c->post_name,
        'url' => get_permalink($c->ID),
        'short_desc' => sv_text(get_post_meta($c->ID, '_sv_short_desc', true)),
        'content_text' => sv_text($c->post_content),
        'sections' => $sections,
        'level' => (string)get_post_meta($c->ID, '_sv_level', true),
        'instructor' => $user ? $user->display_name : '',
        'price' => $price,
        'regular_price' => $regular,
        'modules' => $modules,
    ];
}

$lessons = get_posts(['post_type' => 'sv_lesson', 'post_status' => 'publish', 'numberposts' => -1]);
$out_lessons = [];
$skipped_draft_course = 0;
foreach ($lessons as $l) {
    $cid = (int)get_post_meta($l->ID, '_sv_course_id', true);
    if (!in_array($cid, $course_ids, true)) { $skipped_draft_course++; continue; }
    $out_lessons[] = [
        'id' => $l->ID,
        'title' => html_entity_decode($l->post_title, ENT_QUOTES, 'UTF-8'),
        'slug' => $l->post_name,
        'course_id' => $cid,
        'type' => (string)get_post_meta($l->ID, '_sv_lesson_type', true),
        'content_text' => sv_text($l->post_content),
        'ai_summary' => sv_text(get_post_meta($l->ID, '_sv_ai_summary', true)),
        'assign_instructions' => sv_text(get_post_meta($l->ID, '_sv_p2_assign_instructions', true)),
        'has_video' => get_post_meta($l->ID, '_sv_video_url', true) !== '',
        'duration' => (int)get_post_meta($l->ID, '_sv_duration', true),
        'module' => $lesson_module[$l->ID]['module'] ?? '',
        'order' => $lesson_module[$l->ID]['order'] ?? 9999,
        'url' => get_permalink($l->ID),
    ];
}

// Quiz topics: stems ONLY. Options/answers/explanations never leave the server.
$quizzes = get_posts(['post_type' => 'sv_quiz', 'post_status' => 'publish', 'numberposts' => -1]);
$out_quizzes = [];
$quizzes_draft_course = 0;
foreach ($quizzes as $q) {
    $cid = (int)get_post_meta($q->ID, '_sv_course_id', true);
    if (!in_array($cid, $course_ids, true)) { $quizzes_draft_course++; continue; }
    $data = json_decode((string)get_post_meta($q->ID, '_sv_questions', true), true);
    $stems = [];
    if (is_array($data)) {
        foreach ($data as $item) {
            if (is_array($item) && !empty($item['question'])) {
                $stems[] = sv_text($item['question']);
            }
        }
    }
    $out_quizzes[] = [
        'id' => $q->ID,
        'title' => html_entity_decode($q->post_title, ENT_QUOTES, 'UTF-8'),
        'course_id' => $cid,
        'stems' => $stems,
    ];
}

// Bundles: sv_bundle posts (with their course lists) plus legacy bundle
// products that predate sv_bundle (title contains "Bundle", and product
// 7481 "Ultimate Graphic design Training" — verified bundle offers
// 2026-12-18). Legacy theme demo products are NOT bundles and stay out.
$out_bundles = [];
$bundle_product_ids = [];
foreach (get_posts(['post_type' => 'sv_bundle', 'post_status' => 'publish', 'numberposts' => -1]) as $b) {
    $pid = (int)get_post_meta($b->ID, '_sv_bundle_product_id', true);
    $price = null; $regular = null;
    if ($pid && function_exists('wc_get_product')) {
        $prod = wc_get_product($pid);
        if ($prod) {
            $price = $prod->get_price() === '' ? null : (float)$prod->get_price();
            $regular = $prod->get_regular_price() === '' ? null : (float)$prod->get_regular_price();
        }
    }
    $cids = get_post_meta($b->ID, '_sv_bundle_course_ids', true);
    $ctitles = [];
    if (is_array($cids)) {
        foreach ($cids as $cid) {
            $cp = get_post((int)$cid);
            if ($cp && $cp->post_status === 'publish') {
                $ctitles[] = html_entity_decode($cp->post_title, ENT_QUOTES, 'UTF-8');
            }
        }
    }
    $bundle_product_ids[] = $pid;
    $out_bundles[] = [
        'id' => $b->ID,
        'title' => html_entity_decode($b->post_title, ENT_QUOTES, 'UTF-8'),
        'price' => $price,
        'regular_price' => $regular,
        'url' => $pid ? get_permalink($pid) : '',
        'courses' => $ctitles,
        'blurb' => '',
    ];
}
foreach (get_posts(['post_type' => 'product', 'post_status' => 'publish', 'numberposts' => -1]) as $pr) {
    if (in_array($pr->ID, $bundle_product_ids, true)) continue;
    if (stripos($pr->post_title, 'bundle') === false && $pr->ID !== 7481) continue;
    $prod = function_exists('wc_get_product') ? wc_get_product($pr->ID) : null;
    $out_bundles[] = [
        'id' => $pr->ID,
        'title' => html_entity_decode($pr->post_title, ENT_QUOTES, 'UTF-8'),
        'price' => $prod && $prod->get_price() !== '' ? (float)$prod->get_price() : null,
        'regular_price' => $prod && $prod->get_regular_price() !== '' ? (float)$prod->get_regular_price() : null,
        'url' => get_permalink($pr->ID),
        'courses' => [],
        'blurb' => $prod ? sv_text($prod->get_short_description()) : '',
    ];
}

// Trashed courses: named so the diff can special-case removal alerts
// (a trashed course's legacy students must not be promised lifetime
// access — AI-10) and so stale mentions can be scrubbed from chunks.
$trashed_courses = [];
foreach (get_posts(['post_type' => 'sv_course', 'post_status' => 'trash', 'numberposts' => -1]) as $t) {
    $trashed_courses[] = [
        'id' => $t->ID,
        'title' => html_entity_decode($t->post_title, ENT_QUOTES, 'UTF-8'),
        'slug' => $t->post_name,
    ];
}

$articles = get_posts(['post_type' => 'post', 'post_status' => 'publish', 'numberposts' => -1]);
$out_articles = [];
foreach ($articles as $a) {
    $out_articles[] = [
        'id' => $a->ID,
        'title' => html_entity_decode($a->post_title, ENT_QUOTES, 'UTF-8'),
        'url' => get_permalink($a->ID),
        'content_text' => sv_text($a->post_content),
    ];
}

$payload = [
    'generated_at' => gmdate('Y-m-d\TH:i:s\Z'),
    'courses' => $out_courses,
    'bundles' => $out_bundles,
    'trashed_courses' => $trashed_courses,
    'lessons' => $out_lessons,
    'quizzes' => $out_quizzes,
    'articles' => $out_articles,
    'meta' => [
        'lessons_skipped_draft_course' => $skipped_draft_course,
        'quizzes_skipped_draft_course' => $quizzes_draft_course,
        'quizzes_total_published' => count($quizzes),
    ],
];
file_put_contents($out_path, wp_json_encode($payload));
echo "exported: courses=" . count($out_courses) . " lessons=" . count($out_lessons)
   . " quizzes=" . count($out_quizzes) . " articles=" . count($out_articles) . "\n";
"""


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kw)


def ssh_export() -> dict:
    """Run the read-only WP-CLI export on the VPS and return the parsed JSON."""
    ssh = ["ssh", "-i", SSH_KEY, "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes", SSH_HOST]
    with tempfile.TemporaryDirectory() as td:
        php_local = Path(td) / "sv_export.php"
        php_local.write_text(EXPORT_PHP, encoding="utf-8")
        json_local = Path(td) / "sv_export.json"
        scp = ["scp", "-i", SSH_KEY, "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes"]
        r = _run(scp + [str(php_local), f"{SSH_HOST}:/tmp/sv_export.php"])
        if r.returncode != 0:
            raise RuntimeError(f"scp upload failed: {r.stderr.strip()}")
        try:
            r = _run(ssh + [f"cd {DOCROOT} && wp --allow-root eval-file /tmp/sv_export.php /tmp/sv_export.json"])
            if r.returncode != 0:
                raise RuntimeError(f"wp eval-file failed: {r.stderr.strip()} {r.stdout.strip()}")
            log("server: " + r.stdout.strip())
            r = _run(scp + [f"{SSH_HOST}:/tmp/sv_export.json", str(json_local)])
            if r.returncode != 0:
                raise RuntimeError(f"scp download failed: {r.stderr.strip()}")
            return json.loads(json_local.read_text(encoding="utf-8"))
        finally:
            _run(ssh + ["rm -f /tmp/sv_export.php /tmp/sv_export.json"])


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

def clean_title(title: str) -> str:
    """'1.1 Introduction to Data Analysis' -> 'Introduction to Data Analysis'."""
    t = re.sub(r"^\s*\d+(\.\d+)*[\.\)]?\s+", "", title or "")
    return t.strip() or (title or "").strip()


def chunk_text(text: str, max_chars: int = MAX_CHUNK) -> list[str]:
    """Paragraph-aware chunking; long paragraphs split on sentences."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    chunks: list[str] = []
    cur = ""
    for para in paras:
        pieces = [para] if len(para) <= max_chars else _split_sentences(para, max_chars)
        for piece in pieces:
            if cur and len(cur) + 2 + len(piece) > max_chars:
                chunks.append(cur)
                cur = piece
            else:
                cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        chunks.append(cur)
    return chunks


def _split_sentences(para: str, max_chars: int) -> list[str]:
    sentences = re.split(r"(?<=[.!?])\s+", para)
    out, cur = [], ""
    for s in sentences:
        if cur and len(cur) + 1 + len(s) > max_chars:
            out.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}" if cur else s
        while len(cur) > max_chars:  # pathological single sentence
            out.append(cur[:max_chars])
            cur = cur[max_chars:]
    if cur:
        out.append(cur)
    return out


def _removed_course_phrases(export: dict) -> list[str]:
    """Name variants of trashed courses whose mentions must be scrubbed
    from index chunks (articles written while the course was live still
    quote it — AI-1)."""
    phrases: list[str] = []
    for t in export.get("trashed_courses", []):
        title = (t.get("title") or "").strip()
        if not title:
            continue
        phrases.append(title)
        base = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()
        if base and base != title:
            phrases.append(base)
        # e.g. "2026 Data Analytics Bootcamp" -> also "Data Analytics Bootcamp"
        phrases.append(re.sub(r"^\d{4}\s+", "", base or title))
    return sorted({p for p in phrases if len(p) >= 8}, key=len, reverse=True)


def _scrub_removed_mentions(text: str, phrases: list[str]) -> str:
    """Drop sentences that mention a removed course (price/URL claims in
    those sentences go with them). Generic uses of a word like
    "bootcamp" that do not name the removed course are left alone."""
    if not phrases or not text:
        return text
    low_phrases = [p.lower() for p in phrases]
    if not any(p in text.lower() for p in low_phrases):
        return text
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    kept = [s for s in parts if not any(p in s.lower() for p in low_phrases)]
    return " ".join(kept).strip()


def build_index(export: dict) -> dict:
    courses_by_id = {c["id"]: c for c in export["courses"]}
    removed_phrases = _removed_course_phrases(export)
    chunks: list[dict] = []
    stats = {
        "lessons_total": 0, "lessons_with_text": 0, "lessons_video_only": 0,
        "lessons_assignment": 0, "articles": 0, "quiz_chunks_excluded": 0,
    }

    # Course overview chunks (course page text: outcomes, projects, audience).
    for c in export["courses"]:
        body = _scrub_removed_mentions(c.get("content_text", ""), removed_phrases)
        if c.get("short_desc"):
            body = c["short_desc"] + "\n\n" + body
        prefix = f"{c['title']} (course overview): "
        for i, piece in enumerate(chunk_text(body, max(300, MAX_CHUNK - len(prefix)))):
            chunks.append({
                "id": f"course:{c['slug']}:{i}",
                "course": c["title"], "course_slug": c["slug"],
                "lesson": "Course overview", "lesson_order": -1,
                "module": "", "type": "course", "chunk_index": i,
                "text": prefix + piece,
                "source_url": c["url"], "course_url": c["url"],
                "excluded": False,
            })

    # Lesson chunks.
    lessons = sorted(export["lessons"], key=lambda l: (l["course_id"], l["order"], l["id"]))
    # Neighbouring lesson titles (same course, by curriculum order) give
    # video-only lessons topical context for retrieval.
    by_course: dict[int, list[dict]] = {}
    for l in lessons:
        by_course.setdefault(l["course_id"], []).append(l)
    neighbours: dict[int, tuple[str, str]] = {}
    for course_lessons in by_course.values():
        for i, l in enumerate(course_lessons):
            prev_t = clean_title(course_lessons[i - 1]["title"]) if i > 0 else ""
            next_t = clean_title(course_lessons[i + 1]["title"]) if i + 1 < len(course_lessons) else ""
            neighbours[l["id"]] = (prev_t, next_t)

    for l in lessons:
        c = courses_by_id.get(l["course_id"])
        if not c:
            continue
        stats["lessons_total"] += 1
        title = clean_title(l["title"])
        ltype = (l.get("type") or "text").lower()
        content = (l.get("content_text") or "").strip()
        # Drop download-link boilerplate that carries no teaching content.
        content = re.sub(r"Download (video|Learning Resources HERE|resources?)\b", "", content).strip()
        module = l.get("module", "")
        context = f"{l['title']} — {c['title']}" + (f", {module}" if module and module != c["title"] else "")
        budget = max(300, MAX_CHUNK - len(context) - 2)

        if ltype == "assignment":
            stats["lessons_assignment"] += 1
            body = "\n\n".join(x for x in [l.get("assign_instructions", ""), content] if x)
            pieces = chunk_text(body, budget) or [f"Assignment: {title}."]
            for i, piece in enumerate(pieces):
                chunks.append({
                    "id": f"{c['slug']}:{l['id']}:{i}",
                    "course": c["title"], "course_slug": c["slug"],
                    "lesson": l["title"], "lesson_order": l["order"],
                    "module": module, "type": "assignment",
                    "chunk_index": i,
                    "text": f"{context}: {piece}",
                    "source_url": l["url"], "course_url": c["url"],
                    "excluded": False,
                })
        elif len(content) >= 100:
            stats["lessons_with_text"] += 1
            body = content
            # AI summaries only join the index when the lesson has enough
            # real text to have grounded one (>=300 chars, mirroring the
            # site AI abstention threshold). Summaries cached from
            # near-empty lessons were fabrications (AI-2) and must never
            # be quoted back as course material.
            if l.get("ai_summary") and len(content) >= 300:
                body = (body + "\n\n" + l["ai_summary"]).strip()
            for i, piece in enumerate(chunk_text(body, budget)):
                chunks.append({
                    "id": f"{c['slug']}:{l['id']}:{i}",
                    "course": c["title"], "course_slug": c["slug"],
                    "lesson": l["title"], "lesson_order": l["order"],
                    "module": module, "type": ltype,
                    "chunk_index": i,
                    "text": f"{context}: {piece}",
                    "source_url": l["url"], "course_url": c["url"],
                    "excluded": False,
                })
        else:
            # Video-only lesson: no transcript exists. Chunk = honest context
            # (lesson + module + course + neighbours + any short description).
            stats["lessons_video_only"] += 1
            desc = content if len(content) >= 40 else ""
            text = f"{context}: video lesson covering {title}."
            if module and module != c["title"]:
                text += f" Part of {module}."
            prev_t, next_t = neighbours.get(l["id"], ("", ""))
            around = "; ".join(x for x in [prev_t, next_t] if x)
            if around:
                text += f" Neighbouring lessons: {around}."
            if desc:
                text += f" {desc}"
            # No ai_summary here: video-only lessons have no grounded
            # summary (AI-2); the honest title/module context above is
            # all the index may claim.
            chunks.append({
                "id": f"{c['slug']}:{l['id']}:0",
                "course": c["title"], "course_slug": c["slug"],
                "lesson": l["title"], "lesson_order": l["order"],
                "module": module, "type": "video",
                "chunk_index": 0, "text": text[:MAX_CHUNK],
                "source_url": l["url"], "course_url": c["url"],
                "excluded": False,
            })

    # Quiz topic chunks: stems only, ALWAYS excluded from retrieval.
    for q in export.get("quizzes", []):
        c = courses_by_id.get(q["course_id"])
        if not c or not q.get("stems"):
            continue
        text = f"{q['title']} ({c['title']}) quiz topics: " + " | ".join(q["stems"])
        for i, piece in enumerate(chunk_text(text)):
            chunks.append({
                "id": f"quiz:{q['id']}:{i}",
                "course": c["title"], "course_slug": c["slug"],
                "lesson": q["title"], "lesson_order": 9998,
                "module": "", "type": "quiz", "chunk_index": i,
                "text": piece, "source_url": c["url"], "course_url": c["url"],
                "excluded": True,
            })
            stats["quiz_chunks_excluded"] += 1

    # Articles. Legacy demo posts (lorem-ipsum filler from the old theme,
    # a handful of very short stubs) are excluded so retrieval never quotes
    # placeholder content as course material.
    for a in export.get("articles", []):
        body = _scrub_removed_mentions((a.get("content_text") or "").strip(), removed_phrases)
        if "ipsum dolor" in body.lower() or len(body) < 2000:
            stats["articles_skipped_demo"] = stats.get("articles_skipped_demo", 0) + 1
            continue
        stats["articles"] += 1
        prefix = f"{a['title']} (Skillzversity article): "
        for i, piece in enumerate(chunk_text(body, max(300, MAX_CHUNK - len(prefix)))):
            chunks.append({
                "id": f"article:{a['id']}:{i}",
                "course": "Articles", "course_slug": "articles",
                "lesson": a["title"], "lesson_order": 0,
                "module": "", "type": "article", "chunk_index": i,
                "text": prefix + piece,
                "source_url": a["url"], "course_url": a["url"],
                "excluded": False,
            })

    course_summaries = []
    for c in export["courses"]:
        cl = [l for l in lessons if l["course_id"] == c["id"]]
        course_summaries.append({
            "id": c["id"], "title": c["title"], "slug": c["slug"], "url": c["url"],
            "lessons": len(cl),
            "modules": [m["title"] for m in c.get("modules", []) if m.get("title")],
        })

    return {
        "generated_at": export.get("generated_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": f"{SITE} (WP-CLI read-only export)",
        "courses": course_summaries,
        "stats": stats,
        "export_meta": export.get("meta", {}),
        "chunks": chunks,
    }


# ---------------------------------------------------------------------------
# Catalogue sync into knowledge.json
# ---------------------------------------------------------------------------

TECH_TERMS = [
    "python", "pandas", "numpy", "jupyter", "anaconda", "pycharm", "excel",
    "power query", "pivot", "vlookup", "xlookup", "sql", "mysql", "power bi",
    "dax", "tableau", "coreldraw", "photoshop", "powerpoint", "infographics",
    "project management", "dashboard", "data cleaning", "macros", "finance",
    "accounting", "hr analytics", "data analysis",
]


def _slug_of(url: str) -> str:
    return (url or "").rstrip("/").split("/")[-1]


def _section_items(course: dict, *heads: str) -> list[str]:
    for h, sec in (course.get("sections") or {}).items():
        if any(h.startswith(want) for want in heads):
            return sec.get("items", [])
    return []


def _new_course_entry(c: dict, lesson_count: int) -> dict:
    outcomes = _section_items(c, "what you'll learn", "what you will learn")
    projects_items = _section_items(c, "projects")
    careers = _section_items(c, "who this course is for", "who is this course for")
    modules = [m["title"] for m in c.get("modules", []) if m.get("title")]
    if not outcomes:
        outcomes = [f"Covers {m}" for m in modules[:6]] or [c.get("short_desc", "")]
    if not careers:
        careers = ["Learners building practical, career-ready skills"]
    blob = (c["title"] + " " + " ".join(outcomes)).lower()
    skills = sorted({t for t in TECH_TERMS if t in blob})
    first_para = (c.get("content_text", "").split("\n\n")[0] or c.get("short_desc", "")).strip()
    level = {"all_levels": "All levels"}.get(c.get("level", ""), c.get("level") or "All levels")
    return {
        "title": c["title"],
        "url": c["url"],
        "price_usd": c.get("price"),
        "list_price_usd": c.get("regular_price"),
        "lessons": lesson_count,
        "level": level,
        "instructor": c.get("instructor") or "Skillzversity instructor",
        "category": "Data Analytics",
        "blurb": c.get("short_desc", ""),
        "description": first_para,
        "outcomes": outcomes[:8],
        "careers": careers[:4],
        "prerequisites": f"Listed as {level} on the course page; computer or phone with internet.",
        "projects": " ".join(projects_items[:3]) or "Project-based practice throughout the course.",
        "modules": modules,
        "skills": skills,
        "duration_hours": None,
    }


def sync_catalogue(kb: dict, export: dict) -> dict:
    """Update kb in place from the export; return catalogue diff details.

    The export is authoritative: courses absent from it are REMOVED from
    the KB (not merely reported — the old report-only behaviour is what
    let a trashed bootcamp keep selling for days, AI-1/AI-10), learning
    paths are scrubbed of removed-course references, and bundles are
    synced from the live store.
    """
    diff = {"price_changes": [], "courses_added": [], "courses_removed": [],
            "absent_topics_removed": [], "lesson_count_changes": [],
            "bundles_synced": 0}
    lesson_counts: dict[int, int] = {}
    for l in export["lessons"]:
        lesson_counts[l["course_id"]] = lesson_counts.get(l["course_id"], 0) + 1

    live_by_slug = {c["slug"]: c for c in export["courses"]}
    trashed_titles = {(t.get("title") or "").lower() for t in export.get("trashed_courses", [])}
    known_slugs = set()
    kept_courses = []
    removed_titles: list[str] = []
    for course in kb.get("courses", []):
        slug = _slug_of(course.get("url", ""))
        known_slugs.add(slug)
        live = live_by_slug.get(slug)
        if not live:
            removed_titles.append(course["title"])
            diff["courses_removed"].append({
                "course": course["title"],
                "trashed": course["title"].lower() in trashed_titles,
            })
            continue  # actually removed below (not appended to kept_courses)
        kept_courses.append(course)
        if live.get("price") is not None and course.get("price_usd") != live["price"]:
            diff["price_changes"].append({
                "course": course["title"], "old": course.get("price_usd"), "new": live["price"],
            })
            course["price_usd"] = live["price"]
        if live.get("regular_price") is not None:
            course["list_price_usd"] = live["regular_price"]
        n = lesson_counts.get(live["id"], course.get("lessons"))
        if n != course.get("lessons"):
            diff["lesson_count_changes"].append(
                {"course": course["title"], "old": course.get("lessons"), "new": n})
            course["lessons"] = n
    kb["courses"] = kept_courses

    # Scrub learning paths + site gaps of removed-course references so a
    # removed course cannot survive as a path step, an "alternative", or
    # a stale gap note.
    if removed_titles:
        # Match on name variants too ("2026 Bootcamp page…" must scrub
        # just like the full title does).
        phrases = _removed_course_phrases(export) or removed_titles
        phrases_low = [p.lower() for p in phrases] + [t.lower() for t in removed_titles]
        for path in kb.get("learning_paths", []):
            path["steps"] = [s for s in path.get("steps", []) if s.get("course") not in removed_titles]
            alt = path.get("alternative", "")
            if alt and any(t in alt.lower() for t in phrases_low):
                path.pop("alternative", None)
        gaps = kb.get("site_gaps_for_chris", [])
        if isinstance(gaps, list):
            kb["site_gaps_for_chris"] = [
                g for g in gaps
                if not any(t in str(g).lower() for t in phrases_low)
            ]

    # Add newly published courses (grounded entries from their own pages).
    for slug, live in live_by_slug.items():
        if slug not in known_slugs:
            entry = _new_course_entry(live, lesson_counts.get(live["id"], 0))
            kb.setdefault("courses", []).append(entry)
            diff["courses_added"].append({
                "course": live["title"], "price_usd": live.get("price"),
                "lessons": entry["lessons"], "url": live["url"],
            })

    # Sync bundles from the live store (AI-7): name, USD prices, product
    # link, and the published courses each bundle includes.
    bundles = []
    for b in export.get("bundles", []):
        # Product marketing copy can carry earnings-flavoured claims
        # ("land a high-paying job"); Atlas must not repeat those as
        # promises, so promise-shaped sentences are dropped from blurbs.
        blurb = b.get("blurb") or ""
        blurb = " ".join(
            s.strip() for s in re.split(r"(?<=[.!?])\s+", blurb)
            if s.strip() and not re.search(r"(high-paying|guarantee|skyrocket|earn\s*\$|make money)", s, re.I)
        )[:400]
        bundles.append({
            "title": b.get("title", ""),
            "price_usd": b.get("price"),
            "list_price_usd": b.get("regular_price"),
            "url": b.get("url", ""),
            "courses": b.get("courses", []),
            "blurb": blurb,
        })
    if bundles or "bundles" in export:
        kb["bundles"] = bundles
        diff["bundles_synced"] = len(bundles)

    # Drop absent_topics contradicted by the live catalogue (courses and
    # bundles both count as coverage).
    live_blob = " ".join(
        (c["title"] + " " + " ".join(c.get("skills", []))).lower() for c in kb.get("courses", [])
    ) + " " + " ".join(b["title"].lower() for b in kb.get("bundles", []))
    kept = []
    for a in kb.get("absent_topics", []):
        topic = a["topic"].lower()
        covered = topic in live_blob or all(w in live_blob for w in topic.split())
        if covered:
            diff["absent_topics_removed"].append(a["topic"])
        else:
            kept.append(a)
    kb["absent_topics"] = kept
    return diff


# ---------------------------------------------------------------------------
# Diffing
# ---------------------------------------------------------------------------

def _chunk_hash(chunk: dict) -> str:
    return hashlib.sha256(chunk.get("text", "").encode("utf-8")).hexdigest()[:16]


def diff_indexes(old: dict | None, new: dict) -> dict:
    def lesson_map(idx: dict | None) -> dict[str, str]:
        out: dict[str, str] = {}
        if not idx:
            return out
        for ch in idx.get("chunks", []):
            key = ch["id"].rsplit(":", 1)[0]
            out[key] = out.get(key, "") + _chunk_hash(ch)
        return out

    old_map, new_map = lesson_map(old), lesson_map(new)
    new_keys = sorted(set(new_map) - set(old_map))
    removed_keys = sorted(set(old_map) - set(new_map))
    changed_keys = sorted(k for k in set(new_map) & set(old_map) if new_map[k] != old_map[k])

    def describe(keys: list[str], idx: dict) -> list[dict]:
        by_key = {}
        for ch in idx.get("chunks", []):
            by_key.setdefault(ch["id"].rsplit(":", 1)[0], ch)
        return [{"id": k, "course": by_key[k]["course"], "lesson": by_key[k]["lesson"]}
                for k in keys if k in by_key]

    return {
        "new_lessons": describe(new_keys, new),
        "changed_lessons": describe(changed_keys, new),
        "removed_lessons": describe(removed_keys, old or new),
    }


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="export and report only; write nothing")
    parser.add_argument("--export-file", help="rebuild from a saved export JSON instead of SSH")
    args = parser.parse_args()

    if args.export_file:
        export = json.loads(Path(args.export_file).read_text(encoding="utf-8"))
        log(f"loaded export from {args.export_file}")
    else:
        log(f"exporting from {SSH_HOST} ({DOCROOT}) read-only…")
        export = ssh_export()

    new_index = build_index(export)
    stats = new_index["stats"]
    log(
        f"index built: {len(new_index['courses'])} courses, {stats['lessons_total']} lessons "
        f"({stats['lessons_with_text']} with text, {stats['lessons_video_only']} video-only, "
        f"{stats['lessons_assignment']} assignments), {stats['articles']} articles, "
        f"{len(new_index['chunks'])} chunks ({stats['quiz_chunks_excluded']} quiz chunks excluded)"
    )

    old_index = None
    if INDEX_PATH.exists():
        try:
            old_index = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        except ValueError:
            log("existing lessons_index.json unreadable; treating as first build")

    kb = json.loads(KNOWLEDGE_PATH.read_text(encoding="utf-8"))
    catalogue_diff = sync_catalogue(kb, export)
    lesson_diff = diff_indexes(old_index, new_index)
    diff = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "dry_run": args.dry_run,
        "counts": {
            "courses": len(new_index["courses"]),
            "lessons": stats["lessons_total"],
            "chunks": len(new_index["chunks"]),
            "articles": stats["articles"],
        },
        **lesson_diff,
        **catalogue_diff,
    }
    log(
        f"diff: +{len(lesson_diff['new_lessons'])} new, ~{len(lesson_diff['changed_lessons'])} changed, "
        f"-{len(lesson_diff['removed_lessons'])} removed lessons; "
        f"{len(catalogue_diff['price_changes'])} price changes; "
        f"courses added: {[c['course'] for c in catalogue_diff['courses_added']]}; "
        f"courses REMOVED: {catalogue_diff['courses_removed']}; "
        f"bundles synced: {catalogue_diff.get('bundles_synced', 0)}; "
        f"absent topics removed: {catalogue_diff['absent_topics_removed']}"
    )
    if catalogue_diff["courses_removed"]:
        log("REMOVAL ALERT: courses left the catalogue — marketing change_alerts will draft the member note (trashed courses get support-directed copy, never a lifetime-access claim).")

    if args.dry_run:
        print(json.dumps(diff, indent=2, ensure_ascii=False))
        log("dry-run: nothing written")
        return 0

    kb["generated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    kb["source"] = f"{SITE} (WP-CLI read-only export via refresh_knowledge.py)"
    _atomic_write_json(INDEX_PATH, new_index)
    _atomic_write_json(KNOWLEDGE_PATH, kb)
    _atomic_write_json(DIFF_PATH, diff)
    log(f"wrote {INDEX_PATH.name}, {KNOWLEDGE_PATH.name}, {DIFF_PATH.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
