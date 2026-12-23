# Marketing engine — cadence, approval flow, guardrails

Capability 3 for the Skillzversity community admins. The bots act as a
confident, warm marketer for careers and futures — **inside honesty
guardrails, and draft-first**: nothing posts publicly until Chris approves
the exact text (until he deliberately grants a higher autonomy level below).

Engine: `marketing.py` (stdlib only). Data: `knowledge.json` (catalogue),
`reviews.json` (23 approved on-site reviews, verbatim), `coupons.json`
(WooCommerce coupon verification), `jobs.py`/`jobs_cache.json` (Capability 2),
`last_refresh_diff.json` (Capability 1).

## Voice: Atlas — Career Pathfinder

All marketing copy speaks as **Atlas** (Chris, 2026-12-15): display
"Atlas • Skillzversity", Telegram `@Atlasbot` (Telegram requires bot
usernames to end in "bot" — the display name, description and Atlas's
self-introduction carry no "bot"), Discord simply "Atlas" (the platform BOT
tag is automatic).
Atlas is warm, sharp, and career-focused — a closer who sells the future the
learner is building toward, with "Atlas here from Skillzversity" intros,
pathfinder takes on jobs and next steps, and a "— Atlas, your Skillzversity
guide" sign-off. If asked directly whether she is AI/human, Atlas answers
honestly: *"I'm Atlas, Skillzversity's AI guide — happy to help either way."*
She never claims to be human and never impersonates Chris or an instructor.
Guardrails below apply unchanged — Atlas's confidence comes from real facts,
real reviews, and real prices, never hype.

## Commands

Admin-only (drafts go to the Telegram admin chat / Discord mod-log, never
straight to the group):

| Command | Draft produced |
|---|---|
| `/spotlight [course words]` | Course spotlight (rotates if no course named) |
| `/digest` | Monday weekly digest (wins + jobs + spotlight + study tip) |
| `/proof` | Social-proof post quoting one real review verbatim |
| `/promo` | Coupon promo — only if a verified live coupon exists |
| `/alerts` | New-course / price-change / new-lesson alerts from the refresh diff |

Members keep `/jobs` and normal Q&A. Non-admins using admin commands get a
polite refusal. Admin identity: `TELEGRAM_ADMIN_USER_IDS` /
`DISCORD_ADMIN_USER_IDS` env lists (Telegram admin chat and Discord guild
owner/administrators also count).

CLI (same engine, for cron/manual drafting):
`python3 marketing.py spotlight|digest|proof|promo|alerts [--platform telegram|discord] [--course "…"] [--index N] [--raw]`

## Proposed cadence (Chris to confirm times/channels)

| Post | Cadence | Draft ready | Notes |
|---|---|---|---|
| Jobs digest | Daily | 08:00 NST | `jobs.py format_digest` (Capability 2); marketing adds skill→course tie-ins |
| Weekly digest | Mondays | 09:00 NST | `weekly_digest()` — wins, jobs corner, spotlight, study tip |
| Course spotlight | 3×/week (Mon/Wed/Fri) | 10:00 NST | Rotates all 15 courses; career framing first |
| Social proof | 2×/week (Tue/Thu) | 12:00 NST | Rotates 14 substantive 4–5★ reviews; verbatim quotes |
| Change alerts | On refresh diff | right after refresh | New course / price change / new lessons only |
| Coupon promo | Only while a coupon is verified live | — | Currently none (see below) |

Times are proposals in Chris's timezone (America/St_Johns); the VPS cron
suggestions below generate **drafts for approval**, they do not post.

## Approval flow

1. Draft generated (command or cron) → sent to admin chat / mod-log with
   header `[DRAFT — awaiting Chris approval]` plus source notes (price
   source, review URL/date, jobs source).
2. Chris approves as-is, edits, or rejects. Edits keep guardrails: prices,
   quotes and terms must still match the source files.
