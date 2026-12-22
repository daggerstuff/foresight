#!/usr/bin/env python3
"""Claude Code hook for automatic Foresight context injection and continuous in-flight capture."""

import hashlib
import http.client
import importlib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
from contextlib import suppress
from typing import Any


def _load_plugin_sdk():
    """Import the shared Foresight plugin SDK (FOR-69).

    Installed layout: install.sh copies foresight_plugin_sdk.py next to this
    hook. Repo layout: plugins/sdk/python/. Missing SDK must never break the
    host session — callers fall back to the inline implementations below.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (here, os.path.join(here, "..", "..", "sdk", "python")):
        if os.path.isdir(candidate) and candidate not in sys.path:
            sys.path.insert(0, candidate)
    return importlib.import_module("foresight_plugin_sdk")


try:
    _sdk = _load_plugin_sdk()
except Exception:
    _sdk = None


def _strip_terminal_mcp(value: str) -> str:
    """Drop a terminal ``/mcp`` from a URL path, keeping its query and prefix.

    Trimming the raw string misses ``https://h/mcp?route=blue``, whose REST
    endpoints would then be built under ``/mcp``; ``/api/mcp`` keeps ``/api``.
    """
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return value
    path = parts.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def _resolve_base_url() -> str:
    if _sdk is not None:
        with suppress(Exception):
            return _sdk.resolve_credentials().rest_url
    for env_key in ("FORESIGHT_MCP_URL", "FORESIGHT_URL"):
        value = (os.environ.get(env_key) or "").strip()
        if value:
            return _strip_terminal_mcp(value)
    return "http://127.0.0.1:8764"


FORESIGHT_URL = _resolve_base_url()


def _rest_url(path: str) -> str:
    """FORESIGHT_URL with ``path`` inserted before its query string."""
    parts = urllib.parse.urlsplit(FORESIGHT_URL)
    base = parts.path.rstrip("/")
    target = f"{base}/{path.lstrip('/')}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, target, parts.query, ""))


DEFAULT_SESSION_ID = "claude-session"
DEFAULT_CACHE_TTL_HOURS = 72
DEFAULT_CACHE_MAX_BYTES = 2 * 1024 * 1024
TRANSCRIPT_TAIL_LINES = 60
CACHE_RECENT_ENTRIES = 8

# Secondary switch: "cache" routes hook captures to a local ephemeral cache
# instead of writing into the main Foresight store. "direct" restores the
# original write-to-Foresight behavior.
MODE = (os.environ.get("FORESIGHT_HOOK_MODE") or "cache").strip().lower()
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "foresight")
CACHE_PATH = os.path.join(CACHE_DIR, "hook-cache.jsonl")
CACHE_TTL_HOURS = float(os.environ.get("FORESIGHT_CACHE_TTL_HOURS") or DEFAULT_CACHE_TTL_HOURS)
CACHE_MAX_BYTES = int(os.environ.get("FORESIGHT_CACHE_MAX_BYTES") or DEFAULT_CACHE_MAX_BYTES)

# Gated recall settings (FOR-1). Opt-in until a before/after A/B against the
# retrieval baseline shows the gate does not suppress relevant recall; the
# /ui/api/telemetry/gating counters exist to collect that evidence.
GATED_RECALL_ENABLED = os.environ.get("FORESIGHT_GATED_RECALL", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# Threshold source order: explicit env override, then the persisted RRF config
# (foresight rrf config set --gating-threshold ...), then the default.
# Starting threshold: rank-1 fused contributions are ~0.0147 (vector), ~0.0131
# (graph/temporal), ~0.0115 (semantic), ~0.0164 (keyword), so a single-signal
# paraphrase match sits just below this value. Recalibrate per deployment with
# foresight.rrf_tuning.tune_gating_threshold before turning the gate on.
RRF_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".foresight", "rrf_config.json")


def _saved_gating_threshold():
    """Read ``gating_threshold`` from the persisted RRF config, if usable."""
    try:
        with open(RRF_CONFIG_PATH, encoding="utf-8") as handle:
            value = float(json.load(handle).get("gating_threshold"))
    except Exception:
        return None
    return value if math.isfinite(value) and value > 0 else None


_env_gating_threshold = os.environ.get("FORESIGHT_GATED_RECALL_THRESHOLD") or os.environ.get(
    "FORESIGHT_RECALL_THRESHOLD"
)
GATED_RECALL_THRESHOLD = float(_env_gating_threshold) if _env_gating_threshold else (_saved_gating_threshold() or 0.015)
REMINDER_LINE = "[FORESIGHT] Persistent memory active. Call inject_context or search_memories to recall stored context."
WRITE_BACK_NUDGE = (
    "[FORESIGHT WRITE-BACK] Session produced storable decisions or findings. "
    "Consider persisting them with capture_in_flight_memory or manage_memories before ending."
)

_STORABLE_FACT_PATTERNS = [
    re.compile(r"(?i)\b(?:decided|decision:?|agreed to|we decided|architecture decision)\b"),
    re.compile(r"(?i)\b(?:fixed|solution was|root cause|the fix was|bug fix:?|resolved by)\b"),
    re.compile(r"(?i)\b(?:prefer|preference:?|always use|never use|remember to|remember that)\b"),
    re.compile(r"(?i)\b(?:learned that|key finding|takeaway:?)\b"),
]


def _has_storable_facts(texts):
    """Check if transcript texts contain storable facts, decisions, or fixes."""
    for text in texts:
        for p in _STORABLE_FACT_PATTERNS:
            if p.search(text):
                return True
    return False


def _nudge_marker_path(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]{1,64}", "_", session_id)[:64] or DEFAULT_SESSION_ID
    return os.path.join(CACHE_DIR, f"nudge-{safe}.txt")


def _storable_fact_lines(texts: list[str]) -> list[str]:
    """The lines that matched a storable-fact pattern, plus the line after.

    A decision is often a heading plus its body; fingerprinting only the
    heading would hide a new decision under a repeated heading.
    """
    matches: list[str] = []
    all_lines: list[str] = []
    for text in texts:
        all_lines.extend(text.splitlines())
    for i, line in enumerate(all_lines):
        if any(p.search(line) for p in _STORABLE_FACT_PATTERNS):
            matches.append(line.strip())
            if i + 1 < len(all_lines):
                matches.append(all_lines[i + 1].strip())
    return matches


def _nudge_already_emitted(session_id: str, texts: list[str]) -> bool:
    """True when this exact matching content already produced a nudge.

    The transcript tail persists across Stop events, so the same finding would
    re-emit the nudge on every following turn until it scrolled out of the
    window. The digest covers only the matching lines, so an unrelated
    follow-up does not re-open the nudge.
    """
    digest = hashlib.sha256("\n".join(texts).encode("utf-8", "replace")).hexdigest()
    try:
        with open(_nudge_marker_path(session_id), encoding="utf-8") as handle:
            return handle.read().strip() == digest
    except OSError:
        return False


def _mark_nudge_emitted(session_id: str, texts: list[str]) -> None:
    digest = hashlib.sha256("\n".join(texts).encode("utf-8", "replace")).hexdigest()
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(_nudge_marker_path(session_id), "w", encoding="utf-8") as handle:
            handle.write(digest)
    except OSError:
        pass


# -- Credentials -------------------------------------------------------------
# Resolution order: environment -> ~/.config/foresight/credentials.env
# (written by plugins/claude/install.sh; KEY=VALUE, chmod 600).
CREDS_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "foresight",
    "credentials.env",
)
CREDS = {}

PARSE_FAILED: object = object()

PROMPT_DIRECTIVES = (
    "## Standing Memory Directives",
    "You have access to the Foresight persistent memory MCP server.",
    "- Apply the memories and context blocks above naturally.",
    "- Continuous In-Flight Capture: Store key decisions, bug fixes, operational findings, and user "
    "preferences IMMEDIATELY at any point during tasks using `capture_in_flight_memory` or "
    '`manage_memories(params={"action": "store", ...})`. Do NOT wait for session wrapup.',
    "- At start of tasks or topic shifts, call `inject_context`.",
    "- When user states preferences or makes architecture decisions, call `manage_context_blocks` or "
    "`capture_in_flight_memory` to persist them immediately.",
)

POSTCOMPACT_DIRECTIVES = (
    "## Standing Memory Directives",
    "You have access to the Foresight persistent memory MCP server.",
    "- Apply the memories and context blocks above naturally.",
    "- Continuous In-Flight Capture: Store key decisions, bug fixes, operational findings, and user "
    "preferences IMMEDIATELY using `capture_in_flight_memory` or "
    '`manage_memories(params={"action": "store", ...})`.',
    "- At start of tasks or topic shifts, call `inject_context`.",
    "- When user states preferences or makes architecture decisions, call `manage_context_blocks` or "
    "`capture_in_flight_memory` to persist them immediately.",
)


def _load_credentials():
    if _sdk is not None:
        CREDS.update(_sdk.load_env_file(CREDS_PATH))
        return
    with suppress(Exception), open(CREDS_PATH, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                CREDS[key.strip()] = value.strip().strip('"').strip("'")


def _parse_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return PARSE_FAILED


def _headers():
    if _sdk is not None:
        credentials = _sdk.Credentials(
            base_url=FORESIGHT_URL,
            api_key=API_KEY,
            identity=_IDENTITY,
            user_id=_USER_ID,
        )
        return _sdk.auth_headers(credentials)
    headers = {"Content-Type": "application/json"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    if USER_LANE:
        headers["X-User-Id"] = USER_LANE
    return headers


def _post(url, payload, timeout):
    if _sdk is not None:
        status, _raw = _sdk.post_json(url, payload, headers=_headers(), timeout=timeout)
        return status, _raw
    parts = urllib.parse.urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parts.hostname or "", parts.port, timeout=timeout)
    try:
        body = json.dumps(payload).encode("utf-8")
        connection.request("POST", target, body=body, headers=_headers())
        response = connection.getresponse()
        status, reason = response.status, response.reason
        raw = response.read()
        if status >= http.HTTPStatus.BAD_REQUEST:
            raise RuntimeError(f"HTTP {status}: {reason}")
        return status, raw
    finally:
        connection.close()


def _msg_text(message):
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _summary_text(hook_input):
    for key in ("summary", "custom_instructions", "compacted_summary"):
        value = hook_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


_SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\baws_secret_access_key\s*=\s*[A-Za-z0-9/+=]{40}\b"),
    re.compile(r"\bxox[baprs]-[0-9a-zA-Z-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9-_=]+\.eyJ[A-Za-z0-9-_=]+\.[A-Za-z0-9-_.+/=]+\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9_\-\.]{20,}\b"),
    re.compile(r"\b(?:postgres|postgresql|mysql|mongodb|redis|amqp|mssql):\/\/[^\s:@]+:[^\s:@]+@[^\s\/]+"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:api_key|apikey|client_secret|auth_token)[\"']?\s*[:=]\s*"
        r"(?:\"(?:\\[\s\S]|[^\"\\]){8,}\"|'(?:\\[\s\S]|[^'\\]){8,}'|[A-Za-z0-9_\-./+=]{16,})"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:password|passwd|pwd)[\"']?\s*[:=]\s*"
        r"(?:\"(?:\\[\s\S]|[^\"\\]){8,}\"|'(?:\\[\s\S]|[^'\\]){8,}'|[^\s\"']{8,})"
    ),
]


_PEM_BEGIN_RE = re.compile(r"-----BEGIN ((?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")
_PEM_END_RE = re.compile(r"-----END ((?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")
# One line of base64 key material: a header quoted in prose is not followed by
# any, so only the marker itself is replaced there. The final body line can be
# shorter (e.g. 4+ base64 chars).
_PEM_BODY_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]{16,}$")
_PEM_FINAL_BODY_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]{4,}$")


def _matching_pem_end(text: str, start: int, pem_type: str):
    """The first END marker of the *same* key type after *start*."""
    for end in _PEM_END_RE.finditer(text, start):
        if end.group(1) == pem_type:
            return end
    return None


def _pem_body_end(text: str, start: int) -> int:
    """End offset of the base64 body that follows an unterminated header."""
    pos = start
    if text.startswith("\r\n", pos):
        pos += 2
    elif text.startswith("\n", pos):
        pos += 1
    end = pos
    seen_body = False
    while pos < len(text):
        newline = text.find("\n", pos)
        line = text[pos:] if newline == -1 else text[pos:newline]
        stripped = line.strip()
        if _PEM_BODY_LINE_RE.match(stripped):
            seen_body = True
        elif seen_body and _PEM_FINAL_BODY_LINE_RE.match(stripped):
            return len(text) if newline == -1 else newline + 1
        else:
            return end
        pos = len(text) if newline == -1 else newline + 1
        end = pos
    return end


def _scrub_pem_blocks(text: str) -> str:
    """Redact every PEM private-key block with a linear scan.

    A bounded regex body let a key larger than the bound reach the transcript
    untouched. Scanning with ``search`` from a monotonically advancing offset
    recognises the whole block whatever its length. A header with no END is
    redacted only as far as its base64 body, so a quoted marker in prose loses
    nothing else.
    """
    if "PRIVATE KEY" not in text:
        return text
    pieces: list[str] = []
    pos = 0
    while True:
        begin = _PEM_BEGIN_RE.search(text, pos)
        if begin is None:
            pieces.append(text[pos:])
            return "".join(pieces)
        end = _matching_pem_end(text, begin.end(), begin.group(1))
        pieces.append(text[pos : begin.start()])
        pieces.append("[REDACTED-SECRET]")
        if end is not None:
            pos = end.end()
            continue
        body_start = begin.end()
        body_end = _pem_body_end(text, body_start)
        if body_end <= body_start + 2:
            pos = body_start
            continue
        pos = body_end


def _scrub_secrets(text: str) -> str:
    """Scrub sensitive credentials from captured hook text (FOR-46)."""
    if _sdk is not None:
        with suppress(Exception):
            return _sdk.scrub_secrets(text)
    out = _scrub_pem_blocks(text)
    for p in _SECRET_PATTERNS:
        out = p.sub("[REDACTED-SECRET]", out)
    return out


def _scrub_messages(messages):
    """Return message copies with every text part scrubbed before transport."""
    if _sdk is not None:
        with suppress(Exception):
            return _sdk.scrub_messages(messages)
    if not isinstance(messages, list):
        return []
    cleaned = []
    for message in messages:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        content = message.get("content")
        if isinstance(content, str):
            cleaned.append({**message, "content": _scrub_secrets(content)})
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append({**part, "text": _scrub_secrets(part["text"])})
                else:
                    parts.append(part)
            cleaned.append({**message, "content": parts})
        else:
            cleaned.append(message)
    return cleaned


def _recall_scores(data):
    """Return (formatted, top_score) from an inject response."""
    formatted = data.get("formatted", "")
    top_score = float(data.get("top_score") or 0.0)
    if not top_score and data.get("memories"):
        top_score = float(data["memories"][0].get("combined_score") or 0.0)
    return formatted, top_score


def _should_gate(top_score: float) -> bool:
    return GATED_RECALL_ENABLED and top_score < GATED_RECALL_THRESHOLD


def _track_event(event, *, surface="claude-code", latency_ms=None, fields=None):
    """Best-effort plugin benefit event (FOR-70). Never breaks the hook.

    Runs in a bounded background thread (joined for at most 0.3s) so telemetry
    can never push a hook past the host's timeout budget.
    """
    if _sdk is None:
        return

    def _send():
        with suppress(Exception):
            client = _sdk.ForesightClient(
                credentials=_sdk.Credentials(
                    base_url=FORESIGHT_URL,
                    api_key=API_KEY,
                    identity=_IDENTITY,
                    user_id=_USER_ID,
                )
            )
            client.track_event(event, plugin="claude", surface=surface, latency_ms=latency_ms, fields=fields)

    thread = threading.Thread(target=_send, daemon=True)
    thread.start()
    thread.join(timeout=0.3)


def _recall_and_record(query: str) -> dict[str, Any] | None:
    """Run one recall, record gating + benefit telemetry, return the parsed pieces.

    Shared by the prompt and session-start handlers so both emit the same
    ``/ui/api/telemetry/gating`` and ``/ui/api/telemetry/event`` signals.
    Returns ``None`` when the inject call failed.
    """
    started = time.perf_counter()
    status, body = _post(_rest_url("/ui/api/inject"), {"text": query}, timeout=12.0)
    if status != http.HTTPStatus.OK:
        return None
    data = json.loads(body.decode("utf-8"))
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    formatted, top_score = _recall_scores(data)
    static_and_safety = str(data.get("static_and_safety") or "").strip()
    gated = _should_gate(top_score)
    decision = "gated" if gated else "injected"
    with suppress(Exception):
        _post(
            _rest_url("/ui/api/telemetry/gating"),
            {
                "surface": "claude_hook",
                "decision": decision,
                "top_score": top_score,
                "threshold": GATED_RECALL_THRESHOLD,
            },
            timeout=2.0,
        )
    memory_count, block_count = _emit_marker_memory_counts(data)
    if gated:
        _track_event(
            "recall.gated",
            latency_ms=latency_ms,
            fields={"top_score": top_score, "threshold": GATED_RECALL_THRESHOLD},
        )
    elif formatted:
        _track_event(
            "recall.injected",
            latency_ms=latency_ms,
            fields={
                "memories_injected": memory_count,
                "blocks_injected": block_count,
                "top_score": top_score,
                "gated": False,
            },
        )
    else:
        _track_event("recall.empty", latency_ms=latency_ms)
    return {
        "formatted": formatted,
        "top_score": top_score,
        "static_and_safety": static_and_safety,
        "gated": gated,
        "latency_ms": latency_ms,
    }


def _emit_marker_memory_counts(data: dict[str, Any]) -> tuple[int, int]:
    """Return (memories_injected, blocks_injected) from an inject details payload."""
    memories = data.get("memories")
    memory_count = len(memories) if isinstance(memories, list) else 0
    blocks = 0
    if _sdk is not None:
        with suppress(Exception):
            blocks = _sdk.count_blocks(data)
    if not blocks and isinstance(data.get("context_blocks"), dict):
        blocks = sum(len(v) for v in data["context_blocks"].values() if isinstance(v, list))
    return memory_count, blocks


def _transcript_tail(hook_input, n_lines=TRANSCRIPT_TAIL_LINES):
    """Read the last few entries of the session transcript JSONL.

    Claude Code hook payloads never include the conversation `messages`,
    but they DO include `transcript_path` pointing at the session JSONL.
    Reading the tail gives precompact/stop handlers real content to capture
    (what the session was doing right before the event fired).
    """
    path = hook_input.get("transcript_path")
    if not isinstance(path, str) or not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return []
    out = []
    for line in lines[-n_lines:]:
        obj = _parse_json(line)
        if obj is PARSE_FAILED:
            continue
        if obj.get("type") not in ("user", "assistant"):
            continue
        message = obj.get("message")
        text = _msg_text(message) if isinstance(message, dict) else ""
        text = text.strip()
        if text and "FORESIGHT CONTINUITY" not in text:
            out.append(_scrub_secrets(text))
    return out


def _cache_append(entry):
    """Append an entry to the local ephemeral cache (JSONL) and prune it.

    Cache is dumped semi-often: entries older than cache_ttl_hours are
    dropped, and the file is trimmed back to cache_max_bytes from the tail.
    """
    # Tag the entry with the endpoint + lane that owns it, so a flush under a
    # different identity/endpoint does not upload someone else's captures.
    if "_scope" not in entry:
        entry = {**entry, "_scope": f"{FORESIGHT_URL.rstrip('/')}|{USER_LANE}"}
    os.makedirs(CACHE_DIR, exist_ok=True)
    now = time.time()
    entries = []
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, encoding="utf-8") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line:
                        continue
                    cached = _parse_json(line)
                    if cached is PARSE_FAILED:
                        continue
                    if now - float(cached.get("ts") or 0) < CACHE_TTL_HOURS * 3600:
                        entries.append(cached)
        except Exception:
            entries = []
    entries.append(entry)
    with open(CACHE_PATH, "w", encoding="utf-8") as handle:
        for cached in entries:
            handle.write(json.dumps(cached, ensure_ascii=False) + "\n")
    if os.path.getsize(CACHE_PATH) > CACHE_MAX_BYTES:
        with open(CACHE_PATH, encoding="utf-8") as handle:
            lines = handle.readlines()
        keep_from = len(lines)
        size = 0
        for line in reversed(lines):
            size += len(line)
            if size > CACHE_MAX_BYTES:
                break
            keep_from -= 1
        with open(CACHE_PATH, "w", encoding="utf-8") as handle:
            handle.writelines(lines[keep_from:])


def _cache_recent(n=CACHE_RECENT_ENTRIES):
    """Return the last n cache entries (for postcompact reinjection)."""
    if not os.path.exists(CACHE_PATH):
        return []
    try:
        with open(CACHE_PATH, encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return []
    out = []
    for line in lines[-n:]:
        cached = _parse_json(line)
        if cached is PARSE_FAILED:
            continue
        out.append(cached)
    return out


def _prompt_block(formatted):
    return "\n".join(
        (
            "[FORESIGHT CONTINUITY CONTEXT]",
            formatted,
            "",
            *PROMPT_DIRECTIVES,
            "[/FORESIGHT CONTINUITY CONTEXT]",
        )
    )


_load_credentials()

API_KEY = os.environ.get("FORESIGHT_API_KEY") or CREDS.get("FORESIGHT_API_KEY", "")
_IDENTITY = os.environ.get("FORESIGHT_IDENTITY") or CREDS.get("FORESIGHT_IDENTITY", "")
_USER_ID = os.environ.get("FORESIGHT_USER_ID") or CREDS.get("FORESIGHT_USER_ID", "")
USER_LANE = _USER_ID or (_IDENTITY.split("@", 1)[0] if _IDENTITY else "")


def _handle_capture(hook_input: dict[str, Any]) -> None:
    """Explicit milestone snapshot: reads the transcript tail and stores it."""
    session_id = str(hook_input.get("session_id") or DEFAULT_SESSION_ID)
    tail = _transcript_tail(hook_input, n_lines=40)
    text = "\n".join(tail)
    if not text:
        return
    if MODE == "direct":
        with suppress(Exception):
            _post(
                _rest_url("/ui/api/capture"),
                {"text": text, "session_id": session_id},
                timeout=5.0,
            )
    else:
        with suppress(Exception):
            _cache_append(
                {
                    "ts": time.time(),
                    "kind": "milestone",
                    "session_id": session_id,
                    "text": text[:12000],
                }
            )


def _handle_prompt(hook_input: dict[str, Any]) -> None:
    """Process user prompt, capture in-flight, and inject continuity context."""
    raw_prompt = str(hook_input.get("prompt") or hook_input.get("text") or hook_input.get("message") or "")
    prompt_text = _scrub_secrets(raw_prompt)
    session_id = str(hook_input.get("session_id") or DEFAULT_SESSION_ID)
    messages = _scrub_messages(hook_input.get("messages") or [])

    if MODE == "direct":
        with suppress(Exception):
            _post(
                _rest_url("/ui/api/capture"),
                {"text": prompt_text, "messages": messages, "session_id": session_id},
                timeout=3.0,
            )
    else:
        with suppress(Exception):
            if prompt_text:
                _cache_append(
                    {
                        "ts": time.time(),
                        "kind": "prompt",
                        "session_id": session_id,
                        "text": prompt_text[:4000],
                    }
                )

    with suppress(Exception):
        recall = _recall_and_record(prompt_text)
        if recall is None:
            return
        if recall["gated"]:
            parts = []
            if recall["static_and_safety"]:
                parts.append(recall["static_and_safety"])
            parts.append(REMINDER_LINE)
            gated_block = "\n\n".join(parts)
            sys.stdout.write(
                "\n".join(
                    (
                        "[FORESIGHT CONTINUITY CONTEXT]",
                        gated_block,
                        "[/FORESIGHT CONTINUITY CONTEXT]",
                    )
                )
                + "\n"
            )
        elif recall["formatted"]:
            sys.stdout.write(_prompt_block(recall["formatted"]) + "\n")


def _handle_precompact(hook_input: dict[str, Any]) -> None:
    """Capture pre-compaction state so it survives summarization."""
    session_id = str(hook_input.get("session_id") or DEFAULT_SESSION_ID)
    messages = _scrub_messages(hook_input.get("messages") or [])
    tail = _transcript_tail(hook_input)
    capture_text = "\n".join(_msg_text(message) for message in messages[-40:] if _msg_text(message))
    if tail:
        capture_text = (capture_text + "\n" + "\n".join(tail)).strip()
    if MODE == "direct" and capture_text:
        with suppress(Exception):
            _post(
                _rest_url("/ui/api/capture"),
                {"text": capture_text, "messages": messages[-40:], "session_id": session_id},
                timeout=5.0,
            )
        with suppress(Exception):
            transcript_messages = messages[-20:]
            if not transcript_messages and tail:
                transcript_messages = [{"role": "assistant", "content": text} for text in tail[-20:]]
            _post(
                _rest_url("/session/transcript"),
                {"session_id": session_id, "messages": transcript_messages},
                timeout=12.0,
            )
    else:
        with suppress(Exception):
            if capture_text:
                _cache_append(
                    {
                        "ts": time.time(),
                        "kind": "precompact",
                        "session_id": session_id,
                        "text": capture_text[:12000],
                    }
                )


def _handle_postcompact(hook_input: dict[str, Any]) -> None:
    """Re-inject continuity context right after compaction."""
    session_id = str(hook_input.get("session_id") or DEFAULT_SESSION_ID)
    summary = _scrub_secrets(str(_summary_text(hook_input)))
    query = summary[:2000] if summary else "session continuity after compaction"
    with suppress(Exception):
        if summary:
            _cache_append(
                {
                    "ts": time.time(),
                    "kind": "compaction-summary",
                    "session_id": session_id,
                    "text": summary[:6000],
                }
            )
    recent = []
    with suppress(Exception):
        recent = _cache_recent()
    recent_lines = []
    for entry in recent:
        entry_text = str(entry.get("text") or "").strip()
        if entry_text:
            recent_lines.append(f"- [{entry.get('kind', 'note')}] {entry_text[:400]}")
    formatted = ""
    static_and_safety = ""
    gated = False
    try:
        status, body = _post(_rest_url("/ui/api/inject"), {"text": query}, timeout=12.0)
        if status == http.HTTPStatus.OK:
            data = json.loads(body.decode("utf-8"))
            formatted, top_score = _recall_scores(data)
            static_and_safety = str(data.get("static_and_safety") or "").strip()
            gated = _should_gate(top_score)
    except Exception:
        formatted = ""
    parts = []
    if gated:
        if static_and_safety:
            parts.append(static_and_safety)
        parts.append(REMINDER_LINE)
    elif formatted:
        parts.append(formatted)
    if recent_lines:
        parts.append("## Recent Local Session Cache (ephemeral, auto-dumped)\n" + "\n".join(recent_lines))
    if parts:
        output_block = "\n\n".join(parts)
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PostCompact",
                        "additionalContext": (output_block + "\n" + "\n".join(POSTCOMPACT_DIRECTIVES) + "\n").strip(),
                    }
                }
            )
            + "\n"
        )


def _handle_stop(hook_input: dict[str, Any]) -> None:
    """Process stop/idle event and emit write-back nudge if findings were generated."""
    session_id = str(hook_input.get("session_id") or DEFAULT_SESSION_ID)
    messages = _scrub_messages(hook_input.get("messages") or [])
    tail = _transcript_tail(hook_input)
    if MODE == "direct" and (messages or tail):
        with suppress(Exception):
            transcript_messages = (messages or tail)[-10:]
            if transcript_messages and isinstance(transcript_messages[0], str):
                transcript_messages = [{"role": "assistant", "content": text} for text in transcript_messages]
            _post(
                _rest_url("/session/transcript"),
                {"session_id": session_id, "messages": transcript_messages},
                timeout=12.0,
            )
    elif MODE != "direct":
        with suppress(Exception):
            tail = messages or tail
            stop_text = "\n".join(t for t in tail if isinstance(t, str))
            if stop_text:
                _cache_append(
                    {
                        "ts": time.time(),
                        "kind": "stop",
                        "session_id": session_id,
                        "text": stop_text[-12000:],
                    }
                )

    texts_to_check = []
    if isinstance(tail, list):
        texts_to_check.extend(t for t in tail if isinstance(t, str))
    if isinstance(messages, list):
        texts_to_check.extend(_msg_text(m) for m in messages if isinstance(m, dict))
    fact_lines = _storable_fact_lines(texts_to_check)
    if fact_lines and not _nudge_already_emitted(session_id, fact_lines):
        # Claude Code surfaces Stop-hook stdout only as a JSON systemMessage.
        sys.stdout.write(json.dumps({"systemMessage": WRITE_BACK_NUDGE}) + "\n")
        _mark_nudge_emitted(session_id, fact_lines)


def _get(url, timeout):
    """GET ``url``; return ``(status, parsed_json_or_None)``. Raises on transport errors."""
    parts = urllib.parse.urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parts.hostname or "", parts.port, timeout=timeout)
    try:
        connection.request("GET", target, headers=_headers())
        response = connection.getresponse()
        status, reason = response.status, response.reason
        raw = response.read()
        if status >= http.HTTPStatus.BAD_REQUEST:
            raise RuntimeError(f"HTTP {status}: {reason}")
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:
            return status, None
    finally:
        connection.close()


def _handle_status(doctor: bool = False) -> None:
    """Manual ``status``/``doctor`` surface: server health + local config, fail-safe.

    Emits one ``[FORESIGHT]`` line per fact so the output doubles as the visible
    benefit/status marker from the plugin benefit standard (FOR-70). Always
    exits 0 — diagnostics must never break the host session.
    """
    lane = USER_LANE or "default"
    if doctor:
        sys.stdout.write(f"[FORESIGHT] plugin: claude hook v1 (mode={MODE}, lane={lane})\n")
        sys.stdout.write(f"[FORESIGHT] server: {FORESIGHT_URL}\n")
        sys.stdout.write(
            f"[FORESIGHT] credentials: {CREDS_PATH} ({'present' if os.path.exists(CREDS_PATH) else 'missing'})\n"
        )
        sys.stdout.write(
            f"[FORESIGHT] api_key: {'set' if API_KEY else 'unset'} identity: {'set' if _IDENTITY else 'unset'}\n"
        )
        sys.stdout.write(
            f"[FORESIGHT] gated_recall: {'on' if GATED_RECALL_ENABLED else 'off'} "
            f"(threshold={GATED_RECALL_THRESHOLD})\n"
        )
        try:
            cache_size = os.path.getsize(CACHE_PATH) if os.path.exists(CACHE_PATH) else 0
        except OSError:
            cache_size = 0
        sys.stdout.write(f"[FORESIGHT] local cache: {CACHE_PATH} ({cache_size} bytes)\n")

    health_url = _rest_url("/health")
    try:
        status, data = _get(health_url, timeout=5.0)
    except Exception as exc:
        sys.stdout.write(f"[FORESIGHT] status: unreachable ({type(exc).__name__}: {exc})\n")
        return
    if not isinstance(data, dict):
        sys.stdout.write(f"[FORESIGHT] status: reachable (HTTP {status}, non-JSON body)\n")
        return
    server_status = data.get("status", "unknown")
    extras = []
    if data.get("uptime_seconds") is not None:
        extras.append(f"uptime={int(float(data['uptime_seconds']))}s")
    if data.get("memory_count") is not None:
        extras.append(f"memories={data['memory_count']}")
    suffix = f" ({', '.join(extras)})" if extras else ""
    sys.stdout.write(f"[FORESIGHT] status: {server_status}{suffix}\n")
    _track_event("plugin.health", fields={"ok": server_status == "ok"})


def _handle_sessionstart(hook_input: dict[str, Any]) -> None:
    """Inject continuity context when a session starts.

    The ``compact`` source is skipped: PostCompact already re-injects context
    after compaction, so handling it here too would duplicate the block.
    """
    source = str(hook_input.get("source") or "").strip().lower()
    if source == "compact":
        return
    with suppress(Exception):
        recall = _recall_and_record("session start")
        if recall is None:
            return
        if recall["gated"]:
            parts = [p for p in (recall["static_and_safety"], REMINDER_LINE) if p]
            body_text = "\n\n".join(parts)
        elif recall["formatted"]:
            body_text = "\n\n".join((recall["formatted"], "", *PROMPT_DIRECTIVES))
        else:
            return
        sys.stdout.write(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": "\n".join(
                            ("[FORESIGHT CONTINUITY CONTEXT]", body_text, "[/FORESIGHT CONTINUITY CONTEXT]")
                        ),
                    }
                }
            )
            + "\n"
        )


def _handle_flush() -> None:
    """Drain the local ephemeral cache into Foresight; report counts only."""
    delivered = 0
    if _sdk is not None:
        with suppress(Exception):
            client = _sdk.ForesightClient(
                credentials=_sdk.Credentials(
                    base_url=FORESIGHT_URL,
                    api_key=API_KEY,
                    identity=_IDENTITY,
                    user_id=_USER_ID,
                )
            )
            delivered = client.flush_cache(path=CACHE_PATH)
    if delivered:
        _track_event("capture.stored", fields={"items_stored": delivered, "kinds": "cache-flush"})
        sys.stdout.write(f"[FORESIGHT] flushed {delivered} cached capture(s)\n")


def _resolve_action(argv: list[str] | None) -> str:
    """Determine the action string from argv."""
    args = sys.argv if argv is None else argv
    if len(args) > 1 and args[1]:
        return args[1]
    if len(args) == 1 and not args[0].endswith(".py"):
        return args[0]
    return "prompt"


def _read_hook_input(stdin_text: str | None) -> dict[str, Any]:
    """Read and parse json from stdin if available."""
    if _sdk is not None:
        return _sdk.read_hook_input(stdin_text)
    text_in = stdin_text or ""
    if stdin_text is None:
        with suppress(Exception):
            # A stream without isatty (a test double, a pipe wrapper) is not a
            # terminal: read it. Only a real terminal blocks, so only skip there.
            if not getattr(sys.stdin, "isatty", lambda: False)():
                text_in = sys.stdin.read()
    if not text_in.strip():
        return {}
    parsed = _parse_json(text_in)
    return parsed if parsed is not PARSE_FAILED else {}


def _dispatch_hook(action: str, hook_input: dict[str, Any]) -> None:
    """Route parsed hook payload to its event handler."""
    event_name = str(hook_input.get("hook_event_name") or action).lower()
    if action == "capture":
        _handle_capture(hook_input)
    elif action == "flush":
        _handle_flush()
    elif action in ("status", "doctor"):
        _handle_status(doctor=(action == "doctor"))
    elif action == "sessionstart" or event_name == "sessionstart":
        _handle_sessionstart(hook_input)
    elif "prompt" in event_name or (action == "prompt" and not hook_input.get("hook_event_name")):
        _handle_prompt(hook_input)
    elif "precompact" in event_name or action == "precompact":
        _handle_precompact(hook_input)
    elif "postcompact" in event_name or action == "postcompact":
        _handle_postcompact(hook_input)
    elif "stop" in event_name or "end" in event_name or action in ("stop", "idle"):
        _handle_stop(hook_input)


def main(argv: list[str] | None = None, stdin_text: str | None = None) -> None:
    """Dispatch one hook event from argv and stdin.

    Importing the module only loads configuration (env, credentials file,
    persisted RRF threshold); the dispatcher and any network call run here.
    """
    action = _resolve_action(argv)
    hook_input = _read_hook_input(stdin_text)
    _dispatch_hook(action, hook_input)


if __name__ == "__main__":
    main()
