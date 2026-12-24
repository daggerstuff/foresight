# Foresight Persistent Memory (Cursor)

You have access to the Foresight persistent memory MCP server (server name: `foresight`).
Use it to recall stored context and persist important information across sessions.

## Standing directives

1. Apply any `[FORESIGHT CONTINUITY CONTEXT]` memories and standing preferences injected above naturally.
2. At the start of new tasks, on topic shifts, or before non-trivial planning/coding, call `inject_context` with the current subject to recall relevant context.
3. Continuous in-flight capture: store key decisions, bug fixes, operational findings, and user preferences **immediately** as they arise using `capture_in_flight_memory` or `manage_memories`.
4. When the user states a preference or makes an architecture/technical decision, persist it immediately via `manage_context_blocks` (e.g. `action="update", label="user_preferences"`) or `manage_memories`.

## Tools

- `inject_context` — recall relevant memories for the conversation.
- `manage_memories` — store/update/delete memories.
- `manage_context_blocks` — manage standing guidance and preferences.
- `capture_in_flight_memory` — mid-session capture.
- `search_memories` — search memory.
- `memory.reflect` (if available) — review what is stored.
