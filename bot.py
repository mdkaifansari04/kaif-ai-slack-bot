#!/usr/bin/env python3
"""Local Slack Socket Mode bot with project-channel smart filtering.

Rules implemented here:
- Only operates in the channel named project-blt (configurable via TARGET_CHANNEL_NAME).
- Always processes @mentions in that channel.
- For non-mentioned messages, only processes messages that look technical and actionable.
- Ignores bot messages and unsupported message subtypes.
- Posts all Slack replies as thread replies using say(..., thread_ts=event.get('thread_ts') or event['ts']).
- Forwards full Slack context to a local decision engine and executes returned Slack/GitHub actions.

Decision engine options, checked in this order:
1. DECISION_ENGINE_URL     - HTTP POST endpoint receiving JSON context.
2. DECISION_ENGINE_COMMAND - local command receiving JSON on stdin.
3. Interactive terminal    - prints context and waits for JSON actions.

Expected decision response shape:
{
  "actions": [
    {"type": "reply", "text": "I will look into this."},
    {"type": "reaction", "name": "eyes"},
    {"type": "github_create_issue", "repo": "owner/repo", "title": "...", "body": "...", "labels": ["bug"]},
    {"type": "github_comment_pr", "repo": "owner/repo", "pr_number": 123, "body": "..."},
    {"type": "github_comment_issue", "repo": "owner/repo", "issue_number": 456, "body": "..."}
  ]
}
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests
from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.interval_runner import IntervalRunner
from slack_sdk.web import WebClient

load_dotenv()

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
BOT_LOG_PATH = Path(os.getenv("BOT_LOG_PATH", "./bot_debug.log"))
BOT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(BOT_LOG_PATH, encoding="utf-8"),
    ],
    force=True,
)
log = logging.getLogger("slack-local-decision-bot")

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN", "").strip()
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
DEFAULT_GITHUB_REPO = os.getenv("DEFAULT_GITHUB_REPO", "").strip()
DECISION_ENGINE_URL = os.getenv("DECISION_ENGINE_URL", "").strip()
DECISION_ENGINE_COMMAND = os.getenv("DECISION_ENGINE_COMMAND", "").strip()
DECISION_ENGINE_AUTH_TOKEN = os.getenv("DECISION_ENGINE_AUTH_TOKEN", "").strip()
DECISION_ENGINE_TIMEOUT_SECONDS = int(os.getenv("DECISION_ENGINE_TIMEOUT_SECONDS", "60"))
THREAD_HISTORY_LIMIT = int(os.getenv("THREAD_HISTORY_LIMIT", "50"))
BOT_SOCKET_PING_INTERVAL_SECONDS = float(os.getenv("BOT_SOCKET_PING_INTERVAL_SECONDS", "30"))
BOT_SOCKET_RECONNECT_BACKOFF_SECONDS = float(os.getenv("BOT_SOCKET_RECONNECT_BACKOFF_SECONDS", "5"))
BOT_HISTORY_POLL_ENABLED = os.getenv("BOT_HISTORY_POLL_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
BOT_HISTORY_POLL_INTERVAL_SECONDS = float(os.getenv("BOT_HISTORY_POLL_INTERVAL_SECONDS", "5"))
BOT_HISTORY_POLL_STARTUP_LOOKBACK_SECONDS = float(os.getenv("BOT_HISTORY_POLL_STARTUP_LOOKBACK_SECONDS", "180"))

# If the user did not wire a custom decision engine, use the bundled Hermes
# adapter so queued Slack messages actually reach Hermes instead of falling back
# to no-op interactive mode when the bot is run without a TTY.
if not DECISION_ENGINE_URL and not DECISION_ENGINE_COMMAND:
    _bundled_hermes_engine = Path(__file__).with_name("hermes_decision_engine.py")
    if _bundled_hermes_engine.exists():
        DECISION_ENGINE_COMMAND = f"{shlex.quote(sys.executable)} {shlex.quote(str(_bundled_hermes_engine))}"
BOT_ACK_REACTION = os.getenv("BOT_ACK_REACTION", "eyes").strip().strip(":")
DECISION_INBOX_PATH = Path(os.getenv("DECISION_INBOX_PATH", "./decision_inbox.jsonl"))
SLACK_EVENT_LOG_PATH = Path(os.getenv("SLACK_EVENT_LOG_PATH", "./slack_events.jsonl"))
LOG_FULL_SLACK_EVENTS = os.getenv("LOG_FULL_SLACK_EVENTS", "true").lower() in {"1", "true", "yes", "on"}
TARGET_CHANNEL_NAME = os.getenv("TARGET_CHANNEL_NAME", "project-blt").strip()

_ALLOWED_REPOS_RAW = os.getenv("GITHUB_ALLOWED_REPOS", "").strip()
ALLOWED_GITHUB_REPOS = {r.strip().lower() for r in _ALLOWED_REPOS_RAW.split(",") if r.strip()}

if not SLACK_BOT_TOKEN.startswith("xoxb-"):
    raise RuntimeError("SLACK_BOT_TOKEN is missing or does not look like a bot token.")
if not SLACK_APP_TOKEN.startswith("xapp-"):
    raise RuntimeError("SLACK_APP_TOKEN is missing or does not look like a Socket Mode app token.")
if not TARGET_CHANNEL_NAME:
    raise RuntimeError("TARGET_CHANNEL_NAME must be set; default is project-blt.")

app = App(token=SLACK_BOT_TOKEN)
client: WebClient = app.client
work_queue: queue.Queue[dict[str, Any]] = queue.Queue()
_seen_lock = threading.Lock()
_seen_message_keys: dict[str, float] = {}
_channel_cache_lock = threading.Lock()
_channel_cache: dict[str, dict[str, Any]] = {}
SEEN_TTL_SECONDS = 10 * 60
BOT_USER_ID: str | None = None

# Smart filter configuration.
TECHNICAL_KEYWORDS = {
    "error",
    "exception",
    "traceback",
    "stacktrace",
    "bug",
    "issue",
    "pr",
    "pull request",
    "merge conflict",
    "review",
    "code",
    "deploy",
    "deployment",
    "build",
    "test",
    "tests",
    "pytest",
    "fix",
    "failing",
    "failed",
    "broken",
    "github",
    "repository",
    "repo",
    "branch",
    "commit",
    "ci",
    "workflow",
    "api",
    "endpoint",
    "database",
    "migration",
    "docker",
    "server",
    "frontend",
    "backend",
    "python",
    "javascript",
    "typescript",
    "django",
    "tailwind",
}
DEV_PROJECT_KEYWORDS = {
    "hermes",
    "blt",
    "owasp",
    "gsoc",
    "notion",
    "slack bot",
    "cron",
    "socket mode",
    "github",
    "repo",
    "repository",
    "pull request",
    "pr",
}
HELP_OR_QUESTION_PATTERNS = [
    r"\bhow\s+to\b",
    r"\bhow\s+do\s+i\b",
    r"\bhow\s+can\s+i\b",
    r"\bwhy\s+is\b",
    r"\bwhy\s+does\b",
    r"\bwhat\s+is\s+wrong\b",
    r"\bcan\s+someone\s+help\b",
    r"\bneed\s+help\b",
    r"\bhelp\s+with\b",
    r"\bany\s+idea\b",
]
GREETING_OR_ACK_ONLY = {
    "hi",
    "hello",
    "hey",
    "thanks",
    "thank you",
    "good morning",
    "good afternoon",
    "good evening",
    "lol",
    "haha",
    "cool",
    "nice",
    "awesome",
    "ok",
    "okay",
    "got it",
    "sure",
    "yes",
    "no",
    "yep",
    "nope",
    "great",
    "sounds good",
}
POSITIVE_STATUS_PATTERNS = [
    r"\b(build|tests?|ci|deploy(?:ment)?)\s+(passed|green|done|complete|completed|fixed|deployed|merged)\b",
    r"\b(done|fixed|merged|deployed|shipped)\b[.! ]*$",
]
FILE_REFERENCE_RE = re.compile(
    r"(?:^|\s)[\w./-]+\.(?:py|js|jsx|ts|tsx|html|css|md|yml|yaml|json|toml|sh|sql|go|rs|java|c|cc|cpp|h|hpp|rb|php)(?=\s|$|[:#])",
    re.IGNORECASE,
)
GITHUB_REFERENCE_RE = re.compile(r"(?:github\.com/\S+|\b[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+\b|\b#\d{2,}\b)")


def _now() -> float:
    return time.time()


def _cleanup_seen() -> None:
    cutoff = _now() - SEEN_TTL_SECONDS
    for key, ts in list(_seen_message_keys.items()):
        if ts < cutoff:
            _seen_message_keys.pop(key, None)


def should_skip_duplicate(event: dict[str, Any]) -> bool:
    """Avoid processing the same Slack message twice via app_mention + message."""
    channel = event.get("channel", "")
    ts = event.get("ts") or event.get("event_ts", "")
    if not channel or not ts:
        return False
    key = f"{channel}:{ts}"
    with _seen_lock:
        _cleanup_seen()
        if key in _seen_message_keys:
            return True
        _seen_message_keys[key] = _now()
    return False


def normalize_channel_name(name: str | None) -> str:
    return (name or "").strip().lower()


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")


def log_received_slack_event(stage: str, body: dict[str, Any] | None, event: dict[str, Any] | None) -> None:
    """Log every Slack payload before filtering so delivery can be verified."""
    body = body or {}
    event = event or {}
    payload: dict[str, Any] = {
        "received_at_unix": int(time.time()),
        "stage": stage,
        "body_type": body.get("type"),
        "event_id": body.get("event_id"),
        "event_time": body.get("event_time"),
        "team_id": body.get("team_id") or (body.get("team") or {}).get("id"),
        "event_type": event.get("type"),
        "event_subtype": event.get("subtype"),
        "channel": event.get("channel"),
        "channel_type": event.get("channel_type"),
        "user": event.get("user"),
        "bot_id": event.get("bot_id"),
        "ts": event.get("ts") or event.get("event_ts"),
        "thread_ts": event.get("thread_ts"),
        "text": event.get("text", ""),
    }
    if LOG_FULL_SLACK_EVENTS:
        payload["raw_event"] = event
    append_jsonl(SLACK_EVENT_LOG_PATH, payload)
    log.info(
        "SLACK_EVENT_RECEIVED stage=%s type=%s subtype=%s channel=%s user=%s bot_id=%s ts=%s text=%r",
        stage,
        payload.get("event_type"),
        payload.get("event_subtype"),
        payload.get("channel"),
        payload.get("user"),
        payload.get("bot_id"),
        payload.get("ts"),
        (payload.get("text") or "")[:250],
    )


def slack_event_logging_middleware(body: dict[str, Any], next: Callable[[], None], logger: logging.Logger) -> None:
    """Bolt middleware: log every received event before any listener filters it."""
    try:
        event = (body or {}).get("event") or {}
        log_received_slack_event("middleware", body, event)
    except Exception:
        logger.exception("Failed to log incoming Slack event")
    finally:
        next()


def slack_response_to_dict(response: Any) -> dict[str, Any]:
    """Convert Slack SDK responses safely.

    Slack SDK WebClient methods return SlackResponse objects. `dict(response)` can
    fail for those objects, so use response.data when present.
    """
    if isinstance(response, dict):
        return dict(response)
    data = getattr(response, "data", None)
    if isinstance(data, dict):
        return dict(data)
    # Very defensive fallback for any future mapping-like response type.
    if hasattr(response, "items"):
        return dict(response.items())
    return {"ok": False, "error": f"Unsupported Slack response type: {type(response).__name__}"}


def slack_api_call(method: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
    try:
        response = method(**kwargs)
        return slack_response_to_dict(response)
    except SlackApiError as exc:
        error = exc.response.get("error") if exc.response else str(exc)
        log.warning("Slack API call failed: %s(%s): %s", method.__name__, kwargs, error)
        return {"ok": False, "error": error}
    except Exception as exc:  # defensive logging, not expected
        log.exception("Unexpected Slack API failure in %s", method.__name__)
        return {"ok": False, "error": str(exc)}


def get_channel_info(channel_id: str | None) -> dict[str, Any] | None:
    if not channel_id:
        return None
    with _channel_cache_lock:
        cached = _channel_cache.get(channel_id)
    if cached is not None:
        return cached
    data = slack_api_call(client.conversations_info, channel=channel_id)
    if not data.get("ok"):
        info = {"id": channel_id, "error": data.get("error")}
    else:
        channel = data.get("channel") or {}
        info = {
            "id": channel.get("id"),
            "name": channel.get("name"),
            "is_channel": channel.get("is_channel"),
            "is_group": channel.get("is_group"),
            "is_im": channel.get("is_im"),
            "is_mpim": channel.get("is_mpim"),
            "is_private": channel.get("is_private"),
            "is_archived": channel.get("is_archived"),
        }
    with _channel_cache_lock:
        _channel_cache[channel_id] = info
    return info


def is_target_channel(channel_id: str | None) -> bool:
    """Only operate in the Slack channel named project-blt."""
    channel = get_channel_info(channel_id)
    actual_name = normalize_channel_name((channel or {}).get("name"))
    target_name = normalize_channel_name(TARGET_CHANNEL_NAME)
    if actual_name != target_name:
        log.info("Ignoring channel id=%s name=%s; target=%s", channel_id, actual_name, target_name)
        return False
    return True


def is_bot_message(event: dict[str, Any]) -> bool:
    """Ignore this bot, other bots, and Slack-generated message subtypes."""
    subtype = event.get("subtype")
    return bool(
        event.get("bot_id")
        or (BOT_USER_ID and event.get("user") == BOT_USER_ID)
        or subtype in {"bot_message", "message_changed", "message_deleted"}
    )


def is_bot_mentioned(text: str, bot_user_id: str | None) -> bool:
    if not bot_user_id:
        return False
    return f"<@{bot_user_id}>" in (text or "")


def normalize_message_text(message_text: str) -> str:
    text = (message_text or "").lower().strip()
    text = re.sub(r"<https?://[^>|]+\|([^>]+)>", r"\1", text)
    text = re.sub(r"<[@#!][^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def is_casual_or_ack_only(text: str) -> bool:
    normalized = normalize_message_text(text)
    cleaned = re.sub(r"[^a-z0-9\s]", "", normalized).strip()
    if cleaned in GREETING_OR_ACK_ONLY:
        return True
    tokens = cleaned.split()
    if 0 < len(tokens) <= 4 and all(tok in GREETING_OR_ACK_ONLY for tok in tokens):
        return True
    return False


def looks_like_positive_status_update(text: str) -> bool:
    normalized = normalize_message_text(text)
    if "?" in text:
        return False
    if any(re.search(pattern, normalized) for pattern in POSITIVE_STATUS_PATTERNS):
        # Do not suppress if the status also indicates a problem or request for help.
        problem_terms = {"failed", "failing", "error", "bug", "broken", "stuck", "help", "why", "how"}
        return not any(re.search(rf"\b{re.escape(term)}\b", normalized) for term in problem_terms)
    return False


def contains_keyword(normalized_text: str, keywords: set[str]) -> bool:
    """Keyword match with word boundaries so `pr` does not match `project`."""
    for keyword in keywords:
        pattern = r"(?<![a-z0-9_])" + re.escape(keyword) + r"(?![a-z0-9_])"
        if re.search(pattern, normalized_text):
            return True
    return False


def should_respond(message_text: str) -> bool:
    """Return True only for non-mentioned messages that look technical/actionable.

    True examples:
    - contains technical keywords: error, bug, issue, PR, pull request, code, deploy, build, test, fix
    - asks a development "how to" / "why is" question
    - references GitHub, repositories, PRs/issues, or code files
    - asks about previous work/projects such as Hermes, BLT, OWASP, GSoC, Notion, cron, Slack bot

    False examples:
    - greetings, thanks, acknowledgments
    - casual chat / small talk
    - positive status updates that do not ask for help
    - short yes/no/ok style replies
    """
    if not message_text or not message_text.strip():
        return False
    if is_casual_or_ack_only(message_text):
        return False
    if looks_like_positive_status_update(message_text):
        return False

    normalized = normalize_message_text(message_text)
    tokens = re.findall(r"[a-z0-9_./#-]+", normalized)
    has_question_mark = "?" in message_text
    has_help_pattern = any(re.search(pattern, normalized) for pattern in HELP_OR_QUESTION_PATTERNS)
    has_technical_keyword = contains_keyword(normalized, TECHNICAL_KEYWORDS)
    has_project_keyword = contains_keyword(normalized, DEV_PROJECT_KEYWORDS)
    references_file = bool(FILE_REFERENCE_RE.search(message_text))
    references_github = bool(GITHUB_REFERENCE_RE.search(message_text)) or "github" in normalized
    complex_question = has_question_mark and len(tokens) >= 8
    dev_question = has_help_pattern and (has_technical_keyword or has_project_keyword or references_file or references_github)
    previous_work_question = has_question_mark and has_project_keyword

    if references_file or references_github:
        return True
    if dev_question or previous_work_question:
        return True
    if has_technical_keyword:
        return True
    if complex_question and (has_project_keyword or has_technical_keyword):
        return True
    return False


def minimal_user(user_id: str | None) -> dict[str, Any] | None:
    if not user_id:
        return None
    data = slack_api_call(client.users_info, user=user_id)
    if not data.get("ok"):
        return {"id": user_id, "error": data.get("error")}
    user = data.get("user") or {}
    profile = user.get("profile") or {}
    return {
        "id": user.get("id"),
        "team_id": user.get("team_id"),
        "name": user.get("name"),
        "real_name": user.get("real_name"),
        "display_name": profile.get("display_name"),
        "is_bot": user.get("is_bot"),
        "tz": user.get("tz"),
    }


def minimal_channel(channel_id: str | None) -> dict[str, Any] | None:
    return get_channel_info(channel_id)


def fetch_thread_history(channel: str, thread_ts: str, limit: int = THREAD_HISTORY_LIMIT) -> list[dict[str, Any]]:
    data = slack_api_call(client.conversations_replies, channel=channel, ts=thread_ts, limit=limit)
    messages = data.get("messages") or [] if data.get("ok") else []
    compact: list[dict[str, Any]] = []
    for msg in messages:
        compact.append(
            {
                "type": msg.get("type"),
                "subtype": msg.get("subtype"),
                "user": msg.get("user"),
                "bot_id": msg.get("bot_id"),
                "text": msg.get("text", ""),
                "ts": msg.get("ts"),
                "thread_ts": msg.get("thread_ts"),
                "reactions": msg.get("reactions", []),
                "files": [
                    {
                        "id": f.get("id"),
                        "name": f.get("name"),
                        "mimetype": f.get("mimetype"),
                        "url_private": f.get("url_private"),
                    }
                    for f in msg.get("files", [])
                ],
            }
        )
    return compact


def mentioned_user_ids(text: str) -> list[str]:
    return sorted(set(re.findall(r"<@([A-Z0-9]+)>", text or "")))


def strip_bot_mention(text: str, bot_user_id: str | None) -> str:
    if not bot_user_id:
        return text or ""
    return re.sub(rf"<@{re.escape(bot_user_id)}>[\s:,-]*", "", text or "").strip()


def build_context(
    kind: str,
    body: dict[str, Any],
    event: dict[str, Any],
    bot_user_id: str | None,
    is_mention: bool,
    filter_reason: str,
) -> dict[str, Any]:
    channel = event.get("channel")
    message_ts = event.get("ts") or event.get("event_ts")
    thread_ts = event.get("thread_ts") or message_ts
    text = event.get("text", "")
    permalink = None
    if channel and message_ts:
        link_data = slack_api_call(client.chat_getPermalink, channel=channel, message_ts=message_ts)
        if link_data.get("ok"):
            permalink = link_data.get("permalink")

    history = fetch_thread_history(channel, thread_ts) if channel and thread_ts else []
    user_ids = {event.get("user")}
    user_ids.update(mentioned_user_ids(text))
    for msg in history:
        if msg.get("user"):
            user_ids.add(msg.get("user"))
    users = {uid: minimal_user(uid) for uid in sorted(uid for uid in user_ids if uid)}

    return {
        "kind": kind,
        "received_at_unix": int(time.time()),
        "team_id": body.get("team_id") or (body.get("team") or {}).get("id"),
        "enterprise_id": body.get("enterprise_id"),
        "event_id": body.get("event_id"),
        "event_time": body.get("event_time"),
        "bot_user_id": bot_user_id,
        "target_channel_name": TARGET_CHANNEL_NAME,
        "is_bot_mention": is_mention,
        "filter_reason": filter_reason,
        "message": {
            "channel": channel,
            "channel_type": event.get("channel_type"),
            "user": event.get("user"),
            "text": text,
            "text_without_bot_mention": strip_bot_mention(text, bot_user_id),
            "ts": message_ts,
            "thread_ts": thread_ts,
            "permalink": permalink,
            "raw_event": event,
        },
        "channel": minimal_channel(channel),
        "user": users.get(event.get("user")),
        "users": users,
        "thread": {
            "thread_ts": thread_ts,
            "history": history,
        },
    }


def save_context_to_inbox(context: dict[str, Any]) -> None:
    DECISION_INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
    with DECISION_INBOX_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(context, ensure_ascii=False) + "\n")


def call_decision_engine(context: dict[str, Any]) -> dict[str, Any]:
    """Send context to the configured local engine and return action JSON."""
    save_context_to_inbox(context)

    if DECISION_ENGINE_URL:
        headers = {"Content-Type": "application/json"}
        if DECISION_ENGINE_AUTH_TOKEN:
            headers["Authorization"] = f"Bearer {DECISION_ENGINE_AUTH_TOKEN}"
        response = requests.post(
            DECISION_ENGINE_URL,
            headers=headers,
            json=context,
            timeout=DECISION_ENGINE_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()

    if DECISION_ENGINE_COMMAND:
        proc = subprocess.run(
            shlex.split(DECISION_ENGINE_COMMAND),
            input=json.dumps(context, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=DECISION_ENGINE_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Decision command exited {proc.returncode}: {proc.stderr.strip()}")
        return json.loads(proc.stdout)

    return call_interactive_decision_engine(context)


def call_interactive_decision_engine(context: dict[str, Any]) -> dict[str, Any]:
    """Fallback local decision engine: ask the human in the terminal."""
    msg = context.get("message") or {}
    user = context.get("user") or {}
    channel = context.get("channel") or {}
    print("\n" + "=" * 80)
    print("Slack event received")
    print(f"Channel: #{channel.get('name') or msg.get('channel')}")
    print(f"User: {user.get('display_name') or user.get('real_name') or user.get('name') or msg.get('user')}")
    print(f"Thread: {msg.get('thread_ts')}")
    print(f"Filter: {context.get('filter_reason')} mention={context.get('is_bot_mention')}")
    print(f"Text: {msg.get('text')}")
    print(f"Permalink: {msg.get('permalink')}")
    print(f"Full context appended to: {DECISION_INBOX_PATH.resolve()}")
    print("\nReturn JSON like:")
    print('{"actions":[{"type":"reply","text":"Thanks, I will check."},{"type":"reaction","name":"eyes"}]}')
    print("Leave blank for no action.")

    if not sys.stdin.isatty():
        log.info("No interactive TTY; returning no-op decision.")
        return {"actions": []}

    raw = input("decision> ").strip()
    if not raw:
        return {"actions": []}
    return json.loads(raw)


def github_headers() -> dict[str, str]:
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is required for GitHub actions.")
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "slack-local-decision-bot",
    }


def assert_repo_allowed(repo: str) -> str:
    repo = (repo or DEFAULT_GITHUB_REPO).strip()
    if not repo or "/" not in repo:
        raise ValueError("GitHub action requires repo='owner/repo' or DEFAULT_GITHUB_REPO.")
    if ALLOWED_GITHUB_REPOS and repo.lower() not in ALLOWED_GITHUB_REPOS:
        raise PermissionError(f"Repo {repo} is not in GITHUB_ALLOWED_REPOS.")
    return repo


def github_request(method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"https://api.github.com{path}"
    response = requests.request(method, url, headers=github_headers(), json=payload, timeout=30)
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub API {method} {path} failed: {response.status_code} {response.text[:500]}")
    return response.json() if response.text else {}


def github_create_issue(action: dict[str, Any]) -> dict[str, Any]:
    repo = assert_repo_allowed(action.get("repo", ""))
    payload: dict[str, Any] = {
        "title": action["title"],
        "body": action.get("body", ""),
    }
    if action.get("labels"):
        payload["labels"] = action["labels"]
    if action.get("assignees"):
        payload["assignees"] = action["assignees"]
    return github_request("POST", f"/repos/{repo}/issues", payload)


def github_comment_issue_or_pr(action: dict[str, Any], number_key: str) -> dict[str, Any]:
    repo = assert_repo_allowed(action.get("repo", ""))
    number = action.get(number_key) or action.get("number")
    if not number:
        raise ValueError(f"GitHub comment action requires {number_key} or number.")
    payload = {"body": action["body"]}
    return github_request("POST", f"/repos/{repo}/issues/{int(number)}/comments", payload)


def post_thread_reply(text: str, context: dict[str, Any], say: Callable[..., Any] | None) -> None:
    """Post every Slack response as a thread reply.

    Required response format:
        say(text=response_text, thread_ts=event.get('thread_ts') or event['ts'])
    """
    msg = context.get("message") or {}
    event = msg.get("raw_event") or {}
    response_text = text
    thread_ts = event.get("thread_ts") or event["ts"]
    if say is not None:
        say(text=response_text, thread_ts=thread_ts)
        return
    # Fallback for tests or non-Bolt contexts. Runtime event processing passes say.
    client.chat_postMessage(channel=msg["channel"], text=response_text, thread_ts=thread_ts)


def execute_actions(decision: dict[str, Any], context: dict[str, Any], say: Callable[..., Any] | None) -> None:
    actions = decision.get("actions") or []
    if not isinstance(actions, list):
        raise ValueError("Decision response must contain actions: list")

    msg = context.get("message") or {}
    channel = msg.get("channel")
    message_ts = msg.get("ts")

    for idx, action in enumerate(actions, start=1):
        if not isinstance(action, dict):
            log.warning("Skipping non-object action #%s: %r", idx, action)
            continue
        action_type = (action.get("type") or action.get("action") or "").strip().lower()
        try:
            if action_type in {"noop", "no_op"}:
                continue

            if action_type in {"reply", "slack_reply", "post_message"}:
                # Intentionally ignore action.channel/thread=false; all Slack replies stay in the triggering thread.
                post_thread_reply(action["text"], context, say)
                log.info("Executed threaded Slack reply action.")

            elif action_type in {"reaction", "add_reaction", "slack_reaction"}:
                target_channel = action.get("channel") or channel
                target_ts = action.get("timestamp") or action.get("ts") or message_ts
                name = (action.get("name") or action.get("reaction") or "eyes").strip().strip(":")
                if not target_channel or not target_ts:
                    raise ValueError("Reaction requires channel and timestamp.")
                try:
                    client.reactions_add(channel=target_channel, timestamp=target_ts, name=name)
                except SlackApiError as exc:
                    if exc.response and exc.response.get("error") == "already_reacted":
                        log.info("Reaction already present: %s", name)
                    else:
                        raise
                log.info("Executed Slack reaction action.")

            elif action_type == "github_create_issue":
                issue = github_create_issue(action)
                log.info("Created GitHub issue: %s", issue.get("html_url"))
                if action.get("reply_with_url", True) and channel:
                    post_thread_reply(f"Created GitHub issue: {issue.get('html_url')}", context, say)

            elif action_type in {"github_comment_pr", "github_comment_pull_request"}:
                comment = github_comment_issue_or_pr(action, "pr_number")
                log.info("Commented on PR: %s", comment.get("html_url"))
                if action.get("reply_with_url", True) and channel:
                    post_thread_reply(f"Commented on PR: {comment.get('html_url')}", context, say)

            elif action_type in {"github_comment_issue", "github_comment"}:
                comment = github_comment_issue_or_pr(action, "issue_number")
                log.info("Commented on issue/PR: %s", comment.get("html_url"))
                if action.get("reply_with_url", True) and channel:
                    post_thread_reply(f"Commented on GitHub: {comment.get('html_url')}", context, say)

            else:
                raise ValueError(f"Unsupported action type: {action_type!r}")
        except Exception as exc:
            log.exception("Action #%s failed: %s", idx, action_type)
            if channel and action.get("reply_on_error", True):
                post_thread_reply(f"Action `{action_type or 'unknown'}` failed: {exc}", context, say)


def enqueue_event(
    kind: str,
    body: dict[str, Any],
    event: dict[str, Any],
    say: Callable[..., Any] | None,
    is_mention: bool,
    filter_reason: str,
) -> None:
    channel = event.get("channel")
    if not is_target_channel(channel):
        log.info("Skipping event outside #%s: channel_id=%s", TARGET_CHANNEL_NAME, channel)
        return
    if should_skip_duplicate(event):
        log.info("Skipping duplicate Slack message event.")
        return
    work_queue.put(
        {
            "kind": kind,
            "body": body,
            "event": event,
            "say": say,
            "is_mention": is_mention,
            "filter_reason": filter_reason,
        }
    )
    log.info("Queued %s event from target channel=%s ts=%s reason=%s", kind, channel, event.get("ts"), filter_reason)


def worker_loop(bot_user_id: str | None) -> None:
    while True:
        item = work_queue.get()
        try:
            context = build_context(
                item["kind"],
                item["body"],
                item["event"],
                bot_user_id,
                bool(item.get("is_mention")),
                item.get("filter_reason", "unknown"),
            )
            if BOT_ACK_REACTION:
                msg = context.get("message") or {}
                try:
                    client.reactions_add(
                        channel=msg.get("channel"),
                        timestamp=msg.get("ts"),
                        name=BOT_ACK_REACTION,
                    )
                except SlackApiError as exc:
                    if not exc.response or exc.response.get("error") != "already_reacted":
                        log.debug("Ack reaction failed: %s", exc)
            decision = call_decision_engine(context)
            execute_actions(decision, context, item.get("say"))
        except Exception as exc:
            log.exception("Failed while processing Slack event.")
            try:
                context = build_context(
                    item["kind"],
                    item["body"],
                    item["event"],
                    bot_user_id,
                    bool(item.get("is_mention")),
                    item.get("filter_reason", "unknown"),
                )
                post_thread_reply(f"Local bot processing failed: {exc}", context, item.get("say"))
            except Exception:
                log.exception("Could not send threaded failure reply.")
        finally:
            work_queue.task_done()


def install_socket_mode_resilience(handler: SocketModeHandler) -> None:
    """Force-reconnect Socket Mode if websocket health checks fail.

    The built-in Slack SDK monitor can repeatedly log BrokenPipeError from
    websocket ping/check_state without creating a fresh endpoint. For this local
    bot, a failed health check means the socket is stale enough to replace.
    """
    socket_client = handler.client

    def robust_monitor_current_session() -> None:
        if not getattr(socket_client, "current_app_monitor_started", False):
            return
        try:
            current_session = getattr(socket_client, "current_session", None)
            if current_session is not None:
                current_session.check_state()

            current_session = getattr(socket_client, "current_session", None)
            if socket_client.auto_reconnect_enabled and (current_session is None or not current_session.is_active()):
                log.warning("Socket Mode session is inactive; forcing reconnect")
                socket_client.connect_to_new_endpoint(force=True)
        except Exception as exc:
            log.warning(
                "Socket Mode state check failed; forcing reconnect: %s",
                exc,
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            if getattr(socket_client, "auto_reconnect_enabled", False) and not getattr(socket_client, "closed", False):
                try:
                    socket_client.connect_to_new_endpoint(force=True)
                except Exception:
                    log.exception("Socket Mode forced reconnect failed")

    existing_monitor = getattr(socket_client, "current_app_monitor", None)
    if existing_monitor is not None and existing_monitor.is_alive():
        existing_monitor.shutdown()
    socket_client.current_app_monitor = IntervalRunner(
        robust_monitor_current_session,
        BOT_SOCKET_PING_INTERVAL_SECONDS,
    )
    log.info(
        "Installed resilient Socket Mode monitor: ping_interval=%ss reconnect_backoff=%ss",
        BOT_SOCKET_PING_INTERVAL_SECONDS,
        BOT_SOCKET_RECONNECT_BACKOFF_SECONDS,
    )


def create_socket_mode_handler() -> SocketModeHandler:
    handler = SocketModeHandler(
        app,
        SLACK_APP_TOKEN,
        auto_reconnect_enabled=True,
        ping_interval=BOT_SOCKET_PING_INTERVAL_SECONDS,
    )
    install_socket_mode_resilience(handler)
    return handler


def start_socket_mode_handler_forever() -> None:
    """Run Socket Mode with process-level restart if the handler ever exits."""
    while True:
        handler = create_socket_mode_handler()
        try:
            handler.start()
            return
        except KeyboardInterrupt:
            log.info("Keyboard interrupt received; closing Socket Mode handler")
            handler.close()
            raise
        except Exception:
            log.exception(
                "Socket Mode handler exited unexpectedly; restarting in %s seconds",
                BOT_SOCKET_RECONNECT_BACKOFF_SECONDS,
            )
            try:
                handler.close()
            except Exception:
                log.exception("Failed to close crashed Socket Mode handler cleanly")
            time.sleep(BOT_SOCKET_RECONNECT_BACKOFF_SECONDS)


app.use(slack_event_logging_middleware)


@app.event("app_mention")
def handle_app_mention_events(
    body: dict[str, Any],
    event: dict[str, Any],
    say: Callable[..., Any],
    logger: logging.Logger,
) -> None:
    if is_bot_message(event):
        return
    # Always respond to app mentions in #project-blt. enqueue_event handles channel-name validation.
    enqueue_event("app_mention", body, event, say, is_mention=True, filter_reason="bot_mentioned")


@app.event("message")
def handle_message_events(
    body: dict[str, Any],
    event: dict[str, Any],
    say: Callable[..., Any],
    logger: logging.Logger,
) -> None:
    if is_bot_message(event):
        return
    if not is_target_channel(event.get("channel")):
        return

    text = event.get("text") or ""
    mentioned = is_bot_mentioned(text, BOT_USER_ID)
    if mentioned:
        enqueue_event("message_mention", body, event, say, is_mention=True, filter_reason="bot_mentioned")
        return

    if should_respond(text):
        enqueue_event("message", body, event, say, is_mention=False, filter_reason="smart_filter")
    else:
        log.info("Smart filter ignored non-mentioned message: %r", text[:160])


def main() -> None:
    global BOT_USER_ID
    log.info("Booting Slack local decision bot")
    log.info("Bot debug log path: %s", BOT_LOG_PATH.resolve())
    log.info("Slack raw event log path: %s", SLACK_EVENT_LOG_PATH.resolve())
    log.info("Token presence: bot=%s app=%s", bool(SLACK_BOT_TOKEN), bool(SLACK_APP_TOKEN))
    auth = client.auth_test()
    if not auth.get("ok"):
        raise RuntimeError(f"Slack auth_test failed: {auth}")
    BOT_USER_ID = auth.get("user_id")
    log.info("Connected as bot user %s in team %s (%s)", BOT_USER_ID, auth.get("team"), auth.get("team_id"))
    log.info("Target channel name: #%s", TARGET_CHANNEL_NAME)
    log.info("Decision mode: %s", "url" if DECISION_ENGINE_URL else "command" if DECISION_ENGINE_COMMAND else "interactive-terminal")
    if DECISION_ENGINE_COMMAND:
        log.info("Decision command: %s", DECISION_ENGINE_COMMAND)
    if DECISION_ENGINE_URL:
        log.info("Decision URL configured: %s", DECISION_ENGINE_URL)
    log.info("Inbox path: %s", DECISION_INBOX_PATH.resolve())

    worker = threading.Thread(target=worker_loop, args=(BOT_USER_ID,), daemon=True)
    worker.start()
    log.info("Worker thread started")

    log.info("Starting Slack Socket Mode handler; waiting for events...")
    start_socket_mode_handler_forever()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("Fatal bot startup/runtime error")
        raise