3. Approved text is posted by Chris (or, at higher autonomy, by the bot's
   posting step). `marketing.post_public()` is stubbed: it refuses unless
   `MARKETING_AUTO_POST=1` **and** the draft carries explicit approval.
4. Every draft request is written to `action-log.jsonl` (`marketing-draft`).

### Autonomy levels (Chris picks; default is L0)

- **L0 — Draft only (current).** Bot drafts; Chris posts. Safest launch.
- **L1 — Approve-to-post.** Chris taps approve in admin chat; bot posts the
  approved text. Requires wiring the approval tap → posting step.
- **L2 — Pre-approved categories.** Spotlights/proof/digests auto-post on
  cadence; promos and price alerts still need per-post approval.
- **L3 — Full autonomy.** Not recommended: promos/prices should always have
  a human glance, because a stale price or expired coupon is a trust hit.

Recommendation: launch at L0 for 1–2 weeks, move to L1 once draft quality is
proven, consider L2 for spotlight/proof only.

## VPS cron suggestions (draft generation only)

Run from the bot directory on the VPS. These write drafts to files / the
admin review flow; none of them post publicly.

```cron
# Jobs cache refresh (Capability 2 owns the fetcher; keep its schedule)
# Catalogue refresh (Capability 1) — run alerts immediately after, because
# the next refresh overwrites last_refresh_diff.json.
5 7 * * *  cd /opt/skillzversity-admin && python3 refresh_knowledge.py && python3 marketing.py alerts >> drafts/alerts-$(date +\%F).txt
# Daily jobs digest draft
0 8 * * *  cd /opt/skillzversity-admin && python3 -c "import jobs; print(jobs.format_digest(platform='telegram'))" >> drafts/jobs-$(date +\%F).txt
# Monday weekly digest draft
0 9 * * 1  cd /opt/skillzversity-admin && python3 marketing.py digest >> drafts/weekly-$(date +\%F).txt
# Spotlights Mon/Wed/Fri, proof Tue/Thu (rotation state persists)
0 10 * * 1,3,5 cd /opt/skillzversity-admin && python3 marketing.py spotlight >> drafts/spotlight-$(date +\%F).txt
0 12 * * 2,4   cd /opt/skillzversity-admin && python3 marketing.py proof >> drafts/proof-$(date +\%F).txt
# Coupon re-verification reminder (manual read-only check; see coupons.json)
0 9 1 * *  echo "Re-verify WooCommerce coupons into coupons.json" | mail -s "Skillzversity coupon check" support@skillzversity.com
```

Adjust paths/times to the deployment. If drafts should land directly in the
Telegram admin chat instead of files, the admin runs `/spotlight` etc. — or
wire a small notifier later (L1).

## Guardrails (enforced in code, tested in `--self-test`)

