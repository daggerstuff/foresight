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


def config_path():
    return os.environ.get(
        "SMELT_CONFIG", os.path.expanduser("~/.config/smelt/init.lua")
    )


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
        print(f"  · foresight already registered in {path} (skipping)")
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n" + template(mcp_url))
    print(f"  ✓ Registered foresight MCP server in {path}")


def do_uninstall():
    path = config_path()
    if not os.path.exists(path):
        print(f"  · no smelt config at {path}")
        return
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    if MARKER_START not in content:
        print(f"  · foresight plugin block not present in {path}")
        return
    start = content.index(MARKER_START)
    end = content.index(MARKER_END, start) + len(MARKER_END)
    new = content[:start].rstrip() + "\n\n" + content[end:].lstrip()
    if new.strip() == "":
        new = ""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    print(f"  ✓ Removed foresight block from {path}")


def main():
    if len(sys.argv) < 2:
        print("usage: install_support.py install|uninstall",
              file=sys.stderr)
        return 2
    action = sys.argv[1]
    if action == "install":
        url = os.environ.get("MCP_URL", "http://127.0.0.1:8764/mcp")
        do_install(url)
    elif action == "uninstall":
        do_uninstall()
    else:
        print(f"unknown action: {action}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
