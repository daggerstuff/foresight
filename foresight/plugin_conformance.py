"""Plugin conformance harness (FOR-71).

Proves each plugin in ``plugins/`` actually works rather than merely
containing the right files:

* contract checks — manifest parses against the specVersion-1 contract and
  every declared artifact path exists;
* SDK adoption — informational check for use of the shared Python/TS SDKs;
* functional hook probe — every artifact the manifest declares as ``hook`` and
  ships as Python is executed in a real child process against an in-process
  stub Foresight server. The probe asserts the benefit marker
  (``[FORESIGHT CONTINUITY CONTEXT]``) reaches stdout and that this hook
  really called ``/ui/api/inject``;
* fail-safe probe — the same hook is re-run against an unreachable server
  and must exit 0 without a traceback, proving a down Foresight never breaks
  the host agent session.

Plugins without a runnable hook surface (provider packages, TS extensions)
report ``skip`` for the functional checks — their conformance is covered by
their own test suites until host-fixture agents land (FOR-72+).

CLI::

    python -m foresight.plugin_conformance [plugins_dir] [--json] [--filter ID]

Exit status is 1 when any check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar, NamedTuple

from foresight import plugin_manifest

OK = "pass"
FAIL = "fail"
SKIP = "skip"

HOOK_STDIN = json.dumps(
    {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "conformance-probe",
        "prompt": "conformance probe: recall my preferences",
    }
)
BENEFIT_MARKER = "[FORESIGHT CONTINUITY CONTEXT]"
HOOK_TIMEOUT = 30
STUB_FORMATTED = "## Relevant memories\n- prefers concise answers"

_SDK_MARKERS = ("foresight_plugin_sdk", "@foresight/plugin-sdk")


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""


@dataclass
class PluginReport:
    plugin_id: str
    plugin_dir: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def status(self) -> str:
        if any(c.status == FAIL for c in self.checks):
            return FAIL
        if any(c.status == SKIP for c in self.checks):
            return SKIP
        return OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin": self.plugin_id,
            "dir": self.plugin_dir,
            "status": self.status,
            "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in self.checks],
        }


class _StubHandler(BaseHTTPRequestHandler):
    requests: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        type(self).requests.append(self.path)
        if self.path == "/ui/api/inject":
            payload: dict[str, Any] = {
                "formatted": STUB_FORMATTED,
                "top_score": 0.5,
                "static_and_safety": "",
            }
        else:
            payload = {}
        raw = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: Any) -> None:
        pass


class _StubServer:
    """In-process stub Foresight server for functional probes."""

    def __init__(self) -> None:
        self._handler: type[_StubHandler] = type(
            "ConformanceStubHandler",
            (_StubHandler,),
            {"requests": []},
        )
        self._server = HTTPServer(("127.0.0.1", 0), self._handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def requests(self) -> list[str]:
        return list(self._handler.requests)

    def reset(self) -> None:
        """Forget recorded requests so the next hook is judged on its own calls."""

        self._handler.requests.clear()

    def __enter__(self) -> _StubServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._thread.join(timeout=5)


def _check_manifest(plugin_dir: Path) -> tuple[plugin_manifest.PluginManifest | None, CheckResult]:
    manifest_path = plugin_dir / plugin_manifest.PLUGIN_MANIFEST_FILENAME
    try:
        manifest = plugin_manifest.load_plugin_manifest(manifest_path)
    except Exception as exc:
        return None, CheckResult("manifest-valid", FAIL, f"{manifest_path.name}: {exc}")
    return manifest, CheckResult("manifest-valid", OK, f"specVersion {manifest.spec_version}")


_MIN_REPO_PARENT_DEPTH = 2


def _repo_root(plugin_dir: Path) -> Path:
    """The repository that carries the plugin; ``<plugins-root>/<plugin>`` when it is not checked out."""

    for candidate in plugin_dir.parents:
        if (candidate / ".git").exists():
            return candidate
    if len(plugin_dir.parents) >= _MIN_REPO_PARENT_DEPTH:
        return plugin_dir.parent.parent
    return plugin_dir


def _ships_source(plugin_dir: Path, artifact: plugin_manifest.PluginArtifact) -> bool:
    """True when the artifact is copied in at install time and its origin ships in this checkout.

    An artifact that declares ``source`` is written to ``path`` by the plugin's own
    installer (``install.sh`` copies ``plugins/sdk/python/foresight_plugin_sdk.py`` next
    to the hook), so ``path`` does not exist until the plugin is installed. ``source`` is
    repository-relative by contract, so it resolves against the repository root and never
    against a path that climbs out of it: an origin outside the checkout is not something
    this repository ships.
    """
    if artifact.source is None:
        return False
    root = _repo_root(plugin_dir)
    origin = (root / artifact.source).resolve()
    if not origin.is_relative_to(root):
        return False
    return origin.is_file()


def _shipped(plugin_dir: Path, artifact: plugin_manifest.PluginArtifact) -> bool:
    """True when the artifact's content is present: its declared origin, else its own path."""

    if artifact.source is not None:
        return _ships_source(plugin_dir, artifact)
    return (plugin_dir / artifact.path).exists()


