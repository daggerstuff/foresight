# Foresight for OMO

Wires Foresight memory into [OMO](https://github.com/code-yeongyu/oh-my-openagent)
by registering the Foresight MCP server in the OMO agent MCP config
(`~/.omo/agent/mcp.json`).

## What it installs

- **MCP server registration**: a `foresight` entry under `mcpServers` in
  `~/.omo/agent/mcp.json`, pointing at the Foresight server (default
  `http://127.0.0.1:8764/mcp`). The Foresight tools (`inject_context`,
  `manage_memories`, `search_memories`, …) become available in OMO.
- **senpi extension**: `~/.omo/agent/extensions/foresight-autoinject.ts` —
  appends standing memory directives on `before_agent_start`, injects a recall
  block as an extra system message on `context_with_system`, and captures the
  completed turn on `agent_end`.

## Install

```bash
cd ~/pixelated/foresight
bash plugins/omo/install.sh            # install
bash plugins/omo/install.sh --dry-run  # preview
bash plugins/omo/install.sh --url http://127.0.0.1:8764/mcp
```

The installer is idempotent: if the `foresight` server is already present in
`~/.omo/agent/mcp.json`, it is left untouched. Other MCP servers (e.g. `cubic`)
are preserved.

## Uninstall

```bash
bash plugins/omo/install.sh --uninstall
```

The `foresight` server entry and the extension are removed; `~/.config/foresight/credentials.env`
is left in place because other Foresight plugins may share it.

## Notes

- OMO reads `~/.omo/agent/mcp.json` at startup; restart OMO after installing.
- The extension is loaded from `~/.omo/agent/extensions/`; restart OMO (or
  reload extensions) after installing.
