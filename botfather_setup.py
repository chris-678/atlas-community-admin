#!/usr/bin/env python3
"""Chris-authorized BotFather setup for Atlas (@AtlasSkillzBot), 2026-12-15.

Chris explicitly directed: "Do this thing yourself in telegram."
Actions: revoke exposed token, turn group privacy off, add Atlas to the
Skillzversity group + promote (delete/pin, no ban), DM Atlas once.
Never prints the token value.
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path

BASE = Path.home() / "workspace/custom-connectors/custom.telegram"
PRIVATE = BASE / "private"
cfg = json.loads((PRIVATE / "config.json").read_text())

from telethon import TelegramClient
from telethon.tl.functions.channels import EditAdminRequest, InviteToChannelRequest
from telethon.tl.types import ChatAdminRights
from urllib.parse import urlparse

def make_client():
    proxy = None
    proxy_url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or os.environ.get("all_proxy")
    if proxy_url:
        p = urlparse(proxy_url)
        scheme = (p.scheme or "http").lower()
        proxy = ("socks5" if scheme.startswith("socks") else "http", p.hostname, p.port or 8080, True, p.username, p.password)
    return TelegramClient(str(PRIVATE / "telegram"), int(cfg["api_id"]), cfg["api_hash"], proxy=proxy)

BOT_USERNAME = "AtlasSkillzBot"
TOKEN_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{20,}")

async def click_button(msg, needles):
    if not msg or not msg.buttons:
        return None
    for row in msg.buttons:
        for btn in row:
            text = (btn.text or "").strip()
            if any(n.lower() in text.lower() for n in needles):
                await btn.click()
                return text
    return None

async def main():
    client = make_client()
    await client.connect()
    me = await client.get_me()
    print(f"connected as user id {me.id}")
    botfather = await client.get_entity("BotFather")

    async with client.conversation(botfather, timeout=60) as conv:
        # --- Revoke exposed token ---
        await conv.send_message("/revoke")
        msg = await conv.get_response()
        clicked = await click_button(msg, [BOT_USERNAME, "Atlas"])
        print(f"revoke: bot select -> {clicked}")
        msg = await conv.get_response()
        # BotFather may ask to confirm or directly issue a new token
        if TOKEN_RE.search(msg.text or ""):
            print("revoke: new token issued by BotFather (value not printed)")
        else:
            clicked = await click_button(msg, ["Yes", "Revoke", "Confirm"])
            print(f"revoke: confirm -> {clicked}")
            msg = await conv.get_response()
            print("revoke: new token issued (value not printed)" if TOKEN_RE.search(msg.text or "") else f"revoke: unexpected reply: {(msg.text or '')[:200]}")

        # --- Group privacy off ---
        await conv.send_message("/setprivacy")
        msg = await conv.get_response()
        clicked = await click_button(msg, [BOT_USERNAME, "Atlas"])
        print(f"setprivacy: bot select -> {clicked}")
        msg = await conv.get_response()
        clicked = await click_button(msg, ["Disable"])
        print(f"setprivacy: -> {clicked}")
        msg = await conv.get_response()
        print(f"setprivacy result: {(msg.text or '')[:160]}")

    # --- Find Skillzversity group, add + promote Atlas ---
    bot = await client.get_entity(BOT_USERNAME)
    print(f"bot entity: id {bot.id} username @{bot.username}")
    group = None
    async for dialog in client.iter_dialogs():
        name = (dialog.name or "").lower()
        if "skillzversity" in name and (dialog.is_group or dialog.is_channel):
            group = dialog
            print(f"group found: {dialog.name} (id {dialog.id}, group={dialog.is_group}, channel={dialog.is_channel})")
            break
    if group is None:
        print("group: no Skillzversity group found in dialogs")
    else:
        try:
            await client(InviteToChannelRequest(group.entity, [bot]))
            print("group: Atlas added")
        except Exception as e:
            print(f"group: add result: {type(e).__name__}: {str(e)[:160]}")
        rights = ChatAdminRights(delete_messages=True, pin_messages=True, ban_users=False,
                                 invite_users=True, change_info=False, post_messages=False,
                                 edit_messages=False, add_admins=False)
        try:
            await client(EditAdminRequest(group.entity, bot, rights, rank="Admin"))
            print("group: Atlas promoted (delete+pin, ban off)")
        except Exception as e:
            print(f"group: promote result: {type(e).__name__}: {str(e)[:160]}")

    # --- DM Atlas once ---
    await client.send_message(bot, "Hi Atlas, welcome aboard. Chris here — glad to have you on the team.")
    print("dm: sent to Atlas")
    await client.disconnect()

asyncio.run(main())