def _check_artifacts(plugin_dir: Path, manifest: plugin_manifest.PluginManifest) -> CheckResult:
    missing = [a.path for a in manifest.artifacts if not _shipped(plugin_dir, a)]
    if missing:
        return CheckResult("artifacts-exist", FAIL, f"missing: {', '.join(missing)}")
    return CheckResult("artifacts-exist", OK, f"{len(manifest.artifacts)} artifacts")


def _check_sdk_adoption(plugin_dir: Path, manifest: plugin_manifest.PluginManifest) -> CheckResult:
    haystacks: list[str] = []
    for artifact in manifest.artifacts:
        path = plugin_dir / artifact.path
        if path.is_file() and path.suffix in {".py", ".ts", ".js", ".json", ".sh"}:
            try:
                haystacks.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    if any(marker in text for text in haystacks for marker in _SDK_MARKERS):
        return CheckResult("sdk-adoption", OK, "uses shared plugin SDK")
    return CheckResult("sdk-adoption", SKIP, "no shared SDK import detected")


def _hook_artifacts(plugin_dir: Path, manifest: plugin_manifest.PluginManifest) -> list[Path]:
    # Only files the plugin directory ships can be executed; an install-time copy exists
    # at its destination after install.sh runs, never in the checkout. Python hooks run
    # under sys.executable; .js hooks run under node (fail-safe: no node means skip).
    paths = [
        plugin_dir / a.path
        for a in manifest.artifacts
        if a.type == plugin_manifest.ArtifactType.HOOK and a.path.endswith((".py", ".js"))
    ]
    return [path for path in paths if path.is_file()]


