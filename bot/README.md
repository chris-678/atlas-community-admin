# Skillzversity Community Admin Bots

Telegram + Discord community admin bots sharing one core (`admin_core.py`):
natural persona, catalogue-grounded answers, warn→escalate moderation,
full action logging. Slack is a later phase (see `../deployment-plan.md` §5).

## Files

| File | Purpose |
|---|---|
| `admin_core.py` | Persona loading, knowledge, spam heuristics, moderation ladder, Gemini client + FAQ fallback, reply engine, action log, self-test |
| `telegram_admin.py` | Telegram long-polling bot (stdlib only) |
| `discord_admin.py` | Discord gateway bot (discord.py) |
| `knowledge.json` | Course catalogue + FAQs + rules, seeded live from skillzversity.com; auto-refreshed every 6h at runtime |
| `persona.md` | Persona spec: voice, honesty rule, sample exchanges |
| `config.example.env` | Environment template (no real tokens) |

## Mock run (no tokens, no network)

```bash
python3 telegram_admin.py --self-test
python3 discord_admin.py --self-test
```

Both run the shared core self-test: welcome rendering, course-price
grounding, bot-question honesty, spam warning, sensitive-topic escalation,
`/escalate`, plain-chatter ignore, greeting reply. Expected tail:
`SELF-TEST PASSED`.

## Live run

```bash
cp config.example.env .env   # fill tokens via secure entry on the server
set -a; . ./.env; set +a
python3 telegram_admin.py                 # Telegram (no deps)
pip install 'discord.py>=2.3'             # Discord only
python3 discord_admin.py
python3 telegram_admin.py --refresh-knowledge   # manual catalogue refresh
```

AI replies use the Gemini free tier when `GEMINI_API_KEY` is set;
otherwise the deterministic FAQ/catalogue fallback answers. Either way,
course answers come only from `knowledge.json`.

## systemd (VPS 104.207.66.94)

Deploy to `/opt/skillzversity-admin/`, env file `/opt/skillzversity-admin/.env`
(mode 600), then:

```ini
# /etc/systemd/system/skillzversity-telegram-admin.service
[Unit]
Description=Skillzversity Telegram community admin
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/skillzversity-admin
EnvironmentFile=/opt/skillzversity-admin/.env
ExecStart=/usr/bin/python3 /opt/skillzversity-admin/telegram_admin.py
Restart=always
RestartSec=10
User=skillzversity-admin

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/skillzversity-discord-admin.service
[Unit]
Description=Skillzversity Discord community admin
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/skillzversity-admin
EnvironmentFile=/opt/skillzversity-admin/.env
ExecStart=/opt/skillzversity-admin/venv/bin/python /opt/skillzversity-admin/discord_admin.py
Restart=always
RestartSec=10
User=skillzversity-admin

[Install]
WantedBy=multi-user.target
```

```bash
sudo useradd --system --home /opt/skillzversity-admin skillzversity-admin
sudo systemctl daemon-reload
sudo systemctl enable --now skillzversity-telegram-admin
sudo systemctl enable --now skillzversity-discord-admin
journalctl -u skillzversity-telegram-admin -f
```

## Moderation policy (enforced in code)

- Ladder: warning → warning → escalate to Chris. **No autonomous bans,
  kicks, or mutes.** `AUTO_DELETE_SPAM=1` additionally deletes clear spam
  messages (default off).
- Escalates immediately: payment disputes/refunds, harassment, threats,
  personal data, `/escalate` command.
- Plain member chatter is ignored; the bot replies when addressed,
  mentioned, or clearly asked something.
- Every action → `action-log.jsonl` (daily digest to Chris).

## Capability 1 — Full course brain (Atlas)

Atlas answers concept questions from the real course material, not just the
catalogue. `lessons_index.json` holds paragraph-aware chunks (≤1200 chars)
of every public lesson, course page, and Article, exported read-only from
the live platform by `refresh_knowledge.py`. Video lessons have no
transcripts on the platform, so their chunks carry honest lesson/module/
course context and Atlas points members to the video segment instead of
pretending to quote it. Raw Vimeo URLs are never stored or shared. Quiz
chunks are stored `excluded: true` and are never returned; quiz/test
answer requests get a warm refusal plus concept help.

Retrieval (`admin_core.retrieve_lessons`) is stdlib TF-IDF with
IDF-weighted title matching and a subject-term bonus. Covered questions
cite course + lesson; uncovered topics get an honest "isn't something we
teach" plus the nearest real course. With `GEMINI_API_KEY` set, Gemini
answers are grounded in the retrieved excerpts and rejected if they fail
to cite a retrieved lesson/course or mention a non-catalogue price.

### Knowledge refresh (scheduled, AI-10)

A Assistant cron job (`atlas-daily-knowledge-jobs-refresh`, daily ~03:30 UTC,
goal-owned) runs `refresh_knowledge.py`, then `jobs.py --fetch`, then the
regression suite, and reports removals/failures to Chris. Equivalent host
cron:

```bash
30 3 * * * cd /path/to/community-admin/bot && /usr/bin/python3 refresh_knowledge.py >> refresh.log 2>&1 && /usr/bin/python3 jobs.py --fetch >> refresh.log 2>&1
```

`refresh_knowledge.py` SSHes to the VPS (read-only WP-CLI export),
rebuilds `lessons_index.json`, and syncs `knowledge.json` to the live
catalogue: prices, lesson counts, newly published courses added, courses
absent from the live catalogue **removed** (with learning paths scrubbed
of their references and trashed courses flagged in the diff), and
bundles synced from the store. It writes `last_refresh_diff.json`
(new/changed/removed lessons, price changes, courses added/removed with
a `trashed` flag) for the marketing agent; removal alerts for trashed
courses direct legacy students to support and never claim lifetime
access. `--dry-run` reports without writing. Atlas reloads both
`lessons_index.json` and `knowledge.json` automatically when their
mtimes change. The 6-hour in-bot price scrape only updates prices and
never adds/removes courses.

### Supervision (AI-4)

Atlas runs under systemd (`atlas-telegram.service`, `Restart=always`;
unit source in `../service/`). The poll loop catches
`OSError`/`http.client.HTTPException` (including `RemoteDisconnected`)
with backoff, writes a `heartbeat` timestamp to `state.json` on every
successful poll, and `atlas-watchdog.timer` checks unit + heartbeat
every 5 minutes, restarting the bot if either is stale. To reinstall on
a fresh VM: copy `service/atlas-telegram.service`,
`service/atlas-watchdog.{service,timer}` to `/etc/systemd/system/`,
then `systemctl daemon-reload && systemctl enable --now atlas-telegram atlas-watchdog.timer`.

### Regression tests (AI QA 2026-12-18)

```bash
cd ~/workspace/community-admin/bot
python3 ../tests/test_ai_regressions.py   # AI-1/5/6/7/8/10 regressions
python3 telegram_admin.py --self-test     # core behaviour
python3 jobs.py --self-test
python3 marketing.py --self-test
```
