#!/usr/bin/env python3
"""Regression tests for the 2026-12-18 AI QA defects (AI-1, AI-5..AI-8, AI-10).

Run:  cd ~/workspace/community-admin/bot && python3 ../tests/test_ai_regressions.py
Exit code 0 = all pass. No network, no Telegram sends, no Gemini calls
(deterministic paths only; GEMINI_API_KEY is forced off for the run).
"""
import json
import os
import sys
from pathlib import Path

os.environ.pop("GEMINI_API_KEY", None)
BOT = Path(__file__).resolve().parent.parent / "bot"
sys.path.insert(0, str(BOT))

import admin_core as core  # noqa: E402
import jobs as jobs_engine  # noqa: E402
import marketing as mkt  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"[{name}] {'OK' if ok else 'FAIL'} {detail}")
    if not ok:
        FAILURES.append(name)


kb = core.load_knowledge()
mod = core.Moderation()

# --- AI-1: bootcamp absent everywhere -----------------------------------
titles = [c["title"] for c in kb["courses"]]
check("ai1-kb-14-courses", len(titles) == 14 and not any("bootcamp" in t.lower() for t in titles), str(len(titles)))
check("ai1-path-alternative", not any("bootcamp" in (p.get("alternative") or "").lower() for p in kb["learning_paths"]))
idx = json.loads((BOT / "lessons_index.json").read_text())
bad_chunks = [c["id"] for c in idx["chunks"]
              if "2026 Data Analytics Bootcamp" in c["text"] or "2026-data-analytics-bootcamp" in json.dumps(c)
              or "$145" in c["text"] or "join.slack.com" in c["text"]]
check("ai1-index-clean", not bad_chunks and len(idx["courses"]) == 14, str(bad_chunks[:3]))
check("ai1-jobs-maps", not any("bootcamp" in k.lower() for k in jobs_engine.COURSE_KEYWORDS)
      and not any("bootcamp" in k.lower() for k in jobs_engine.COURSE_TO_PATHS))
cache = jobs_engine.load_cache()
check("ai1-jobs-cache", bool(cache) and not any("bootcamp" in (j.get("matched_course") or "").lower() for j in cache["jobs"]))
coupons = json.loads((BOT / "coupons.json").read_text())
check("ai1-coupon-scope", all(11266 not in c.get("restricted_course_ids", []) for c in coupons["coupons"]))
a = core.fallback_reply("Tell me about the Data Analytics Bootcamp", kb)
check("ai1-bootcamp-refusal", "doesn't currently offer" in a and "$145" not in a and "2026-data-analytics-bootcamp" not in a, a[:80])
a = core.fallback_reply("Do I get a certificate?", kb)
check("ai1-cert-no-bootcamp", "bootcamp" not in a.lower() and "70% pass mark" in a, a[:80])
a = core.fallback_reply("I want to become a data analyst", kb)
check("ai1-goal-no-bootcamp", "bootcamp" not in a.lower() and "$145" not in a)
try:
    mkt.spotlight(course="Data Analytics Bootcamp", kb=kb)
    check("ai1-spotlight-refused", False, "spotlight produced a draft")
except ValueError:
    check("ai1-spotlight-refused", True)
upsell = mkt.upsell({"job": {"title": "Data Analyst Intern", "matched_course": "2026 Data Analytics Bootcamp (Certificate Access)",
                              "matched_path": "Data Analyst Path (beginner to job-ready)"}}, kb=kb) if hasattr(mkt, "upsell") else None
check("ai1-upsell-no-bootcamp", upsell is None or "bootcamp" not in upsell.text.lower())

# --- AI-5: guarantee questions get the denial ---------------------------
for q in ("Is an internship guaranteed after finishing?",
          "Will finishing guarantee me a job?",
          "Do you guarantee job placement?",
          "How much will I earn after this course?"):
    a = core.fallback_reply(q, kb)
    d = core.handle_message(core.Incoming("telegram", "g1", "gu1", "Test", q), mod, kb)
    ok = ("does not guarantee" in a or "can't promise" in a) and "Hey, welcome" not in a and d.action == "reply" and "guarantee" in d.text.lower() or "can't promise" in d.text.lower()
    check(f"ai5-denial:{q[:28]}", bool(ok), a[:70])
check("ai5-greeting-word-boundary", core.GREETING_RE.search("internship") is None and core.GREETING_RE.search("hi there") is not None)
check("ai5-model-net", core._model_promises_guarantee("We guarantee you a job after this course.")
      and not core._model_promises_guarantee("Skillzversity does not guarantee a job."))

