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


def _strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments plus trailing commas, respecting strings.

    A naive line filter breaks on inline comments (``"model": "x" // note``)
    and block comments; this scans character-by-character so strings containing
    ``//`` (e.g. URLs) are preserved. Trailing commas are removed with the same
    string-aware pass so a literal ``",}"`` inside a value is never rewritten.
    """
    out: list[str] = []
    i = 0
    in_string = False
    escape = False
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            escape, in_string = _string_state(ch, escape, in_string)
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch == "," and _is_trailing_comma(text, i):
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _string_state(ch: str, escape: bool, in_string: bool) -> tuple[bool, bool]:
    """Advance (escape, in_string) for one character inside a JSON string."""
    if escape:
        return False, in_string
    if ch == "\\":
        return True, in_string
    if ch == '"':
        return False, False
    return False, in_string


def _is_trailing_comma(text: str, index: int) -> bool:
    """True when the comma at ``index`` is followed (past whitespace/comments) by } or ]."""
    j = index + 1
    n = len(text)
    while j < n:
        if text[j] in " \t\r\n":
            j += 1
            continue
        if text[j] == "/" and j + 1 < n and text[j + 1] == "/":
            while j < n and text[j] != "\n":
                j += 1
            continue
        if text[j] == "/" and j + 1 < n and text[j + 1] == "*":
            j += 2
            while j + 1 < n and not (text[j] == "*" and text[j + 1] == "/"):
                j += 1
            j += 2
            continue
        break
    return j < n and text[j] in "}]"


def _load_jsonc(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(_strip_jsonc(raw))
    except Exception as exc:
        # Refuse to overwrite a config we cannot parse: returning {} here would
        # silently drop the user's model, provider, and other settings.
        sys.exit(f"cannot parse {path}: {exc}")
    if not isinstance(data, dict):
        sys.exit(f"cannot parse {path}: expected a JSON object at the root")
    return data


def _dump(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2) + "\n"
    # The config can carry a plaintext bearer token: create the file owner-only
    # before writing so it is never briefly world-readable, and let a chmod
    # failure surface instead of hiding it.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _clean_value(value: str) -> str:
    """Reject newlines so a value cannot inject extra dotenv assignments."""
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        sys.exit("credentials values must be single-line (no newline characters)")
    return value


def write_credentials() -> None:
    p = pathlib.Path(os.environ["CREDS_FILE"])
    updates = {}
    if os.environ.get("API_KEY"):
        updates["FORESIGHT_API_KEY"] = _clean_value(os.environ["API_KEY"])
    if os.environ.get("IDENTITY"):
        updates["FORESIGHT_IDENTITY"] = _clean_value(os.environ["IDENTITY"])
    if os.environ.get("USER_ID"):
        updates["FORESIGHT_USER_ID"] = _clean_value(os.environ["USER_ID"])
    if os.environ.get("MCP_URL"):
        updates["FORESIGHT_MCP_URL"] = _clean_value(os.environ["MCP_URL"])
    clear_key = os.environ.get("CLEAR_API_KEY") == "1" and not os.environ.get("API_KEY")

    lines = []
    seen = set()
    if p.exists():
        for line in p.read_text().splitlines():
            m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
            if m and clear_key and m.group(1) == "FORESIGHT_API_KEY":
                seen.add(m.group(1))
                continue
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
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    lane = os.environ.get("USER_ID", "") or os.environ.get("IDENTITY", "")
    if lane:
        headers["X-User-Id"] = lane.split("@", 1)[0] if "@" in lane else lane
    if headers:
        entry["headers"] = headers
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
