#!/usr/bin/env python3
"""Config-writing helpers for plugins/codex/install.sh.

Each subcommand reads its inputs from the environment the installer exports
and mutates exactly one file: the shared hook credentials, the Codex
``config.toml`` (``[mcp_servers.foresight]``), the user ``hooks.json``, or
the global ``AGENTS.md`` context file.
"""

import json
import os
import pathlib
import re
import sys

HOOK_BASENAME = "foresight_hook.py"
AGENTS_MD_BEGIN = "<!-- foresight:begin -->"
AGENTS_MD_END = "<!-- foresight:end -->"
MCP_TABLE = "mcp_servers.foresight"

_HEADER_RE = re.compile(r"^\s*\[\[?\s*([^\]\[]+?)\s*\]?\]\s*(?:#.*)?$")
_TRIPLE_RE = re.compile(r'"""|\'\'\'')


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


# -- Codex: ~/.codex/config.toml ----------------------------------------------


def _toml_sections(lines):
    """Return [(header_name, start_line, end_line)] for each table header.

    ``end_line`` is exclusive. Triple-quoted strings are tracked so a ``[``
    inside a multiline string is not mistaken for a table header.
    """
    sections = []
    in_str = None
    for i, line in enumerate(lines):
        if in_str is None:
            m = _HEADER_RE.match(line)
            if m:
                name = m.group(1).strip().strip('"')
                sections.append((name, i, len(lines)))
        # Track multiline string state on this line.
        for match in _TRIPLE_RE.finditer(line):
            token = match.group(0)
            if in_str is None:
                in_str = token
            elif in_str == token:
                in_str = None
    # Compute end lines: each section runs to the next header or EOF.
    result = []
    for idx, (name, start, _end) in enumerate(sections):
        end = sections[idx + 1][1] if idx + 1 < len(sections) else len(lines)
        result.append((name, start, end))
    return result


def _is_foresight_table(name):
    return name == MCP_TABLE or name.startswith(MCP_TABLE + ".")


def _mcp_block():
    url = os.environ["MCP_URL"]
    api_key = os.environ.get("API_KEY", "")
    lines = [
        f"[{MCP_TABLE}]",
        f'url = "{url}"',
        "startup_timeout_sec = 30.0",
        "",
    ]
    if api_key:
        lines += [
            f"[{MCP_TABLE}.http_headers]",
            f'Authorization = "Bearer {api_key}"',
            "",
        ]
    return lines


def codex_mcp():
    p = pathlib.Path(os.environ["CONFIG_TOML"])
    text = p.read_text() if p.exists() else ""
    lines = text.splitlines()
    drop = set()
    for name, start, end in _toml_sections(lines):
        if _is_foresight_table(name):
            drop.update(range(start, end))
    kept = [line for i, line in enumerate(lines) if i not in drop]
    while kept and not kept[-1].strip():
        kept.pop()
    block = _mcp_block()
    new_lines = kept + ([""] if kept else []) + block
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(new_lines).rstrip() + "\n")


def unmerge_codex_mcp():
    p = pathlib.Path(os.environ["CONFIG_TOML"])
    if not p.exists():
        return
    lines = p.read_text().splitlines()
    drop = set()
    for name, start, end in _toml_sections(lines):
        if _is_foresight_table(name):
            drop.update(range(start, end))
    if not drop:
        return
    kept = [line for i, line in enumerate(lines) if i not in drop]
    while kept and not kept[-1].strip():
        kept.pop()
    p.write_text("\n".join(kept).rstrip() + ("\n" if kept else ""))


# -- Codex hooks: ~/.codex/hooks.json ------------------------------------------


def _fragment(name):
    path = pathlib.Path(os.environ["PLUGIN_DIR"]) / "hooks" / name
    text = path.read_text()
    return text.replace("@@HOOK_CMD@@", os.environ["HOOK_CMD"])


def _merge_codex_hooks(hooks):
    fragment = json.loads(_fragment("codex-hooks.json"))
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


def _drop_codex_hooks(hooks):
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


def codex_hooks():
    p = pathlib.Path(os.environ["CODEX_HOOKS"])
    data = _load(p)
    hooks = data.setdefault("hooks", {})
    _merge_codex_hooks(hooks)
    _dump(p, data)


def unmerge_codex_hooks():
    p = pathlib.Path(os.environ["CODEX_HOOKS"])
    data = _load(p)
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return
    before = json.dumps(hooks, sort_keys=True)
    _drop_codex_hooks(hooks)
    if json.dumps(hooks, sort_keys=True) != before:
        if not hooks:
            data.pop("hooks", None)
        _dump(p, data)


# -- Global context file: ~/.codex/AGENTS.md -----------------------------------


def _agents_md_block():
    rule = pathlib.Path(os.environ["PLUGIN_DIR"]) / "rules" / "foresight.md"
    body = rule.read_text().strip()
    return f"{AGENTS_MD_BEGIN}\n{body}\n{AGENTS_MD_END}\n"


def agents_md():
    p = pathlib.Path(os.environ["AGENTS_MD"])
    text = p.read_text() if p.exists() else ""
    block = _agents_md_block()
    pattern = re.compile(re.escape(AGENTS_MD_BEGIN) + r".*?" + re.escape(AGENTS_MD_END) + r"\n?", re.DOTALL)
    if pattern.search(text):
        text = pattern.sub(block, text)
    else:
        text = text.rstrip() + "\n\n" + block if text.strip() else block
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def unmerge_agents_md():
    p = pathlib.Path(os.environ["AGENTS_MD"])
    if not p.exists():
        return
    text = p.read_text()
    pattern = re.compile(r"\n*" + re.escape(AGENTS_MD_BEGIN) + r".*?" + re.escape(AGENTS_MD_END) + r"\n?", re.DOTALL)
    new_text = pattern.sub("", text).rstrip() + "\n"
    if new_text != text:
        p.write_text(new_text if new_text.strip() else "")


COMMANDS = {
    "credentials": write_credentials,
    "codex-mcp": codex_mcp,
    "unmerge-codex-mcp": unmerge_codex_mcp,
    "codex-hooks": codex_hooks,
    "unmerge-codex-hooks": unmerge_codex_hooks,
    "agents-md": agents_md,
    "unmerge-agents-md": unmerge_agents_md,
}


if __name__ == "__main__":
    COMMANDS[sys.argv[1]]()
