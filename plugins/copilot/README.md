# Foresight plugin for GitHub Copilot CLI

Persistent memory for Copilot CLI via the Foresight server. Hooks recall on
`sessionStart` / `userPromptSubmitted` and capture transcripts on `sessionEnd`.

## Install

```bash
bash plugins/copilot/install.sh
```

Options: `--url URL`, `--api-key KEY`, `--identity ID`, `--dry-run`,
`--uninstall`.

Env overrides: `FORESIGHT_MCP_URL`, `FORESIGHT_API_KEY`, `FORESIGHT_IDENTITY`,
`COPILOT_HOME` (default `~/.copilot`).

## What gets installed

- `~/.copilot/hooks/foresight-hook.js`
- `~/.copilot/hooks/foresight.json` (hook registration)
- `~/.config/foresight/credentials.env` (chmod 600) when credentials are given

## Behavior

- Recall: `sessionstart` / `prompt` actions POST to `/ui/api/inject` and emit
  `hookSpecificOutput.additionalContext` plus `additionalContext` with the
  `[FORESIGHT CONTINUITY CONTEXT]` block. Copilot CLI surfaces context from
  `sessionStart`; a `userPromptSubmitted` hook's stdout is not injected by the
  host, so prompt-time recall there is best-effort (the event still feeds
  telemetry and the prompt is staged for session-end capture).
- Capture: `sessionend` scrubs and POSTs the last messages to
  `/session/transcript`.
- Status/doctor: `node ~/.copilot/hooks/foresight-hook.js status` prints
  `[FORESIGHT] status: ...`; `doctor` adds config detail.
- Telemetry: `recall.injected`, `recall.empty`, `capture.stored`,
  `plugin.health`.
- Fail-safe: recall and capture paths exit 0 and emit `{}` on failure; `status` prints `[FORESIGHT] status: unreachable`.

## Uninstall

```bash
bash plugins/copilot/install.sh --uninstall
```
