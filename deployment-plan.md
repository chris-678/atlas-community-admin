# Skillzversity Community Admin — Deployment Plan

## Status (2026-12-15, Telegram live deployment)

- **Atlas is deployed on this VM** as systemd unit `atlas-telegram`
  (unit copy: `service/atlas-telegram.service`; logs:
  `logs/atlas-telegram.log`; state: `bot/state.json`). It long-polls
  Telegram through the Assistant credential-surrogate connector
  `custom.telegram-bot` — no raw token in code, env, or logs.
- Bot identity (verified via getMe): **Atlas, @AtlasSkillzBot, id 9126207246**.
- Telegram-side setup done: group privacy **disabled**; Atlas added to
  **"Skillzversity's Training Hub"** (chat id -1002376254229) and promoted
  admin (delete + pin, ban off); Chris (Telegram user id 6826112547) is the
  escalation target and marketing-command admin.
- **Pending:** Chris enters the fresh BotFather token via the secure
  reconnect link (the first token was revoked after a screenshot exposure;
  the reconnect also fixes the credential placement to
  `url_path_segment:/bot{}/{}`, because the original `/bot{}/getMe`
  placement only swapped getMe). Until then the service retries getMe
  every 30s and recovers automatically. On first successful poll it sets
  the bot description/commands automatically.
- Guardrails live: AUTO_DELETE_SPAM=0, MARKETING_AUTO_POST=0, escalations
  to Chris, grounded answers only.
- Live verification checklist once the token lands: group welcome on a new
  member, a lesson question (e.g. pivot tables), /jobs data analyst,
  a spam-link warn, and an escalation reaching Chris's DM.


**Scope (Chris, 2026-12-15): Telegram first, then Discord. Slack is a later phase.**
**Persona rule (Chris, confirmed): natural, human-feeling admin conversation; honest about being an AI assistant if asked directly; never impersonate Chris or another real person; no robotic "as an AI" phrasing volunteered.**

## 1. What the admin does (all platforms)

- Welcomes new members and starts the intro thread.
- Answers course questions from the live Skillzversity catalogue only
  (`bot/knowledge.json`, refreshed from skillzversity.com — never invented
  prices, dates, or contents).
- Keeps the room tidy: spam/link heuristics with a warn → warn → escalate
  ladder. **No autonomous bans, kicks, or mutes.** Message deletion for
  clear spam only if Chris enables `AUTO_DELETE_SPAM=1` (default: warn + log).
- Escalates to Chris immediately: payment disputes/refunds, harassment,
  threats, personal-data exposure, anything involving minors, legal threats.
  Members can also type `/escalate`.
- Ignores plain member chatter — it replies when addressed, mentioned, or
  clearly asked a question, so it never talks over the community.
- Logs every action to `action-log.jsonl` for Chris's review.

### Guardrails at launch

- **Draft-first approvals:** public announcements (launches, promos, schedule
  changes) are drafted by the admin and approved by Chris before posting.
  Everyday Q&A and welcomes run autonomously.
- **No bans/kicks/deletions of members without Chris's approval.** The bot
  warns and escalates; Chris decides.
- **Full action log** reviewed in a daily digest (see §6).
- **Sensitive topics escalate** (above). The bot never asks for card
  details, passwords, or one-time codes.

## 2. Persona spec

- **Name options:** "Skillzversity Admin" (recommended — clear, brand-safe),
  "Skillzversity Team", "SV Community Admin". Username suggestions:
  `@SkillzversityAdminBot` (Telegram), `Skillzversity Admin` (Discord).
  Profile bio line: "Community admin for Skillzversity — course help,
  welcomes and keeping things tidy. Run by the Skillzversity team with AI
  assistance." (Honest at profile level without turning every message into
  a disclaimer.)
- **Tone:** warm, natural, concise; contractions and plain words; members'
  names; one good follow-up question over information dumps; match the
  room's energy. Skillzversity positioning: sell careers, not courses —
  real instructors show learners how to put AI to work.
