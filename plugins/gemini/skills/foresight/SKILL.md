---
name: foresight
description: Persistent memory via the Foresight MCP server — recall context across sessions, capture decisions and findings in-flight, and check memory health.
---

# Foresight persistent memory

Foresight gives you durable memory that survives sessions, projects, and
agent restarts. The `foresight` MCP server is configured for this environment;
call its tools directly — no setup needed.

## When to recall

- **Session/task start or topic shift** → call `inject_context` with a short
  natural-language description of what you are doing. It returns the most
  relevant memories plus standing context blocks in one shot.
- **Specific lookup** → `search_memories` (keyword/semantic/hybrid),
  `manage_context_blocks` to list standing guidance, temporal queries for
  "what changed recently" questions.
- Hook-injected `[FORESIGHT CONTINUITY CONTEXT]` blocks already contain the
  top recall results — do not call `inject_context` again for the same turn.

## When to capture

Store IMMEDIATELY — mid-task, not at wrap-up:

- Architecture/design decisions and their rationale
- Bug fixes: symptom → root cause → fix
- User preferences and conventions ("always use X", "never do Y")
- Operational findings: flaky tests, deploy quirks, environment gotchas

Tools: `capture_in_flight_memory` for quick stores, `manage_memories` with
`{"action": "store" | "update" | "delete", ...}` for lifecycle control,
`manage_context_blocks` for standing guidance the agent should always see.

## Rules

- NEVER store secrets, API keys, tokens, passwords, or credentials.
- Memory calls are best-effort: if the server is unreachable, continue the
  task normally — do not retry in a loop or block on memory.
- Lane/identity is configured by the installer; do not pass tenant or user
  ids as loose tool arguments.

## Status

`python3 ~/.gemini/foresight/foresight_hook.py status` — one-line health
check; `doctor` for config detail. Both exit 0 even when the server is down.
