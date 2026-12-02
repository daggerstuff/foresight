---
name: foresight
description: "Foresight persistent memory: recall context at task start, store decisions and findings in-flight, check status. Use when the foresight MCP server is connected or the user asks to remember something across sessions."
license: MIT
metadata:
  author: daggerstuff
  version: '1.0.0'
---

# Foresight

Foresight is a persistent memory MCP server. Memories and context blocks
survive across sessions, projects, and agent restarts.

## Recall

- At task start or topic shifts, call `inject_context` with a short
  description of what you are working on; use `search_memories` for targeted
  lookups.
- `[FORESIGHT CONTINUITY CONTEXT]` blocks injected by the hook are already
  loaded — apply them, do not echo them back.

## Capture

- Store durable facts IMMEDIATELY: decisions, bug fixes and root causes,
  user preferences, conventions, operational findings. Use
  `capture_in_flight_memory` or `manage_memories` with `{"action": "store"}`.
- NEVER store secrets, API keys, tokens, or credentials.

## Status

- `python3 ~/.codex/foresight/foresight_hook.py status` prints a one-line
  `[FORESIGHT] status:` health check; `doctor` adds config detail. Both exit
  0 even when the server is down.
