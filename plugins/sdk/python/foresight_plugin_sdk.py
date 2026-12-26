"""Foresight plugin SDK for Python hook/provider targets (FOR-69).

Single-file, stdlib-only module so agent plugins can vendor or import it
without third-party dependencies. Distributed copies live next to the hook
that uses them (see ``plugins/claude/install.sh``); in this repo the module
is importable from ``plugins/sdk/python``.

Provides the pieces every Python plugin was hand-rolling:

- server discovery (``FORESIGHT_MCP_URL`` / ``FORESIGHT_URL`` / default
  ``http://127.0.0.1:8764``)
- credential loading (environment first, then
  ``~/.config/foresight/credentials.env``, KEY=VALUE, chmod 600)
- auth headers (``Authorization: Bearer`` + ``X-User-Id`` lane)
- fail-safe HTTP POST (``post_json``) and hook payload parsing
- a small ``ForesightClient`` covering the REST surfaces hooks actually use
  (``/ui/api/inject``, ``/ui/api/capture``, ``/session/transcript``,
  ``/ui/api/telemetry/gating``) plus MCP ``tools/call``

Fail-safe contract: ``post_json`` and ``ForesightClient.post`` raise
``ForesightError``/``ForesightHTTPError`` on transport, redirect, or HTTP
failure and never return partial data. The high-level ``ForesightClient``
helpers never raise: ``inject_context`` and ``call_tool`` return ``None`` when
no text comes back, and ``capture_text``, ``capture_transcript`` and
``post_telemetry`` return ``True`` when the server accepted the write or
``False`` when it did not. A down server can therefore never break the host
agent session, and the return value — not an exception handler — is how a
caller learns whether a call landed.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

__version__ = "0.2.0"

DEFAULT_BASE_URL = "http://127.0.0.1:8764"
DEFAULT_TIMEOUT = 12.0
MCP_PROTOCOL_VERSION = "2026-07-28"
RECALL_BLOCK_START = "[FORESIGHT CONTINUITY CONTEXT]"
RECALL_BLOCK_END = "[/FORESIGHT CONTINUITY CONTEXT]"
DEFAULT_GATING_THRESHOLD = 0.015
DEFAULT_CACHE_TTL_HOURS = 72.0
DEFAULT_CACHE_MAX_BYTES = 2 * 1024 * 1024


class ForesightError(RuntimeError):
    """Base error for SDK transport/protocol failures."""


class ForesightHTTPError(ForesightError):
    """Raised by ``post_json`` when the server answers >= 400."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"HTTP {status}: {reason}")
        self.status = status
        self.reason = reason


# -- Credentials -------------------------------------------------------------


def default_credentials_path(env: Mapping[str, str] | None = None) -> str:
    """Return the conventional credentials.env path (XDG-aware)."""
    environ: Mapping[str, str] = os.environ if env is None else env
    config_home = environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_home, "foresight", "credentials.env")


def _posix_modes_are_enforced() -> bool:
    """Whether ``st_mode`` carries access bits.

    Windows synthesizes them from the read-only flag, so every file there reads
    as ``0o666`` whatever its ACL; the ACL is the whole gate and this check must
    not reject the file.
    """
    return os.name != "nt"