- Atlas identity honesty: Atlas is Skillzversity's AI guide and says so when
  asked directly ("I'm Atlas, Skillzversity's AI guide — happy to help either
  way"). No "bot" in her display name, description, or self-introduction;
  the Telegram username `@Atlasbot` carries the suffix only because
  Telegram mandates it for bot usernames.
- Sell careers/futures; real instructors lead. Never "learn from AI tutors"
  (the in-course AI assistant is a support feature, not the teacher).
- Zero hype: no fake scarcity, countdowns, "hurry/act now/last chance",
  invented discounts, deadlines, or prices; no guaranteed-employment claims.
- Every `$` figure in a draft must exist in `knowledge.json` (catalogue or
  course-page list price). No "% off" math is ever computed.
- Reviews quoted **verbatim** from `reviews.json` (fetched from the public
  course pages; spelling/typos untouched), author exactly as shown on site,
  with course link. Only substantive 4–5★ reviews rotate as proof; the one
  1★ review stays in the file for an honest record and is never used as praise.
- Promos only for coupons verified live in `coupons.json`, re-checked
  against expiry at draft time. **Current status (verified 2026-12-16):
  no live coupon.** `workshop2.0` exists (100% percent, Excel + Bootcamp)
  but expired 2026-03-31 23:59 UTC, so `/promo` honestly returns no draft.
  To run a workshop promo, Chris extends/recreates the coupon in
  WooCommerce, then `coupons.json` is re-verified before any promo draft.
- Prices quote USD + point to the site currency toggle (NGN/CAD/EUR/GBP);
  figures are never converted by the bot.
- Lengths are platform-safe (Telegram 4096, Discord 2000); fitting shrinks
  optional bulk (jobs count, tie-ins, blurb) and never cuts a review quote
  or drops the spotlight/study-tip sections.
- Change alerts only announce what the refresh diff proves, and price
  alerts only when the new price matches the refreshed catalogue. Baseline
  lesson floods (first index build) are suppressed.
- Draft-first always at L0/L1: admin header on every draft, public posting
  stubbed behind `MARKETING_AUTO_POST` (default off).

## Sample drafts (real engine output, 2026-12-16)

### Spotlight (Telegram, admin form)

```
[DRAFT — awaiting Chris approval]
Kind: spotlight · Platform: telegram
Course: Data Analysis with Microsoft Excel
Price source: knowledge.json catalogue (live site fetch)
URL: https://skillzversity.com/courses/data-analysis-with-microsoft-excel/

— — — post text below — — —

COURSE SPOTLIGHT: DATA ANALYSIS WITH MICROSOFT EXCEL

Atlas here from Skillzversity — your career pathfinder in this community. Building toward work as a Data Analyst (first data skill)? This is one of the steps that gets you there — 78 project-based lessons with Awesome Emmanuel, taught step by step by a real instructor.

Made for: Data Analyst (first data skill); Office professional working faster in spreadsheets; Aspiring analyst building toward Power BI, SQL and Python

WHAT YOU'LL BE ABLE TO DO
• Excel fundamentals for analysis: data types, structured datasets, formatting, conditional formatting and protection
• Core functions: IF, SUMIF, COUNTIF and multi-condition versions, text and date functions, error handling, lookups with VLOOKUP, XLOOKUP…
• Data cleaning: duplicates and blanks, Text to Columns, data validation, searchable dropdowns, missing records

Projects you'll build: Real-world sales performance analysis (descriptive, diagnostic, predictive and prescriptive views) and a capstone project you can show in a portfolio or discuss in interviews.

Price: $13.99 USD (course page list price $50.00) — the site also shows NGN/CAD/EUR/GBP via the currency toggle.
Lifetime access, a verifiable certificate when you pass the final assessment, and short quizzes after lessons so the learning sticks.

Start with the free preview lesson — no commitment, just feel the pace: https://skillzversity.com/courses/data-analysis-with-microsoft-excel/

Tell me the career you're aiming for and I'll map this into your path — that's my favourite part of the job.
— Atlas, your Skillzversity pathfinder
```

### Social proof (Telegram, post text)

```
FROM A SKILLZVERSITY LEARNER

Atlas here from Skillzversity. I could talk about our courses all day — but our learners say it better:

“Honestly this course is worth everything! I never knew Excel has such functions and thank God for our Couch Mr. Awesome Emmanuel because he took time to break everything bit by bit. Thank you Skillversity for putting up this program.”

— Ezemba Victor Nnaemeka, on Data Analysis with Microsoft Excel (5/5)

Read more learner reviews and try the free preview lesson: https://skillzversity.com/courses/data-analysis-with-microsoft-excel/

Want a path like theirs? Tell me your goal and I'll point you to the right first step.
— Atlas, your Skillzversity pathfinder
```

### Weekly digest (Telegram, post text — week of Dec 14, 2026)

```
SKILLZVERSITY WEEKLY — WEEK OF DECEMBER 14, 2026

Atlas here from Skillzversity with your Monday roundup: learner wins, fresh roles, one course to explore, and a study tip.

LEARNER WINS

“I feel great because I learned so many new things I never knew were possible in Excel. The clarity of the lectures made everything easy to understand. Thank you so much.”

— Oladosu Adekunle, on Data Analysis with Microsoft Excel (5/5)

More reviews + free preview: https://skillzversity.com/courses/data-analysis-with-microsoft-excel/

JOBS CORNER

• Senior Power BI Consultant (m/w/d) — Datasolut Gmbh (Köln)
  Matches: Business Intelligence (BI) Analyst Path · https://www.arbeitnow.com/jobs/companies/datasolut-gmbh/senior-power-bi-consultant-koln-25206
• Financial Analyst — Transfr (Remote)
  Matches: Finance Analyst Path · https://remoteOK.com/remote-jobs/remote-financial-analyst-transfr-1138847
• Junior Product Manager & Business Analyst (m/w/d) — Doo (München)
  Matches: Data Analyst Path (beginner to job-ready) · https://www.arbeitnow.com/jobs/companies/doo/junior-product-manager-business-analyst-munchen-157256
Listings from public job boards — always check the posting itself before applying; roles can close early and no outcome is guaranteed.

Atlas's pathfinder take — skills in these listings that you can build here:
• “Senior Power BI Consultant (m/w/d)” — the Business Intelligence (BI) Analyst Path covers its skills in Business Intelligence with Power BI ($13.99 USD, 21 lessons): https://skillzversity.com/courses/business-intelligence-with-power-bi/
• “Financial Analyst” — the Finance Analyst Path covers its skills in Financial Analysis, Accounting & Modeling with Microsoft Excel ($25.00 USD, 57 lessons): https://skillzversity.com/courses/financial-analysis-accounting-amp-modeling-with-microsoft-excel/
• This role asks for dashboard — the Data Analyst Path (beginner to job-ready) covers it in Data Analysis with Microsoft Excel ($13.99 USD, 78 lessons): https://skillzversity.com/courses/data-analysis-with-microsoft-excel/

COURSE SPOTLIGHT

Data Analysis with Microsoft Excel — 78 lessons with Awesome Emmanuel, $13.99 USD. Master Excel data analysis in 78 project-based lessons: formulas, cleaning, PivotTables, dashboards and internship-style practice for job-ready skills.

Free preview lesson: https://skillzversity.com/courses/data-analysis-with-microsoft-excel/

STUDY TIP

Steady beats rushed: course pages suggest about 30 minutes a day. Lessons are bite-size and access is lifetime, so a small daily session compounds fast.

What are you learning this week? Tell me your goal and I'll point you to the right next step.

— Atlas, your Skillzversity pathfinder
```

### Upsell (after a course Q&A about Excel)

```
Atlas's pathfinder take — natural next step on the Data Analyst Path (beginner to job-ready): Database Management with MySQL ($13.99 USD, 46 lessons) — SQL from installation to joins, views and stored procedures — the querying skill analyst interviews test. Free preview lesson here: https://skillzversity.com/courses/database-management-with-mysql/
```

## Decisions Chris must make

1. **Autonomy level** — stay L0 (draft only) or move to L1 approve-to-post?
   Recommendation: L0 for 1–2 weeks, then L1.
2. **Digest/cadence times** — confirm or adjust the proposed NST times and
   days (jobs 08:00 daily, weekly Mon 09:00, spotlight Mon/Wed/Fri 10:00,
   proof Tue/Thu 12:00).
3. **Channels** — which Telegram group / Discord channels receive approved
   posts, and confirm admin-chat / mod-log destinations for drafts.
4. **Admin IDs** — provide Telegram/Discord user IDs for
   `TELEGRAM_ADMIN_USER_IDS` / `DISCORD_ADMIN_USER_IDS`.
5. **Coupon** — `workshop2.0` is expired (2026-03-31). Extend/recreate it
   in WooCommerce if a live workshop promo is wanted; marketing stays
   promo-free until re-verified.
6. **Review rotation** — confirm the 14-review substantive pool and the
   verbatim-with-typos policy (e.g. "Couch" stays, because quotes are exact).
