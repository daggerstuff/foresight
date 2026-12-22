#!/usr/bin/env python3
"""Foresight hook for OpenAI Codex CLI.

Speaks the Codex hooks contract (``~/.codex/hooks.json`` or ``[hooks]`` in
``config.toml``):

- stdin: one JSON object with ``session_id``, ``transcript_path``, ``cwd``,
  ``hook_event_name`` (PascalCase, e.g. ``UserPromptSubmit``), ``model``,
  ``turn_id``, ``prompt`` (UserPromptSubmit), ``source`` (SessionStart),
  ``trigger`` (PreCompact), ``reason`` (SessionEnd), ``last_assistant_message``
  (Stop).
- stdout: ``{"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}``
  injects model-visible context on SessionStart/UserPromptSubmit; ``{}`` (or a
  ``systemMessage``) elsewhere. Codex treats exit 0 + no output as success.

Actions are passed as argv[1] by the installed hook commands; raw Codex event
names are also accepted. ``prompt`` doubles as the manual/conformance alias.

Fail-safe contract: every code path exits 0; a down Foresight server must
never break the host agent session.
"""

import hashlib
import http.client
import importlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from contextlib import suppress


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
    parts = urllib.parse.urlsplit(FORESIGHT_URL)
    base = parts.path.rstrip("/")
    target = f"{base}/{path.lstrip('/')}"
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, target, parts.query, ""))


DEFAULT_SESSION_ID = "codex-session"
TRANSCRIPT_TAIL_LINES = 60
CACHE_RECENT_ENTRIES = 8
_ENVELOPE_MAX_DEPTH = 3

MODE = (os.environ.get("FORESIGHT_HOOK_MODE") or "cache").strip().lower()
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "foresight")
CACHE_PATH = os.path.join(CACHE_DIR, "hook-cache.jsonl")

# Gated recall (FOR-1): opt-in; same env contract as the Claude hook.
GATED_RECALL_ENABLED = os.environ.get("FORESIGHT_GATED_RECALL", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
RRF_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".foresight", "rrf_config.json")


def _saved_gating_threshold():
    try:
        with open(RRF_CONFIG_PATH, encoding="utf-8") as handle:
            value = float(json.load(handle).get("gating_threshold"))
    except Exception:
        return None
    return value if value > 0 else None


_env_gating_threshold = os.environ.get("FORESIGHT_GATED_RECALL_THRESHOLD") or os.environ.get(
    "FORESIGHT_RECALL_THRESHOLD"
)
GATED_RECALL_THRESHOLD = float(_env_gating_threshold) if _env_gating_threshold else (_saved_gating_threshold() or 0.015)

REMINDER_LINE = "[FORESIGHT] Persistent memory active. Call inject_context or search_memories to recall stored context."

PROMPT_DIRECTIVES = (
    "## Standing Memory Directives",
    "You have access to the Foresight persistent memory MCP server.",
    "- Apply the memories and context blocks above naturally.",
    "- Continuous In-Flight Capture: Store key decisions, bug fixes, operational findings, and user "
    "preferences IMMEDIATELY using the foresight MCP tools (capture_in_flight_memory or "
    'manage_memories with action "store"). Do NOT wait for session wrapup.',
    "- At start of tasks or topic shifts, call `inject_context`.",
)

# -- Credentials -------------------------------------------------------------
CREDS_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "foresight",
    "credentials.env",
)
CREDS = {}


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


def _get(url, timeout):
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


# -- Payload helpers ---------------------------------------------------------


def _first(payload, *names):
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _prompt_text(payload):
    """User prompt: Codex sends ``prompt`` on UserPromptSubmit."""
    return _first(payload, "prompt", "text", "message", "user_input")


def _session_id(payload):
    return _first(payload, "session_id", "sessionId") or DEFAULT_SESSION_ID


def _transcript_path(payload):
    return _first(payload, "transcript_path", "transcriptPath")


def _event_name(payload, action):
    """Canonical PascalCase Codex event name for hookSpecificOutput."""
    raw = str(payload.get("hook_event_name") or "").strip()
    if raw in CODEX_EVENTS:
        return raw
    return _ACTION_EVENTS.get((action or "").strip().lower(), "UserPromptSubmit")