def load_env_file(path: str) -> dict[str, str]:
    """Parse a KEY=VALUE env file. Missing, unreadable or shared files yield ``{}``.

    The file holds an API key, so a mode other users can read means the key is
    already exposed; such a file is ignored instead of trusted.
    """
    values: dict[str, str] = {}
    with suppress(Exception):
        if _posix_modes_are_enforced() and os.stat(path).st_mode & 0o077:
            return values
    with suppress(Exception), open(path, encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _split_base_url(url: str) -> urllib.parse.SplitResult:
    """Split a Foresight URL, rejecting anything that is not http(s).

    ``http.client`` picks its connection class from the scheme and falls back to
    a cleartext ``HTTPConnection`` for everything it does not recognise, so an
    ``ftp://`` URL would silently put the request (and the API key) on an
    unencrypted HTTP connection. Callers rebuild the URL from these parts
    instead of concatenating strings, because appending a path to a URL that
    carries a query lands inside the query (``?route=blue/mcp``).
    """
    try:
        parts = urllib.parse.urlsplit(url.strip())
        _ = parts.port  # a malformed port raises here, not at connection time
    except ValueError as exc:
        raise ForesightError(f"invalid URL {url}: {exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise ForesightError(f"invalid URL {url}: expected an http:// or https:// scheme")
    if not parts.hostname:
        raise ForesightError(f"invalid URL {url}: no host")
    return parts


def _with_path(parts: urllib.parse.SplitResult, path: str) -> str:
    """Rebuild ``parts`` with ``path``, keeping scheme, host, port and query."""
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def rest_base(base_url: str) -> str:
    """REST root: ``base_url`` with a terminal ``/mcp`` removed."""
    parts = _split_base_url(base_url)
    path = parts.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    return _with_path(parts, path)


def rest_path(base_url: str, path: str) -> str:
    """URL for the REST ``path`` under ``base_url``, keeping the base query."""
    parts = _split_base_url(rest_base(base_url))
    base = parts.path.rstrip("/")
    return _with_path(parts, f"{base}/{path.lstrip('/')}")


@dataclass(frozen=True)
class Credentials:
    """Resolved connection settings. Secrets are never logged or repr'd."""

    base_url: str = DEFAULT_BASE_URL
    api_key: str = field(default="", repr=False)
    identity: str = ""
    user_id: str = ""
    extra: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def lane(self) -> str:
        """Memory lane derived from identity (``alice@acme`` -> ``alice``)."""
        return self.identity.split("@", 1)[0] if self.identity else ""

    @property
    def mcp_url(self) -> str:
        """MCP endpoint: the base URL with ``/mcp`` appended to its path."""
        parts = _split_base_url(self.base_url)
        path = parts.path.rstrip("/")
        return _with_path(parts, path if path.endswith("/mcp") else f"{path}/mcp")

    @property
    def rest_url(self) -> str:
        """REST base: ``base_url`` without a terminal ``/mcp``.

        The REST endpoints (``/ui/api/inject``, ``/ui/api/capture``,
        ``/session/transcript``, ``/ui/api/telemetry/gating``) are registered at
        the app root, so posting to ``<base>/mcp/ui/api/...`` 404s when the
        discovered URL is the MCP endpoint.
        """
        return rest_base(self.base_url)


def resolve_base_url(env: Mapping[str, str] | None = None, creds: Mapping[str, str] | None = None) -> str:
    """Server discovery: env override -> credentials file -> local default."""
    environ = os.environ if env is None else env
    file_values = creds or {}
    return (
        environ.get("FORESIGHT_MCP_URL")
        or environ.get("FORESIGHT_URL")
        or file_values.get("FORESIGHT_MCP_URL")
        or file_values.get("FORESIGHT_URL")
        or DEFAULT_BASE_URL
    )


def resolve_credentials(
    env: Mapping[str, str] | None = None,
    creds_path: str | None = None,
) -> Credentials:
    """Resolve credentials with precedence: environment > credentials.env."""
    environ = os.environ if env is None else env
    path = creds_path or default_credentials_path(environ)
    file_values = load_env_file(path)

    def pick(*names: str) -> str:
        for name in names:
            value = environ.get(name) or file_values.get(name)
            if value:
                return value
        return ""

    return Credentials(
        base_url=resolve_base_url(environ, file_values),
        api_key=pick("FORESIGHT_API_KEY"),
        identity=pick("FORESIGHT_IDENTITY"),
        user_id=pick("FORESIGHT_USER_ID"),
        extra=file_values,
    )


def auth_headers(credentials: Credentials | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Standard Foresight request headers: JSON + Bearer + X-User-Id lane."""
    creds = credentials or resolve_credentials()
    headers = {"Content-Type": "application/json"}
    if creds.api_key:
        headers["Authorization"] = f"Bearer {creds.api_key}"
    lane = creds.user_id or creds.lane
    if lane:
        headers["X-User-Id"] = lane
    if extra:
        headers.update(extra)
    return headers


# -- Transport ----------------------------------------------------------------


def _is_loopback_host(hostname: str) -> bool:
    """True for ``localhost`` and loopback IP literals; false for anything else."""
    host = hostname.strip("[]").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _require_secure_transport(parts: urllib.parse.SplitResult, headers: dict[str, str] | None) -> None:
    """Refuse to send an ``Authorization`` header in cleartext off loopback.

    A configured ``http://`` base URL would otherwise put the API key on the
    wire for any network observer; loopback development stays supported.
    """
    if parts.scheme == "https" or not headers:
        return
    if not any(name.lower() == "authorization" for name in headers):
        return
    hostname = parts.hostname or ""
    if _is_loopback_host(hostname):
        return
    raise ForesightError(
        f"refusing to send credentials over cleartext HTTP to {hostname or parts.netloc}; "
        "use https:// or a loopback address"
    )


def post_json(
    url: str,
    payload: Any,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, bytes]:
    """POST a JSON body; return ``(status, raw_body)``.

    Raises ``ForesightHTTPError`` on status >= 400, and ``ForesightError`` on a
    redirect status, transport failure, invalid or non-HTTP URL, or cleartext
    credential transport. Callers that must never break the host agent should
    wrap in ``contextlib.suppress(Exception)`` or use a client helper.
    """
    parts = _split_base_url(url)
    port = parts.port
    _require_secure_transport(parts, headers)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    try:
        connection = connection_type(parts.hostname or "", port, timeout=timeout)
    except Exception as exc:
        raise ForesightError(f"cannot connect to {parts.hostname or url}: {exc}") from exc
    try:
        body = json.dumps(payload).encode("utf-8")
        connection.request(
            "POST",
            target,
            body=body,
            headers=headers or {"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        status, reason = response.status, response.reason
        raw = response.read()
    except ForesightError:
        raise
    except Exception as exc:
        raise ForesightError(f"request to {url} failed: {exc}") from exc
    finally:
        connection.close()
    if http.HTTPStatus.MULTIPLE_CHOICES <= status < http.HTTPStatus.BAD_REQUEST:
        # http.client never follows a redirect, so a 3xx means the endpoint
        # moved. Reporting it as success would hand the caller an empty body
        # from the redirect target it never fetched.
        raise ForesightError(f"refusing redirect {status} from {url}: the endpoint moved")
    if status >= http.HTTPStatus.BAD_REQUEST:
        raise ForesightHTTPError(status, reason or "")
    return status, raw


def get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, bytes]:
    """GET ``url``; return ``(status, raw_body)`` with the same error contract as ``post_json``."""
    parts = _split_base_url(url)
    _require_secure_transport(parts, headers)
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    try:
        connection = connection_type(parts.hostname or "", parts.port, timeout=timeout)
    except Exception as exc:
        raise ForesightError(f"cannot connect to {parts.hostname or url}: {exc}") from exc
    try:
        connection.request("GET", target, headers=headers or {})
        response = connection.getresponse()
        status, reason = response.status, response.reason
        raw = response.read()
    except ForesightError:
        raise
    except Exception as exc:
        raise ForesightError(f"request to {url} failed: {exc}") from exc
    finally:
        connection.close()
    if http.HTTPStatus.MULTIPLE_CHOICES <= status < http.HTTPStatus.BAD_REQUEST:
        raise ForesightError(f"refusing redirect {status} from {url}: the endpoint moved")
    if status >= http.HTTPStatus.BAD_REQUEST:
        raise ForesightHTTPError(status, reason or "")
    return status, raw


def parse_json(raw: str | bytes) -> Any:
    """Parse JSON, returning ``None`` on any failure (hook-friendly)."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except Exception:
        return None


def read_hook_input(stdin_text: str | None = None) -> dict[str, Any]:
    """Read a hook payload from stdin (or ``stdin_text``); ``{}`` on failure."""
    text_in = stdin_text or ""
    if stdin_text is None:
        with suppress(Exception):
            # A stream without isatty (a test double, a pipe wrapper) is not a
            # terminal: read it. Only a real terminal blocks, so only skip there.
            if not getattr(sys.stdin, "isatty", lambda: False)():
                text_in = sys.stdin.read()
    if not text_in.strip():
        return {}
    parsed = parse_json(text_in)
    return parsed if isinstance(parsed, dict) else {}


# -- MCP -----------------------------------------------------------------------


def _is_rpc_response(frame: dict[str, Any]) -> bool:
    """True for a JSON-RPC response frame (``result`` or ``error`` present)."""
    return "result" in frame or "error" in frame


def _is_rpc_notification(frame: dict[str, Any]) -> bool:
    """True for a JSON-RPC notification frame (``method`` and no ``id``)."""
    return "method" in frame and "id" not in frame


def _iter_sse_events(body: str) -> Iterator[str]:
    """Yield each SSE event's data payload, joined across that event's lines.

    SSE ends an event on a blank line and allows one event's payload to span
    several ``data:`` lines. A parser that decodes each line on its own loses a
    payload split that way, and one that requires the space in ``data: `` misses
    the equally legal ``data:{"result": 1}``. A single leading space is part of
    the framing, not the payload; ``:`` comment lines carry no data. Only a real
    newline ends a line: ``splitlines`` also splits on U+2028, which is legal
    inside a JSON string and would cut a payload in half.
    """
    data: list[str] = []
    for raw_line in body.split("\n"):
        line = raw_line.rstrip("\r")
        if not line:
            if data:
                yield "\n".join(data)
                data = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            value = line[len("data:") :]
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


def parse_sse_result(body: str) -> dict[str, Any] | None:
    """Extract the JSON-RPC response from a plain or SSE-framed body.

    MCP allows notifications (``notifications/message``,
    ``notifications/progress``) to arrive before the response on the same
    stream, so a notification frame is skipped instead of being mistaken for
    the result. A plain JSON body is returned as-is; a stream with no response
    frame falls back to its first non-notification frame so plain-data servers
    keep working.
    """
    if not body:
        return None
    parsed = parse_json(body)
    if isinstance(parsed, dict):
        return parsed
    fallback: dict[str, Any] | None = None
    for event in _iter_sse_events(body):
        candidate = parse_json(event)
        if not isinstance(candidate, dict):
            continue
        if _is_rpc_response(candidate):
            return candidate
        if fallback is None and not _is_rpc_notification(candidate):
            fallback = candidate
    return fallback


def mcp_result_text(result: Any) -> str | None:
    """Flatten an MCP ``tools/call`` result to text (content[].text joined)."""
    if result is None:
        return None
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            texts: list[str] = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text")
                    if isinstance(text, str):
                        texts.append(text)
            return "\n".join(texts)
        return json.dumps(result)
    return json.dumps(result)


# -- Secret scrubbing ----------------------------------------------------------

_SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"(?i)\baws_secret_access_key[\"']?\s*[:=]\s*"
        r"(?:[\"'][A-Za-z0-9/+=]{40}[\"']|[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=]))"
    ),
    re.compile(r"\bxox[baprs]-[0-9a-zA-Z-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9-_=]+\.eyJ[A-Za-z0-9-_=]+\.[A-Za-z0-9-_.+/=]+\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9_\-.]{20,}\b"),
    re.compile(r"\b(?:postgres|postgresql|mysql|mongodb|redis|amqp|mssql):\/\/[^\s:@]+:[^\s:@]+@[^\s\/]+"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:api_key|apikey|client_secret|auth_token)[\"']?\s*[:=]\s*"
        r"(?:\"(?:\\[\s\S]|[^\"\\]){4,}\"|'(?:\\[\s\S]|[^'\\]){4,}'|[A-Za-z0-9_\-./+=]{8,})"
    ),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:password|passwd|pwd|token|secret)[\"']?\s*[:=]\s*"
        r"(?:\"(?:\\[\s\S]|[^\"\\]){4,}\"|'(?:\\[\s\S]|[^'\\]){4,}'|[^\s\"',;]{4,})"
    ),
]
_PEM_BEGIN_RE = re.compile(r"-----BEGIN ((?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")
_PEM_END_RE = re.compile(r"-----END ((?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")