class HookRun(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


def _node_binary() -> str | None:
    """Path to ``node`` when available, else ``None`` (JS hook probes are skipped)."""

    return shutil.which("node")


def _hook_command(hook: Path) -> list[str] | None:
    """Interpreter + script for a hook artifact, or ``None`` when no runtime exists."""
    if hook.suffix == ".py":
        return [sys.executable, str(hook)]
    if hook.suffix == ".js":
        node = _node_binary()
        return [node, str(hook)] if node else None
    return None


async def _run_hook_async(hook: Path, foresight_url: str, work_dir: Path) -> HookRun:
    env = dict(os.environ)
    env["FORESIGHT_MCP_URL"] = foresight_url
    env["FORESIGHT_URL"] = foresight_url
    env["XDG_CACHE_HOME"] = str(work_dir / "cache")
    env["XDG_CONFIG_HOME"] = str(work_dir / "config")
    for key in ("FORESIGHT_API_KEY", "FORESIGHT_IDENTITY", "FORESIGHT_USER_ID", "FORESIGHT_HOOK_MODE"):
        env.pop(key, None)
    command = _hook_command(hook)
    if command is None:
        raise FileNotFoundError(f"no runtime for {hook.name}")
    process = await asyncio.create_subprocess_exec(
        *command,
        "prompt",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        cwd=str(work_dir),
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(HOOK_STDIN.encode()), timeout=HOOK_TIMEOUT)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    return HookRun(
        returncode=process.returncode or 0,
        stdout=stdout.decode("utf-8", "replace"),
        stderr=stderr.decode("utf-8", "replace"),
    )


def _run_hook(hook: Path, foresight_url: str, work_dir: Path) -> HookRun:
    return asyncio.run(_run_hook_async(hook, foresight_url, work_dir))


def _extension_artifacts(plugin_dir: Path, manifest: plugin_manifest.PluginManifest) -> list[Path]:
    """JS/TS extension entrypoints (hookless surfaces) the harness can execute."""
    paths = [
        plugin_dir / a.path
        for a in manifest.artifacts
        if a.type == plugin_manifest.ArtifactType.EXTENSION and a.path.endswith((".js", ".ts"))
    ]
    return [path for path in paths if path.is_file()]


_EXTENSION_PROBE_JS = """
import { pathToFileURL } from 'node:url'

const target = process.argv[2]
const captured = []
const originalFetch = globalThis.fetch
globalThis.fetch = async (url, init) => {
  captured.push(String(url))
  return originalFetch(url, init)
}

const isTs = target.endsWith('.ts')
let mod
try {
  const url = pathToFileURL(target).href + '?probe=' + Date.now()
  mod = await import(url)
} catch (err) {
  const message = String(err)
  // Missing host peer dependency (e.g. 'mastracode') or an unbuilt sibling
  // `.js` re-export means the artifact cannot run in this checkout (SKIP).
  // Any other import failure is a broken artifact (FAIL).
  const missing = /Cannot find (?:package|module) '([^']+)'/.exec(message)
  const specifier = missing ? missing[1] : ''
  const unbuiltSibling = specifier.endsWith('.js') && specifier.includes('/plugins/')
  const barePackage = Boolean(specifier) && !specifier.startsWith('.') && !specifier.startsWith('/')
  const unresolved = message.includes('ERR_MODULE_NOT_FOUND') && (barePackage || unbuiltSibling)
  console.log(JSON.stringify({ ok: false, skip: unresolved, reason: message }))
  process.exit(0)
}
const plugin = mod.default ?? mod.ForesightAutoInject ?? mod
if (typeof plugin !== 'function') {
  console.log(JSON.stringify({ ok: false, skip: true, reason: 'no default export function' }))
  process.exit(0)
}
const handlers = {}
const fakeApi = { on(event, handler) { handlers[event] = handler } }
let result
let returned = plugin(fakeApi)
if (returned && typeof returned.then === 'function') {
  returned = await returned
}
// OMP-style host API (ohmypi, omo, ...): the plugin registers handlers on the
// `pi` object (fakeApi.on). Hooks-object style (opencode, ...) returns an
// object of named hooks instead. Prefer whichever actually registered handlers,
// then fall back to the returned hooks object.
if (Object.keys(handlers).length > 0) {
  if (handlers.before_agent_start) {
    const returnedFromHandler = await handlers.before_agent_start(
      {},
      { sessionId: 'probe', injectContext(t) { result = t } },
    )
    if (!result && returnedFromHandler && returnedFromHandler.systemPrompt) {
      result = Array.isArray(returnedFromHandler.systemPrompt)
        ? returnedFromHandler.systemPrompt.join(String.fromCharCode(10))
        : String(returnedFromHandler.systemPrompt)
    }
  }
} else {
  const hooks = returned ?? {}
  if (hooks && hooks['experimental.chat.system.transform']) {
    const output = { system: [] }
    await hooks['experimental.chat.system.transform']({ prompt: 'conformance probe' }, output)
    result = output.system.join(String.fromCharCode(10))
  }
}
const injected = captured.some((u) => u.includes('/ui/api/inject') || u.includes('/mcp'))
const ok = Boolean(result && result.includes('[FORESIGHT'))
console.log(JSON.stringify({ ok, injected, result: String(result || '').slice(0, 200) }))
"""


async def _run_extension_probe(extension: Path, foresight_url: str, work_dir: Path) -> HookRun:
    node = _node_binary()
    if node is None:
        raise FileNotFoundError("node not available")
    env = dict(os.environ)
    env["FORESIGHT_MCP_URL"] = foresight_url
    env["FORESIGHT_URL"] = foresight_url
    env["XDG_CACHE_HOME"] = str(work_dir / "cache")
    env["XDG_CONFIG_HOME"] = str(work_dir / "config")
    for key in ("FORESIGHT_API_KEY", "FORESIGHT_IDENTITY", "FORESIGHT_USER_ID"):
        env.pop(key, None)
    script = work_dir / "probe-extension.mjs"
    script.write_text(_EXTENSION_PROBE_JS, encoding="utf-8")
    process = await asyncio.create_subprocess_exec(
        node,
        "--experimental-strip-types",
        str(script),
        str(extension),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        cwd=str(work_dir),
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=HOOK_TIMEOUT)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    return HookRun(
        returncode=process.returncode or 0,
        stdout=stdout.decode("utf-8", "replace"),
        stderr=stderr.decode("utf-8", "replace"),
    )


def _probe_extensions(plugin_dir: Path, manifest: plugin_manifest.PluginManifest) -> list[CheckResult]:
    """Run JS/TS extension artifacts against the stub server (functional probe only)."""
    extensions = _extension_artifacts(plugin_dir, manifest)
    if not extensions:
        return []
    if _node_binary() is None:
        return [CheckResult("functional-extension", SKIP, "node not available")]
    results: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="foresight-ext-conformance-") as tmp, _StubServer() as stub:
        work_dir = Path(tmp)
        for extension in extensions:
            rel = extension.relative_to(plugin_dir)
            stub.reset()
            try:
                proc = asyncio.run(_run_extension_probe(extension, stub.base_url, work_dir))
            except TimeoutError:
                results.append(CheckResult("functional-extension", FAIL, f"{rel}: timed out"))
                continue
            if proc.returncode != 0:
                results.append(
                    CheckResult("functional-extension", FAIL, f"{rel}: exit {proc.returncode}: {proc.stderr[:200]}")
                )
                continue
            payload = _parse_json_line(proc.stdout)
            if payload and payload.get("skip") is True:
                reason = payload.get("reason", "not an entrypoint")
                results.append(CheckResult("functional-extension", SKIP, f"{rel}: {reason}"))
            elif payload and payload.get("ok") and payload.get("injected"):
                results.append(CheckResult("functional-extension", OK, f"{rel}: inject called, marker emitted"))
            else:
                results.append(
                    CheckResult(
                        "functional-extension",
                        FAIL,
                        f"{rel}: probe={payload!r} stderr={proc.stderr[:160]!r}",
                    )
                )
    return results


