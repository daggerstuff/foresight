## Foresight persistent memory

This environment has the **Foresight** persistent-memory MCP server
(`foresight`). Memory survives across sessions and projects.

- At task start or topic shifts, call the `inject_context` MCP tool with a
  short description of what you are working on; use `search_memories` for
  targeted lookups.
- Store durable facts IMMEDIATELY — decisions, bug fixes and root causes,
  user preferences, conventions, operational findings — via
  `capture_in_flight_memory` or `manage_memories` (`{"action": "store"}`).
- NEVER store secrets, API keys, tokens, or credentials.
- Context blocks injected by the Foresight hook appear as
  `[FORESIGHT CONTINUITY CONTEXT]` blocks — apply them, do not echo them.