CODEX_EVENTS = {
    "SessionStart",
    "SessionEnd",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "PreCompact",
    "PostCompact",
    "UserPromptSubmit",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "Interrupt",
    "PreModelRequest",
    "PostModelRequest",
}

_ACTION_EVENTS = {
    "sessionstart": "SessionStart",
    "session_start": "SessionStart",
    "prompt": "UserPromptSubmit",
    "userpromptsubmit": "UserPromptSubmit",
    "precompact": "PreCompact",
    "pre_compact": "PreCompact",
    "postcompact": "PostCompact",
    "post_compact": "PostCompact",
    "stop": "Stop",
    "sessionend": "SessionEnd",
    "session_end": "SessionEnd",
}


# -- Cache (ephemeral local capture, FORESIGHT_HOOK_MODE=cache default) --------


def _cache_append(entry):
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
                    try:
                        cached = json.loads(line)
                    except (ValueError, TypeError):
                        cached = None
                    if cached is not None and now - float(cached.get("ts") or 0) < 72 * 3600:
                        entries.append(cached)
        except Exception:
            entries = []
    entries.append(entry)
    with open(CACHE_PATH, "w", encoding="utf-8") as handle:
        for cached in entries:
            handle.write(json.dumps(cached, ensure_ascii=False) + "\n")
    try:
        if os.path.getsize(CACHE_PATH) > 2 * 1024 * 1024:
            with open(CACHE_PATH, encoding="utf-8") as handle:
                lines = handle.readlines()
            keep_from = len(lines)
            size = 0
            for line in reversed(lines):
                size += len(line)
                if size > 2 * 1024 * 1024:
                    break
                keep_from -= 1
            with open(CACHE_PATH, "w", encoding="utf-8") as handle:
                handle.writelines(lines[keep_from:])
    except OSError:
        pass


# -- Secret scrubbing (lightweight; the Claude hook carries the full scrubber) -

_SECRET_RES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9_\-\.]{20,}\b"),
    re.compile(
        r"(?i)\b(?:api_key|apikey|client_secret|auth_token)[\"']?\s*[:=]\s*"
        r"(?:\"[^\"]{8,}\"|'[^']{8,}'|[A-Za-z0-9_\-./+=]{16,})"
    ),
]


def _scrub_secrets(text):
    """Redact obvious credentials before text leaves the machine."""
    if _sdk is not None:
        with suppress(Exception):
            return _sdk.scrub_secrets(text)
    if not isinstance(text, str):
        return text
    out = text
    for pattern in _SECRET_RES:
        out = pattern.sub("[REDACTED-SECRET]", out)
    return out


# -- Recall -------------------------------------------------------------------


def _recall_scores(data):
    formatted = data.get("formatted", "")
    top_score = float(data.get("top_score") or 0.0)
    return formatted, top_score


def _should_gate(top_score):
    return GATED_RECALL_ENABLED and top_score < GATED_RECALL_THRESHOLD


def _track_event(event, *, surface="codex", latency_ms=None, fields=None):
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
            client.track_event(event, plugin="codex", surface=surface, latency_ms=latency_ms, fields=fields)

    thread = threading.Thread(target=_send, daemon=True)
    thread.start()
    thread.join(timeout=0.3)


def _recall_block(query):
    """Return the continuity-context block for ``query``, or "" on any failure."""
    if not query:
        return ""
    started = time.perf_counter()
    try:
        status, body = _post(_rest_url("/ui/api/inject"), {"text": query}, timeout=12.0)
    except Exception:
        return ""
    if status != http.HTTPStatus.OK:
        return ""
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return ""
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    formatted, top_score = _recall_scores(data)
    static_and_safety = str(data.get("static_and_safety") or "").strip()
    gated = _should_gate(top_score)
    with suppress(Exception):
        _post(
            _rest_url("/ui/api/telemetry/gating"),
            {
                "surface": "codex_hook",
                "decision": "gated" if gated else "injected",
                "top_score": top_score,
                "threshold": GATED_RECALL_THRESHOLD,
            },
            timeout=2.0,
        )
    memories = data.get("memories")
    memory_count = len(memories) if isinstance(memories, list) else 0
    if gated:
        _track_event(
            "recall.gated",
            latency_ms=latency_ms,
            fields={"top_score": top_score, "threshold": GATED_RECALL_THRESHOLD},
        )
        parts = []
        if static_and_safety:
            parts.append(static_and_safety)
        parts.append(REMINDER_LINE)
        body_text = "\n\n".join(parts)
    elif formatted:
        _track_event(
            "recall.injected",
            latency_ms=latency_ms,
            fields={"memories_injected": memory_count, "top_score": top_score, "gated": False},
        )
        body_text = "\n\n".join((formatted, "", *PROMPT_DIRECTIVES))
    else:
        _track_event("recall.empty", latency_ms=latency_ms)
        return ""
    return "\n".join(("[FORESIGHT CONTINUITY CONTEXT]", body_text, "[/FORESIGHT CONTINUITY CONTEXT]"))


