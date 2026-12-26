"""Tests for the plugin conformance harness (FOR-71)."""

from __future__ import annotations

import json
from pathlib import Path

from foresight import plugin_conformance as conformance

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = REPO_ROOT / "plugins"


def _report_for(reports, plugin_id: str):
    return next(r for r in reports if r.plugin_id == plugin_id)


def _check(report, name: str):
    return next(c for c in report.checks if c.name == name)


def _write_manifest(plugin_dir: Path, plugin_id: str, artifacts: list[dict]) -> None:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "foresight.plugin.json").write_text(
        json.dumps(
            {
                "specVersion": 1,
                "id": plugin_id,
                "name": plugin_id.title(),
                "version": "0.0.1",
                "targets": ["claude-code"],
                "surfaces": ["hooks"],
                "requires": {"foresight": ">=0.19.0", "transports": ["http"], "capabilities": []},
                "artifacts": artifacts,
            }
        )
    )


INJECTING_HOOK = (
    "import json, os, sys, urllib.request\n"
    "sys.stdin.read()\n"
    'url = os.environ["FORESIGHT_MCP_URL"]\n'
    "request = urllib.request.Request(\n"
    '    url + "/ui/api/inject",\n'
    '    data=json.dumps({"query": "continuity"}).encode(),\n'
    '    headers={"Content-Type": "application/json"},\n'
    ")\n"
    "urllib.request.urlopen(request, timeout=10).read()\n"
    "print({marker!r})\n"
)

SILENT_HOOK = "import sys\nsys.stdin.read()\nprint({marker!r})\n"


class TestRunConformance:
    def test_all_manifest_plugins_reported(self):
        reports = conformance.run_conformance(PLUGINS_DIR)
        ids = {r.plugin_id for r in reports}
        assert ids == {
            "claude",
            "codex",
            "copilot",
            "cursor",
            "gemini",
            "generic-mcp",
            "goose",
            "hermes",
            "mastracode",
            "ohmypi",
            "omo",
            "opencode",
            "smelt",
            "web",
        }

    def test_no_failures_on_repo_plugins(self):
        reports = conformance.run_conformance(PLUGINS_DIR)
        assert all(r.status != conformance.FAIL for r in reports)

    def test_claude_hook_functional_and_fail_safe(self):
        reports = conformance.run_conformance(PLUGINS_DIR)
        claude = _report_for(reports, "claude")
        functional = _check(claude, "functional-hook")
        assert functional.status == conformance.OK
        fail_safe = _check(claude, "fail-safe")
        assert fail_safe.status == conformance.OK

    def test_non_hook_plugins_skip_functional(self):
        reports = conformance.run_conformance(PLUGINS_DIR)
        for plugin_id in ("hermes", "mastracode"):
            report = _report_for(reports, plugin_id)
            assert _check(report, "functional-hook").status == conformance.SKIP
            assert _check(report, "manifest-valid").status == conformance.OK
            assert _check(report, "artifacts-exist").status == conformance.OK

    def test_filter_limits_to_one_plugin(self):
        reports = conformance.run_conformance(PLUGINS_DIR, only="hermes")
        assert [r.plugin_id for r in reports] == ["hermes"]