# --- AI-6: routing -------------------------------------------------------
a = core.fallback_reply("How much is the Power BI course in naira?", kb)
check("ai6-powerbi-core", "Business Intelligence with Power BI" in a and "$13.99" in a and "$20.00" not in a, a[:80])
a = core.fallback_reply("What will I learn in the Power BI DAX course?", kb)
check("ai6-dax-stays-dax", "Power BI DAX & Projects" in a and "$20.00" in a, a[:80])
a = core.fallback_reply("I'm a beginner, what next after Excel?", kb)
check("ai6-next-after-excel", "Database Management with MySQL" in a and "next step" in a.lower(), a[:80])
a = core.fallback_reply("I finished the MySQL course, what should I do next?", kb)
check("ai6-next-after-mysql", "Internship" in a, a[:80])

# --- AI-7: bundles + no internal-note leak -------------------------------
check("ai7-bundles-in-kb", len(kb.get("bundles", [])) == 8)
a = core.fallback_reply("Do you have a digital marketing bundle?", kb)
check("ai7-dm-bundle", "Digital Marketing Bundle" in a and "$10.00" in a, a[:80])
a = core.fallback_reply("What bundles do you offer?", kb)
check("ai7-bundle-list", "3 in 1" in a and "Ultimate Graphic" in a, a[:80])
a = core.fallback_reply("Do you have a machine learning course?", kb)
check("ai7-no-internal-leak", "Do not quote" not in a and "internal" not in a.lower() and "don't currently have" in a.lower(), a[:80])
a = core.fallback_reply("How much is the Excel data analysis course?", kb)
check("ai7-course-not-bundle-hijack", "Data Analysis with Microsoft Excel" in a and "$13.99" in a)

# --- AI-8: certificate wording ------------------------------------------
CERT = "Complete every lesson and pass every quiz (70% pass mark); your verifiable certificate is then issued automatically."
check("ai8-kb-cert", CERT in kb["study_guidance"]["certificates"])
a = core.fallback_reply("Do I get a certificate for the Excel course?", kb)
check("ai8-answer-cert", "pass every quiz (70% pass mark)" in a and "final assessment" not in a.lower(), a[:80])
spot = mkt.spotlight(index=0, kb=kb)
check("ai8-marketing-cert", "pass every quiz (70% pass mark)" in spot.text and "final assessment" not in spot.text.lower())

# --- AI-10: refresh diff + trashed alert copy ----------------------------
# The real diff holds a trashed removal only on the run that removes the
# course (2026-12-18 Bootcamp); later clean refreshes overwrite it with
# []. So assert the rules, not that day's state: (1) every real removal
# carries the trashed flag; (2) every real trashed alert obeys the copy
# rules; (3) a synthetic diff exercises the trashed-copy path every run.
diff = json.loads((BOT / "last_refresh_diff.json").read_text())
removed = diff.get("courses_removed", [])
check("ai10-diff-trashed-flag", all(isinstance(r, dict) and "trashed" in r for r in removed), str(removed)[:90])
alerts = mkt.change_alerts(kb=kb)
trashed_alerts = [x for x in alerts if x.meta.get("Trashed") == "True"]
check("ai10-trashed-alert-copy",
      all("lifetime access" not in x.text.lower() and "support@skillzversity.com" in x.text for x in trashed_alerts),
      f"real trashed alerts: {len(trashed_alerts)}")
import tempfile  # noqa: E402
fixture = {"courses_added": [], "price_changes": [], "new_lessons": [],
           "courses_removed": [{"course": "Fixture Trashed Course", "trashed": True},
                               {"course": "Fixture Unlisted Course", "trashed": False}]}
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
    json.dump(fixture, fh)
    fixture_path = Path(fh.name)
try:
    fx = mkt.change_alerts(kb=kb, diff_path=fixture_path)
finally:
    fixture_path.unlink(missing_ok=True)
fx_trashed = [x for x in fx if x.meta.get("Trashed") == "True"]
fx_unlisted = [x for x in fx if x.meta.get("Trashed") == "False"]
check("ai10-trashed-fixture", len(fx_trashed) == 1 and len(fx_unlisted) == 1
      and "Fixture Trashed Course" in fx_trashed[0].text
      and "lifetime access" not in fx_trashed[0].text.lower()
      and "support@skillzversity.com" in fx_trashed[0].text
      and "lifetime access" in fx_unlisted[0].text.lower())

# --- Prices = DB truth (audit 2026-12-18) --------------------------------
EXPECTED = {
    "Business Intelligence with Power BI": 13.99,
    "Data Analysis with Microsoft Excel": 13.99,
    "Power BI DAX & Projects – Power BI Internship": 20.00,
    "Data Analysis with Python Programming": 14.99,
    "The Project Management Course: Beginner to PROject Manager": 50.00,
}
prices_ok = all(next(c for c in kb["courses"] if c["title"] == t)["price_usd"] == p for t, p in EXPECTED.items())
check("prices-db-truth", prices_ok)

print("REGRESSIONS", "PASSED" if not FAILURES else f"FAILED ({len(FAILURES)}): {FAILURES}")
raise SystemExit(0 if not FAILURES else 1)
