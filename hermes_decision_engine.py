#!/usr/bin/env python3
"""Hermes-backed decision engine for bot.py.

Reads the full Slack context JSON from stdin, invokes Hermes locally, and prints
a JSON decision object to stdout:

    {"actions": [{"type": "reply", "text": "..."}]}

The Slack bot executes those actions. Hermes should not directly call Slack from
inside this script; it should only decide which actions the bot should execute.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_SECONDS = int(os.getenv("HERMES_DECISION_TIMEOUT_SECONDS", "180"))
DEFAULT_HERMES_COMMAND = os.getenv(
    "HERMES_COMMAND",
    "hermes --profile blt-dev chat -Q -q",
).strip()
LOG_PATH = Path(os.getenv("HERMES_DECISION_LOG", "./hermes_decision_engine.log"))

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def log(message: str) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(message.rstrip() + "\n")
    except Exception:
        pass


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first valid JSON object from Hermes output."""
    cleaned = strip_ansi(text).strip()
    if not cleaned:
        raise ValueError("Hermes returned empty output")

    # Fast path: exact JSON.
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    # Markdown fenced JSON.
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        data = json.loads(fence.group(1))
        if isinstance(data, dict):
            return data

    # General balanced-object scan.
    starts = [m.start() for m in re.finditer(r"\{", cleaned)]
    for start in starts:
        depth = 0
        in_string = False
        escape = False
        for idx in range(start, len(cleaned)):
            ch = cleaned[idx]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = cleaned[start : idx + 1]
                        try:
                            data = json.loads(candidate)
                        except json.JSONDecodeError:
                            break
                        if isinstance(data, dict):
                            return data
                        break
    raise ValueError(f"Could not parse JSON decision from Hermes output: {cleaned[:1000]}")


def normalize_decision(decision: dict[str, Any]) -> dict[str, Any]:
    actions = decision.get("actions", [])
    if actions is None:
        actions = []
    if not isinstance(actions, list):
        raise ValueError("Decision JSON must contain actions as a list")

    cleaned_actions: list[dict[str, Any]] = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        action_type = str(action.get("type") or action.get("action") or "").strip()
        if not action_type:
            continue
        action["type"] = action_type
        cleaned_actions.append(action)
    return {"actions": cleaned_actions}


def build_prompt(context: dict[str, Any]) -> str:
    message = context.get("message") or {}
    channel = context.get("channel") or {}
    thread = context.get("thread") or {}

    compact_summary = {
        "kind": context.get("kind"),
        "target_channel_name": context.get("target_channel_name"),
        "filter_reason": context.get("filter_reason"),
        "is_bot_mention": context.get("is_bot_mention"),
        "channel": channel,
        "message": {
            "text": message.get("text"),
            "text_without_bot_mention": message.get("text_without_bot_mention"),
            "user": message.get("user"),
            "ts": message.get("ts"),
            "thread_ts": message.get("thread_ts"),
            "permalink": message.get("permalink"),
        },
        "user": context.get("user"),
        "thread_history": thread.get("history", []),
    }

    return f"""
You are Hermes acting as a local Slack decision engine for mdkaifansari04.

You receive one Slack message context from the local bot. Decide what the bot
should do. Return ONLY a single JSON object. No markdown. No explanation.

Allowed JSON shape:
{{"actions": [ACTION, ...]}}

Allowed actions:
1. Reply in Slack thread:
   {{"type":"reply","text":"short helpful response"}}
2. Add a Slack reaction:
   {{"type":"reaction","name":"eyes"}}
3. Create a GitHub issue:
   {{"type":"github_create_issue","repo":"owner/repo","title":"...","body":"...","labels":["bug"]}}
4. Comment on a GitHub PR:
   {{"type":"github_comment_pr","repo":"owner/repo","pr_number":123,"body":"..."}}
5. Comment on a GitHub issue:
   {{"type":"github_comment_issue","repo":"owner/repo","issue_number":123,"body":"..."}}
6. No action:
   {{"actions":[]}}

Rules:
- Do not claim you executed anything; the local bot executes returned actions.
- Keep replies concise and useful.
- If details are missing, ask a focused follow-up question with a reply action.
- If asked for code/GitHub/BLT help, respond with the next concrete step.
- Only return GitHub mutation actions when the user clearly requested that action
  and the target repo/issue/PR is clear.
- Default repo for OWASP BLT work is OWASP-BLT/BLT.
- The Slack bot will force all replies into the original thread.

Slack context JSON:
{json.dumps(compact_summary, ensure_ascii=False, indent=2)}
""".strip()


def call_hermes(prompt: str) -> str:
    if not DEFAULT_HERMES_COMMAND:
        raise RuntimeError("HERMES_COMMAND is empty")
    cmd = shlex.split(DEFAULT_HERMES_COMMAND) + [prompt]
    log(f"Running Hermes command: {DEFAULT_HERMES_COMMAND} <prompt:{len(prompt)} chars>")
    started = time.monotonic()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        check=False,
    )
    elapsed = time.monotonic() - started
    log(
        "Hermes command finished: "
        f"returncode={proc.returncode} elapsed={elapsed:.1f}s stdout_chars={len(proc.stdout or '')} stderr_chars={len(proc.stderr or '')}"
    )
    if proc.stderr:
        log("Hermes stderr preview:\n" + proc.stderr[:2000])
    if proc.returncode != 0:
        log("Hermes stdout preview:\n" + (proc.stdout or "")[:2000])
        raise RuntimeError(f"Hermes exited with code {proc.returncode}: {(proc.stderr or proc.stdout)[:1000]}")
    return proc.stdout


def decision_from_plain_hermes_text(output: str, parse_error: Exception) -> dict[str, Any]:
    """Use Hermes' plain-text answer as a Slack reply if it did not emit JSON.

    The prompt asks for strict JSON, but this bot is deliberately dependent on
    Hermes for the final user-facing answer. If Hermes gives a useful plain text
    response instead of JSON, wrap that response into a thread reply rather than
    dropping it or only reporting a parser error.
    """
    cleaned = strip_ansi(output).strip()
    cleaned = re.sub(r"^```(?:text|markdown)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    if not cleaned:
        raise ValueError(f"Could not parse Hermes output and no plain-text fallback was available: {parse_error}")
    if len(cleaned) > 3000:
        cleaned = cleaned[:2997].rstrip() + "..."
    log(f"Wrapped non-JSON Hermes output as Slack reply after parse error: {parse_error}")
    return {"actions": [{"type": "reply", "text": cleaned}]}


def fallback_error_decision(exc: Exception) -> dict[str, Any]:
    text = f"I received this, but my local Hermes decision engine failed: {exc}"
    if len(text) > 3000:
        text = text[:2997].rstrip() + "..."
    return {"actions": [{"type": "reply", "text": text}]}


def main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        print(json.dumps({"actions": []}))
        return

    context = json.loads(raw)
    prompt = build_prompt(context)
    try:
        output = call_hermes(prompt)
        try:
            decision = normalize_decision(extract_json_object(output))
        except Exception as parse_exc:
            decision = normalize_decision(decision_from_plain_hermes_text(output, parse_exc))
    except Exception as exc:
        log(f"Decision failed: {exc}")
        decision = fallback_error_decision(exc)
    print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
