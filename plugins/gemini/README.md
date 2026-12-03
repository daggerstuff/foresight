# Foresight plugin for Gemini CLI & Antigravity

Persistent memory for Google's Gemini-family agents — via the
[Foresight](https://github.com/daggerstuff/foresight) MCP server. Injects
continuity context on session start and per-turn, captures transcripts on
stop/compact, and teaches the agent the Foresight skill.

One plugin covers both surfaces because they share the `~/.gemini` home:

| Target | MCP config | Hooks | Context/rules | Skills |
| --- | --- | --- | --- | --- |
| `gemini-cli` | `~/.gemini/settings.json` → `mcpServers.foresight` (`httpUrl`) | `settings.json` `hooks` (SessionStart / BeforeAgent / SessionEnd / PreCompress) | managed block in `~/.gemini/GEMINI.md` | — |
| `antigravity` (App, IDE, CLI) | `~/.gemini/config/mcp_config.json` → `mcpServers.foresight` (`serverUrl`) | `~/.gemini/config/hooks.json` named groups (SessionStart / PreInvocation / Stop) | `~/.gemini/config/rules/foresight.md` | `~/.gemini/config/skills/foresight/SKILL.md` |

The hook (`hooks/foresight_hook.py`) auto-detects which dialect the host
speaks from the stdin payload (snake_case vs camelCase) and answers in the
matching output contract — `hookSpecificOutput.additionalContext` for
Gemini CLI, `injectSteps` for Antigravity.

## Quick install

Prerequisite: the Foresight server must be running
(`foresight-server --port 8764`, or `bash install.sh` at the repo root).

```bash
bash plugins/gemini/install.sh
```

That wires both targets. Narrow it with `--gemini-cli` or `--antigravity`.

### Options

```bash
bash plugins/gemini/install.sh --gemini-cli    # Gemini CLI only
bash plugins/gemini/install.sh --antigravity   # Antigravity only
bash plugins/gemini/install.sh --url http://host:8764/mcp
bash plugins/gemini/install.sh --api-key <key> --identity alice
bash plugins/gemini/install.sh --dry-run       # preview changes
bash plugins/gemini/install.sh --uninstall     # remove everything added
```

Environment overrides: `FORESIGHT_MCP_URL`, `FORESIGHT_API_KEY`,
`FORESIGHT_IDENTITY`. `GEMINI_CLI_HOME` is the parent of `.gemini` (useful for
testing).

## What gets installed

- `~/.gemini/foresight/foresight_hook.py` (+ vendored `foresight_plugin_sdk.py`)
- `~/.gemini/settings.json`: `mcpServers.foresight` + `hooks` entries (idempotent merge)
- `~/.gemini/GEMINI.md`: a managed `<!-- foresight:begin/end -->` block
- `~/.gemini/config/mcp_config.json`: `mcpServers.foresight`
- `~/.gemini/config/hooks.json`: `foresight-session`, `foresight-recall`, `foresight-capture` groups
- `~/.gemini/config/rules/foresight.md` and `~/.gemini/config/skills/foresight/SKILL.md`
- `~/.config/foresight/credentials.env` (chmod 600) when `--api-key`/`--identity` are given

## Visible markers

- Recall: `[FORESIGHT CONTINUITY CONTEXT]` … `[/FORESIGHT CONTINUITY CONTEXT]`
  injected via `additionalContext` (Gemini CLI) or `injectSteps` (Antigravity).
- Status: `python3 ~/.gemini/foresight/foresight_hook.py status` →
  `[FORESIGHT] status: ok (...)`; `doctor` for config detail. Both exit 0
  even when the server is down.

## Uninstall

```bash
bash plugins/gemini/install.sh --uninstall
```

Removes the hook files, MCP entries, hook registrations, the `GEMINI.md`
block, and the rule/skill files. `credentials.env` is left in place — it may
be shared with other Foresight plugins.

## Notes

- All hook calls fail silently when the server is down — the agent keeps
  working and memory resumes when Foresight is back.
- `FORESIGHT_HOOK_MODE=cache` (default) keeps captures in a local ephemeral
  cache (`~/.cache/foresight/hook-cache.jsonl`, 72h TTL); set
  `FORESIGHT_HOOK_MODE=direct` to write straight into Foresight.
- Per-turn recall is deduplicated: Antigravity `PreInvocation` fires before
  every model call, so the hook only re-injects when the prompt changes.
- Gated recall (FOR-1) is available via `FORESIGHT_GATED_RECALL=true` with
  the same threshold env vars as the Claude hook.
