# Foresight plugin for Codex CLI

Persistent memory for OpenAI Codex via the
[Foresight](https://github.com/daggerstuff/foresight) MCP server. Injects
continuity context on session start and per user prompt, captures transcript
state on compact/stop/session-end, and adds Foresight guidance to
`AGENTS.md`.

## Surfaces

| Surface | Location | What it does |
| --- | --- | --- |
| MCP | `~/.codex/config.toml` → `[mcp_servers.foresight]` | Streamable-HTTP server at `FORESIGHT_URL/mcp` (optional `http_headers` bearer) |
| Hooks | `~/.codex/hooks.json` | SessionStart / UserPromptSubmit recall, PreCompact / PostCompact / Stop / SessionEnd capture |
| Guidance | `~/.codex/AGENTS.md` | Managed `<!-- foresight:begin/end -->` block |
| Skill | `~/.agents/skills/foresight/` | Installed only when absent — Codex reads `~/.agents/skills` natively |

The hook (`hooks/foresight_hook.py`) speaks the Codex hooks contract:
`hookSpecificOutput.additionalContext` for context injection, `{}` /
`systemMessage` elsewhere, exit 0 on every path.

## Quick install

Prerequisite: the Foresight server must be running
(`foresight-server --port 8764`, or `bash install.sh` at the repo root).

```bash
bash plugins/codex/install.sh
```

### Options

```bash
bash plugins/codex/install.sh --url http://host:8764/mcp
bash plugins/codex/install.sh --api-key <key> --identity alice
bash plugins/codex/install.sh --dry-run       # preview changes
bash plugins/codex/install.sh --uninstall     # remove everything added
```

Environment overrides: `FORESIGHT_MCP_URL`, `FORESIGHT_API_KEY`,
`FORESIGHT_IDENTITY`, `CODEX_HOME` (default `~/.codex`),
`CODEX_SKILLS_HOME` (default `~/.agents/skills`).

## Hook trust (required once)

Codex does not run non-managed hooks until they are reviewed. After
installing, start Codex and run `/hooks` — trust the Foresight entries
(SessionStart, UserPromptSubmit, PreCompact, PostCompact, Stop, SessionEnd).
The installer prints this reminder on completion.

## What gets installed

- `~/.codex/foresight/foresight_hook.py` (+ vendored `foresight_plugin_sdk.py`)
- `~/.codex/config.toml`: `[mcp_servers.foresight]` with `url` (and
  `[mcp_servers.foresight.http_headers]` when `--api-key` is given). The whole
  `mcp_servers.foresight*` table set is replaced — per-tool `approval_mode`
  overrides under it are not preserved.
- `~/.codex/hooks.json`: Foresight entries merged per event (idempotent;
  other hooks untouched)
- `~/.codex/AGENTS.md`: managed `<!-- foresight:begin/end -->` block
- `~/.agents/skills/foresight/SKILL.md`: only when no foresight skill exists
- `~/.config/foresight/credentials.env` (chmod 600) when `--api-key`/`--identity` are given

## Visible markers

- Recall: `[FORESIGHT CONTINUITY CONTEXT]` … `[/FORESIGHT CONTINUITY CONTEXT]`
  injected via `hookSpecificOutput.additionalContext` on SessionStart and
  UserPromptSubmit (surfaces in the UI as a `[FORESIGHT] continuity context
  injected` system message).
- Status: `python3 ~/.codex/foresight/foresight_hook.py status` →
  `[FORESIGHT] status: ok (...)`; `doctor` for config detail. Both exit 0
  even when the server is down.

## Capture lanes

- `UserPromptSubmit`: in-flight capture of each prompt (cache mode by
  default, `FORESIGHT_HOOK_MODE=direct` to write straight to Foresight).
- `PreCompact` / `PostCompact`: transcript-tail capture around compaction;
  the follow-up `SessionStart` with `source: "compact"` re-injects
  continuity context (PostCompact cannot carry `additionalContext`).
- `Stop` / `SessionEnd`: transcript-tail capture at turn/session end.

## Uninstall

```bash
bash plugins/codex/install.sh --uninstall
```

Removes the hook files, `[mcp_servers.foresight*]` tables, Foresight hook
entries, the `AGENTS.md` block, and the plugin-installed skill (only when it
is recognizably the plugin's own copy). `credentials.env` is left in place —
it may be shared with other Foresight plugins.

## Notes

- All hook calls fail silently when the server is down — the agent keeps
  working and memory resumes when Foresight is back.
- `FORESIGHT_HOOK_MODE=cache` (default) keeps captures in a local ephemeral
  cache (`~/.cache/foresight/hook-cache.jsonl`, 72h TTL); set
  `FORESIGHT_HOOK_MODE=direct` to write straight into Foresight.
- Per-turn recall is deduplicated on prompt hash.
- Gated recall (FOR-1) is available via `FORESIGHT_GATED_RECALL=true` with
  the same threshold env vars as the Claude hook.