def _parse_json_line(stdout: str) -> dict[str, Any] | None:
    for raw_line in reversed(stdout.splitlines()):
        candidate = raw_line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _probe_hooks(plugin_dir: Path, manifest: plugin_manifest.PluginManifest) -> list[CheckResult]:
    hooks = _hook_artifacts(plugin_dir, manifest)
    if not hooks:
        return [
            CheckResult(
                "functional-hook",
                SKIP,
                "no runnable hook artifact; covered by host-fixture agents (FOR-72+)",
            )
        ]
    results: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="foresight-conformance-") as tmp, _StubServer() as stub:
        work_dir = Path(tmp)
        for hook in hooks:
            rel = hook.relative_to(plugin_dir)
            if _hook_command(hook) is None:
                results.append(CheckResult("functional-hook", SKIP, f"{rel}: node not available"))
                continue
            stub.reset()
            try:
                proc = _run_hook(hook, stub.base_url, work_dir)
            except TimeoutError:
                results.append(CheckResult("functional-hook", FAIL, f"{rel}: timed out"))
                continue
            if proc.returncode != 0:
                results.append(
                    CheckResult("functional-hook", FAIL, f"{rel}: exit {proc.returncode}: {proc.stderr[:200]}")
                )
                continue
            saw_inject = "/ui/api/inject" in stub.requests
            has_marker = BENEFIT_MARKER in proc.stdout
            if saw_inject and has_marker:
                results.append(CheckResult("functional-hook", OK, f"{rel}: inject called, benefit marker emitted"))
            else:
                results.append(
                    CheckResult(
                        "functional-hook",
                        FAIL,
                        f"{rel}: inject_called={saw_inject} marker={has_marker} stdout={proc.stdout[:120]!r}",
                    )
                )

            try:
                dead = _run_hook(hook, "http://127.0.0.1:1", work_dir)
            except TimeoutError:
                # A hook that hangs on an unreachable server is the failure this
                # check exists to catch, so the timeout is a verdict about the
                # hook, not a crash of the harness.
                results.append(CheckResult("fail-safe", FAIL, f"{rel}: timed out with the server down"))
                continue
            if dead.returncode == 0 and "Traceback" not in dead.stderr:
                results.append(CheckResult("fail-safe", OK, f"{rel}: server-down exits cleanly"))
            else:
                results.append(
                    CheckResult(
                        "fail-safe",
                        FAIL,
                        f"{rel}: exit {dead.returncode} stderr={dead.stderr[:200]!r}",
                    )
                )
    return results


