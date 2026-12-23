#!/usr/bin/env python3
"""Configure Atlas's Telegram profile via the Bot API (idempotent).

Sets description, short description, and the command menu. Safe to run
repeatedly; the polling service also runs this once its first getUpdates
succeeds, so the profile lands automatically after credential rotation.
"""
from __future__ import annotations

import sys

sys.path.insert(0, "/home/platform/workspace/custom-connectors/custom.telegram-bot/bin")
import telegram_api  # noqa: E402

DESCRIPTION = ("Atlas — your Skillzversity guide. Ask me about courses, "
               "learning paths, and jobs. skillzversity.com")
SHORT_DESCRIPTION = "Your Skillzversity guide — courses, learning paths, and jobs."
COMMANDS = [
    {"command": "start", "description": "Say hi and see what Atlas can do"},
    {"command": "courses", "description": "Browse Skillzversity courses"},
    {"command": "paths", "description": "See career learning paths"},
    {"command": "jobs", "description": "Jobs matched to your path, e.g. /jobs data analyst"},
    {"command": "help", "description": "How Atlas can help you"},
    {"command": "escalate", "description": "Flag something for the Skillzversity team"},
]


def configure() -> dict:
    results = {}
    results["setMyDescription"] = telegram_api.api_call(
        "setMyDescription", {"description": DESCRIPTION})
    results["setMyShortDescription"] = telegram_api.api_call(
        "setMyShortDescription", {"short_description": SHORT_DESCRIPTION})
    results["setMyCommands"] = telegram_api.api_call(
        "setMyCommands", {"commands": COMMANDS})
    return results


def main() -> int:
    results = configure()
    ok = True
    for method, res in results.items():
        status = "ok" if res.get("ok") else (
            f"FAILED {res.get('error_code')} {res.get('description', '')}")
        print(f"{method}: {status}")
        ok = ok and bool(res.get("ok"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
