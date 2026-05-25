# Slack Local Decision Bot

A local Slack Socket Mode bot for macOS. It only operates in the Slack channel named `project-blt`, always responds to @mentions there, and uses smart filtering for non-mentioned channel messages. It builds a full context payload, forwards that payload to a local decision engine, then executes returned actions such as threaded Slack replies, reactions, GitHub issue creation, and GitHub PR/issue comments.

The bot runs only while your Mac is awake and this Python process is running. All Slack replies are posted in threads, never as new top-level channel messages. The Socket Mode loop includes a local reconnect watchdog so dropped websocket health checks such as `BrokenPipeError` force a fresh Slack endpoint instead of leaving the bot stale.

## Files

- `bot.py` — Slack Socket Mode bot and action executor.
- `requirements.txt` — Python dependencies.
- `.env.example` — configuration template.
- `.gitignore` — keeps `.env` and runtime logs out of git.

## 1. Slack app configuration

In your Slack app settings:

1. Enable Socket Mode.
2. Create an App-Level Token with scope:
   - `connections:write`
3. Bot Token Scopes recommended:
   - `app_mentions:read`
   - `channels:history`
   - `channels:read`
   - `groups:history` if private channels are needed
   - `groups:read` if private channels are needed
   - `im:history` if DMs are needed
   - `im:read` if DMs are needed
   - `mpim:history` if group DMs are needed
   - `mpim:read` if group DMs are needed
   - `users:read`
   - `chat:write`
   - `reactions:write`
4. Event Subscriptions / Subscribe to bot events:
   - `app_mention`
   - `message.channels`
   - Optional: `message.groups`, `message.im`, `message.mpim`
5. Reinstall the app to your workspace after changing scopes/events.
6. Invite the bot to any channel where it should read messages:
   `/invite @your-bot-name`

## 2. Local setup

From this directory:

```bash
cd /Users/mdkaifansari04/code/slack-local-decision-bot
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and add your real Slack tokens. Do not commit `.env`.

If you want GitHub actions, also set:

```dotenv
GITHUB_TOKEN=github_pat_or_token_here
DEFAULT_GITHUB_REPO=OWASP-BLT/BLT
GITHUB_ALLOWED_REPOS=OWASP-BLT/BLT,mdkaifansari04/BLT
```

The GitHub token needs repo permissions appropriate for what you want the bot to do:

- Create issues: Issues read/write or repo access depending on repository visibility.
- Comment on PRs: Pull requests/issues comment permission; GitHub PR comments use the Issues comments API endpoint.

## 3. Decision engine modes

The bot supports three modes.

### Mode A: HTTP local decision engine

Set:

```dotenv
DECISION_ENGINE_URL=http://127.0.0.1:8000/slack/decide
DECISION_ENGINE_AUTH_TOKEN=
```

The bot POSTs full Slack context as JSON to that endpoint.

The bundled Hermes command engine (`hermes_decision_engine.py`) asks Hermes for strict JSON. If Hermes accidentally returns a plain text answer instead of JSON, the adapter wraps that text as a Slack thread reply so the bot still responds instead of silently dropping the message.

Example response:

```json
{
  "actions": [
    {"type": "reaction", "name": "eyes"},
    {"type": "reply", "text": "I received this and will check."}
  ]
}
```

### Mode B: Local command decision engine

Set:

```dotenv
DECISION_ENGINE_COMMAND=python3 ./my_decision_engine.py
```

The command receives JSON context on stdin and must print JSON action output on stdout.

### Mode C: Interactive terminal fallback

If neither `DECISION_ENGINE_URL` nor `DECISION_ENGINE_COMMAND` is set, the bot prints every Slack event in your terminal and asks for JSON actions manually.

Example manual input:

```json
{"actions":[{"type":"reply","text":"Thanks, I am looking into it."},{"type":"reaction","name":"eyes"}]}
```

All contexts are also appended to:

```text
./decision_inbox.jsonl
```

Every Slack event received by Bolt, before any channel/filter decision, is logged to both stdout and:

```text
./slack_events.jsonl
```

If this file stays empty while you send Slack messages, Slack is not delivering events to the running bot process. Check Socket Mode, event subscriptions, scopes, and whether the bot is invited to `project-blt`.

## 4. Supported actions

### Slack reply

Slack replies are always sent as thread replies under the triggering message. `channel`, `thread`, and `thread_ts` overrides are intentionally ignored for reply actions so the bot never posts a top-level response.

```json
{"type":"reply","text":"Message text"}
```

### Slack reaction

```json
{"type":"reaction", "name":"eyes"}
```

### Create GitHub issue

```json
{
  "type": "github_create_issue",
  "repo": "OWASP-BLT/BLT",
  "title": "Bug title",
  "body": "Issue body",
  "labels": ["bug"]
}
```

### Comment on PR

```json
{
  "type": "github_comment_pr",
  "repo": "OWASP-BLT/BLT",
  "pr_number": 123,
  "body": "PR comment body"
}
```

### Comment on issue

```json
{
  "type": "github_comment_issue",
  "repo": "OWASP-BLT/BLT",
  "issue_number": 456,
  "body": "Issue comment body"
}
```

## 5. Run locally

```bash
cd /Users/mdkaifansari04/code/slack-local-decision-bot
source .venv/bin/activate
python bot.py
```

Keep this terminal open. The bot is active only while this process is running.

## 6. Test

1. Invite the bot to the `project-blt` channel.
2. Mention it:
   `@your-bot-name hello`
   Mentions in `project-blt` are always forwarded to the decision engine.
3. Send a non-mentioned technical message, for example:
   `Why is the BLT test build failing on this PR?`
   Casual messages like `hi`, `cool`, or `thanks` are ignored.
4. In interactive mode, the event appears in your terminal and waits for JSON actions.
5. Paste a simple reply action:

```json
{"actions":[{"type":"reply","text":"Local bot test received."}]}
```

## 8. Troubleshooting no events

Run:

```bash
cd /Users/mdkaifansari04/code/slack-local-decision-bot
source .venv/bin/activate
python diagnose_slack.py
```

What the key signals mean:

- `bot auth_test: ok` means the `xoxb-` token is valid.
- `apps.connections.open: ok` means the `xapp-` token can open Socket Mode.
- `channel lookup 'project-blt': 1 match(es)` and `is_member=True` means the bot can see the channel and is invited.
- `bot_debug.log` showing `A new session has been established` means the local Socket Mode websocket is connected.
- If all of the above are OK but `slack_events.jsonl` stays empty after you send messages, Slack is not delivering events to the app. Fix Slack App config:
  1. App settings → Event Subscriptions → Enable Events = On
  2. Subscribe to bot events:
     - `app_mention`
     - `message.channels`
  3. OAuth & Permissions scopes should include:
     - `app_mentions:read`
     - `channels:history`
     - `channels:read`
     - `chat:write`
     - `reactions:write`
     - `users:read`
  4. Reinstall the app to the workspace after changing events/scopes.
  5. Invite the bot again in Slack:
     `/invite @your-bot-name`

## 9. Safety notes

- Keep `.env` local. It is ignored by git.
- Rotate Slack tokens if they were pasted into chat, issue trackers, or committed anywhere.
- Use `TARGET_CHANNEL_NAME=project-blt` to set the only Slack channel where the bot operates.
- Use `GITHUB_ALLOWED_REPOS=owner/repo` to restrict GitHub actions.
- Keep GitHub tokens least-privilege.