def check_plugin(plugin_dir: Path) -> PluginReport:
    plugin_dir = plugin_dir.resolve()
    report = PluginReport(plugin_id=plugin_dir.name, plugin_dir=str(plugin_dir))
    manifest, result = _check_manifest(plugin_dir)
    report.checks.append(result)
    if manifest is None:
        return report
    report.plugin_id = manifest.id
    report.checks.append(_check_artifacts(plugin_dir, manifest))
    report.checks.append(_check_sdk_adoption(plugin_dir, manifest))
    report.checks.extend(_probe_hooks(plugin_dir, manifest))
    report.checks.extend(_probe_extensions(plugin_dir, manifest))
    return report


def run_conformance(plugins_root: Path, only: str | None = None) -> list[PluginReport]:
    reports: list[PluginReport] = []
    for child in sorted(plugins_root.iterdir()):
        if not child.is_dir() or (only and child.name != only):
            continue
        if not (child / plugin_manifest.PLUGIN_MANIFEST_FILENAME).exists():
            continue
        reports.append(check_plugin(child))
    return reports


def _print_report(reports: list[PluginReport]) -> None:
    for report in reports:
        sys.stdout.write(f"{report.plugin_id}: {report.status.upper()}\n")
        for check in report.checks:
            sys.stdout.write(f"  [{check.status}] {check.name}: {check.detail}\n")
    counts = {status: sum(1 for r in reports if r.status == status) for status in (OK, FAIL, SKIP)}
    sys.stdout.write(f"\n{len(reports)} plugins — {counts[OK]} pass, {counts[FAIL]} fail, {counts[SKIP]} skip\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Foresight plugin conformance harness")
    parser.add_argument("plugins_dir", nargs="?", default="plugins", type=Path)
    parser.add_argument("--json", action="store_true", help="emit JSON report")
    parser.add_argument("--filter", default=None, help="only check the plugin with this directory name")
    args = parser.parse_args(argv)

    reports = run_conformance(args.plugins_dir, only=args.filter)
    if not reports:
        sys.stderr.write(f"no plugin manifests found under {args.plugins_dir}\n")
        return 1
    if args.json:
        sys.stdout.write(json.dumps([r.to_dict() for r in reports], indent=2) + "\n")
    else:
        _print_report(reports)
    return 1 if any(r.status == FAIL for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