- **Honesty rule:** if asked "are you a bot/AI/human?", answer honestly and
  warmly. Never claim to be human; never post as Chris.
- Full persona + sample exchanges (welcome, course question, spam warning,
  "are you a bot?", escalation): `bot/persona.md`.

## 3. Telegram (Phase 1 — launch first)

### Architecture

```
Telegram group ──long-polling──> telegram_admin.py (VPS 104.207.66.94, systemd)
                                    ├─ admin_core.py (persona, knowledge, moderation)
                                    ├─ knowledge.json (refreshed every 6h from skillzversity.com)
                                    ├─ Gemini free tier (optional; FAQ fallback without key)
                                    └─ action-log.jsonl ──> daily digest to Chris
Escalations ──> TELEGRAM_ADMIN_CHAT_ID (Chris's DM with the bot or a private mod group)
```

Long-polling (not webhook) at launch: no public endpoint, no TLS plumbing,
works behind the existing server setup. Switch to webhook later only if
message volume demands it.

### Chris's taps (only he can do these)

1. Open **@BotFather** in Telegram → `/newbot` → name "Atlas • Skillzversity",
   username `Atlasbot` (handle @Atlasbot; Telegram mandates the "bot" suffix
   on bot usernames). If taken, try in order: `AtlasSkillzBot`,
   `AskAtlasBot`, `AtlasGuidesBot`.
2. BotFather returns the bot token → paste it via **secure entry** (never in
   chat). It lands in the server env file as `TELEGRAM_BOT_TOKEN`.
3. Optional but recommended: `/setprivacy` → **Disable** (so the bot can
   read group messages for spam detection and questions; with privacy on it
   only sees commands/mentions). `/setdescription` + `/setabouttext` with
   the bio line above. `/setuserpic` with the Skillzversity logo.
4. Add the bot to the Skillzversity Telegram group → promote to **admin**
   with: *Delete messages* (used only if `AUTO_DELETE_SPAM=1`), *Pin
   messages*, *Invite users via link* (optional). Leave *Ban users* OFF at
   launch (Chris keeps that power); it can be granted later for
   Chris-approved actions.
5. Message the bot once privately (so escalations can DM Chris) — or create
   a private "Skillzversity Mod Log" group with Chris + bot and use its
   chat ID as `TELEGRAM_ADMIN_CHAT_ID`.

### Assistant's setup (after tokens land)

- Deploy `bot/` to `/opt/skillzversity-admin/` on the VPS, create the env
  file from `config.example.env`, install the systemd unit (README),
  run `--self-test`, then start the service and verify live: welcome test,
  course-question test, spam test, `/escalate` test, log check.

## 4. Discord (Phase 2)

### Architecture

```
Discord server ──gateway (discord.py)──> discord_admin.py (VPS, systemd)
                                            ├─ admin_core.py (shared)
                                            ├─ knowledge.json (shared, 6h refresh)
                                            ├─ Gemini free tier (optional)
                                            └─ action-log.jsonl
Escalations ──> #mod-log (private channel, DISCORD_MODLOG_CHANNEL_ID)
```

### Chris's taps

1. Discord Developer Portal → **New Application** "Atlas" →
   **Bot** → *Add Bot* → copy token via **secure entry**
   (`DISCORD_BOT_TOKEN`). Set the username to "Atlas" with Atlas avatar/bio (no "bot" in the name; Discord adds its own BOT tag).
2. Bot page → **Privileged Gateway Intents**: enable **Server Members
   Intent** and **Message Content Intent** (needed for welcomes and
   reading questions).
3. **OAuth2 → URL Generator**: scope `bot`; permissions (least privilege):
   *View Channels, Send Messages, Read Message History, Embed Links* —
   plus *Manage Messages* only if Chris wants spam auto-deletion later.
   **Do not grant Administrator.** Open the generated URL, pick the
   Skillzversity server, authorize.
