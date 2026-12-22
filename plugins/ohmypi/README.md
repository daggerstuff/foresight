# Foresight plugin for Oh My Pi (OMP)

Persistent memory for the OMP Pi runtime. Injects continuity context when an
agent starts and captures the session transcript when it ends.

## Install

```bash
bash plugins/ohmypi/install.sh
```

Options: `--url URL`, `--api-key KEY`, `--identity ID`, `--dry-run`,
`--uninstall`.

Env overrides: `FORESIGHT_MCP_URL`, `FORESIGHT_API_KEY`, `FORESIGHT_IDENTITY`,
`OMP_HOME` (default `~/.omp`).

## What gets installed

- `~/.omp/agent/extensions/foresight-omp-autoinject.ts`
- `~/.config/foresight/credentials.env` (chmod 600) when credentials are given

## Behavior

- `before_agent_start`: calls `/ui/api/inject` and appends the
  `[FORESIGHT CONTINUITY CONTEXT]` block to the returned `systemPrompt` array
  (preserving the host's existing prompt).
- `agent_end`: scrubs and sends the last messages to `process_session_transcript`
  via MCP.
- Telemetry: records `recall.injected` / `recall.empty` / `capture.stored`.
- Fail-safe: all failures are swallowed; a down server never breaks OMP.

## Uninstall

```bash
bash plugins/ohmypi/install.sh --uninstall
```
