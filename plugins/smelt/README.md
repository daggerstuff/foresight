# Foresight for Smelt

Wires Foresight memory into [Smelt](https://github.com/Inception-ai/smelt)
by registering the Foresight MCP server in the Smelt Lua config
(`~/.config/smelt/init.lua`) via `smelt.mcp.register("foresight", …)`.

## What it installs

- **MCP server registration**: an idempotent `smelt.mcp.register("foresight", …)`
  block pointing at the Foresight server (default `http://127.0.0.1:8764/mcp`,
  streamable HTTP). The Foresight tools (`inject_context`, `manage_memories`,
  `search_memories`, …) become available to Smelt once it connects.

## Install

```bash
cd ~/pixelated/foresight
bash plugins/smelt/install.sh            # install
bash plugins/smelt/install.sh --dry-run  # preview
bash plugins/smelt/install.sh --url http://127.0.0.1:8764/mcp
```

The installer is idempotent: if `smelt.mcp.register("foresight"` is already
present in `init.lua` (e.g. hand-registered), it is left untouched.

## Uninstall

```bash
bash plugins/smelt/install.sh --uninstall
```

Only the marked Foresight block is removed; `~/.config/foresight/credentials.env`
is left in place because other Foresight plugins may share it.

## Notes

- Smelt loads `~/.config/smelt/init.lua` at startup; restart Smelt after
  installing.
- Auto-injection uses the server's `foresight_autocontext` MCP prompt, the same
  mechanism as other Foresight agents.
