"""Skillzversity Discord community admin bot (discord.py gateway).

Run modes:
  python3 discord_admin.py --self-test    # mock run, no token, no discord.py needed
  DISCORD_BOT_TOKEN=... python3 discord_admin.py

Behaviour mirrors the Telegram bot via admin_core.py:
- Welcomes new members (on_member_join).
- Answers course questions when mentioned, in DMs, or when a message is
  clearly a question/help request (admin_core decides; plain chatter is
  ignored so the bot never talks over the community).
- Spam heuristics: warn -> warn -> escalate. No autonomous bans/kicks.
  Message deletion only if AUTO_DELETE_SPAM=1.
- /escalate (message command) and sensitive topics escalate to the
  mod-log channel (DISCORD_MODLOG_CHANNEL_ID) for Chris.
- /jobs [focus] shares real fetched job listings matched to Skillzversity
  paths (jobs.py; cache refreshed by cron). Natural requests like "any
  data analyst jobs?" route to the same engine via admin_core.
- Every action is appended to action-log.jsonl.

Required gateway intents: Guilds, Guild Members (privileged — enable in
the Developer Portal), Guild Messages, Message Content (privileged —
enable in the Developer Portal). Bot permissions (least privilege):
View Channels, Send Messages, Read Message History, Manage Messages
(only if AUTO_DELETE_SPAM=1), Embed Links. Do NOT grant Administrator.

Setup (Chris): create the app + bot in the Discord Developer Portal,
paste the token via secure entry, invite with the scoped OAuth URL.
See ../deployment-plan.md.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import admin_core as core  # noqa: E402
import jobs as jobs_engine  # noqa: E402

TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
MODLOG_CHANNEL_ID = os.environ.get("DISCORD_MODLOG_CHANNEL_ID", "").strip()
# Marketing (Capability 3): comma-separated Discord user IDs allowed to run
# /spotlight /digest /proof /promo /alerts. The guild owner and members with
# the Administrator permission also count.
ADMIN_USER_IDS = {u.strip() for u in os.environ.get("DISCORD_ADMIN_USER_IDS", "").split(",") if u.strip()}


def _is_admin(message) -> bool:
    if str(message.author.id) in ADMIN_USER_IDS:
        return True
    guild = getattr(message, "guild", None)
    if guild is not None and getattr(guild, "owner_id", None) == message.author.id:
        return True
    perms = getattr(message.author, "guild_permissions", None)
    return bool(perms is not None and getattr(perms, "administrator", False))


def _marketing_command(clean: str, message, kb: dict):
    """Handle marketing commands. Returns (reply_text, draft_text|None) or None.

    Admin commands produce DRAFTS only: the draft goes to the mod-log channel
    for Chris's approval and is never posted publicly by this code path.
    """
    parts = clean.strip().split()
    if not parts:
        return None
    cmd = parts[0].lower()
    arg = " ".join(parts[1:]).strip()
    if cmd not in ("/spotlight", "/digest", "/proof", "/promo", "/alerts"):
        return None
    if not _is_admin(message):
        return "That one's for the admin team — they use it to prepare community posts. Happy to help with courses or your learning path though: just ask!", None
    import marketing as mkt
    core.log_action("marketing-draft", "discord", str(message.channel.id), str(message.author.id), cmd)
    if cmd == "/spotlight":
        draft = mkt.spotlight(course=arg or None, platform="discord", kb=kb)
    elif cmd == "/digest":
        draft = mkt.weekly_digest(platform="discord", kb=kb)
    elif cmd == "/proof":
        draft = mkt.social_proof(platform="discord", kb=kb)
    elif cmd == "/promo":
        draft = mkt.coupon_promo(platform="discord", kb=kb)
    else:  # /alerts
        alerts = mkt.change_alerts(platform="discord", kb=kb)
        if not alerts:
            return "No catalogue changes to announce right now (no refresh diff, or no changes in it).", None
        return None, "\n\n---\n\n".join(a.admin_text() for a in alerts)
    if draft is None:
        return "Nothing honest to draft there right now (for promos: no verified live coupon — see coupons.json).", None
    return None, draft.admin_text()


def run_bot() -> int:
    try:
        import discord  # type: ignore
    except ImportError:
        print("discord.py is not installed. Install with: pip install 'discord.py>=2.3'", file=sys.stderr)
        return 2
    if not TOKEN:
        print("DISCORD_BOT_TOKEN is not set. Run with --self-test for the mock mode.", file=sys.stderr)
        return 2

    kb = core.load_knowledge()
    mod = core.Moderation()

    intents = discord.Intents.default()
    intents.members = True           # privileged: enable in Developer Portal
    intents.message_content = True   # privileged: enable in Developer Portal
    client = discord.Client(intents=intents)

    async def escalate(summary: str) -> None:
        core.log_action("escalation-sent", "discord", MODLOG_CHANNEL_ID or "-", "-", summary[:200])
        if MODLOG_CHANNEL_ID:
            channel = client.get_channel(int(MODLOG_CHANNEL_ID))
            if channel is not None:
                await channel.send(f"Community escalation:\n{summary}")

    @client.event
    async def on_ready():
        print(f"online as {client.user} — serving {len(client.guilds)} guild(s)")

    @client.event
    async def on_member_join(member):
        channel = member.guild.system_channel
        if channel is not None:
            await channel.send(core.welcome_text(member.display_name))
        core.log_action("welcome", "discord", str(member.guild.id), str(member.id), member.display_name)
        mod.state(str(member.id)).messages = 0

    @client.event
    async def on_message(message):
        if message.author.bot:
            return
        text = message.content or ""
        mentioned = client.user in message.mentions
        clean = text.replace(f"<@{client.user.id}>", "").strip() if mentioned else text
        if mentioned and not clean:
            clean = "help"

        # /jobs [focus] — real fetched listings matched to Skillzversity
        # paths (Discord markdown formatting). Cache-only reads; the daily
        # cron refreshes jobs_cache.json.
        if clean.lower().startswith("/jobs"):
            query = jobs_engine.parse_jobs_command(clean)
            await message.reply(
                jobs_engine.handle_jobs_query(query, platform="discord"),
                mention_author=False,
            )
            core.log_action("reply", "discord", str(message.channel.id),
                            str(message.author.id), f"jobs: {clean[:120]}")
            return

        # Marketing commands (Capability 3): drafts go to the mod-log channel
        # for Chris's approval — never auto-posted publicly.
        if clean.startswith("/"):
            handled = _marketing_command(clean, message, kb)
            if handled is not None:
                reply_text, draft_text = handled
                if draft_text:
                    # Chunk at paragraph boundaries (Discord caps messages at 2000 chars).
                    chunks, buf = [], ""
                    for para in draft_text.split("\n\n"):
                        if len(buf) + len(para) + 2 > 1900 and buf:
                            chunks.append(buf)
                            buf = para
                        else:
                            buf = f"{buf}\n\n{para}" if buf else para
                    if buf:
                        chunks.append(buf)
                    target = None
                    if MODLOG_CHANNEL_ID:
                        target = client.get_channel(int(MODLOG_CHANNEL_ID))
                    if target is not None and target.id != message.channel.id:
                        for chunk in chunks:
                            await target.send(chunk)
                        await message.reply(
                            "Draft prepared and sent to the mod-log for approval — it'll be posted once approved.",
                            mention_author=False,
                        )
                    else:
                        for chunk in chunks:
                            await message.reply(chunk, mention_author=False)
                elif reply_text:
                    await message.reply(reply_text, mention_author=False)
                return
        incoming = core.Incoming(
            platform="discord",
            chat_id=str(message.channel.id),
            user_id=str(message.author.id),
            user_name=message.author.display_name,
            text=clean,
            is_new_member=mod.state(str(message.author.id)).messages <= 3,
            is_command=clean.startswith("/") or mentioned,
        )
        decision = core.handle_message(incoming, mod, kb)
        if decision.action == "ignore":
            return
        if decision.action == "warn" and core.AUTO_DELETE_SPAM:
            try:
                await message.delete()
            except Exception:  # noqa: BLE001
                pass
        await message.reply(decision.text, mention_author=False)
        if decision.action == "escalate":
            await escalate(
                f"#{getattr(message.channel, 'name', message.channel.id)} · "
                f"{message.author.display_name} ({message.author.id}): {text[:300]}\nReason: {decision.reason}"
            )

    client.run(TOKEN)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true", help="mock run without token/network")
    parser.add_argument("--refresh-knowledge", action="store_true", help="refresh knowledge.json from the live catalogue and exit")
    args = parser.parse_args()
    if args.self_test:
        print("discord_admin self-test (mock mode)")
        return core.self_test()
    if args.refresh_knowledge:
        print(core.refresh_knowledge_from_site())
        return 0
    return run_bot()


if __name__ == "__main__":
    raise SystemExit(main())
