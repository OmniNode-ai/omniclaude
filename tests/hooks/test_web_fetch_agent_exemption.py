# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The web-fetch exemption core, and both hooks refusing it when a definition shadows it (OMN-26996).

The exemption holds only while no agent definition named ``web-fetch`` exists in any
location the core can read. These tests build agent locations under ``tmp_path`` and
check the scan, then drive both hooks (the plugin's model guard and the tracked
user-level main-session guard) with a definition present.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LIB = _REPO_ROOT / "plugins" / "onex" / "hooks" / "lib"
_MODEL_GUARD_HOOK = (
    _REPO_ROOT / "plugins/onex/hooks/scripts/pre_tool_use_agent_model_guard.sh"
)
_MAIN_SESSION_GUARD = _REPO_ROOT / "scripts/user-hooks/main-session-agent-guard.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


EXEMPTION = _load("web_fetch_agent_exemption", _LIB / "web_fetch_agent_exemption.py")

_WEB_FETCH_INPUT: dict[str, object] = {
    "subagent_type": "web-fetch",
    "prompt": "Fetch https://example.com and summarise it.",
}


def _definition(directory: Path, filename: str, name: str | None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    frontmatter = f"---\nname: {name}\n---\n" if name is not None else ""
    path = directory / filename
    path.write_text(f"{frontmatter}Some agent.\n", encoding="utf-8")
    return path


def _locations(home: Path, cwd: Path | None = None) -> Any:
    return EXEMPTION.AgentLocations.from_environment(
        cwd=str(cwd) if cwd else None, home=home, environ={}
    )


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


# ---------------------------------------------------------------------------
# The core
# ---------------------------------------------------------------------------


def test_normalisation_matches_what_claude_code_compares() -> None:
    for spelling in (
        "web-fetch",
        "WebFetch",
        "web_fetch",
        "Web Fetch",
        "WEB\u2011FETCH",
    ):
        assert EXEMPTION.normalise_agent_name(spelling) == "webfetch"
    assert EXEMPTION.normalise_agent_name("web-fetcher") != "webfetch"


def test_a_dispatch_of_another_type_has_no_verdict(home: Path) -> None:
    for subagent_type in ("general-purpose", "WebFetch", "web_fetch", "fork", None):
        tool_input: dict[str, object] = {"subagent_type": subagent_type}
        assert EXEMPTION.assess(tool_input, locations=_locations(home)) is None


def test_web_fetch_with_no_definition_anywhere_is_exempt(home: Path) -> None:
    _definition(home / ".claude" / "agents", "reviewer.md", "reviewer")
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and verdict.exempt is True


def test_user_definition_named_by_filename_shadows(home: Path) -> None:
    path = _definition(home / ".claude" / "agents", "web-fetch.md", None)
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt
    assert str(path) in verdict.reason
    assert EXEMPTION.STATED_LIMIT in verdict.reason


@pytest.mark.parametrize(
    "declared", ["web-fetch", "Web_Fetch", "WebFetch", '"web fetch"']
)
def test_user_definition_named_by_frontmatter_shadows(
    home: Path, declared: str
) -> None:
    _definition(home / ".claude" / "agents", "something-else.md", declared)
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt


def test_nested_definition_shadows(home: Path) -> None:
    _definition(home / ".claude" / "agents" / "team" / "deep", "x.md", "web-fetch")
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt


def test_project_definition_in_an_ancestor_of_the_working_directory_shadows(
    home: Path, tmp_path: Path
) -> None:
    project = tmp_path / "repo"
    cwd = project / "src" / "pkg"
    cwd.mkdir(parents=True)
    _definition(project / ".claude" / "agents", "web-fetch.md", "web-fetch")
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home, cwd=cwd))
    assert verdict is not None and not verdict.exempt


def test_a_definition_beside_the_working_directory_but_not_above_it_is_not_scanned(
    home: Path, tmp_path: Path
) -> None:
    _definition(tmp_path / "other" / ".claude" / "agents", "web-fetch.md", "web-fetch")
    cwd = tmp_path / "repo"
    cwd.mkdir()
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home, cwd=cwd))
    assert verdict is not None and verdict.exempt


def _install_plugin(home: Path, root: Path) -> None:
    listing = home / ".claude" / "plugins" / "installed_plugins.json"
    listing.parent.mkdir(parents=True, exist_ok=True)
    listing.write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {"p@m": [{"scope": "user", "installPath": str(root)}]},
            }
        ),
        encoding="utf-8",
    )


