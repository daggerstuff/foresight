# Sample session — what Foresight looks like in Claude Code

A scripted session showing the visible markers the plugin emits. Markers follow
the benefit standard in `plugins/telemetry/README.md`: recall shows
`[FORESIGHT CONTINUITY CONTEXT]`, capture confirms with `[FORESIGHT]`, and the
write-back nudge uses `[FORESIGHT WRITE-BACK]`.

## 1. Recall on prompt submit

User prompt:

```
how did we configure the staging deploy last time?
```

The UserPromptSubmit hook calls `POST /ui/api/inject`, and Claude Code receives:

```
[FORESIGHT CONTINUITY CONTEXT]
## Relevant memories
- Staging deploys run `foresight deploy --env staging` from CI, not locally (2026-10-14)
- Deploy rollback procedure: `foresight rollback --to <tag>`; takes ~40s

## Standing Memory Directives
You have access to the Foresight persistent memory MCP server.
- Apply the memories and context blocks above naturally.
- Continuous In-Flight Capture: Store key decisions, bug fixes, operational findings, and user preferences IMMEDIATELY ...
- At start of tasks or topic shifts, call `inject_context`.
- When user states preferences or makes architecture decisions, call `manage_context_blocks` or `capture_in_flight_memory` to persist them immediately.
[/FORESIGHT CONTINUITY CONTEXT]
```

When gated recall is enabled (`FORESIGHT_GATED_RECALL=true`) and the top score
is below threshold, the memory body is withheld and only the reminder is shown:

```
[FORESIGHT CONTINUITY CONTEXT]
[FORESIGHT] Persistent memory active. Call inject_context or search_memories to recall stored context.
[/FORESIGHT CONTINUITY CONTEXT]
```

## 2. In-flight capture during the session

When the user states a durable fact — e.g. "always deploy staging from CI" — the
hook's write-back nudge appears as a system message at Stop:

```
[FORESIGHT WRITE-BACK] Session produced storable decisions or findings. Consider persisting them with capture_in_flight_memory or manage_memories before ending.
```

In `FORESIGHT_HOOK_MODE=direct`, prompt/stop/precompact payloads are also POSTed
to `/ui/api/capture` and `/session/transcript` immediately. In the default
`cache` mode they land in `~/.cache/foresight/hook-cache.jsonl` (ephemeral,
72h TTL) and are flushed on demand.

## 3. Post-compact re-injection

After `/compact`, the PostCompact hook re-injects recall plus the recent local
cache via `hookSpecificOutput.additionalContext` — the same
`[FORESIGHT CONTINUITY CONTEXT]` block shape as step 1.

## 4. Status / doctor

```bash
python3 ~/.claude/hooks/foresight_hook.py status   # one-line health check
python3 ~/.claude/hooks/foresight_hook.py doctor   # config + health detail
```

```
[FORESIGHT] status: ok (uptime=331960s, memories=1281)
```

## 5. Failure mode

With the Foresight server stopped, every hook exits 0 with no stdout — Claude
Code sessions continue normally and memory resumes when the server returns.
`status` reports `[FORESIGHT] status: unreachable (...)` instead of failing.