4. In the server: create a private **#mod-log** channel (Chris + admin
   role + bot only), enable Developer Mode, copy its channel ID for
   `DISCORD_MODLOG_CHANNEL_ID`. Place the bot's role below Chris's role.
5. Optional: set a welcome channel as the server system channel so
   `on_member_join` welcomes land there.

### Assistant's setup

- Same VPS deploy as Telegram (shared `admin_core.py`, separate systemd
  unit), `pip install discord.py`, self-test, then live verification:
  join welcome, mention question, spam warning, escalation to #mod-log.

## 5. Slack (Phase 3 — later, short version)

Slack runs through the Assistant Slack connector under Chris's own Slack
account (posts appear under Chris's name, with approval previews for
sends). No bot hosting needed. Phase-3 scope when Chris is ready:
connect Slack (`/opt/platform/bin/slack authorize-url`), pick channels,
draft-first announcements + thread summaries + follow-ups under the same
persona/guardrail rules. Because messages post as Chris, Slack stays
draft-and-approve for anything public — no autonomous posting.

## 6. Logging & reporting to Chris

- `action-log.jsonl`: every welcome, reply, warning, escalation (timestamp,
  platform, chat, user, detail).
- **Daily digest** (Assistant, from the log): members welcomed, questions
  answered (top topics), warnings issued, escalations needing Chris's
  decision, any catalogue questions the bot couldn't answer (knowledge
  gaps to fix).
- **Immediate escalation** on sensitive topics — no waiting for the digest.
- Weekly: review warnings for false positives; tune spam heuristics and
  knowledge gaps with Chris.

## 7. Knowledge grounding

- `bot/knowledge.json` seeded from the live catalogue (fetched
  2026-12-16: 12 courses with USD prices, FAQs, refund/support rules).
- Bots refresh prices from `https://skillzversity.com/courses/` every 6
  hours (`--refresh-knowledge` for manual runs); on fetch failure the last
  good file is kept.
- AI replies (Gemini free tier, `GEMINI_API_KEY` via env) are constrained
  by the persona + knowledge + rules; a deterministic FAQ/catalogue
  fallback answers whenever Gemini is unset or errors, and the honesty
  rule is enforced in code even over model output.

## 8. Costs

- Telegram Bot API: free. Discord bot: free. VPS: existing server (no new
  hosting). Gemini: free tier (same approach as the site AI). Slack
  connector: included. **Total new spend: $0.**

## 9. Rollout order & launch checklist

1. **Telegram** (fastest win — community already there):
   Chris: BotFather + token via secure entry + admin grant.
   Assistant: deploy, self-test, live verification, 48h watch with daily digest.
2. **Discord**: Chris: Developer Portal app + intents + OAuth invite +
   #mod-log. Assistant: deploy + verify as above.
3. **Tune week**: review logs with Chris — false-positive warnings,
   unanswered questions, tone adjustments; decide on `AUTO_DELETE_SPAM`.
4. **Slack** when Chris wants it (Phase 3, §5).

### Chris's exact taps, consolidated

| # | Tap | Where |
|---|-----|-------|
| 1 | `/newbot` → name "Atlas • Skillzversity", username `Atlasbot` (@Atlasbot; fallbacks @AtlasSkillzBot → @AskAtlasBot → @AtlasGuidesBot) | Telegram @BotFather |
| 2 | Paste bot token | Secure entry |
| 3 | `/setprivacy` → Disable; description/photo | @BotFather |
| 4 | Add bot to group; promote admin (Delete/Pin) | Telegram group settings |
| 5 | DM the bot once (or create Mod Log group) | Telegram |
| 6 | New Application "Atlas" + Add Bot (username "Atlas") | Discord Developer Portal |
| 7 | Paste bot token | Secure entry |
| 8 | Enable Server Members + Message Content intents | Developer Portal |
| 9 | OAuth invite (scoped permissions) to server | Generated URL |
| 10 | Create private #mod-log; copy channel ID | Discord server |