def _emit_recall_once(query, session_id):
    """Dedupe per-turn injections on prompt hash."""
    digest = hashlib.sha256(query.encode("utf-8", "replace")).hexdigest()
    marker = os.path.join(CACHE_DIR, f"last-inject-{session_id}.txt")
    try:
        with open(marker, encoding="utf-8") as handle:
            if handle.read().strip() == digest:
                return ""
    except OSError:
        pass
    block = _recall_block(query)
    if block:
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(marker, "w", encoding="utf-8") as handle:
                handle.write(digest)
        except OSError:
            pass
    return block


# -- Output shaping ------------------------------------------------------------


def _out_codex(event, block):
    """Codex hook output: hookSpecificOutput.additionalContext, or {}."""
    if not block:
        sys.stdout.write("{}\n")
        return
    obj = {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": block,
        },
        "systemMessage": "[FORESIGHT] continuity context injected",
    }
    sys.stdout.write(json.dumps(obj) + "\n")


def _emit_recall(payload, query, event=None):
    block = _emit_recall_once(_scrub_secrets(query), _session_id(payload))
    _out_codex(event or _event_name(payload, "prompt"), block)


# -- Capture -------------------------------------------------------------------


def _msg_text(message):
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        return "\n".join(part for part in (_msg_text(item) for item in message) if part)
    if not isinstance(message, dict):
        return ""
    for key in ("text", "content"):
        if isinstance(message.get(key), str):
            return message[key]
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                for key in ("text", "content", "value"):
                    if isinstance(part.get(key), str):
                        parts.append(part[key])
                        break
        return "\n".join(parts)
    return ""