class TestCheckPlugin:
    def test_missing_artifact_fails(self, tmp_path: Path):
        plugin_dir = tmp_path / "broken"
        plugin_dir.mkdir()
        (plugin_dir / "foresight.plugin.json").write_text(
            json.dumps(
                {
                    "specVersion": 1,
                    "id": "broken",
                    "name": "Broken",
                    "version": "0.0.1",
                    "targets": ["claude-code"],
                    "surfaces": ["hooks"],
                    "requires": {"foresight": ">=0.19.0", "transports": ["http"], "capabilities": []},
                    "artifacts": [{"type": "hook", "path": "nope.py"}],
                }
            )
        )
        report = conformance.check_plugin(plugin_dir)
        assert report.status == conformance.FAIL
        assert _check(report, "artifacts-exist").status == conformance.FAIL
        assert "nope.py" in _check(report, "artifacts-exist").detail

    def test_artifact_installed_from_source_passes_when_source_ships(self, tmp_path: Path):
        plugin_dir = tmp_path / "plugins" / "copying"
        plugin_dir.mkdir(parents=True)
        origin = tmp_path / "plugins" / "sdk" / "python" / "shared_sdk.py"
        origin.parent.mkdir(parents=True)
        origin.write_text("MARKER = 1\n")
        (plugin_dir / "foresight.plugin.json").write_text(
            json.dumps(
                {
                    "specVersion": 1,
                    "id": "copying",
                    "name": "Copying",
                    "version": "0.0.1",
                    "targets": ["claude-code"],
                    "surfaces": ["hooks"],
                    "requires": {"foresight": ">=0.19.0", "transports": ["http"], "capabilities": []},
                    "artifacts": [
                        {
                            "type": "source",
                            "path": "hooks/shared_sdk.py",
                            "source": "plugins/sdk/python/shared_sdk.py",
                        }
                    ],
                }
            )
        )
        report = conformance.check_plugin(plugin_dir)
        assert _check(report, "artifacts-exist").status == conformance.OK

    def test_artifact_installed_from_source_fails_when_source_missing(self, tmp_path: Path):
        plugin_dir = tmp_path / "plugins" / "copying"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "foresight.plugin.json").write_text(
            json.dumps(
                {
                    "specVersion": 1,
                    "id": "copying",
                    "name": "Copying",
                    "version": "0.0.1",
                    "targets": ["claude-code"],
                    "surfaces": ["hooks"],
                    "requires": {"foresight": ">=0.19.0", "transports": ["http"], "capabilities": []},
                    "artifacts": [
                        {
                            "type": "source",
                            "path": "hooks/shared_sdk.py",
                            "source": "plugins/sdk/python/shared_sdk.py",
                        }
                    ],
                }
            )
        )
        report = conformance.check_plugin(plugin_dir)
        artifacts = _check(report, "artifacts-exist")
        assert artifacts.status == conformance.FAIL
        assert "hooks/shared_sdk.py" in artifacts.detail

    def test_invalid_manifest_fails_fast(self, tmp_path: Path):
        plugin_dir = tmp_path / "bad"
        plugin_dir.mkdir()
        (plugin_dir / "foresight.plugin.json").write_text("{not json")
        report = conformance.check_plugin(plugin_dir)
        assert report.status == conformance.FAIL
        assert report.checks[0].name == "manifest-valid"
        assert report.checks[0].status == conformance.FAIL

    def test_main_exit_codes(self, tmp_path: Path, capsys):
        assert conformance.main([str(PLUGINS_DIR)]) == 0
        out = capsys.readouterr().out
        assert "claude: PASS" in out
        assert conformance.main([str(tmp_path)]) == 1


class TestCliJson:
    def test_json_report_shape(self, capsys):
        code = conformance.main([str(PLUGINS_DIR), "--json", "--filter", "claude"])
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload[0]["plugin"] == "claude"
        assert payload[0]["status"] == "pass"
        names = {c["name"] for c in payload[0]["checks"]}
        assert {"manifest-valid", "artifacts-exist", "functional-hook", "fail-safe"} <= names


class TestHookTimeouts:
    def _plugin_with_hook(self, tmp_path: Path) -> Path:
        plugin_dir = tmp_path / "hung"
        plugin_dir.mkdir()
        (plugin_dir / "hook.py").write_text("raise SystemExit(0)\n")
        (plugin_dir / "foresight.plugin.json").write_text(
            json.dumps(
                {
                    "specVersion": 1,
                    "id": "hung",
                    "name": "Hung",
                    "version": "0.0.1",
                    "targets": ["claude-code"],
                    "surfaces": ["hooks"],
                    "requires": {"foresight": ">=0.19.0", "transports": ["http"], "capabilities": []},
                    "artifacts": [{"type": "hook", "path": "hook.py"}],
                }
            )
        )
        return plugin_dir

    def test_hung_fail_safe_probe_fails_instead_of_raising(self, tmp_path: Path, monkeypatch):
        plugin_dir = self._plugin_with_hook(tmp_path)
        calls: list[str] = []

        def fake_run_hook(hook: Path, foresight_url: str, _work_dir: Path) -> conformance.HookRun:
            calls.append(foresight_url)
            if foresight_url.startswith("http://127.0.0.1:1"):
                raise TimeoutError(f"{hook.name} exceeded {conformance.HOOK_TIMEOUT}s")
            return conformance.HookRun(returncode=0, stdout=conformance.BENEFIT_MARKER, stderr="")

        monkeypatch.setattr(conformance, "_run_hook", fake_run_hook)
        report = conformance.check_plugin(plugin_dir)
        fail_safe = _check(report, "fail-safe")
        assert fail_safe.status == conformance.FAIL
        assert "timed out" in fail_safe.detail
        assert any(url.startswith("http://127.0.0.1:1") for url in calls)


