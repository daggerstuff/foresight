#!/usr/bin/env python3
"""Config-writing helpers for plugins/copilot/install.sh."""

import json
import os
import pathlib
import re
import sys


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


def _ps_path(path: str) -> str:
    """Native Windows path for a PowerShell entry, escaped for a double-quoted string.

    On POSIX the path is left as-is; on Windows backslashes are native and
    quotes are escaped for PowerShell. ``$`` and backticks are escaped so the
    path cannot expand variables.
    """
    native = path.replace("/", "\\") if os.name == "nt" else path
    return native.replace("`", "``").replace('"', '`"').replace("$", "`$")


def _bash_path(path: str) -> str:
    """Quote a path for a double-quoted bash command (no expansion/injection)."""
    return path.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")


def render_hooks() -> None:
    """Write the hook registration with the installed hook path baked in."""
    fragment = json.loads(pathlib.Path(os.environ["FRAGMENT_SRC"]).read_text(encoding="utf-8"))
    hook_dest = os.environ["HOOK_DEST"]
    hook_ps = _ps_path(hook_dest)
    # Substitute BEFORE serialization so JSON escaping of backslashes/quotes is
    # handled by json.dumps rather than string replacement on encoded output.
    rendered_text = json.dumps(fragment, indent=2)
    rendered_text = rendered_text.replace("@@HOOK_PATH_PS@@", json.dumps(hook_ps)[1:-1]).replace(
        "@@HOOK_PATH@@", json.dumps(_bash_path(hook_dest))[1:-1]
    )
    out = pathlib.Path(os.environ["HOOK_JSON"])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered_text + "\n", encoding="utf-8")


COMMANDS = {
    "credentials": write_credentials,
    "hooks": render_hooks,
}


if __name__ == "__main__":
    COMMANDS[sys.argv[1]]()
