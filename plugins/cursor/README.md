# Foresight for Cursor

Wires Foresight memory into [Cursor](https://cursor.com/) by registering the
Foresight MCP server in the global Cursor MCP config (`~/.cursor/mcp.json`).

## What it installs

- **MCP server registration**: a `foresight` entry under `mcpServers` in
  `~/.cursor/mcp.json`, pointing at the Foresight server (default
  `http://127.0.0.1:8764/mcp`). The Foresight tools (`inject_context`,
  `manage_memories`, `search_memories`, …) become available in Cursor.
- **Global rules**: a `~/.cursor/rules/foresight.md` rule that directs the model
  to call `inject_context` on topic shifts and to capture decisions/preferences
  immediately with `manage_memories`/`capture_in_flight_memory`. (Cursor has no
  JSON lifecycle-hook system, so the rule is the injection/capture surface.)

## Install

```bash
cd ~/pixelated/foresight
bash plugins/cursor/install.sh            # install
bash plugins/cursor/install.sh --dry-run  # preview
bash plugins/cursor/install.sh --url http://127.0.0.1:8764/mcp
```

The installer is idempotent: if the `foresight` server is already present in
`~/.cursor/mcp.json`, it is left untouched. Other MCP servers are preserved.

## Uninstall

```bash
bash plugins/cursor/install.sh --uninstall
```

The `foresight` server entry and the `~/.cursor/rules/foresight.md` rule are
removed; `~/.config/foresight/credentials.env` is left in place because other
Foresight plugins may share it.

## Notes

- Cursor reads `~/.cursor/mcp.json` at startup; restart Cursor after installing.
- Project-scoped servers can alternatively be added via a `.cursor/mcp.json` in
  each repo; this plugin uses the global config so it applies everywhere.
