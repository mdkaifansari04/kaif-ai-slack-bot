"""Tiny example decision engine command.

Usage in .env:
DECISION_ENGINE_COMMAND=python3 ./example_decision_engine.py

It receives Slack context JSON on stdin and prints action JSON on stdout.
Replace this file with your actual local decision logic.
"""

from __future__ import annotations

import json
import sys

context = json.load(sys.stdin)
message = context.get("message", {})
text = (message.get("text_without_bot_mention") or message.get("text") or "").strip()

if "github issue" in text.lower():
    decision = {
        "actions": [
            {"type": "reaction", "name": "memo"},
            {
                "type": "reply",
                "text": "I can create a GitHub issue if you return a github_create_issue action from the real engine.",
            },
        ]
    }
else:
    decision = {
        "actions": [
            {"type": "reaction", "name": "eyes"},
            {"type": "reply", "text": f"Local decision engine received: {text or '(empty message)'}"},
        ]
    }

print(json.dumps(decision))
