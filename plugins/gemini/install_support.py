#!/usr/bin/env python3
"""Config-writing helpers for plugins/gemini/install.sh.

Each subcommand reads its inputs from the environment the installer exports
and mutates exactly one file: the shared hook credentials, the Gemini CLI
``settings.json`` (MCP server + hooks), the global ``GEMINI.md`` context
file, the Antigravity ``mcp_config.json``, or the Antigravity ``hooks.json``.
"""

import json
import os
import pathlib
import re
import sys

HOOK_BASENAME = "foresight_hook.py"
GEMINI_MD_BEGIN = "<!-- foresight:begin -->"
GEMINI_MD_END = "<!-- foresight:end -->"

GEMINI_MD_BLOCK = """<!-- foresight:begin -->
## Foresight persistent memory

This environment has the **Foresight** persistent-memory MCP server
(`foresight`). Memory survives across sessions and projects.

- At task start or topic shifts, call the `inject_context` MCP tool with a
  short description of what you are working on; use `search_memories` for
  targeted lookups.
- Store durable facts IMMEDIATELY — decisions, bug fixes and root causes,
  user preferences, conventions, operational findings — via
  `capture_in_flight_memory` or `manage_memories` (`{"action": "store"}`).
- NEVER store secrets, API keys, tokens, or credentials.
- Context blocks injected by the Foresight hook appear as
  `[FORESIGHT CONTINUITY CONTEXT]` blocks — apply them, do not echo them.
<!-- foresight:end -->
"""


def _load(path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception as exc:
        sys.exit(f"cannot parse {path}: {exc}")


def _dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _is_foresight_hook_command(command):
    return HOOK_BASENAME in str(command)


def write_credentials():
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


def _auth_headers():
    api_key = os.environ.get("API_KEY", "")
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _mcp_entry(transport_key):
    entry = {transport_key: os.environ["MCP_URL"]}
    headers = _auth_headers()
    if headers:
        entry["headers"] = headers
    return entry


# -- Gemini CLI: ~/.gemini/settings.json ---------------------------------------


def _fragment(name):
    path = pathlib.Path(os.environ["PLUGIN_DIR"]) / "hooks" / name
    text = path.read_text()
    return text.replace("@@HOOK_CMD@@", os.environ["HOOK_CMD"])


def _merge_gemini_hooks(data):
    fragment = json.loads(_fragment("gemini-cli-hooks.json"))
    hooks = data.setdefault("hooks", {})
    for event, entries in fragment.items():
        existing = hooks.setdefault(event, [])
        kept = []
        for entry in existing:
            inner = entry.get("hooks") if isinstance(entry, dict) else None
            if isinstance(inner, list) and any(
                isinstance(h, dict) and _is_foresight_hook_command(h.get("command", "")) for h in inner
            ):
                continue
            kept.append(entry)
        kept.extend(entries)
        hooks[event] = kept


def _drop_gemini_hooks(data):
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in list(hooks):
        entries = hooks.get(event)
        if not isinstance(entries, list):
            continue
        kept = []
        for entry in entries:
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            inner = entry.get("hooks")
            if isinstance(inner, list):
                filtered = [
                    h for h in inner if not (isinstance(h, dict) and _is_foresight_hook_command(h.get("command", "")))
                ]
                if filtered:
                    kept.append({**entry, "hooks": filtered})
            else:
                kept.append(entry)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        data.pop("hooks", None)


def gemini_settings():
    p = pathlib.Path(os.environ["SETTINGS"])
    data = _load(p)
    mcp = data.setdefault("mcpServers", {})
    mcp["foresight"] = _mcp_entry("httpUrl") | {"type": "http"}
    _merge_gemini_hooks(data)
    _dump(p, data)


def unmerge_gemini_settings():
    p = pathlib.Path(os.environ["SETTINGS"])
    data = _load(p)
    mcp = data.get("mcpServers")
    changed = False
    if isinstance(mcp, dict) and "foresight" in mcp:
        del mcp["foresight"]
        changed = True
        if not mcp:
            data.pop("mcpServers", None)
    if isinstance(data.get("hooks"), dict):
        before = json.dumps(data["hooks"], sort_keys=True)
        _drop_gemini_hooks(data)
        changed = changed or json.dumps(data.get("hooks", {}), sort_keys=True) != before
    if changed:
        _dump(p, data)


# -- Global context file: ~/.gemini/GEMINI.md ----------------------------------


def gemini_md():
    p = pathlib.Path(os.environ["GEMINI_MD"])
    text = p.read_text() if p.exists() else ""
    block = GEMINI_MD_BLOCK
    pattern = re.compile(re.escape(GEMINI_MD_BEGIN) + r".*?" + re.escape(GEMINI_MD_END) + r"\n?", re.DOTALL)
    if pattern.search(text):
        text = pattern.sub(block, text)
    else:
        text = text.rstrip() + "\n\n" + block if text.strip() else block
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def unmerge_gemini_md():
    p = pathlib.Path(os.environ["GEMINI_MD"])
    if not p.exists():
        return
    text = p.read_text()
    pattern = re.compile(r"\n*" + re.escape(GEMINI_MD_BEGIN) + r".*?" + re.escape(GEMINI_MD_END) + r"\n?", re.DOTALL)
    new_text = pattern.sub("", text).rstrip() + "\n"
    if new_text != text:
        p.write_text(new_text if new_text.strip() else "")


# -- Antigravity: ~/.gemini/config/mcp_config.json + hooks.json ----------------


def antigravity_mcp():
    p = pathlib.Path(os.environ["MCP_CONFIG"])
    data = _load(p)
    mcp = data.setdefault("mcpServers", {})
    mcp["foresight"] = _mcp_entry("serverUrl")
    _dump(p, data)


def unmerge_antigravity_mcp():
    p = pathlib.Path(os.environ["MCP_CONFIG"])
    data = _load(p)
    mcp = data.get("mcpServers")
    if isinstance(mcp, dict) and "foresight" in mcp:
        del mcp["foresight"]
        if not mcp:
            data.pop("mcpServers", None)
        _dump(p, data)


def antigravity_hooks():
    p = pathlib.Path(os.environ["AG_HOOKS"])
    data = _load(p)
    fragment = json.loads(_fragment("antigravity-hooks.json"))
    for name, events in fragment.items():
        data[name] = events
    _dump(p, data)


def unmerge_antigravity_hooks():
    p = pathlib.Path(os.environ["AG_HOOKS"])
    data = _load(p)
    fragment = json.loads(_fragment("antigravity-hooks.json"))
    changed = False
    for name in fragment:
        if name in data:
            del data[name]
            changed = True
    if changed:
        _dump(p, data)


COMMANDS = {
    "credentials": write_credentials,
    "gemini-settings": gemini_settings,
    "unmerge-gemini-settings": unmerge_gemini_settings,
    "gemini-md": gemini_md,
    "unmerge-gemini-md": unmerge_gemini_md,
    "antigravity-mcp": antigravity_mcp,
    "unmerge-antigravity-mcp": unmerge_antigravity_mcp,
    "antigravity-hooks": antigravity_hooks,
    "unmerge-antigravity-hooks": unmerge_antigravity_hooks,
}


if __name__ == "__main__":
    COMMANDS[sys.argv[1]]()