class TestHookSelection:
    def test_artifact_declared_as_another_type_is_not_executed(self, tmp_path: Path):
        plugin_dir = tmp_path / "typed"
        (plugin_dir / "hooks").mkdir(parents=True)
        ran = plugin_dir / "ran.txt"
        (plugin_dir / "hooks" / "tool.py").write_text(
            f"from pathlib import Path\nPath({str(ran)!r}).write_text('ran')\n"
        )
        _write_manifest(plugin_dir, "typed", [{"type": "skill", "path": "hooks/tool.py"}])

        report = conformance.check_plugin(plugin_dir)

        assert _check(report, "functional-hook").status == conformance.SKIP
        assert not ran.exists()

    def test_each_hook_is_judged_on_its_own_requests(self, tmp_path: Path):
        plugin_dir = tmp_path / "two"
        (plugin_dir / "hooks").mkdir(parents=True)
        marker = conformance.BENEFIT_MARKER
        (plugin_dir / "hooks" / "a_injects.py").write_text(INJECTING_HOOK.replace("{marker!r}", repr(marker)))
        (plugin_dir / "hooks" / "b_silent.py").write_text(SILENT_HOOK.replace("{marker!r}", repr(marker)))
        _write_manifest(
            plugin_dir,
            "two",
            [
                {"type": "hook", "path": "hooks/a_injects.py"},
                {"type": "hook", "path": "hooks/b_silent.py"},
            ],
        )

        report = conformance.check_plugin(plugin_dir)

        functional = [c for c in report.checks if c.name == "functional-hook"]
        assert [c.status for c in functional] == [conformance.OK, conformance.FAIL]
        assert "b_silent.py" in functional[1].detail
        assert report.status == conformance.FAIL


class TestDeclaredSource:
    def test_source_is_repository_relative_not_plugin_relative(self, tmp_path: Path):
        plugin_dir = tmp_path / "plugins" / "esc"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "escapee.py").write_text("X = 1\n")
        _write_manifest(
            plugin_dir,
            "esc",
            [{"type": "source", "path": "hooks/escapee.py", "source": "escapee.py"}],
        )

        report = conformance.check_plugin(plugin_dir)

        assert _check(report, "artifacts-exist").status == conformance.FAIL

    def test_source_that_climbs_out_of_the_repository_is_rejected(self, tmp_path: Path):
        plugin_dir = tmp_path / "plugins" / "esc"
        plugin_dir.mkdir(parents=True)
        (tmp_path / "outside.py").write_text("X = 1\n")
        _write_manifest(
            plugin_dir,
            "esc",
            [{"type": "source", "path": "hooks/outside.py", "source": "../outside.py"}],
        )

        report = conformance.check_plugin(plugin_dir)

        assert _check(report, "manifest-valid").status == conformance.FAIL
        assert report.status == conformance.FAIL

    def test_declared_source_must_ship_even_when_the_destination_exists(self, tmp_path: Path):
        plugin_dir = tmp_path / "plugins" / "keep"
        (plugin_dir / "hooks").mkdir(parents=True)
        (plugin_dir / "hooks" / "kept.py").write_text("X = 1\n")
        _write_manifest(
            plugin_dir,
            "keep",
            [
                {
                    "type": "source",
                    "path": "hooks/kept.py",
                    "source": "plugins/sdk/python/missing.py",
                }
            ],
        )

        report = conformance.check_plugin(plugin_dir)
        artifacts = _check(report, "artifacts-exist")

        assert artifacts.status == conformance.FAIL
        assert "hooks/kept.py" in artifacts.detail
