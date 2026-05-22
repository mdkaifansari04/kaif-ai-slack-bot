#!/usr/bin/env python3
"""Slack Socket Mode bot diagnostics without printing secrets."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from slack_sdk import WebClient

load_dotenv(".env")

PROJECT_DIR = Path(__file__).resolve().parent
TARGET_CHANNEL_NAME = os.getenv("TARGET_CHANNEL_NAME", "project-blt")
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN", "")


def token_status(name: str, value: str, prefix: str) -> None:
    ok = bool(value and value.startswith(prefix))
    print(f"{name}: {'ok' if ok else 'missing/invalid'} prefix={value[:5] if value else ''}")


def main() -> None:
    print("=== Local checks ===")
    print("project_dir:", PROJECT_DIR)
    print(".env exists:", (PROJECT_DIR / ".env").exists())
    print("bot.py exists:", (PROJECT_DIR / "bot.py").exists())
    print("bot_debug.log exists:", (PROJECT_DIR / "bot_debug.log").exists())
    print("slack_events.jsonl exists:", (PROJECT_DIR / "slack_events.jsonl").exists())
    if (PROJECT_DIR / "slack_events.jsonl").exists():
        print("slack_events.jsonl size:", (PROJECT_DIR / "slack_events.jsonl").stat().st_size)
    token_status("SLACK_BOT_TOKEN", SLACK_BOT_TOKEN, "xoxb-")
    token_status("SLACK_APP_TOKEN", SLACK_APP_TOKEN, "xapp-")
    print("TARGET_CHANNEL_NAME:", TARGET_CHANNEL_NAME)

    print("\n=== Slack API checks ===")
    bot = WebClient(token=SLACK_BOT_TOKEN)
    auth = bot.auth_test()
    print("bot auth_test: ok")
    print("team:", auth.get("team"), auth.get("team_id"))
    print("bot user_id:", auth.get("user_id"))
    print("bot_id:", auth.get("bot_id"))

    app_client = WebClient(token=SLACK_APP_TOKEN)
    conn = app_client.apps_connections_open(app_token=SLACK_APP_TOKEN)
    print("apps.connections.open: ok")
    print("socket url received:", bool(conn.get("url")))

    print("\n=== Channel check ===")
    found = []
    cursor = None
    while True:
        resp = bot.conversations_list(types="public_channel", exclude_archived=True, limit=200, cursor=cursor)
        for channel in resp.get("channels", []):
            if (channel.get("name") or "").lower() == TARGET_CHANNEL_NAME.lower():
                found.append(channel)
        cursor = (resp.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    print(f"public channel lookup {TARGET_CHANNEL_NAME!r}: {len(found)} match(es)")
    for channel in found:
        print(
            "channel:",
            channel.get("id"),
            channel.get("name"),
            "is_member=", channel.get("is_member"),
            "is_private=", channel.get("is_private"),
        )

    print("\nIf auth + socket + channel are OK but slack_events.jsonl stays empty after messages,")
    print("the issue is almost certainly Slack App Event Subscriptions, not local Python code.")
    print("Enable bot events: app_mention and message.channels, then reinstall the app.")


if __name__ == "__main__":
    main()
