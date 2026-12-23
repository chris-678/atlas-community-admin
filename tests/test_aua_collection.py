#!/usr/bin/env python3
"""Tests for Atlas Ask Us Anything collection (Dec 20-26, 2026).

Run:  cd ~/workspace/community-admin/bot && python3 ../tests/test_aua_collection.py
No network, no Telegram sends: collection writes to a temp tracker.
"""
import csv
import os
import sys
import tempfile
from pathlib import Path

os.environ.pop("GEMINI_API_KEY", None)
os.environ["ATLAS_AUA_FORCE"] = "1"
BOT = Path(__file__).resolve().parent.parent / "bot"
sys.path.insert(0, str(BOT))

import telegram_admin as ta  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"[{name}] {'OK' if ok else 'FAIL'} {detail}")
    if not ok:
        FAILURES.append(name)


tmp = tempfile.mkdtemp()
tracker = os.path.join(tmp, "question-tracker.csv")
os.environ["ATLAS_AUA_TRACKER"] = tracker

dm = {"id": 111, "type": "private"}
group = {"id": -1002376254229, "type": "supergroup", "title": "Hub"}
ada = {"id": 42, "username": "ada_learns", "first_name": "Ada"}
bola = {"id": 43, "first_name": "Bola"}

check("q-detect-question-mark", ta._aua_is_question("How do I get remote data jobs?"))
check("q-detect-ask-prefix", ta._aua_is_question("ASK how do I price freelance work"))
check("q-detect-question-word", ta._aua_is_question("What should I learn first for marketing"))
check("q-reject-greeting", not ta._aua_is_question("hi"))
check("q-reject-statement", not ta._aua_is_question("I finished the Excel course today"))
check("strip-ask", ta._aua_question_text("ASK: How do I start?") == "How do I start?")
check("strip-slash-ask", ta._aua_question_text("/ask How do I start?") == "How do I start?")

ack = ta._aua_collect(dm, ada, "ASK How do I get my first remote data job?")
check("dm-collected-ack", ack == ta.AUA_ACK, str(ack))
rows = list(csv.DictReader(open(tracker, encoding="utf-8")))
check("dm-row", len(rows) == 1 and rows[0]["channel"] == "telegram_dm"
      and rows[0]["asker_handle"] == "@ada_learns"
      and rows[0]["question_verbatim"] == "How do I get my first remote data job?"
      and rows[0]["status"] == "collected" and rows[0]["replied"] == "yes",
      str(rows))

ack2 = ta._aua_collect(dm, ada, "ASK How do I get my first remote data job?")
rows = list(csv.DictReader(open(tracker, encoding="utf-8")))
check("dm-duplicate", ack2 == ta.AUA_ACK_DUP and len(rows) == 1, str(ack2))

ack3 = ta._aua_collect(group, bola, "What is the best way to learn Power BI?")
rows = list(csv.DictReader(open(tracker, encoding="utf-8")))
check("group-collected", ack3 == ta.AUA_ACK and len(rows) == 2
      and rows[1]["channel"] == "telegram_group"
      and rows[1]["asker_handle"] == "Bola", str(rows[-1]))

ack4 = ta._aua_collect(dm, bola, "I can't access my course after login, please help?")
rows = list(csv.DictReader(open(tracker, encoding="utf-8")))
check("support-flows-to-help", ack4 is None and len(rows) == 3
      and rows[2]["status"] == "support" and rows[2]["replied"] == "no",
      str(rows[-1]))

ack5 = ta._aua_collect(dm, ada, "thank you so much")
rows = list(csv.DictReader(open(tracker, encoding="utf-8")))
check("non-question-ignored", ack5 is None and len(rows) == 3)

print("FAILURES:", FAILURES or "none")
sys.exit(1 if FAILURES else 0)
