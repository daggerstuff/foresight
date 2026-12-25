# Foresight for any MCP client (config generator)

A config generator for MCP-capable clients that do not ship a native
Foresight plugin. It prints a ready-to-paste Foresight MCP server snippet
(streamable-HTTP) in the format your client expects, so you can drop the
server into your MCP config without hand-writing the entry.

## When to use this

Use `generic-mcp` when your agent/client speaks MCP but has no dedicated
`plugins/<agent>/` entry in the matrix — e.g. a custom `.mcp.json` reader, a
toy harness, or a client whose config format matches one of the three here.
For first-class agents (Claude Code, Cursor, Codex, Goose, Smelt, …) use their
native plugin instead, which also wires hooks/skills/transcript capture.

## Generate a snippet

```bash
cd ~/pixelated/foresight
bash plugins/generic-mcp/install.sh                            # JSON mcpServers → stdout
bash plugins/generic-mcp/install.sh --format toml              # Codex config.toml block
bash plugins/generic-mcp/install.sh --format yaml              # Goose config.yaml block
bash plugins/generic-mcp/install.sh --url http://host:8764/mcp
bash plugins/generic-mcp/install.sh --api-key $KEY             # remote/authenticated server
bash plugins/generic-mcp/install.sh --out ~/.cursor/mcp.json   # write to a file
bash plugins/generic-mcp/install.sh --dry-run                  # preview
```

Environment equivalents: `FORESIGHT_MCP_URL` and `FORESIGHT_API_KEY`.

## Formats

| `--format` | Where it drops in | Shape |
| --- | --- | --- |
| `json` | `~/.cursor/mcp.json`, Claude Code `.mcp.json`, any `mcpServers`-style config | `{"mcpServers":{"foresight":{...}}}` |
| `toml` | `~/.codex/config.toml` | `[mcp_servers.foresight]` table (+ `http_headers` when `--api-key`) |
| `yaml` | `~/.config/goose/config.yaml` | `extensions.foresight` streamable_http block |

All emit a `foresight` server targeting the Foresight MCP endpoint (default
`http://127.0.0.1:8764/mcp`). When `--api-key` (or `FORESIGHT_API_KEY`) is
set, a `Authorization: Bearer` header is included for remote/authenticated
deployments.

## Install / uninstall

The generator never edits client configs itself — it only writes the file you
name with `--out`, or prints to stdout. Install runs `install.sh --format json`
to show the default snippet; uninstall just removes whatever file you created
with `--out`.

## Notes

- The generated entry gives you the Foresight **MCP tools** (`inject_context`,
  `manage_memories`, `search_memories`, …), not the automatic per-turn context
  injection or transcript capture that native plugins provide.
- Restart your client after adding the snippet so it picks up the new server.