def _matching_pem_end(text: str, start: int, pem_type: str) -> re.Match[str] | None:
    for end in _PEM_END_RE.finditer(text, start):
        if end.group(1) == pem_type:
            return end
    return None


def _scrub_pem_blocks(text: str) -> str:
    """Redact every PEM private-key block with a linear scan (no length bound)."""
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
        # No matching END marker: redact from the BEGIN marker to the end of the
        # text so truncated key material (even an empty/short body) never leaks.
        return "".join(pieces)


def scrub_secrets(text: str) -> str:
    """Scrub credentials, tokens, and private keys from text before it leaves the host."""
    out = _scrub_pem_blocks(text)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[REDACTED-SECRET]", out)
    return out


def scrub_messages(messages: Any) -> list[Any]:
    """Return message copies with every text part scrubbed before transport."""
    if not isinstance(messages, list):
        return []
    cleaned: list[Any] = []
    for message in messages:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        content = message.get("content")
        if isinstance(content, str):
            cleaned.append({**message, "content": scrub_secrets(content)})
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict):
                    scrubbed = {
                        key: scrub_secrets(value) if isinstance(value, str) else value for key, value in part.items()
                    }
                    parts.append(scrubbed)
                else:
                    parts.append(part)
            cleaned.append({**message, "content": parts})
        else:
            cleaned.append(message)
    return cleaned


