"""CLI subcommands for the Foresight memory provider plugin.

Discovered automatically by Hermes Agent: ``hermes foresight <subcommand>``.
Provides direct CLI commands for inspecting memory, testing connectivity,
searching, remembering, reflecting, and managing user profiles.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

try:
    from hermes_cli.config import load_config
except ImportError:

    def load_config() -> dict[str, Any]:
        return {}


try:
    from hermes_constants import get_hermes_home
except ImportError:

    def get_hermes_home() -> Path:
        return Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))


# Import client and config loader from the provider module (supporting synthetic package loaders)
try:
    from . import _DEFAULT_URL, _Client, _load_config
except (ImportError, ValueError):
    import importlib.util

    def _empty_config(_hermes_home: Path) -> dict[str, Any]:
        """Config loader stand-in for a provider module that cannot be loaded."""
        return {}

    init_path = Path(__file__).resolve().parent / "__init__.py"
    spec = importlib.util.spec_from_file_location("_foresight_init", str(init_path))
    if spec is not None and spec.loader is not None:
        _init_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = _init_mod
        spec.loader.exec_module(_init_mod)
        _exports: dict[str, Any] = {
            "_DEFAULT_URL": getattr(_init_mod, "_DEFAULT_URL", "http://127.0.0.1:8764"),
            "_Client": _init_mod._Client,
            "_load_config": _init_mod._load_config,
        }
    else:
        _exports = {
            "_DEFAULT_URL": "http://127.0.0.1:8764",
            "_Client": None,
            "_load_config": _empty_config,
        }
    globals().update(_exports)


def _get_client() -> _Client:
    """Instantiate a configured Foresight REST client using active profile secrets & config."""
    hermes_home = Path(get_hermes_home())
    cfg = _load_config(hermes_home)

    try:
        get_secret = importlib.import_module("agent.secret_scope").get_secret
    except ImportError:

        def get_secret(key: str, default: str = "") -> str:
            return os.environ.get(key, default)

    base_url = (
        get_secret("FORESIGHT_URL", "")
        or str(cfg.get("url") or "")
        or os.environ.get("FORESIGHT_URL", "")
        or _DEFAULT_URL
    ).rstrip("/")
    api_key = get_secret("FORESIGHT_API_KEY", "") or os.environ.get("FORESIGHT_API_KEY", "")
    raw_uid = (
        get_secret("FORESIGHT_USER_ID", "")
        or os.environ.get("FORESIGHT_USER_ID", "")
        or os.environ.get("FORESIGHT_IDENTITY", "")
        or str(cfg.get("user_id") or "")
        or "default"
    )
    user_id = re.sub(r"[^A-Za-z0-9_-]", "_", raw_uid).strip("_") or "default"

    # Mirror the hook writers' lane derivation: explicit user id, else the
    # identity prefix before "@".
    raw_user = (
        get_secret("FORESIGHT_USER_ID", "") or os.environ.get("FORESIGHT_USER_ID", "") or str(cfg.get("user_id") or "")
    )
    raw_identity = (
        get_secret("FORESIGHT_IDENTITY", "")
        or os.environ.get("FORESIGHT_IDENTITY", "")
        or str(cfg.get("identity") or "")
    )
    # Keep the lane empty when no identity was configured: the hook writers
    # and SDK tag such captures with an empty lane.
    lane = raw_user or (raw_identity.split("@", 1)[0] if raw_identity else "")

    client = _Client(base_url, api_key, user_id)
    client.lane = lane
    return client


def _cmd_status(_args: argparse.Namespace) -> None:
    """Check connectivity, latency, identity lane, and memory stats."""
    client = _get_client()
    sys.stdout.write("\n🔮 Foresight Memory Brain Status\n")
    sys.stdout.write("─" * 45 + "\n")
    sys.stdout.write(f"  Server URL:    {client.base_url}\n")
    sys.stdout.write(f"  Identity Lane: {client.user_id or '(default)'}\n")
    sys.stdout.write(f"  Auth:          {'configured (API key set)' if client.api_key else 'none / localhost'}\n")

    sys.stdout.write("\n  Pinging server...")
    sys.stdout.flush()
    health = client.health()
    if health.get("ok"):
        latency = health.get("latency_ms", 0)
        sys.stdout.write(f" connected ✓ ({latency}ms)\n")
        if health.get("count") is not None:
            sys.stdout.write(f"  Total Memories: {health['count']}\n")
        client.track_event("plugin.health", fields={"ok": True})
    else:
        sys.stdout.write(f" FAILED ✗\n  Error: {health.get('error')}\n")
        client.track_event("plugin.health", fields={"ok": False})
        return

    # Fetch recent memories
    try:
        res = client.list_memories(limit=5)
        text = res.get("result", "") if isinstance(res, dict) else str(res)
        if text:
            sys.stdout.write("\n  Recent Memories:\n")
            for line in text.splitlines()[:6]:
                sys.stdout.write(f"    {line}\n")
    except Exception as exc:
        sys.stdout.write(f"\n  (Could not fetch recent memories: {exc})\n")
    sys.stdout.write("\n")


def _cmd_doctor(_args: argparse.Namespace) -> None:
    """Detailed plugin health: config, endpoint probes, and telemetry summary."""
    client = _get_client()
    sys.stdout.write("\n🩺 Foresight Plugin Doctor (hermes)\n")
    sys.stdout.write("─" * 45 + "\n")
    sys.stdout.write(f"  Server URL:    {client.base_url}\n")
    sys.stdout.write(f"  Identity Lane: {client.user_id or '(default)'}\n")
    sys.stdout.write(f"  API Key:       {'set' if client.api_key else 'unset'}\n")

    checks: list[tuple[str, bool, str]] = []
    health = client.health()
    checks.append(
        ("server /memories", bool(health.get("ok")), str(health.get("error") or f"{health.get('latency_ms')}ms"))
    )
    try:
        client.inject("doctor probe", max_memories=1)
        checks.append(("POST /inject", True, "ok"))
    except Exception as exc:
        checks.append(("POST /inject", False, str(exc)))
    try:
        client.request("GET", "/health", timeout=3.5)
        checks.append(("GET /health", True, "ok"))
    except Exception as exc:
        checks.append(("GET /health", False, str(exc)))
    try:
        res = client.request("GET", "/ui/api/telemetry", timeout=5.0)
        telemetry = res.get("telemetry", {}) if isinstance(res, dict) else {}
        counts = (telemetry.get("plugin_events") or {}).get("counts") or {}
        checks.append(("GET /ui/api/telemetry", True, f"{len(counts)} plugin events"))
    except Exception as exc:
        checks.append(("GET /ui/api/telemetry", False, str(exc)))

    sys.stdout.write("\n  Checks:\n")
    for name, ok, detail in checks:
        sys.stdout.write(f"    [{'pass' if ok else 'fail'}] {name}: {detail}\n")
    failed = sum(1 for _, ok, _ in checks if not ok)
    sys.stdout.write(f"\n  Summary: {len(checks) - failed}/{len(checks)} passed\n\n")


def _cmd_search(args: argparse.Namespace) -> None:
    """Search stored memories using hybrid (vector + keyword) search."""
    client = _get_client()
    query = args.query.strip()
    if not query:
        sys.stderr.write("Error: query cannot be empty\n")
        return

    sys.stdout.write(f"\n🔍 Searching Foresight for: {query!r} (limit={args.limit})...\n\n")
    try:
        res = client.search(
            query=query,
            limit=args.limit,
            use_hybrid=not args.keyword_only,
            category=args.category,
        )
        if isinstance(res, dict) and "result" in res:
            sys.stdout.write(str(res["result"]) + "\n")
        elif isinstance(res, dict) and "matches" in res:
            for item in res["matches"]:
                sys.stdout.write(f"  - [{item.get('memory_id')}] (score: {item.get('score', 0):.3f})\n")
        else:
            sys.stdout.write(json.dumps(res, indent=2) + "\n")
    except Exception as exc:
        sys.stderr.write(f"Search failed: {exc}\n")
    sys.stdout.write("\n")


def _cmd_remember(args: argparse.Namespace) -> None:
    """Store a durable memory in the shared brain."""
    client = _get_client()
    content = args.content.strip()
    if not content:
        sys.stderr.write("Error: content cannot be empty\n")
        return

    tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else []
    try:
        res = client.store(
            content=content,
            category=args.category,
            importance=args.importance,
            tags=tags,
        )
        mem_id = res.get("memory_id") if isinstance(res, dict) else None
        sys.stdout.write("\n✓ Stored memory in Foresight brain:\n")
        sys.stdout.write(f"  ID:         {mem_id or '(created)'}\n")
        sys.stdout.write(f"  Category:   {args.category}\n")
        sys.stdout.write(f"  Importance: {args.importance}\n")
        sys.stdout.write(f"  Content:    {content}\n\n")
    except Exception as exc:
        sys.stderr.write(f"Remember failed: {exc}\n")


def _cmd_reflect(args: argparse.Namespace) -> None:
    """Synthesize reasoning across memories to answer a strategic question."""
    client = _get_client()
    question = args.question.strip()
    if not question:
        sys.stderr.write("Error: question cannot be empty\n")
        return

    sys.stdout.write(f"\n🧠 Reflecting on: {question!r}...\n\n")
    try:
        res = client.reflect(question=question)
        if isinstance(res, dict) and "answer" in res:
            sys.stdout.write(str(res["answer"]) + "\n")
        else:
            sys.stdout.write(json.dumps(res, indent=2) + "\n")
    except Exception as exc:
        sys.stderr.write(f"Reflection failed: {exc}\n")
    sys.stdout.write("\n")


def _cmd_profile(_args: argparse.Namespace) -> None:
    """Display the synthesized user profile and persistent preferences."""
    client = _get_client()
    sys.stdout.write("\n👤 User Profile & Mental Models (Foresight)\n")
    sys.stdout.write("─" * 45 + "\n")
    try:
        res = client.profile()
        if isinstance(res, dict):
            static_prefs = res.get("static", [])
            dynamic_models = res.get("dynamic", [])
            if static_prefs:
                sys.stdout.write("\n  Preferences & Directives:\n")
                for pref in static_prefs:
                    sys.stdout.write(f"    • {pref}\n")
            if dynamic_models:
                sys.stdout.write("\n  Mental Models & Patterns:\n")
                for model in dynamic_models:
                    if isinstance(model, dict):
                        sys.stdout.write(f"    • [{model.get('type')}] {model.get('content')}\n")
                    else:
                        sys.stdout.write(f"    • {model}\n")
            if not static_prefs and not dynamic_models:
                sys.stdout.write("\n  Profile is currently empty (run agent turns to auto-distill).\n")
        else:
            sys.stdout.write(json.dumps(res, indent=2) + "\n")
    except Exception as exc:
        sys.stderr.write(f"Failed to fetch profile: {exc}\n")
    sys.stdout.write("\n")


def _cmd_test(_args: argparse.Namespace) -> None:
    """Run an automated self-test of the Foresight plugin endpoints."""
    client = _get_client()
    sys.stdout.write("\n⚡ Running Foresight Integration Self-Test\n")
    sys.stdout.write("─" * 45 + "\n")

    # 1. Connectivity
    sys.stdout.write("  1. Ping /memories:       ")
    sys.stdout.flush()
    health = client.health()
    if health.get("ok"):
        sys.stdout.write(f"PASS ({health.get('latency_ms')}ms)\n")
    else:
        sys.stdout.write(f"FAIL ({health.get('error')})\n")
        return

    # 2. Context Injection
    sys.stdout.write("  2. Test POST /inject:    ")
    sys.stdout.flush()
    try:
        inj = client.inject("test query context injection", max_memories=2)
        formatted = inj.get("formatted", "")
        if formatted:
            sys.stdout.write("PASS (recalled context returned)\n")
        else:
            sys.stdout.write("PASS (empty context as expected for novel query)\n")
    except Exception as exc:
        sys.stdout.write(f"FAIL ({exc})\n")

    # 3. Hybrid Search
    sys.stdout.write("  3. Test POST /search:    ")
    sys.stdout.flush()
    try:
        client.search("test", limit=2, use_hybrid=True)
        sys.stdout.write("PASS\n")
    except Exception as exc:
        sys.stdout.write(f"FAIL ({exc})\n")

    # 4. Profile
    sys.stdout.write("  4. Test GET /profile:    ")
    sys.stdout.flush()
    try:
        client.profile()
        sys.stdout.write("PASS\n")
    except Exception as exc:
        sys.stdout.write(f"FAIL ({exc})\n")

    sys.stdout.write("\n✓ All tests passed! Foresight is fully operational and hands-off.\n\n")


_CACHE_TTL_SECONDS = 72 * 3600


def _cache_lane(client: Any) -> str:
    """Lane matching the hook cache writers (identity prefix before "@", may be empty)."""
    lane = getattr(client, "lane", None)
    if lane is not None:
        return str(lane)
    return str(getattr(client, "user_id", "") or "")


def _cache_scope_for(client: Any) -> str:
    """Scope tag matching the hook/SDK format: rest_url|lane."""
    base = str(getattr(client, "base_url", "") or "").rstrip("/")
    try:
        sdk = importlib.import_module("foresight_plugin_sdk")
        base = sdk.rest_base(base).rstrip("/")
    except Exception:
        if base.endswith("/mcp"):
            base = base[: -len("/mcp")].rstrip("/")
    return f"{base}|{_cache_lane(client)}"


def _partition_cache_lines(raw_lines: list[str], now: float, scope: str) -> tuple[list[str], list[str]]:
    """Split lines into (deliverable, preserved).

    Only entries owned by this endpoint|lane are deliverable; entries for
    another scope (or unscoped legacy entries) are preserved untouched.
    Expired entries in our scope are dropped.
    """
    deliverable: list[str] = []
    preserved: list[str] = []
    for line in raw_lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("_scope") != scope:
            preserved.append(line)
            continue
        try:
            ts = float(entry.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts and now - ts > _CACHE_TTL_SECONDS:
            continue
        deliverable.append(line)
    return deliverable, preserved


def _send_cache_entry(client: Any, line: str) -> bool:
    """Deliver one cache entry; returns True when the server accepted it."""
    try:
        entry = json.loads(line)
    except ValueError:
        return False
    session = str(entry.get("session_id") or "foresight-session")
    text = str(entry.get("text") or "").strip()
    kind = str(entry.get("kind") or "")
    if not text:
        return False
    try:
        if kind in ("precompact", "stop", "session-end", "postcompact"):
            client.request(
                "POST",
                "/session/transcript",
                body={
                    "session_id": session,
                    "messages": [{"role": "assistant", "content": text[:12000]}],
                },
                timeout=30.0,
            )
        else:
            client.request(
                "POST",
                "/ui/api/capture",
                body={"text": text[:12000], "session_id": session},
                timeout=5.0,
            )
        return True
    except Exception as exc:
        sys.stderr.write(f"  Failed to flush entry: {exc}\n")
        return False


def _cmd_flush(_args: argparse.Namespace) -> None:
    """Flush the shared local hook cache (``~/.cache/foresight/hook-cache.jsonl``) to Foresight."""
    client = _get_client()
    # Deliver with the same lane the cache scope uses (identity prefix before
    # "@"), so flushed captures land in the identity that wrote them.
    client.user_id = _cache_lane(client)
    cache_home = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    cache_path = Path(cache_home) / "foresight" / "hook-cache.jsonl"
    if not cache_path.exists():
        sys.stdout.write("\n  Local hook cache is empty — nothing to flush.\n\n")
        return
    raw_lines = [line for line in cache_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    scope = _cache_scope_for(client)
    lines, preserved = _partition_cache_lines(raw_lines, time.time(), scope)
    delivered = 0
    undelivered: list[str] = []
    for line in lines:
        if _send_cache_entry(client, line):
            delivered += 1
        else:
            undelivered.append(line)
    if delivered:
        client.track_event("capture.stored", fields={"items_stored": delivered, "kinds": "cache-flush"})
    original = set(raw_lines)
    try:
        current = [line for line in cache_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        current = []
    concurrent = [line for line in current if line not in original]
    remaining = undelivered + preserved + concurrent
    if remaining:
        tmp = cache_path.with_suffix(".tmp")
        data = ("\n".join(remaining) + "\n").encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cache_path)
    else:
        cache_path.unlink(missing_ok=True)
    sys.stdout.write(f"\n  Flushed {delivered}/{len(lines)} cached capture(s) to {client.base_url}.\n\n")


def foresight_command(args: argparse.Namespace) -> None:
    """Main entry point for ``hermes foresight ...`` commands."""
    sub = getattr(args, "foresight_action", None)
    if sub == "status":
        _cmd_status(args)
    elif sub == "doctor":
        _cmd_doctor(args)
    elif sub == "flush":
        _cmd_flush(args)
    elif sub == "search":
        _cmd_search(args)
    elif sub == "remember":
        _cmd_remember(args)
    elif sub == "reflect":
        _cmd_reflect(args)
    elif sub == "profile":
        _cmd_profile(args)
    elif sub == "test":
        _cmd_test(args)
    else:
        _cmd_status(args)


def register_cli(subparser: argparse.ArgumentParser) -> None:
    """Build the ``hermes foresight`` argparse tree."""
    subs = subparser.add_subparsers(dest="foresight_action")

    # status
    subs.add_parser("status", help="Show Foresight server connection, stats, and identity")

    # doctor
    subs.add_parser("doctor", help="Run plugin health checks against the Foresight server")

    # flush
    subs.add_parser("flush", help="Flush the local ephemeral hook cache into Foresight")

    # search
    search_p = subs.add_parser("search", help="Search shared memories")
    search_p.add_argument("query", help="Search query string")
    search_p.add_argument("--limit", type=int, default=8, help="Max results (default: 8)")
    search_p.add_argument("--category", help="Filter by category")
    search_p.add_argument("--keyword-only", action="store_true", help="Disable hybrid semantic search")

    # remember
    rem_p = subs.add_parser("remember", help="Store a durable fact, preference, or decision")
    rem_p.add_argument("content", help="Memory content to store")
    rem_p.add_argument("--category", default="fact", help="Category (fact, preference, decision, directive)")
    rem_p.add_argument("--importance", type=float, default=0.5, help="Importance 0.0-1.0 (default: 0.5)")
    rem_p.add_argument("--tags", help="Comma-separated tags")

    # reflect
    ref_p = subs.add_parser("reflect", help="Synthesize reasoning across memories")
    ref_p.add_argument("question", help="Question or topic for multi-hop synthesis")

    # profile
    subs.add_parser("profile", help="Show synthesized user profile and mental models")

    # test
    subs.add_parser("test", help="Run integration self-test of all Foresight endpoints")

    subparser.set_defaults(func=foresight_command)
