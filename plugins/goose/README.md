# Foresight for Goose

Wires Foresight memory into [Goose](https://goose-docs.ai/) by registering the
Foresight MCP server as a `streamable_http` extension in goose's config
(`~/.config/goose/config.yaml`).

## What it installs

- **Extension registration**: an idempotent `foresight` extension block under
  `extensions:` in `~/.config/goose/config.yaml`, pointing at the Foresight
  server (default `http://127.0.0.1:8764/mcp`). The Foresight tools
  (`inject_context`, `manage_memories`, `search_memories`, …) become available
  to goose once it connects.
- **Hooks plugin**: a goose Hooks plugin at `~/.agents/plugins/foresight/`
  (`plugin.json`, `hooks/hooks.json`, `scripts/foresight_hook.py`). It captures
  the user prompt in-flight on `UserPromptSubmit` and the final assistant
  message on `SessionEnd`/`Stop`.
- **Standing directives (MOIM)**: sets `GOOSE_MOIM_MESSAGE_FILE` (in
  `~/.profile` and `~/.config/environment.d/foresight.conf`) to point at
  `~/.config/goose/foresight-guardrails.txt`, which instructs the model to use
  the Foresight tools and capture memory in-flight.

## Install

```bash
cd ~/pixelated/foresight
bash plugins/goose/install.sh            # install
bash plugins/goose/install.sh --dry-run  # preview
bash plugins/goose/install.sh --url http://127.0.0.1:8764/mcp
```

The installer is idempotent: if the `foresight` extension is already present in
`config.yaml`, it is left untouched. Other extensions and root settings are
preserved.

## Uninstall

```bash
bash plugins/goose/install.sh --uninstall
```

The `foresight` extension block, the hooks plugin, the guardrails file, and the
`GOOSE_MOIM_MESSAGE_FILE` env lines are removed; `~/.config/foresight/credentials.env`
is left in place because other Foresight plugins may share it.

## Notes

- Goose reads `~/.config/goose/config.yaml` at startup; restart goose after
  installing.
- The hooks plugin is discovered from `~/.agents/plugins/foresight/` (user scope).
- `GOOSE_MOIM_MESSAGE_FILE` is read by goose at session start; start a new
  terminal (or re-source `~/.profile`) for it to take effect.
- Credentials are not embedded in `config.yaml` (goose deliberately ignores API
  keys there). Foresight reads its shared credentials from
  `~/.config/foresight/credentials.env`.
- If no config.yaml exists yet, the installer creates one with only the
  extensions section.
