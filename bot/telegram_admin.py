"""Atlas — Skillzversity Telegram community admin (long-polling).

Transport: Telegram Bot API through the Assistant dynamic-credential
surrogate exchange (connection custom.telegram-bot) via
~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_api.py.
The raw bot token never appears in code, env, arguments, or logs.

Run modes:
  python3 telegram_admin.py --self-test   # mock run, no network
  python3 telegram_admin.py               # live polling (supervised service)

Behaviour (shared core in admin_core.py):
- Welcomes new members; answers course/lesson questions from the
  grounded knowledge base (Gemini free tier if GEMINI_API_KEY is set,
  deterministic fallback otherwise).
- Spam heuristics: warn -> warn -> escalate to Chris. No autonomous
  bans/kicks. Message deletion only if AUTO_DELETE_SPAM=1 (default off).
- /escalate and sensitive topics escalate to Chris and are logged.
  Until Chris's admin chat is known (env TELEGRAM_ADMIN_CHAT_ID or the
  first DM to Atlas, persisted in state.json), escalations are logged
  locally as pending.
- /jobs [focus] shares real fetched listings (jobs.py cache).
- /paths lists the Skillzversity career paths; /courses, /start, /help
  are handled by the core.
- Marketing commands (/spotlight /digest /proof /promo /alerts) are
  admin-only and produce drafts for Chris's approval — never auto-posted.
- Polling offset, admin identity, and known chats persist in state.json
  next to this file, so restarts resume cleanly.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import time
import urllib.error

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, "/home/platform/workspace/custom-connectors/custom.telegram-bot/bin")
import admin_core as core  # noqa: E402
import jobs as jobs_engine  # noqa: E402

try:
    import telegram_api  # noqa: E402
except Exception:  # noqa: BLE001 - self-test must work even if helper missing
    telegram_api = None  # type: ignore[assignment]

STATE_PATH = os.environ.get(
    "ATLAS_TELEGRAM_STATE", os.path.join(_HERE, "state.json"))
ENV_ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()
ENV_ADMIN_USER_IDS = {u.strip() for u in
                      os.environ.get("TELEGRAM_ADMIN_USER_IDS", "").split(",")
                      if u.strip()}


class State:
    """Persisted polling/admin state (offset, admin chat, known chats)."""

    def __init__(self) -> None:
        self.offset: int = 0
        self.admin_chat_id: str = ENV_ADMIN_CHAT_ID
        self.admin_user_ids: set[str] = set(ENV_ADMIN_USER_IDS)
        self.known_chats: dict[str, dict] = {}
        self.bot_username: str = ""
        self._load()

    def _load(self) -> None:
        try:
            with open(STATE_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return
        self.offset = int(data.get("offset", 0))
        self.admin_chat_id = self.admin_chat_id or str(data.get("admin_chat_id", ""))
        self.admin_user_ids |= {str(u) for u in data.get("admin_user_ids", [])}
        self.known_chats = data.get("known_chats", {}) or {}
        self.bot_username = str(data.get("bot_username", ""))

    def save(self) -> None:
        data = {
            "offset": self.offset,
            "admin_chat_id": self.admin_chat_id,
            "admin_user_ids": sorted(self.admin_user_ids),
            "known_chats": self.known_chats,
            "bot_username": self.bot_username,
            # Freshness heartbeat for the supervisor: updated on every
            # successful poll, so a hung/dead loop is detectable from
            # state.json alone (AI-4).
            "heartbeat": int(time.time()),
        }
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, STATE_PATH)

    def note_chat(self, chat: dict) -> None:
        cid = str(chat.get("id", ""))
        if cid:
            self.known_chats[cid] = {
                "type": chat.get("type", ""),
                "title": chat.get("title") or chat.get("first_name") or "",
                "last_seen": int(time.time()),
            }

    def discover_admin(self, chat: dict, sender: dict) -> None:
        """First private DM to Atlas is Chris introducing himself: record
        that chat/user as the escalation target until env overrides."""
        if self.admin_chat_id or chat.get("type") != "private":
            return
        uid = str(sender.get("id", ""))
        if not uid:
            return
        self.admin_chat_id = str(chat.get("id", ""))
        self.admin_user_ids.add(uid)
        self.save()
        core.log_action("admin-discovered", "telegram", self.admin_chat_id,
                        uid, sender.get("first_name", ""))
        print(f"admin chat discovered: user {uid} (escalations now routed)",
              flush=True)


STATE = State()


def _is_admin(user_id: str, chat_id) -> bool:
    return user_id in STATE.admin_user_ids or (
        bool(STATE.admin_chat_id) and str(chat_id) == STATE.admin_chat_id)


def api(method: str, payload: dict | None = None, timeout: int = 40) -> dict:
    if telegram_api is None:
        raise RuntimeError("telegram_api helper unavailable")
    result = telegram_api.api_call(method, payload or {}, timeout=timeout)
    if not result.get("ok"):
        raise RuntimeError(
            f"{method} failed: {result.get('error_code')} "
            f"{result.get('description', '')}".strip())
    return result


def send(chat_id, text: str, reply_to: int | None = None) -> None:
    payload = {"chat_id": chat_id, "text": text,
               "disable_web_page_preview": True}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    api("sendMessage", payload)


def typing(chat_id) -> None:
    try:
        api("sendChatAction", {"chat_id": chat_id, "action": "typing"},
            timeout=10)
    except Exception:  # noqa: BLE001 - cosmetic only
        pass


def escalate_to_chris(summary: str) -> None:
    if STATE.admin_chat_id:
        core.log_action("escalation-sent", "telegram",
                        STATE.admin_chat_id, "-", summary[:200])
        try:
            send(STATE.admin_chat_id, f"Community escalation:\n{summary}")
        except Exception:  # noqa: BLE001 - must not crash the loop
            core.log_action("escalation-failed", "telegram",
                            STATE.admin_chat_id, "-", summary[:200])
    else:
        core.log_action("escalation-pending", "telegram", "-", "-",
                        summary[:200])
        print("escalation logged locally (admin chat not known yet): "
              f"{summary[:120]}", flush=True)


def _paths_text(kb: dict) -> str:
    lines = ["Here are the routes I can map for you — tell me your goal "
             "and I'll sequence the courses:\n"]
    for path in kb.get("learning_paths", []):
        steps = path.get("steps", [])
        names = " → ".join(
            s.get("course") or s.get("title") or "" for s in steps
            if isinstance(s, dict))
        lines.append(f"• {path.get('name', 'Path')}" +
                     (f": {names}" if names else ""))
    lines.append("\nAsk me things like “I want to become a data analyst” "
                 "and I'll build your route. Full catalogue: "
                 "skillzversity.com/courses")
    return "\n".join(lines)


def _marketing_command(text: str, user_id: str, chat_id, kb: dict):
    """Admin marketing commands -> drafts for Chris. Returns
    (reply_text, draft_text|None) or None if not a marketing command."""
    parts = text.strip().split()
    if not parts:
        return None
    cmd = parts[0].lower().split("@")[0]
    arg = " ".join(parts[1:]).strip()
    if cmd not in ("/spotlight", "/digest", "/proof", "/promo", "/alerts"):
        return None
    if not _is_admin(user_id, chat_id):
        return ("That one's for the admin team — they use it to prepare "
                "community posts. Happy to help with courses or your "
                "learning path though: just ask!", None)
    import marketing as mkt
    core.log_action("marketing-draft", "telegram", str(chat_id), user_id, cmd)
    if cmd == "/spotlight":
        try:
            draft = mkt.spotlight(course=arg or None, platform="telegram", kb=kb)
        except ValueError:
            return ("No current course matches that — it may no longer be offered, "
                    "so there's nothing honest to spotlight. Try /spotlight with a "
                    "live course name, or /spotlight on its own to rotate.", None)
    elif cmd == "/digest":
        draft = mkt.weekly_digest(platform="telegram", kb=kb)
    elif cmd == "/proof":
        draft = mkt.social_proof(platform="telegram", kb=kb)
    elif cmd == "/promo":
        draft = mkt.coupon_promo(platform="telegram", kb=kb)
    else:  # /alerts
        alerts = mkt.change_alerts(platform="telegram", kb=kb)
        if not alerts:
            return ("No catalogue changes to announce right now "
                    "(no refresh diff, or no changes in it).", None)
        return None, "\n\n---\n\n".join(a.admin_text() for a in alerts)
    if draft is None:
        return ("Nothing honest to draft there right now (for promos: no "
                "verified live coupon — see coupons.json).", None)
    return None, draft.admin_text()


# --- Ask Us Anything collection (Dec 20-26, 2026) -------------------------
# Group members currently cannot post (default permissions mute them), so
# questions also arrive by private DM. During the AUA window Atlas collects
# question messages (group or DM) into the Week 1 question tracker and
# replies with the approved acknowledgement instead of answering itself;
# answers are curated for Mon Dec 28. Course-support messages are logged
# but still flow to the normal grounded-help path (collection never
# blocks help). Behaviour switches off automatically after Dec 26 Lagos.
AUA_ACK = ("Noted for Ask Us Anything week \U0001F3AF Answers publish "
           "Monday Dec 28. If it's urgent course help, email "
           "support@skillzversity.com and we'll fix it directly.")
AUA_ACK_DUP = ("Already noted for Ask Us Anything week \U0001F3AF "
               "Answers publish Monday Dec 28.")
_AUA_QUESTION_START = (
    "ask", "how", "what", "why", "when", "where", "which", "who",
    "can", "could", "should", "is", "are", "do", "does", "will", "would")
_AUA_SUPPORT_WORDS = (
    "login", "log in", "password", "can't access", "cannot access",
    "cant access", "locked out", "certificate", "payment failed",
    "paid but", "refund", "won't open", "wont open", "error when")


def _aua_active() -> bool:
    if os.environ.get("ATLAS_AUA_FORCE") == "1":
        return True
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("Africa/Lagos")).date()
    except Exception:  # noqa: BLE001 - fall back to local date
        from datetime import date
        today = date.today()
    from datetime import date
    return date(2026, 12, 20) <= today <= date(2026, 12, 26)


def _aua_tracker_path() -> str:
    return os.environ.get(
        "ATLAS_AUA_TRACKER",
        "/home/platform/workspace/proactivity/week1-v2-launch-ready-2026-12-19/question-tracker.csv")


def _aua_question_text(text: str) -> str:
    """Strip an ASK / /ask prefix, returning the question itself."""
    t = text.strip()
    low = t.lower()
    for prefix in ("/ask", "ask"):
        if low == prefix:
            return ""
        if low.startswith(prefix + " ") or low.startswith(prefix + ":"):
            return t[len(prefix):].lstrip(" :").strip()
    return t


def _aua_is_question(text: str) -> bool:
    t = text.strip()
    if not t:
        return False
    low = t.lower()
    if low.startswith("ask ") or low.startswith("ask:") or low.startswith("/ask"):
        return True
    if "?" in t:
        return True
    first = low.split()[0].strip(".,!") if low.split() else ""
    return first in _AUA_QUESTION_START and len(t) >= 12


def _aua_is_support(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in _AUA_SUPPORT_WORDS)


def _aua_collect(chat: dict, sender: dict, text: str) -> str | None:
    """Log an AUA question to the tracker. Returns the acknowledgement to
    send, or None when normal handling should proceed (support issue or
    not a question)."""
    if not _aua_active() or not _aua_is_question(text):
        return None
    import csv as _csv
    from datetime import datetime
    from zoneinfo import ZoneInfo
    question = _aua_question_text(text) or text.strip()
    handle = ("@" + sender["username"]) if sender.get("username") else (
        sender.get("first_name") or str(sender.get("id", "")))
    channel = ("telegram_dm" if chat.get("type") == "private"
               else "telegram_group")
    support = _aua_is_support(question)
    path = _aua_tracker_path()
    rows = []
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
    norm = " ".join(question.lower().split())
    duplicate = any(
        (r.get("asker_handle") == handle
         and " ".join((r.get("question_verbatim") or "").lower().split()) == norm)
        for r in rows)
    if not duplicate:
        new_file = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=[
                "date", "channel", "asker_handle", "question_verbatim",
                "pillar", "theme", "status", "replied", "featured_dec28",
                "notes"])
            if new_file:
                writer.writeheader()
            writer.writerow({
                "date": datetime.now(ZoneInfo("Africa/Lagos")).date().isoformat(),
                "channel": channel,
                "asker_handle": handle,
                "question_verbatim": question,
                "pillar": "", "theme": "",
                "status": "support" if support else "collected",
                "replied": "no" if support else "yes",
                "featured_dec28": "",
                "notes": "atlas-auto; user_id=" + str(sender.get("id", "")),
            })
    core.log_action("aua-support" if support else "aua-collected",
                    "telegram", str(chat.get("id")), str(sender.get("id", "")),
                    question[:160])
    if support:
        return None  # normal grounded help follows; collection never blocks
    return AUA_ACK_DUP if duplicate else AUA_ACK


def handle_update(update: dict, mod: core.Moderation, kb: dict) -> None:
    # Bot added/removed or promoted: record group membership honestly.
    member_update = update.get("my_chat_member")
    if member_update:
        chat = member_update.get("chat", {})
        new_status = (member_update.get("new_chat_member") or {}).get("status", "")
        STATE.note_chat(chat)
        STATE.save()
        core.log_action("membership", "telegram", str(chat.get("id")), "-",
                        f"{chat.get('title', '')} status={new_status}")
        print(f"membership: chat {chat.get('id')} "
              f"({chat.get('title', chat.get('type', ''))}) -> {new_status}",
              flush=True)
        return

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    sender = msg.get("from", {})
    user_id = str(sender.get("id", ""))
    user_name = sender.get("first_name") or sender.get("username") or "friend"
    STATE.note_chat(chat)
    STATE.discover_admin(chat, sender)

    # New member welcome (including Atlas himself being added).
    for member in msg.get("new_chat_members", []) or []:
        if member.get("is_bot"):
            if str(member.get("id")) and STATE.bot_username:
                core.log_action("membership", "telegram", str(chat_id), "-",
                                "Atlas added to chat")
            continue
        name = member.get("first_name") or "friend"
        send(chat_id, core.welcome_text(name))
        core.log_action("welcome", "telegram", str(chat_id),
                        str(member.get("id")), name)
        mod.state(str(member.get("id"))).messages = 0

    text = msg.get("text", "") or ""
    if not text:
        return
    first = text.split()[0].lower().split("@")[0]

    # /jobs [focus] — real fetched listings (cache; never live-fetch).
    if first == "/jobs":
        typing(chat_id)
        query = jobs_engine.parse_jobs_command(text)
        send(chat_id, jobs_engine.handle_jobs_query(query, platform="telegram"),
             reply_to=msg.get("message_id"))
        core.log_action("reply", "telegram", str(chat_id), user_id,
                        f"jobs: {text[:120]}")
        return

    if first == "/paths":
        typing(chat_id)
        send(chat_id, _paths_text(kb), reply_to=msg.get("message_id"))
        core.log_action("reply", "telegram", str(chat_id), user_id, "paths")
        return

    # Marketing commands: drafts to the admin chat, never auto-posted.
    if text.startswith("/"):
        handled = _marketing_command(text, user_id, chat_id, kb)
        if handled is not None:
            reply_text, draft_text = handled
            if draft_text:
                target = STATE.admin_chat_id or chat_id
                send(target, draft_text)
                if str(target) != str(chat_id):
                    send(chat_id, "Draft prepared and sent to admin review — "
                                  "it'll be posted once approved.",
                         reply_to=msg.get("message_id"))
            elif reply_text:
                send(chat_id, reply_text, reply_to=msg.get("message_id"))
            return

    # Ask Us Anything week: collect questions (DM or group) for Dec 28.
    if first == "/ask" or not text.startswith("/"):
        ack = _aua_collect(chat, sender, text)
        if ack:
            typing(chat_id)
            send(chat_id, ack, reply_to=msg.get("message_id"))
            return
        if first == "/ask" and _aua_active():
            send(chat_id, "Send your question like this: ASK + your "
                          "question — I'll collect it for Monday Dec 28 "
                          "answers.", reply_to=msg.get("message_id"))
            return

    is_new = mod.state(user_id).messages <= 3
    incoming = core.Incoming(
        platform="telegram",
        chat_id=str(chat_id),
        user_id=user_id,
        user_name=user_name,
        text=text,
        is_new_member=is_new,
        is_command=text.startswith("/"),
    )
    decision = core.handle_message(incoming, mod, kb)
    if decision.action == "ignore":
        return
    if decision.action == "warn" and core.AUTO_DELETE_SPAM:
        try:
            api("deleteMessage", {"chat_id": chat_id,
                                  "message_id": msg.get("message_id")})
        except Exception:  # noqa: BLE001
            pass
    typing(chat_id)
    send(chat_id, decision.text, reply_to=msg.get("message_id"))
    if decision.action == "escalate":
        escalate_to_chris(
            f"Group {chat.get('title', chat_id)} · {user_name} ({user_id}): "
            f"{text[:300]}\nReason: {decision.reason}")


def _kb_mtime() -> float | None:
    try:
        return os.path.getmtime(core.KNOWLEDGE_PATH)
    except OSError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true",
                        help="mock run without network")
    parser.add_argument("--refresh-knowledge", action="store_true",
                        help="refresh knowledge.json from the live catalogue and exit")
    args = parser.parse_args()

    if args.self_test:
        print("telegram_admin self-test (mock mode)")
        return core.self_test()
    if args.refresh_knowledge:
        print(core.refresh_knowledge_from_site())
        return 0
    if telegram_api is None:
        print("telegram_api helper not found; cannot run live.",
              file=sys.stderr)
        return 2

    kb = core.load_knowledge()
    mod = core.Moderation()
    # Retry getMe until the credential works: during token rotation the
    # stored credential may briefly be revoked (401) — stay up and
    # recover automatically instead of crash-looping the supervisor.
    me = None
    while me is None:
        try:
            me = api("getMe")["result"]
        except KeyboardInterrupt:
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"getMe not ready ({exc}); retrying in 30s",
                  file=sys.stderr, flush=True)
            time.sleep(30)
    STATE.bot_username = me.get("username", "")
    STATE.save()
    print(f"online as @{STATE.bot_username} — polling from offset "
          f"{STATE.offset}…", flush=True)
    profile_configured = False
    last_refresh = time.time()
    kb_mtime = _kb_mtime()
    backoff = 5
    while True:
        try:
            if time.time() - last_refresh > 6 * 3600:
                try:
                    core.refresh_knowledge_from_site()
                    kb = core.load_knowledge()
                    kb_mtime = _kb_mtime()
                except Exception:  # noqa: BLE001
                    pass
                last_refresh = time.time()
            # Pick up the daily full refresh (refresh_knowledge.py) without
            # a restart: reload the KB whenever the file changes.
            current_mtime = _kb_mtime()
            if current_mtime is not None and kb_mtime is not None and current_mtime != kb_mtime:
                try:
                    kb = core.load_knowledge()
                    kb_mtime = current_mtime
                    print("knowledge.json changed on disk; KB reloaded", flush=True)
                except Exception:  # noqa: BLE001 - keep serving the old KB
                    pass
            updates = api("getUpdates",
                          {"offset": STATE.offset, "timeout": 30,
                           "allowed_updates": ["message", "edited_message",
                                               "my_chat_member"]},
                          timeout=45)
            backoff = 5  # a successful poll resets the failure backoff
            STATE.save()  # heartbeat: proves the loop is alive
            if not profile_configured:
                # First successful poll: set description/commands once.
                try:
                    import configure_profile
                    results = configure_profile.configure()
                    profile_configured = all(
                        r.get("ok") for r in results.values())
                    print(f"profile configured: {profile_configured}",
                          flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"profile config deferred: {exc}",
                          file=sys.stderr, flush=True)
            for update in updates.get("result", []):
                STATE.offset = update["update_id"] + 1
                STATE.save()
                try:
                    handle_update(update, mod, kb)
                except Exception as exc:  # noqa: BLE001 - one bad update
                    print(f"update {update.get('update_id')} failed: {exc}",
                          file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            return 0
        except (urllib.error.URLError, TimeoutError, OSError,
                http.client.HTTPException) as exc:
            # Transient network failures — including http.client
            # RemoteDisconnected/IncompleteRead, the uncaught error that
            # killed Atlas on 2026-12-16 (AI-4) — must never end the
            # process. Back off and keep polling.
            print(f"network hiccup: {exc!r}; retrying in {backoff}s",
                  file=sys.stderr, flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)
        except RuntimeError as exc:
            # API-level failure (e.g. credential being rotated): back off
            # longer and keep the service alive for the supervisor.
            print(f"api error: {exc}; retrying in 30s",
                  file=sys.stderr, flush=True)
            time.sleep(30)
        except Exception as exc:  # noqa: BLE001 - last-resort guard
            # Anything unexpected (bad JSON shape, helper hiccup): log,
            # back off, and stay alive. A dead admin helps nobody; the
            # supervisor + heartbeat make persistent failure visible.
            print(f"unexpected poll error: {exc!r}; retrying in {backoff}s",
                  file=sys.stderr, flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)


if __name__ == "__main__":
    raise SystemExit(main())
