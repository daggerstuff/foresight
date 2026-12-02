---
description: Foresight persistent memory — recall, capture, and status conventions for Gemini/Antigravity agents.
---

# Foresight persistent memory

This workspace has access to the **Foresight** persistent-memory MCP server
(`foresight`). Memory survives across sessions, projects, and agents.

## Recall

- At the start of tasks or topic shifts, call the `inject_context` MCP tool
  with a short description of what you are working on.
- Use `search_memories` for targeted lookups (decisions, preferences, past
  fixes, conventions).
- Context blocks (standing guidance) are injected automatically by the
  Foresight hook as `[FORESIGHT CONTINUITY CONTEXT]` blocks — apply them
  naturally; do not echo them back to the user.

## Capture

- Store durable facts IMMEDIATELY when they appear — do not wait for
  session end: decisions, bug fixes and root causes, user preferences,
  conventions, and operational findings.
- Use `capture_in_flight_memory` or `manage_memories` with
  `{"action": "store", ...}`.
- Secrets, credentials, and tokens must never be stored.

## Status

- `python3 ~/.gemini/foresight/foresight_hook.py status` prints a one-line
  `[FORESIGHT] status:` health check; `doctor` adds config detail. Both are
  safe to run at any time and exit 0 even when the server is down.
