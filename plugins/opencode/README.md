# Foresight plugin for OpenCode

Persistent memory for OpenCode via the Foresight server. Injects continuity
context into the system prompt, captures completed turns in the background,
scrubs credentials, and reports benefit markers/telemetry.

## Install

```bash
bash plugins/opencode/install.sh
```

Options: `--url URL`, `--api-key KEY`, `--identity ID`, `--dry-run`,
`--uninstall`.

Env overrides: `FORESIGHT_MCP_URL`, `FORESIGHT_API_KEY`, `FORESIGHT_IDENTITY`,
`OPENCODE_HOME` (default `~/.config/opencode`).

## What gets installed

- `~/.config/opencode/plugins/foresight-autoinject.js`
- `opencode.json(c)`: `mcp.foresight` (remote MCP endpoint) + `plugin` entry
- `~/.config/foresight/credentials.env` (chmod 600) when credentials are given

## Behavior

- Recall: REST `/ui/api/inject` first, MCP `inject_context` fallback. The
  `[FORESIGHT CONTINUITY CONTEXT]` block is appended to the system prompt.
- Capture: completed assistant turns are scrubbed and distilled via
  `process_session_transcript` in the background.
- Telemetry: events (`recall.injected`, `recall.empty`, `capture.stored`) are
  recorded via `/ui/api/telemetry/event`. The plugin appends the continuity
  block to the system prompt and has no status/doctor surface.
- Fail-safe: server errors/outages never break the session; recall retries
  back off for 15s.

## Uninstall

```bash
bash plugins/opencode/install.sh --uninstall
```