# -- Payload helpers -----------------------------------------------------------


def first_text(payload: Mapping[str, Any], *names: str) -> str:
    """First non-blank string value among ``names`` in ``payload``."""
    for name in names:
        value = payload.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def prompt_text(payload: Mapping[str, Any]) -> str:
    """User prompt across agent dialects (Claude/Codex ``prompt``, Gemini ``prompt``, Antigravity ``lastUserInput``)."""
    return first_text(payload, "prompt", "lastUserInput", "last_user_input", "user_input", "message", "text")


def session_id(payload: Mapping[str, Any], default: str = "foresight-session") -> str:
    """Session identifier across agent dialects."""
    return first_text(payload, "session_id", "sessionId", "conversationId", "conversation_id") or default


def transcript_path(payload: Mapping[str, Any]) -> str:
    """Transcript path across agent dialects."""
    return first_text(payload, "transcript_path", "transcriptPath")


def message_text(message: Any) -> str:
    """Extract plain text from one message (string, dict, or list of content parts)."""
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        return "\n".join(part for part in (message_text(item) for item in message) if part)
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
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
    return next(
        (value for key in ("text", "content") if isinstance((value := message.get(key)), str)),
        "",
    )


def transcript_tail(
    payload: Mapping[str, Any],
    n_lines: int = 60,
    *,
    scrub: bool = True,
) -> list[str]:
    """Last user/model text entries from a host transcript JSONL (format-tolerant)."""
    path = transcript_path(payload)
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return []
    out: list[str] = []
    for line in lines[-n_lines:]:
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            obj = None
        if not isinstance(obj, dict):
            continue
        text = ""
        for key in ("text", "content", "prompt", "parts", "message"):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                break
            if value is not None:
                candidate = message_text(value) if isinstance(value, (dict, list)) else ""
                if candidate.strip():
                    text = candidate.strip()
                    break
        if text and "FORESIGHT CONTINUITY" not in text:
            out.append(scrub_secrets(text) if scrub else text)
    return out


# -- Local ephemeral cache -----------------------------------------------------


def cache_dir(env: Mapping[str, str] | None = None) -> str:
    """Default local hook cache directory (XDG-aware)."""
    environ = os.environ if env is None else env
    return os.path.join(environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "foresight")


def cache_scope(credentials: Credentials | None = None) -> str:
    """Scope tag (endpoint + lane) identifying which server/identity owns a capture."""
    creds = credentials or resolve_credentials()
    try:
        base = creds.rest_url.rstrip("/")
    except ForesightError:
        base = creds.base_url.rstrip("/")
    lane = creds.user_id or creds.lane
    return f"{base}|{lane}"


