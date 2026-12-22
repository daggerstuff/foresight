#!/usr/bin/env python3
"""Config-writing helpers for plugins/ohmypi/install.sh (credentials only)."""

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


COMMANDS = {
    "credentials": write_credentials,
}


if __name__ == "__main__":
    COMMANDS[sys.argv[1]]()
