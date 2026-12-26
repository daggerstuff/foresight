#!/usr/bin/env python3
"""Install/uninstall helper for the Smelt Foresight plugin.

Edits the Smelt Lua config (default `~/.config/smelt/init.lua`, override with
$SMELT_CONFIG) to register the Foresight MCP server via `smelt.mcp.register`.

Idempotent: never adds the block twice, even when the user already
hand-registered foresight before this plugin was installed.
"""

import os
import sys

MARKER_START = "-- >>> Foresight plugin (smelt) <<<"
MARKER_END = "-- <<< Foresight plugin (smelt) >>>"
MIN_ARGS = 2


def config_path():
    return os.environ.get("SMELT_CONFIG", os.path.expanduser("~/.config/smelt/init.lua"))


def template(mcp_url):
    here = os.path.dirname(os.path.abspath(__file__))
    tpl = os.path.join(here, "lua", "foresight.lua")
    with open(tpl, encoding="utf-8") as fh:
        return fh.read().replace("{MCP_URL}", mcp_url)


def already_present(content):
    return 'smelt.mcp.register("foresight"' in content


def do_install(mcp_url):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    content = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
    if already_present(content):
        sys.stdout.write(f"  · foresight already registered in {path} (skipping)\n")
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n" + template(mcp_url))
    sys.stdout.write(f"  ✓ Registered foresight MCP server in {path}\n")


def do_uninstall():
    path = config_path()
    if not os.path.exists(path):
        sys.stdout.write(f"  · no smelt config at {path}\n")
        return
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    if MARKER_START not in content:
        sys.stdout.write(f"  · foresight plugin block not present in {path}\n")
        return
    start = content.index(MARKER_START)
    end = content.index(MARKER_END, start) + len(MARKER_END)
    new = content[:start].rstrip() + "\n\n" + content[end:].lstrip()
    if new.strip() == "":
        new = ""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    sys.stdout.write(f"  ✓ Removed foresight block from {path}\n")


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