try:
    import fcntl as _fcntl
except ImportError:  # Windows: advisory flock is unavailable
    _fcntl = None


class _CacheLock:
    """Exclusive advisory lock held for the duration of a cache read/modify/write."""

    def __init__(self, cache_path: str) -> None:
        self._lock_path = f"{cache_path}.lock"
        self._handle: Any = None

    def __enter__(self) -> _CacheLock:
        parent = os.path.dirname(self._lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._handle = open(self._lock_path, "a+", encoding="utf-8")
        if _fcntl is not None:
            with suppress(Exception):
                _fcntl.flock(self._handle.fileno(), _fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._handle is None:
            return
        if _fcntl is not None:
            with suppress(Exception):
                _fcntl.flock(self._handle.fileno(), _fcntl.LOCK_UN)
        with suppress(Exception):
            self._handle.close()


def cache_append(
    entry: dict[str, Any],
    *,
    path: str | None = None,
    ttl_hours: float = DEFAULT_CACHE_TTL_HOURS,
    max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
    scope: str | None = None,
) -> None:
    """Append an entry to the local ephemeral cache (JSONL), pruning TTL/size."""
    if "_scope" not in entry:
        entry = {**entry, "_scope": scope if scope is not None else cache_scope()}
    cache_path = path or os.path.join(cache_dir(), "hook-cache.jsonl")
    with _CacheLock(cache_path):
        _cache_append_locked(entry, cache_path, ttl_hours=ttl_hours, max_bytes=max_bytes)


def _cache_append_locked(
    entry: dict[str, Any],
    cache_path: str,
    *,
    ttl_hours: float = DEFAULT_CACHE_TTL_HOURS,
    max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
) -> None:
    parent = os.path.dirname(cache_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    now = time.time()
    entries: list[dict[str, Any]] = []
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line:
                        continue
                    cached = parse_json(line)
                    if isinstance(cached, dict) and now - float(cached.get("ts") or 0) < ttl_hours * 3600:
                        entries.append(cached)
        except Exception:
            entries = []
    entries.append(entry)
    with open(cache_path, "w", encoding="utf-8") as handle:
        for cached in entries:
            handle.write(json.dumps(cached, ensure_ascii=False) + "\n")
    with suppress(OSError):
        # Captured prompts/transcripts are sensitive: keep the cache owner-only.
        os.chmod(cache_path, 0o600)
    try:
        if os.path.getsize(cache_path) > max_bytes:
            with open(cache_path, encoding="utf-8") as handle:
                lines = handle.readlines()
            keep_from = len(lines)
            size = 0
            for line in reversed(lines):
                size += len(line)
                if size > max_bytes:
                    break
                keep_from -= 1
            with open(cache_path, "w", encoding="utf-8") as handle:
                handle.writelines(lines[keep_from:])
            with suppress(OSError):
                os.chmod(cache_path, 0o600)
    except OSError:
        pass


def cache_recent(
    n: int = 8,
    *,
    path: str | None = None,
    ttl_hours: float = DEFAULT_CACHE_TTL_HOURS,
) -> list[dict[str, Any]]:
    """Return the last ``n`` unexpired cache entries (newest last)."""
    cache_path = path or os.path.join(cache_dir(), "hook-cache.jsonl")
    if not os.path.exists(cache_path):
        return []
    try:
        with open(cache_path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except Exception:
        return []
    now = time.time()
    out: list[dict[str, Any]] = []
    for line in lines[-n:]:
        cached = parse_json(line)
        if isinstance(cached, dict) and now - float(cached.get("ts") or 0) < ttl_hours * 3600:
            out.append(cached)
    return out


def cache_pop(
    *,
    path: str | None = None,
    ttl_hours: float = DEFAULT_CACHE_TTL_HOURS,
) -> list[dict[str, Any]]:
    """Read the full cache (all unexpired entries) and clear the file."""
    cache_path = path or os.path.join(cache_dir(), "hook-cache.jsonl")
    with _CacheLock(cache_path):
        entries = cache_recent(sys.maxsize, path=cache_path, ttl_hours=ttl_hours)
        with suppress(OSError):
            if os.path.exists(cache_path):
                os.remove(cache_path)
        return entries


# -- Benefit markers & gating --------------------------------------------------


def format_recall_marker(memories: int, blocks: int = 0, latency_ms: float | None = None) -> str:
    """One-line benefit marker: ``[FORESIGHT] recall · <n> memories · <m> blocks · <ms>ms``."""
    parts = [f"{memories} memories", f"{blocks} blocks"]
    line = f"[FORESIGHT] recall · {' · '.join(parts)}"
    if latency_ms is not None:
        line += f" · {latency_ms:.0f}ms"
    return line


def format_capture_marker(items: int, kinds: str = "") -> str:
    """One-line capture confirmation: counts and kinds only, never content."""
    suffix = f" · {kinds}" if kinds else ""
    return f"[FORESIGHT] captured · {items} items{suffix}"


def format_gated_marker(threshold: float) -> str:
    """One-line gated-recall notice (FOR-1)."""
    return f"[FORESIGHT] recall gated · score <{threshold:g} · directives only"


def gating_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether gated recall is enabled via ``FORESIGHT_GATED_RECALL``."""
    environ = os.environ if env is None else env
    return (environ.get("FORESIGHT_GATED_RECALL") or "false").strip().lower() in ("1", "true", "yes", "on")


def saved_gating_threshold() -> float | None:
    """Read ``gating_threshold`` from the persisted RRF config, if usable."""
    path = os.path.join(os.path.expanduser("~"), ".foresight", "rrf_config.json")
    try:
        with open(path, encoding="utf-8") as handle:
            value = float(json.load(handle).get("gating_threshold"))
    except Exception:
        return None
    return value if value > 0 else None


def gating_threshold(env: Mapping[str, str] | None = None) -> float:
    """Threshold source order: explicit env override, persisted RRF config, default."""
    environ = os.environ if env is None else env
    raw = environ.get("FORESIGHT_GATED_RECALL_THRESHOLD") or environ.get("FORESIGHT_RECALL_THRESHOLD")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return saved_gating_threshold() or DEFAULT_GATING_THRESHOLD


def should_gate(top_score: float, *, enabled: bool, threshold: float) -> bool:
    """True when gated recall suppresses a low-confidence injection."""
    return enabled and top_score < threshold


def recall_scores(data: Mapping[str, Any]) -> tuple[str, float]:
    """Return ``(formatted, top_score)`` from an inject response (fail-safe on malformed data)."""
    formatted = data.get("formatted", "")
    try:
        top_score = float(data.get("top_score") or 0.0)
    except (TypeError, ValueError):
        top_score = 0.0
    if not top_score and data.get("memories"):
        first = data["memories"][0]
        if isinstance(first, dict):
            try:
                top_score = float(first.get("combined_score") or 0.0)
            except (TypeError, ValueError):
                top_score = 0.0
    return formatted if isinstance(formatted, str) else "", top_score


def count_blocks(data: Mapping[str, Any]) -> int:
    """Count context-block entries present in an inject details response."""
    blocks = data.get("context_blocks")
    if isinstance(blocks, dict):
        return sum(len(v) for v in blocks.values() if isinstance(v, list))
    if isinstance(blocks, list):
        return len(blocks)
    return 0


def format_recall_block(formatted: str, directives: tuple[str, ...] = ()) -> str:
    """Wrap a recall payload in the standard continuity-context block."""
    lines = [RECALL_BLOCK_START, formatted]
    if directives:
        lines.append("")
        lines.extend(directives)
    lines.append(RECALL_BLOCK_END)
    return "\n".join(lines)


def dedupe_key(query: str) -> str:
    """Hash used to dedupe per-turn injections on prompt content."""
    return hashlib.sha256(query.encode("utf-8", "replace")).hexdigest()


# -- Client --------------------------------------------------------------------


@dataclass
class ForesightClient:
    """Fail-safe REST + MCP client for agent plugins.

    ``post`` raises ``ForesightError``/``ForesightHTTPError``; every other
    helper swallows transport/HTTP failures and returns ``None`` so a hook can
    never break the host agent session. Use ``from_env`` for the standard
    env -> credentials.env resolution.
    """

    credentials: Credentials = field(default_factory=resolve_credentials)
    timeout: float = DEFAULT_TIMEOUT

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, creds_path: str | None = None) -> ForesightClient:
        return cls(credentials=resolve_credentials(env, creds_path))

    @property
    def base_url(self) -> str:
        return self.credentials.base_url.rstrip("/")

    def post(self, path: str, payload: Any, timeout: float | None = None) -> tuple[int, Any]:
        """POST ``path`` (e.g. ``/ui/api/inject``); return ``(status, parsed_json)``."""
        status, raw = post_json(
            rest_path(self.credentials.base_url, path),
            payload,
            headers=auth_headers(self.credentials),
            timeout=timeout or self.timeout,
        )
        return status, parse_json(raw)

    def get(self, path: str, timeout: float | None = None) -> tuple[int, Any]:
        """GET ``path`` (e.g. ``/health``); return ``(status, parsed_json)``."""
        status, raw = get_json(
            rest_path(self.credentials.base_url, path),
            headers=auth_headers(self.credentials),
            timeout=timeout or self.timeout,
        )
        return status, parse_json(raw)

    def health(self, timeout: float = 5.0) -> dict[str, Any]:
        """Server liveness snapshot; never raises (``{"ok": False, ...}`` when unreachable)."""
        try:
            status, data = self.get("/health", timeout=timeout)
        except ForesightError as exc:
            return {"ok": False, "error": str(exc)}
        if not isinstance(data, dict):
            return {"ok": status == http.HTTPStatus.OK, "status": "reachable", "http_status": status}
        return {"ok": True, **data}

    def inject_context(self, text: str, timeout: float | None = None) -> str | None:
        """Single-roundtrip context injection; returns the formatted block.

        Falls back to the MCP ``inject_context`` tool when the REST endpoint is
        unavailable, so plugins keep recall on a server that only exposes MCP.
        """
        try:
            _, data = self.post("/ui/api/inject", {"text": text}, timeout=timeout)
        except ForesightError:
            arguments: dict[str, Any] = {"conversation_text": text}
            lane = self.credentials.user_id or self.credentials.lane
            if lane:
                # The server resolves the lane from this argument first and from
                # the API key second, so an invented placeholder would read a
                # lane the key cannot see. Omitting it lets the key's own lane
                # apply.
                arguments["user_id"] = lane
            return self.call_tool("inject_context", arguments, timeout=timeout)
        if isinstance(data, dict):
            formatted = data.get("formatted")
            return formatted.strip() if isinstance(formatted, str) and formatted.strip() else None
        return None

    def recall(
        self,
        text: str,
        *,
        max_memories: int = 6,
        timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Structured recall: ``{formatted, top_score, memories, blocks, static_and_safety, gated, latency_ms}``.

        Returns ``None`` when the server is unreachable or returns no formatted
        content. Never raises. Use this when a caller needs counts/scores for
        benefit markers or gated-recall decisions; ``inject_context`` stays the
        minimal text-only helper.
        """
        started = time.perf_counter()
        payload: dict[str, Any] = {"text": text, "max_memories": max_memories}
        try:
            _, data = self.post("/ui/api/inject", payload, timeout=timeout)
        except ForesightError:
            arguments: dict[str, Any] = {"conversation_text": text, "max_memories": max_memories}
            lane = self.credentials.user_id or self.credentials.lane
            if lane:
                arguments["user_id"] = lane
            fallback = self.call_tool("inject_context", arguments, timeout=timeout)
            if not fallback or not fallback.strip():
                return None
            return {
                "formatted": fallback.strip(),
                "top_score": 0.0,
                "memories": [],
                "blocks": 0,
                "static_and_safety": "",
                "gated": False,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        if not isinstance(data, dict):
            return None
        formatted, top_score = recall_scores(data)
        if not formatted.strip():
            return None
        memories = data.get("memories")
        return {
            "formatted": formatted.strip(),
            "top_score": top_score,
            "memories": memories if isinstance(memories, list) else [],
            "blocks": count_blocks(data),
            "static_and_safety": str(data.get("static_and_safety") or "").strip(),
            "gated": False,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    def _post_ok(self, path: str, payload: Any, timeout: float) -> bool:
        """POST and report delivery; ``False`` on any failure, never raises."""
        try:
            status, _ = self.post(path, payload, timeout=timeout)
        except ForesightError:
            return False
        return http.HTTPStatus.OK <= status < http.HTTPStatus.MULTIPLE_CHOICES

    def capture_text(self, text: str, session_id: str, messages: list[Any] | None = None) -> bool:
        """In-flight capture via ``/ui/api/capture``; ``True`` when delivered."""
        payload: dict[str, Any] = {"text": text, "session_id": session_id}
        if messages:
            payload["messages"] = messages
        return self._post_ok("/ui/api/capture", payload, 5.0)

    def capture_transcript(self, session_id: str, messages: list[Any]) -> bool:
        """Distillation transcript via ``/session/transcript``; ``True`` when delivered."""
        return self._post_ok("/session/transcript", {"session_id": session_id, "messages": messages}, 12.0)

    def post_telemetry(self, payload: dict[str, Any], timeout: float = 2.0) -> bool:
        """Telemetry via ``/ui/api/telemetry/gating``; ``True`` when delivered."""
        return self._post_ok("/ui/api/telemetry/gating", payload, timeout)

    def track_event(
        self,
        event: str,
        *,
        plugin: str = "unknown",
        surface: str = "unknown",
        latency_ms: float | None = None,
        fields: dict[str, Any] | None = None,
    ) -> bool:
        """Record a plugin benefit/health event via ``/ui/api/telemetry/event`` (FOR-70).

        Fail-safe like the rest of the SDK: an unreachable or erroring server is
        reported as ``False`` and never interrupts the hook that emitted the event.

        ``fields`` must contain only small scalar values (counts, scores,
        booleans) — never memory content, titles, or bodies. See
        ``plugins/telemetry/README.md`` for the event catalog and privacy rules.
        """
        payload: dict[str, Any] = {"event": event, "plugin": plugin, "surface": surface}
        if latency_ms is not None:
            payload["latency_ms"] = latency_ms
        if fields:
            payload["fields"] = fields
        return self._post_ok("/ui/api/telemetry/event", payload, 2.0)

    def flush_cache(self, *, path: str | None = None) -> int:
        """Drain the local ephemeral hook cache into Foresight; return items delivered.

        Cache mode keeps captures local by default (``FORESIGHT_HOOK_MODE=cache``).
        Calling this flushes the JSONL cache to ``/ui/api/capture`` and
        ``/session/transcript`` so sessions started offline still land in the
        brain once the server returns. Fail-safe: undelivered entries stay in
        the cache and the return value counts only what the server accepted.
        Entries are claimed atomically under the cache lock before delivery so
        two concurrent flushes never upload the same capture twice.
        """
        cache_path = path or os.path.join(cache_dir(), "hook-cache.jsonl")
        scope = cache_scope(self.credentials)
        self._recover_journal(cache_path, scope)
        if not os.path.exists(cache_path):
            return 0
        claimed = self._claim_scope_entries(cache_path)
        if not claimed:
            return 0
        delivered = 0
        undelivered: list[dict[str, Any]] = []
        for entry in claimed:
            if self._deliver_cached_entry(entry):
                delivered += 1
            else:
                undelivered.append(entry)
        if undelivered:
            self._restore_entries(cache_path, undelivered, scope)
        else:
            with suppress(OSError):
                os.remove(self._journal_path(cache_path, scope))
        return delivered

    @staticmethod
    def _journal_path(cache_path: str, scope: str) -> str:
        # One journal per endpoint|lane scope, so a concurrent flusher for a
        # different scope never removes another scope's recovery journal.
        digest = hashlib.sha256(scope.encode("utf-8", "replace")).hexdigest()[:16]
        return f"{cache_path}.inflight.{digest}"

    @classmethod
    def _recover_journal(cls, cache_path: str, scope: str) -> None:
        """Merge any leftover in-flight journal for this scope back into the cache."""
        journal = cls._journal_path(cache_path, scope)
        if not os.path.exists(journal):
            return
        with _CacheLock(cache_path):
            pending = cache_recent(sys.maxsize, path=journal)
            if pending:
                current = cache_recent(sys.maxsize, path=cache_path)
                cls._write_entries(cache_path, pending + current)
            with suppress(OSError):
                os.remove(journal)

    def _claim_scope_entries(self, cache_path: str) -> list[dict[str, Any]]:
        """Remove and return entries matching this client's scope, atomically.

        Claimed entries are written to a durable in-flight journal before they
        are removed from the cache, so an interrupted flush can be recovered.
        """
        my_scope = cache_scope(self.credentials)
        with _CacheLock(cache_path):
            all_entries = cache_recent(sys.maxsize, path=cache_path)
            claimed = [e for e in all_entries if e.get("_scope") == my_scope]
            if not claimed:
                return []
            self._write_entries(self._journal_path(cache_path, my_scope), claimed)
            self._write_entries(cache_path, [e for e in all_entries if e.get("_scope") != my_scope])
            return claimed

    def _restore_entries(self, cache_path: str, entries: list[dict[str, Any]], scope: str) -> None:
        """Restore undelivered entries to the front of the cache and clear the journal."""
        with _CacheLock(cache_path):
            current = cache_recent(sys.maxsize, path=cache_path)
            existing = {json.dumps(e, sort_keys=True, ensure_ascii=False) for e in current}
            restored = []
            for entry in entries:
                key = json.dumps(entry, sort_keys=True, ensure_ascii=False)
                if key not in existing:
                    restored.append(entry)
                    existing.add(key)
            self._write_entries(cache_path, restored + current)
            with suppress(OSError):
                os.remove(self._journal_path(cache_path, scope))

    @staticmethod
    def _write_entries(cache_path: str, entries: list[dict[str, Any]]) -> None:
        if not entries:
            with suppress(OSError):
                os.remove(cache_path)
            return
        parent = os.path.dirname(cache_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        with suppress(OSError):
            os.chmod(cache_path, 0o600)

    def _deliver_cached_entry(self, entry: dict[str, Any]) -> bool:
        """Deliver one cached capture; True when the server accepted it."""
        session = str(entry.get("session_id") or "foresight-session")
        text = str(entry.get("text") or "").strip()
        kind = str(entry.get("kind") or "")
        if not text:
            return False
        if kind in ("precompact", "stop", "session-end", "postcompact"):
            return self.capture_transcript(
                session,
                [{"role": "assistant", "content": text[:12000]}],
            )
        return self.capture_text(text[:12000], session)

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float | None = None) -> str | None:
        """MCP ``tools/call`` against ``<base>/mcp``; returns joined text or None."""
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        # AuthMiddleware.on_call_tool reads the key from the message metadata and
        # never from the Bearer header, so an unauthenticated call is rejected.
        if self.credentials.api_key:
            meta["api_key"] = self.credentials.api_key
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": name,
                # Every MCP tool takes one pydantic model named ``params``.
                "arguments": {"params": arguments},
                "_meta": meta,
            },
        }
        try:
            status, raw = post_json(
                self.credentials.mcp_url,
                payload,
                headers=auth_headers(
                    self.credentials,
                    {
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
                        "Mcp-Method": "tools/call",
                        "Mcp-Name": name,
                    },
                ),
                timeout=timeout or self.timeout,
            )
        except ForesightError:
            return None
        if status != http.HTTPStatus.OK:
            return None
        response = parse_sse_result(raw.decode("utf-8", errors="replace"))
        if not response or response.get("error"):
            return None
        result = response.get("result")
        if isinstance(result, dict) and result.get("isError"):
            return None
        return mcp_result_text(result)
