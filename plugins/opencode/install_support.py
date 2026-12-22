#!/usr/bin/env python3
"""Config-writing helpers for plugins/opencode/install.sh.

Mutates the OpenCode config (opencode.json / opencode.jsonc) to register the
Foresight MCP server and autoinject plugin, and writes shared hook credentials.
"""

import json
import os
import pathlib
import re
import sys


def _load_jsonc(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    raw = path.read_text()
    clean = []
    for line in raw.splitlines():
        if not line.strip().startswith("//"):
            clean.append(line)
    try:
        data = json.loads("\n".join(clean))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _dump(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def write_credentials() -> None:
    p = pathlib.Path(os.environ["CREDS_FILE"])
    updates = {}
    if os.environ.get("API_KEY"):
        updates["FORESIGHT_API_KEY"] = os.environ["API_KEY"]
    if os.environ.get("IDENTITY"):
        updates["FORESIGHT_IDENTITY"] = os.environ["IDENTITY"]

    lines = []
    seen = set()
    if p.exists():
        for line in p.read_text().splitlines():
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if m and m.group(1) in updates:
                lines.append(f"{m.group(1)}={updates[m.group(1)]}")
                seen.add(m.group(1))
            else:
                lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            lines.append(f"{k}={v}")
    p.write_text("\n".join(lines).rstrip() + "\n")
    os.chmod(p, 0o600)


def merge_opencode() -> None:
    p = pathlib.Path(os.environ["OPENCODE_CONFIG"])
    data = _load_jsonc(p)

    mcp = data.setdefault("mcp", {})
    entry: dict[str, object] = {
        "type": "remote",
        "url": os.environ["MCP_URL"],
        "enabled": True,
    }
    api_key = os.environ.get("API_KEY", "")
    if api_key:
        entry["headers"] = {"Authorization": f"Bearer {api_key}"}
    mcp["foresight"] = entry

    plugins = data.get("plugin")
    if not isinstance(plugins, list):
        plugins = []
    plugin_entry = "./plugins/foresight-autoinject.js"
    if plugin_entry not in plugins:
        plugins.append(plugin_entry)
    data["plugin"] = plugins

    _dump(p, data)


def unmerge_opencode() -> None:
    p = pathlib.Path(os.environ["OPENCODE_CONFIG"])
    data = _load_jsonc(p)
    changed = False
    mcp = data.get("mcp")
    if isinstance(mcp, dict) and "foresight" in mcp:
        del mcp["foresight"]
        changed = True
        if not mcp:
            data.pop("mcp", None)
    plugins = data.get("plugin")
    if isinstance(plugins, list):
        kept = [item for item in plugins if item != "./plugins/foresight-autoinject.js"]
        if len(kept) != len(plugins):
            changed = True
            if kept:
                data["plugin"] = kept
            else:
                data.pop("plugin", None)
    if changed:
        _dump(p, data)


COMMANDS = {
    "credentials": write_credentials,
    "opencode": merge_opencode,
    "unmerge-opencode": unmerge_opencode,
}


if __name__ == "__main__":
    COMMANDS[sys.argv[1]]()