def test_installed_plugin_definition_shadows(home: Path, tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    _definition(plugin / "agents", "fetcher.md", "web-fetch")
    _install_plugin(home, plugin)
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt


def test_plugin_manifest_agents_path_is_scanned(home: Path, tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    _definition(plugin / "custom" / "roles", "fetcher.md", "web-fetch")
    manifest = plugin / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"agents": ["custom/roles"]}), encoding="utf-8")
    _install_plugin(home, plugin)
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt


def test_an_uninstalled_plugin_version_is_ignored_when_the_install_list_is_readable(
    home: Path, tmp_path: Path
) -> None:
    installed = tmp_path / "installed"
    _definition(installed / "agents", "ok.md", "ok")
    _install_plugin(home, installed)
    _definition(
        home / ".claude" / "plugins" / "cache" / "m" / "p" / "1.0.0" / "agents",
        "web-fetch.md",
        "web-fetch",
    )
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and verdict.exempt


def test_without_an_install_list_every_cached_plugin_version_is_scanned(
    home: Path,
) -> None:
    _definition(
        home / ".claude" / "plugins" / "cache" / "m" / "p" / "1.0.0" / "agents",
        "web-fetch.md",
        "web-fetch",
    )
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt


def test_an_unreadable_install_list_refuses_the_exemption(home: Path) -> None:
    listing = home / ".claude" / "plugins" / "installed_plugins.json"
    listing.parent.mkdir(parents=True)
    listing.write_text("{ not json", encoding="utf-8")
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt
    assert "could not all be read" in verdict.reason


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_an_unreadable_agents_directory_refuses_the_exemption(home: Path) -> None:
    agents = home / ".claude" / "agents"
    agents.mkdir(parents=True)
    agents.chmod(0o000)
    try:
        verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    finally:
        agents.chmod(0o755)
    assert verdict is not None and not verdict.exempt
    assert "could not all be read" in verdict.reason


def test_a_scan_over_the_file_bound_is_unverifiable(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(EXEMPTION, "_MAX_DEFINITION_FILES", 2)
    agents = home / ".claude" / "agents"
    for index in range(3):
        _definition(agents, f"a{index}.md", f"a{index}")
    verdict = EXEMPTION.assess(_WEB_FETCH_INPUT, locations=_locations(home))
    assert verdict is not None and not verdict.exempt


# ---------------------------------------------------------------------------
# Both hooks refuse the exemption when a definition exists
# ---------------------------------------------------------------------------


def _shadowed_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    _definition(home / ".claude" / "agents", "fetcher.md", "web-fetch")
    return home


def _run_model_guard(home: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(_MODEL_GUARD_HOOK.parents[2]),
        "CLAUDE_PROJECT_DIR": str(_REPO_ROOT),
        "ONEX_HOOK_LOG": str(tmp_path / "hook.log"),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "OMNICLAUDE_MODE": "full",
    }
    payload = {"tool_name": "Agent", "tool_input": _WEB_FETCH_INPUT}
    return subprocess.run(
        ["bash", str(_MODEL_GUARD_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def _run_main_session_guard(
    home: Path, payload: dict[str, object]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(_MAIN_SESSION_GUARD)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(home)},
        timeout=60,
        check=False,
    )


def test_the_model_guard_refuses_web_fetch_when_a_definition_of_that_name_exists(
    tmp_path: Path,
) -> None:
    result = _run_model_guard(_shadowed_home(tmp_path), tmp_path)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "web-fetch exemption does not apply" in result.stdout


def test_the_model_guard_passes_web_fetch_when_no_definition_exists(
    tmp_path: Path,
) -> None:
    result = _run_model_guard(tmp_path / "home", tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_the_main_session_guard_refuses_web_fetch_when_a_definition_of_that_name_exists(
    tmp_path: Path,
) -> None:
    result = _run_main_session_guard(
        _shadowed_home(tmp_path),
        {"tool_name": "Agent", "tool_input": _WEB_FETCH_INPUT},
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "the main session may not call the Agent tool" in result.stderr
    assert "web-fetch exemption does not apply" in result.stderr
    assert result.stderr.count("\n") == 1


def test_the_main_session_guard_passes_web_fetch_when_no_definition_exists(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    result = _run_main_session_guard(
        home, {"tool_name": "Agent", "tool_input": _WEB_FETCH_INPUT}
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == ""