def _envelope_texts(obj, depth=0):
    """Harvest message text from one transcript envelope, format-tolerant.

    Codex rollout JSONL nests entries (``response_item`` → ``payload`` →
    ``message`` → ``content``); the transcript format is explicitly not a
    stable interface, so we walk the common envelopes without assuming a
    schema.
    """
    if depth > _ENVELOPE_MAX_DEPTH or not isinstance(obj, dict):
        return []
    texts = []
    for key in ("text", "content", "parts", "message", "prompt"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            texts.append(value.strip())
        elif isinstance(value, (dict, list)):
            candidate = _msg_text(value)
            if candidate.strip():
                texts.append(candidate.strip())
    for key in ("payload", "item", "entry", "response_item"):
        nested = obj.get(key)
        if isinstance(nested, dict):
            texts.extend(_envelope_texts(nested, depth + 1))
        elif isinstance(nested, list):
            for item in nested:
                texts.extend(_envelope_texts(item, depth + 1))
    return texts


def _transcript_tail(payload, n_lines=TRANSCRIPT_TAIL_LINES):
    """Last user/model text from the Codex rollout JSONL (format-tolerant)."""
    path = _transcript_path(payload)
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return []
    out = []
    for line in lines[-n_lines:]:
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            obj = None
        if not isinstance(obj, dict):
            continue
        for text in _envelope_texts(obj):
            if text and "FORESIGHT CONTINUITY" not in text:
                out.append(_scrub_secrets(text))
    return out


def _capture(payload, kind):
    session_id = _session_id(payload)
    tail = _transcript_tail(payload)
    prompt = _scrub_secrets(_prompt_text(payload))
    text = "\n".join(tail)
    if prompt:
        text = (prompt + "\n" + text).strip()
    if not text:
        return
    if MODE == "direct":
        with suppress(Exception):
            _post(
                _rest_url("/ui/api/capture"),
                {"text": text[:12000], "session_id": session_id},
                timeout=5.0,
            )
            _track_event("capture.stored", fields={"items_stored": 1, "kinds": kind})
    else:
        with suppress(Exception):
            _cache_append(
                {
                    "ts": time.time(),
                    "kind": kind,
                    "session_id": session_id,
                    "text": text[:12000],
                }
            )


def _capture_light(payload, prompt):
    """In-flight capture of the prompt itself (cache mode by default)."""
    session_id = _session_id(payload)
    if MODE == "direct":
        with suppress(Exception):
            _post(
                _rest_url("/ui/api/capture"),
                {"text": _scrub_secrets(prompt)[:4000], "session_id": session_id},
                timeout=3.0,
            )
            _track_event("capture.stored", fields={"items_stored": 1, "kinds": "prompt"})
    else:
        with suppress(Exception):
            _cache_append(
                {
                    "ts": time.time(),
                    "kind": "prompt",
                    "session_id": session_id,
                    "text": _scrub_secrets(prompt)[:4000],
                }
            )


# -- Status / doctor ------------------------------------------------------------


def _handle_status(doctor=False):
    if doctor:
        sys.stdout.write(f"[FORESIGHT] plugin: codex hook (mode={MODE}, lane={USER_LANE or 'default'})\n")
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
        status, data = _get(_rest_url("/health"), timeout=5.0)
    except Exception as exc:
        sys.stdout.write(f"[FORESIGHT] status: unreachable ({type(exc).__name__}: {exc})\n")
        return
    if not isinstance(data, dict):
        sys.stdout.write(f"[FORESIGHT] status: reachable (HTTP {status}, non-JSON body)\n")
        return
    extras = []
    if data.get("uptime_seconds") is not None:
        extras.append(f"uptime={int(float(data['uptime_seconds']))}s")
    if data.get("memory_count") is not None:
        extras.append(f"memories={data['memory_count']}")
    suffix = f" ({', '.join(extras)})" if extras else ""
    sys.stdout.write(f"[FORESIGHT] status: {data.get('status', 'unknown')}{suffix}\n")
    _track_event("plugin.health", fields={"ok": data.get("status") == "ok"})


# -- Dispatch -------------------------------------------------------------------

_SESSION_ACTIONS = {"sessionstart", "session_start"}
_PROMPT_ACTIONS = {"prompt", "userpromptsubmit", "user_prompt_submit"}
_STOP_ACTIONS = {"stop", "sessionend", "session_end"}
_PRECOMPACT_ACTIONS = {"precompact", "pre_compact"}
_POSTCOMPACT_ACTIONS = {"postcompact", "post_compact"}


def _send_cached_entry(entry):
    """POST one cache entry; True on a 2xx response."""
    session = str(entry.get("session_id") or "codex-session")
    text = str(entry.get("text") or "").strip()
    kind = str(entry.get("kind") or "")
    if not text:
        return False
    try:
        if kind in ("precompact", "stop", "session-end", "postcompact"):
            status, _ = _post(
                _rest_url("/session/transcript"),
                {"session_id": session, "messages": [{"role": "assistant", "content": text[:12000]}]},
                timeout=12.0,
            )
        else:
            status, _ = _post(
                _rest_url("/ui/api/capture"),
                {"text": text[:12000], "session_id": session},
                timeout=5.0,
            )
        return http.HTTPStatus.OK <= status < http.HTTPStatus.MULTIPLE_CHOICES
    except Exception:
        return False


def _flush_entry(line, scope, now):
    """Classify one cache line: 'delivered', 'keep' (retain), or 'drop' (expired)."""
    try:
        entry = json.loads(line)
    except (ValueError, TypeError):
        return "drop"
    # Leave entries owned by another endpoint/lane (or unscoped legacy) alone.
    if entry.get("_scope") != scope:
        return "keep"
    try:
        ts = float(entry.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts and now - ts > 72 * 3600:
        return "drop"
    return "delivered" if _send_cached_entry(entry) else "keep"


def _cache_scope():
    """Scope tag matching the SDK's endpoint|lane format."""
    return f"{FORESIGHT_URL.rstrip('/')}|{USER_LANE}"


def _flush_inline():
    """Drain the cache without the SDK; returns items delivered."""
    if not os.path.exists(CACHE_PATH):
        return 0
    try:
        with open(CACHE_PATH, encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return 0
    now = time.time()
    delivered = 0
    undelivered = []
    scope = _cache_scope()
    # Every original line is excluded from the "concurrent" set, including
    # expired ones, so TTL eviction actually removes them.
    original_lines = {line.strip() for line in lines}
    for line in lines:
        outcome = _flush_entry(line, scope, now)
        if outcome == "delivered":
            delivered += 1
        elif outcome == "keep":
            undelivered.append(json.loads(line))
    # Preserve entries another hook appended during delivery.
    try:
        with open(CACHE_PATH, encoding="utf-8") as handle:
            current = [ln.strip() for ln in handle.readlines() if ln.strip()]
    except OSError:
        current = []
    concurrent = [ln for ln in current if ln not in original_lines]
    remaining = undelivered + [json.loads(ln) for ln in concurrent if _valid_json(ln)]
    if remaining:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as handle:
            for entry in remaining:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    else:
        with suppress(OSError):
            os.remove(CACHE_PATH)
    return delivered


def _valid_json(line):
    try:
        return json.loads(line) is not None
    except (ValueError, TypeError):
        return False


def _handle_flush():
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
    else:
        with suppress(Exception):
            delivered = _flush_inline()
    if delivered:
        _track_event("capture.stored", fields={"items_stored": delivered, "kinds": "cache-flush"})
        sys.stdout.write(f"[FORESIGHT] flushed {delivered} cached capture(s)\n")


def _dispatch_util(action, payload):
    if action == "status":
        _handle_status(doctor=False)
    elif action == "doctor":
        _handle_status(doctor=True)
    elif action == "flush":
        _handle_flush()
    else:
        _capture(payload, "milestone")


def _dispatch(action, payload):
    action = (action or "").strip().lower()
    # Explicit utility actions win over event-name matching.
    if action in ("status", "doctor", "capture", "flush"):
        _dispatch_util(action, payload)
        return
    event = _event_name(payload, action)
    event_lower = event.lower()
    if not action or action in _SESSION_ACTIONS or event_lower == "sessionstart":
        # SessionStart carries no prompt yet; after compaction recall on the
        # continuity query so the post-compact SessionStart(source=compact)
        # re-injects context (PostCompact cannot carry additionalContext).
        source = str(payload.get("source") or "").strip().lower()
        if source == "compact":
            query = "session continuity after compaction"
        else:
            query = _prompt_text(payload) or "session start"
        _emit_recall(payload, query, event)
    elif action in _PROMPT_ACTIONS or event_lower == "userpromptsubmit":
        query = _prompt_text(payload)
        if query:
            _capture_light(payload, query)
        _emit_recall(payload, query or "session continuity", event)
    elif action in _PRECOMPACT_ACTIONS or event_lower == "precompact":
        _capture(payload, "precompact")
        sys.stdout.write("{}\n")
    elif action in _POSTCOMPACT_ACTIONS or event_lower == "postcompact":
        # PostCompact supports only common output fields — no context
        # injection. Capture the compaction boundary and stay silent.
        _capture(payload, "postcompact")
        sys.stdout.write("{}\n")
    elif action in _STOP_ACTIONS or event_lower in ("stop", "sessionend"):
        _capture(payload, "stop" if event_lower == "stop" else "session-end")
        sys.stdout.write("{}\n")
    else:
        # Unknown event: stay silent and successful.
        sys.stdout.write("{}\n")


def _read_hook_input(stdin_text):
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
    try:
        parsed = json.loads(text_in)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


_load_credentials()

API_KEY = os.environ.get("FORESIGHT_API_KEY") or CREDS.get("FORESIGHT_API_KEY", "")
_IDENTITY = os.environ.get("FORESIGHT_IDENTITY") or CREDS.get("FORESIGHT_IDENTITY", "")
_USER_ID = os.environ.get("FORESIGHT_USER_ID") or CREDS.get("FORESIGHT_USER_ID", "")
USER_LANE = _USER_ID or (_IDENTITY.split("@", 1)[0] if _IDENTITY else "")


def main(argv=None, stdin_text=None):
    args = sys.argv if argv is None else argv
    action = args[1] if len(args) > 1 and args[1] else "prompt"
    payload = _read_hook_input(stdin_text)
    _dispatch(action, payload)


if __name__ == "__main__":
    main()
