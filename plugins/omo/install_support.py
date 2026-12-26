#!/usr/bin/env python3
"""Install/uninstall helper for the OMO Foresight plugin.

Edits the OMO agent MCP config (default `~/.omo/agent/mcp.json`, override with
$OMO_MCP). Merges a `foresight` entry into `mcpServers`. Idempotent: never adds
the server twice, and preserves every other server entry.
"""

import json
import os
import shutil
import sys

SERVER_NAME = "foresight"
MIN_ARGS = 2

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.join(os.path.expanduser("~"), ".omo", "agent", "extensions")
EXT_DEST = os.path.join(EXT_DIR, "foresight-autoinject.ts")
EXT_SRC = os.path.join(PLUGIN_DIR, "extensions", "foresight-autoinject.ts")


def config_path():
    return os.environ.get("OMO_MCP", os.path.expanduser("~/.omo/agent/mcp.json"))


def do_install(mcp_url):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            try:
                data = json.load(fh)
            except json.JSONDecodeError:
                data = {}
    else:
        data = {}
    if not isinstance(data, dict):
        data = {}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    if SERVER_NAME in servers:
        sys.stdout.write(f"  · foresight already registered in {path} (skipping)\n")
        do_install_extension()
        return
    servers[SERVER_NAME] = {"url": mcp_url}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    sys.stdout.write(f"  ✓ Registered foresight MCP server in {path}\n")
    do_install_extension()


def do_uninstall():
    path = config_path()
    do_uninstall_extension()
    if not os.path.exists(path):
        sys.stdout.write(f"  · no omo mcp config at {path}\n")
        return
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    servers = data.get("mcpServers", {})
    if SERVER_NAME not in servers:
        sys.stdout.write(f"  · foresight server not present in {path}\n")
        return
    del servers[SERVER_NAME]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    sys.stdout.write(f"  ✓ Removed foresight MCP server from {path}\n")


def do_install_extension():
    if not os.path.exists(EXT_SRC):
        sys.stdout.write("  · extensions/foresight-autoinject.ts missing; skipping extension install\n")
        return
    os.makedirs(EXT_DIR, exist_ok=True)
    shutil.copy2(EXT_SRC, EXT_DEST)
    sys.stdout.write(f"  ✓ Installed OMO extension {EXT_DEST}\n")


def do_uninstall_extension():
    if os.path.exists(EXT_DEST):
        os.remove(EXT_DEST)
        sys.stdout.write(f"  ✓ Removed OMO extension {EXT_DEST}\n")


def main():
    if len(sys.argv) < MIN_ARGS:
        sys.stderr.write("usage: install_support.py install|uninstall\n")
        return 2
    action = sys.argv[1]
    if action == "install":
        url = os.environ.get("MCP_URL", "http://127.0.0.1:8764/mcp")
        do_install(url)
    elif action == "uninstall":
        do_uninstall()
    else:
        sys.stderr.write(f"unknown action: {action}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
